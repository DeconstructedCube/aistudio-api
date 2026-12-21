"""Account failover and concurrency orchestration."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from aistudio_api.api.state import runtime_state
from aistudio_api.domain.errors import QuotaErrorInfo
from aistudio_api.infrastructure.gateway.session import GatewaySession, SessionContext
from aistudio_api.infrastructure.utils.logger import get_logger

if TYPE_CHECKING:
    from aistudio_api.application.account_rotator import AccountRotator
    from aistudio_api.infrastructure.account.account_models import AccountMeta

logger = get_logger("orchestrator")
MAX_RETRIES = 5


def get_max_retries() -> int:
    """Resolve effective max_retries from config.yaml (or respect test-monkeypatched MAX_RETRIES)."""
    if MAX_RETRIES != 5:
        return max(1, int(MAX_RETRIES))
    try:
        from aistudio_api.infrastructure.config import get_configured_rotator_settings

        cfg = get_configured_rotator_settings()
        raw = cfg.get("max_retries")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return max(1, int(raw))
    except Exception:
        pass
    return max(1, int(MAX_RETRIES))


_switch_lock: asyncio.Lock | None = None
_switch_lock_loop: asyncio.AbstractEventLoop | None = None
_last_switch_time: float = 0.0


def _get_switch_lock() -> asyncio.Lock:
    global _switch_lock, _switch_lock_loop
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if _switch_lock is None or _switch_lock_loop is not loop:
        _switch_lock = asyncio.Lock()
        _switch_lock_loop = loop
    return _switch_lock


def _matches_allowed_tiers(
    account: AccountMeta | None, allowed_tier_keys: set[str]
) -> bool:
    if not allowed_tier_keys:
        return True
    if account is None:
        return False
    from aistudio_api.infrastructure.account.benefit_tier import normalize_benefit_tier

    return normalize_benefit_tier(account.tier).lower() in allowed_tier_keys


def _can_reuse_account(
    account: AccountMeta | None,
    rotator: AccountRotator,
    *,
    model: str | None,
    allowed_tier_keys: set[str],
) -> bool:
    """Check whether account satisfies tier constraints and is currently available."""
    return bool(
        account is not None
        and account.id
        and _matches_allowed_tiers(account, allowed_tier_keys)
        and rotator.is_account_available(account.id, model=model)
    )


def _is_session_bound_to_account(account_id: str) -> bool:
    """注册表目标、凭据路径、Cookie 代际、登录索引和权益一致时才能复用会话。"""
    account_service = runtime_state.account_service
    client = runtime_state.client
    if account_service is None or client is None or client.session is None:
        return False
    account = account_service.get_active_account()
    context = client.session.active_context
    if (
        account is None
        or account.id != account_id
        or not account.enabled
        or not isinstance(context, SessionContext)
        or not client.session.is_ready
        or not context.cookies
    ):
        return False
    auth_path = account_service.get_account_auth_path(account_id)
    if auth_path is None or context.auth_file != str(auth_path):
        return False
    from aistudio_api.infrastructure.account.benefit_tier import normalize_benefit_tier

    return bool(
        context.cookie_id == (account.cookie_id or "")
        and context.auth_user == (account.auth_user or "0")
        and normalize_benefit_tier(context.tier) == normalize_benefit_tier(account.tier)
    )


def _clear_gateway_context() -> None:
    """无可用目标时清空内存凭据，禁止旧的禁用会话继续被新请求使用。"""
    client = runtime_state.client
    if client is not None and client.session is not None:
        client.session.set_ready_context(SessionContext())


async def _ensure_bound_account(
    account_id: str, *, force_refresh: bool = False
) -> bool:
    """持有切号锁时完成实际会话交接，并验证激活结果。"""
    global _last_switch_time
    if not force_refresh and _is_session_bound_to_account(account_id):
        return True
    account_service = runtime_state.account_service
    client = runtime_state.client
    if account_service is None or client is None or client.session is None:
        _clear_gateway_context()
        return False
    account = account_service.get_account(account_id)
    if (
        account is None
        or not account.enabled
        or account_service.get_account_auth_path(account_id) is None
    ):
        _clear_gateway_context()
        return False
    try:
        result = await account_service.activate_account(account_id, client.session)
    except Exception:
        _clear_gateway_context()
        raise
    if result is None or not _is_session_bound_to_account(account_id):
        _clear_gateway_context()
        return False
    _last_switch_time = time.time()
    return True


def _resolve_model_tier_constraints(
    model: str | None,
) -> tuple[str, tuple[str, ...], set[str]]:
    """解析目标模型所需订阅层级、候选白名单与小写匹配集合。"""
    if not model:
        return "Free", (), set()
    from aistudio_api.infrastructure.account.benefit_tier import normalize_benefit_tier
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    if not model_discovery.is_paid_model(model):
        return "Free", (), set()
    raw_tiers = model_discovery.get_required_tiers(model)
    req_tier = raw_tiers[0] if raw_tiers else "Free"
    if raw_tiers:
        req_tiers = tuple(raw_tiers)
        allowed_keys = {normalize_benefit_tier(t).lower() for t in req_tiers}
        return req_tier, req_tiers, allowed_keys
    return req_tier, (), set()


def _resolve_allowed_tiers(
    model: str | None,
    required_tiers: tuple[str, ...] | list[str] | None,
) -> tuple[tuple[str, ...] | list[str] | None, set[str]]:
    if required_tiers:
        from aistudio_api.infrastructure.account.benefit_tier import (
            normalize_benefit_tier,
        )

        allowed_tier_keys = {normalize_benefit_tier(t).lower() for t in required_tiers}
        return required_tiers, allowed_tier_keys
    _, inferred_tiers, allowed_tier_keys = _resolve_model_tier_constraints(model)
    return (inferred_tiers or required_tiers), allowed_tier_keys


def _can_fast_reuse_active_account(
    *,
    model: str | None,
    failed_account_id: str | None,
    allowed_tier_keys: set[str],
    entry_time: float,
) -> bool:
    """Optimistic lock-free check when another coroutine already switched to a healthy account."""
    rotator = runtime_state.rotator
    account_service = runtime_state.account_service
    if rotator is None or account_service is None:
        return False
    cur_active = account_service.get_active_account()
    return bool(
        cur_active is not None
        and (cur_active.id != failed_account_id or _last_switch_time >= entry_time)
        and _can_reuse_account(
            cur_active,
            rotator,
            model=model,
            allowed_tier_keys=allowed_tier_keys,
        )
        and _is_session_bound_to_account(cur_active.id)
    )


def _should_reuse_under_lock(
    current_active: AccountMeta | None,
    rotator: AccountRotator,
    *,
    model: str | None,
    failed_account_id: str | None,
    allowed_tier_keys: set[str],
    entry_time: float,
    is_session_expired: bool,
) -> bool:
    if not _can_reuse_account(
        current_active,
        rotator,
        model=model,
        allowed_tier_keys=allowed_tier_keys,
    ):
        return False
    assert current_active is not None
    current_id = current_active.id
    switched_after_entry = _last_switch_time >= entry_time and (
        not is_session_expired or current_id != failed_account_id
    )
    switched_to_other = bool(failed_account_id and current_id != failed_account_id)
    return switched_after_entry or switched_to_other


def _handle_no_next_account(
    rotator: AccountRotator,
    current_active: AccountMeta | None,
    *,
    model: str | None,
    failed_account_id: str | None,
    allowed_tier_keys: set[str],
    is_session_expired: bool,
) -> bool:
    if is_session_expired:
        logger.error("账号 %s 登录态失效且无备用账号可用", failed_account_id)
    else:
        logger.warning(
            "无可用备用账号: model=%s, failed=%s",
            model,
            failed_account_id,
        )
    cur_stats = (
        rotator.get_account_stats(current_active.id)
        if current_active is not None
        else None
    )
    cur_wrong_tier = bool(
        allowed_tier_keys
        and current_active is not None
        and not _matches_allowed_tiers(current_active, allowed_tier_keys)
    )
    # 仅当当前会话本身不可用（无账号、禁用、失效或订阅不足）时清空会话；
    # 仅在目标 model 上触发 429 冷却时保留会话供其他可用模型继续复用。
    if (
        current_active is None
        or not current_active.enabled
        or (cur_stats is not None and cur_stats.session_expired)
        or cur_wrong_tier
    ):
        _clear_gateway_context()
    return False


async def _apply_selected_account(
    rotator: AccountRotator,
    current_active: AccountMeta | None,
    next_account: AccountMeta,
    *,
    model: str | None,
    failed_account_id: str | None,
    allowed_tier_keys: set[str],
    is_session_expired: bool,
) -> bool:
    global _last_switch_time
    current_id = current_active.id if current_active else None
    if (
        current_id is None
        or next_account.id != current_id
        or not _is_session_bound_to_account(next_account.id)
    ):
        activated = await _ensure_bound_account(next_account.id, force_refresh=True)
        if activated:
            _last_switch_time = time.time()
            rotator.record_dispatched(next_account.id)
            logger.info(
                "切换账号: %s -> %s (tier=%s), model=%s",
                current_id,
                next_account.id,
                next_account.tier,
                model,
            )
        return activated

    # 登录态失效严禁在原账号原地重试
    if is_session_expired and (
        failed_account_id == current_id or next_account.id == failed_account_id
    ):
        logger.error("账号 %s 登录态已失效，跳过原地重试", failed_account_id)
        _clear_gateway_context()
        return False

    # 单账号模式或所有其他账号均不可用时（非登录态失效，如偶发 403/传输抖动），强制刷新当前会话
    if failed_account_id and failed_account_id == current_id:
        logger.info("无其他备用账号，重置当前会话: account=%s", current_id)
        activated = await _ensure_bound_account(current_id, force_refresh=True)
        if activated:
            rotator.clear_auth_errors(current_id)
            _last_switch_time = time.time()
        return activated

    if _can_reuse_account(
        current_active,
        rotator,
        model=model,
        allowed_tier_keys=allowed_tier_keys,
    ):
        return await _ensure_bound_account(current_id)

    _clear_gateway_context()
    return False


async def try_switch_account(
    model: str | None = None,
    failed_account_id: str | None = None,
    required_tiers: tuple[str, ...] | list[str] | None = None,
    *,
    is_session_expired: bool = False,
    expected_cookie_id: str | None = None,
) -> bool:
    """尝试切换到下一个对目标 model 可用的账号。防止并发级联切号。"""
    entry_time = time.time()
    required_tiers, allowed_tier_keys = _resolve_allowed_tiers(model, required_tiers)

    # 乐观快速预检：若无需记录永久失效/短时隔离，且当前活跃账号已被并发请求切换至健康状态，直接免锁复用
    if (
        failed_account_id
        and not is_session_expired
        and _can_fast_reuse_active_account(
            model=model,
            failed_account_id=failed_account_id,
            allowed_tier_keys=allowed_tier_keys,
            entry_time=entry_time,
        )
    ):
        return True

    async with _get_switch_lock():
        rotator = runtime_state.rotator
        account_service = runtime_state.account_service
        client = runtime_state.client

        if (
            rotator is None
            or account_service is None
            or client is None
            or client.session is None
        ):
            _clear_gateway_context()
            return False

        current_active = account_service.get_active_account()
        current_id = current_active.id if current_active else None

        # 等待切号锁期间可能已重新导入，旧认证结果不得处罚新代际。
        if (
            failed_account_id
            and expected_cookie_id is not None
            and not account_service.is_cookie_generation_current(
                failed_account_id, expected_cookie_id
            )
        ):
            logger.info(
                "忽略等待切号锁期间过期的认证结果: account=%s", failed_account_id
            )
            if current_active is not None and _can_reuse_account(
                current_active,
                rotator,
                model=model,
                allowed_tier_keys=allowed_tier_keys,
            ):
                return await _ensure_bound_account(current_active.id)
            # 忽略旧代际处罚，但仍须选择并绑定一个当前可用账号。
            failed_account_id = None
            is_session_expired = False

        # 当前代际的失效必须先记到失败账号，随后才能复用并发已切换的健康会话。
        if failed_account_id and is_session_expired:
            rotator.record_session_expired(failed_account_id, model=model)

        if current_active is not None and _should_reuse_under_lock(
            current_active,
            rotator,
            model=model,
            failed_account_id=failed_account_id,
            allowed_tier_keys=allowed_tier_keys,
            entry_time=entry_time,
            is_session_expired=is_session_expired,
        ):
            logger.info(
                "复用并发已切换账号: account=%s, model=%s",
                current_active.id,
                model,
            )
            return await _ensure_bound_account(current_active.id)

        next_account = await rotator.get_next_account(
            model=model,
            current_account_id=current_id,
            failed_account_id=failed_account_id,
            required_tiers=required_tiers,
            is_session_expired=is_session_expired,
        )
        if next_account is None:
            return _handle_no_next_account(
                rotator,
                current_active,
                model=model,
                failed_account_id=failed_account_id,
                allowed_tier_keys=allowed_tier_keys,
                is_session_expired=is_session_expired,
            )

        return await _apply_selected_account(
            rotator,
            current_active,
            next_account,
            model=model,
            failed_account_id=failed_account_id,
            allowed_tier_keys=allowed_tier_keys,
            is_session_expired=is_session_expired,
        )


async def _resolve_active_session_context() -> SessionContext | None:
    """解析并返回当前活跃账号对应的内存 SessionContext 快照。"""
    client = runtime_state.client
    session = getattr(client, "session", None) if client is not None else None
    if not isinstance(session, GatewaySession):
        return None
    account_svc = runtime_state.account_service
    if account_svc is not None:
        active_acc = account_svc.get_active_account()
        if active_acc is not None:
            auth_path = account_svc.get_account_auth_path(active_acc.id)
            if auth_path is not None:
                return await session.transition_to_account(
                    str(auth_path), force_refresh=False
                )
    if session.is_ready:
        return session.active_context
    return None


def _raise_missing_paid_tier_error(model: str | None, req_tier: str) -> None:
    from fastapi import HTTPException

    raise HTTPException(
        status_code=403,
        detail={
            "message": f"模型 '{model}' 需要 Google AI Studio {req_tier} 订阅，当前账号池中无就绪的付费账号。",
            "type": "permission_denied",
        },
    )


def _summarize_pool_unavailability(
    rotator: AccountRotator,
    enabled_pool: list[AccountMeta],
    model: str | None,
) -> tuple[list[float], int]:
    cooling_remaining: list[float] = []
    expired_count = 0
    for acc in enabled_pool:
        stats = rotator.get_account_stats(acc.id)
        if stats is None:
            continue
        if stats.session_expired:
            expired_count += 1
        elif not stats.is_available(model):
            cooling_remaining.append(stats.get_cooldown_remaining(model))
    return cooling_remaining, expired_count


def _raise_all_cooling_error(model: str | None, min_cd: float) -> None:
    from fastapi import HTTPException

    retry_after = str(max(1, int(min_cd)))
    if min_cd > 600:
        msg = (
            f"All accounts reached daily quota for model '{model or 'default'}'. "
            "Quota resets at 00:00 PST."
        )
    else:
        msg = (
            f"Rate limit exceeded (HTTP 429, retry after ~{retry_after}s): "
            "all eligible accounts are cooling down"
        )
    raise HTTPException(
        status_code=429,
        detail={"message": msg, "type": "rate_limit_exceeded"},
        headers={"Retry-After": retry_after},
    )


def _raise_no_available_account_error(
    model: str | None,
    req_tier: str,
    allowed_tiers: set[str],
) -> None:
    """区分付费订阅缺失(403)、全员 429 冷却(429)、全员失效(401)与无可用账号(503)。"""
    from fastapi import HTTPException

    account_svc = runtime_state.account_service
    rotator = runtime_state.rotator
    accounts = account_svc.list_accounts() if account_svc else []
    enabled_pool = [
        acc
        for acc in accounts
        if acc.enabled and _matches_allowed_tiers(acc, allowed_tiers)
    ]
    if allowed_tiers and not enabled_pool:
        _raise_missing_paid_tier_error(model, req_tier)
    if rotator is not None and enabled_pool:
        cooling_remaining, expired_count = _summarize_pool_unavailability(
            rotator, enabled_pool, model
        )
        if cooling_remaining:
            _raise_all_cooling_error(model, min(cooling_remaining))
        if expired_count == len(enabled_pool):
            raise HTTPException(
                status_code=401,
                detail={
                    "message": "All accounts have expired sessions. Please import fresh cookies.",
                    "type": "auth_error",
                },
            )
    if allowed_tiers:
        _raise_missing_paid_tier_error(model, req_tier)
    raise HTTPException(503, detail="No available accounts for this request.")


async def ensure_active_account(
    attempt: int, model: str | None = None
) -> SessionContext | None:
    """每次尝试核对真实会话绑定并返回 SessionContext 快照，权益不足时抢切，并遵循调度策略轮转。"""
    from aistudio_api.infrastructure.account.benefit_tier import normalize_benefit_tier

    account_svc = runtime_state.account_service
    rotator = runtime_state.rotator
    current = account_svc.get_active_account() if account_svc else None
    req_tier, req_tiers, allowed_tiers = _resolve_model_tier_constraints(model)

    # 核心拦截：检测目标模型是否为 Paid 模型且当前账号层级不满足要求
    if allowed_tiers and not _matches_allowed_tiers(current, allowed_tiers):
        cur_tier = normalize_benefit_tier(current.tier if current else None)
        logger.info(
            "模型 %s 要求 %s 订阅，当前账号 %s (%s)，切换至对应等级账号",
            model,
            req_tier,
            current.id if current else "none",
            cur_tier,
        )
        switched = await try_switch_account(model=model, required_tiers=req_tiers)
        if not switched:
            logger.warning(
                "模型 %s 要求 %s 订阅，当前无可用对应等级账号",
                model,
                req_tier,
            )
            _raise_no_available_account_error(model, req_tier, allowed_tiers)
        return await _resolve_active_session_context()

    if (
        current is not None
        and rotator is not None
        and rotator.is_account_available(current.id, model=model)
    ):
        # 首次尝试按配置策略（sticky / round_robin / 配额阈值）评估是否需要轮转账号；
        # 若为 sticky 且当前活跃健康账号未达软阈值，可直接免锁短路复用。
        if attempt == 0:
            preferred = await rotator.get_next_account(
                model=model,
                current_account_id=current.id,
                required_tiers=req_tiers or None,
            )
            if preferred is not None and preferred.id != current.id:
                async with _get_switch_lock():
                    if rotator.is_account_available(
                        preferred.id, model=model
                    ) and await _ensure_bound_account(preferred.id, force_refresh=True):
                        rotator.record_dispatched(preferred.id)
                        return await _resolve_active_session_context()

        if _is_session_bound_to_account(current.id):
            rotator.record_dispatched(current.id)
            client_obj = runtime_state.client
            bound_ctx = (
                client_obj.session.active_context
                if client_obj is not None and client_obj.session is not None
                else None
            )
            if isinstance(bound_ctx, SessionContext):
                return bound_ctx
            return await _resolve_active_session_context()
        async with _get_switch_lock():
            # 等锁期间目标可能变化，只为最新且可用的注册表目标同步凭据。
            current = account_svc.get_active_account() if account_svc else None
            if current is not None and _can_reuse_account(
                current,
                rotator,
                model=model,
                allowed_tier_keys=allowed_tiers,
            ):
                logger.info(
                    "同步注册表与实际会话: account=%s, 尝试=%d",
                    current.id,
                    attempt + 1,
                )
                if await _ensure_bound_account(current.id):
                    rotator.record_dispatched(current.id)
                    return await _resolve_active_session_context()
                # 当前账号凭据损坏时退出锁，继续尝试健康备用账号。

    if not await try_switch_account(
        model=model,
        failed_account_id=current.id if current else None,
        required_tiers=req_tiers or None,
    ):
        _raise_no_available_account_error(model, req_tier, allowed_tiers)
    return await _resolve_active_session_context()


def record_rotator_event(
    event: str,
    model: str | None = None,
    usage: dict[str, object] | None = None,
    account_id: str | None = None,
    *,
    daily: bool = False,
    quota_info: QuotaErrorInfo | None = None,
) -> None:
    """记录指定账号事件；未指定时沿用活跃账号，显式未知目标不能回退。"""
    rotator = runtime_state.rotator
    if not rotator:
        return
    account_service = runtime_state.account_service
    if account_id is not None:
        if not account_id or (
            account_service is not None
            and account_service.get_account(account_id) is None
        ):
            return
        target_account_id = account_id
    else:
        account = account_service.get_active_account() if account_service else None
        if account is None:
            return
        target_account_id = account.id
    if event == "success":
        rotator.record_success(target_account_id, model=model, usage=usage)
    elif event == "rate_limited":
        kwargs: dict[str, object] = {"model": model}
        if daily:
            kwargs["daily"] = True
        if quota_info is not None:
            kwargs["quota_info"] = quota_info
        rotator.record_rate_limited(target_account_id, **kwargs)  # type: ignore[arg-type]
    elif event == "auth_error":
        rotator.record_auth_error(target_account_id, model=model)
    elif event == "error":
        rotator.record_error(target_account_id, model=model)


__all__ = [
    "MAX_RETRIES",
    "ensure_active_account",
    "get_max_retries",
    "record_rotator_event",
    "try_switch_account",
]
