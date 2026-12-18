"""Account-aware retry policies, 403 tiered recovery, and call history recording."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal

from fastapi import HTTPException

from aistudio_api.api.state import runtime_state
from aistudio_api.application import account_orchestrator
from aistudio_api.application.account_orchestrator import (
    MAX_RETRIES,
    get_max_retries,
)
from aistudio_api.application.call_history import call_history_store
from aistudio_api.application.chat_service import NormalizedGeminiRequest
from aistudio_api.application.error_classifier import (
    SHORT_RATE_LIMIT_COOLDOWN_SECONDS,
    active_account_cooldown_remaining,
    clean_upstream_error_message,
    is_daily_quota_message,
)
from aistudio_api.domain.errors import (
    AccountRestrictedError,
    AccountVerificationRequiredError,
    AistudioError,
    AuthError,
    QuotaErrorInfo,
    RegionNotSupportedError,
    RequestError,
    SessionExpiredError,
    StaleSessionError,
    UsageLimitExceeded,
    is_transient_rpc_error,
    is_transport_error,
    parse_quota_error_info,
)
from aistudio_api.infrastructure.account import cookie_parser
from aistudio_api.infrastructure.account.account_store import AccountMeta
from aistudio_api.infrastructure.gateway.client import (
    AIStudioClient,
    PreparedRequest,
)
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.utils.logger import (
    get_logger,
    set_current_request_account,
)

logger = get_logger("api.gemini")

AUTH_403_MAX_RETRIES = 5

SwitchAccountFn = Callable[..., Awaitable[bool]]
RecordEventFn = Callable[..., None]


def effective_max_retries() -> int:
    if MAX_RETRIES != 5:
        return max(1, int(MAX_RETRIES))
    return get_max_retries()


def request_context_snapshot(client: AIStudioClient) -> SessionContext:
    """在签名前绑定本次账号，未知来源用空上下文阻止回退到新活跃账号。"""
    session = getattr(client, "session", None)
    context = getattr(session, "active_context", None) if session is not None else None
    return context if isinstance(context, SessionContext) else SessionContext()


def request_account(
    request_ctx: SessionContext | None,
) -> tuple[AccountMeta | None, str | None]:
    """按本次请求凭据定位账号，显式未知来源不能落到新的全局账号。"""
    account_svc = runtime_state.account_service
    if account_svc is None:
        return None, None
    if request_ctx is not None:
        if not request_ctx.auth_file:
            return None, None
        account_id = Path(request_ctx.auth_file).parent.name
        acc = account_svc.get_account(account_id)
        set_current_request_account(
            account_id,
            getattr(acc, "auth_user", None) if acc else request_ctx.auth_user,
        )
        return acc, account_id
    account = account_svc.get_active_account()
    if account is not None:
        set_current_request_account(
            getattr(account, "id", None), getattr(account, "auth_user", "0")
        )
    return account, getattr(account, "id", None) if account else None


def is_request_generation_current(request_ctx: SessionContext | None) -> bool:
    """认证结果只能影响生成该请求时使用的 Cookie 代际。"""
    account_svc = runtime_state.account_service
    if request_ctx is None or not request_ctx.auth_file or account_svc is None:
        return True
    return bool(
        account_svc.is_cookie_generation_current(
            Path(request_ctx.auth_file).parent.name, request_ctx.cookie_id
        )
    )


def record_call_history(
    *,
    endpoint: str,
    model: str,
    status: Literal["success", "rate_limited", "error"],
    http_status: int,
    request_ctx: SessionContext | None,
    stream: bool = False,
    duration_ms: float = 0.0,
    ttft_ms: float | None = None,
    usage: dict[str, object] | None = None,
    finish_reason: str | None = None,
    error_message: str = "",
    cooldown_seconds: int | None = None,
    limit_unit: str = "",
    limit_value: int | None = None,
    dimension: str = "",
) -> None:
    acc, acc_id = request_account(request_ctx)
    acc_name = ""
    auth_user = request_ctx.auth_user if request_ctx is not None else ""
    tier = request_ctx.tier if request_ctx is not None else ""
    if acc is not None:
        acc_name = (
            getattr(acc, "email", None)
            or getattr(acc, "name", None)
            or str(getattr(acc, "id", "") or "")
        )
        auth_user = str(getattr(acc, "auth_user", None) or auth_user or "")
        tier = str(getattr(acc, "tier", None) or tier or "")
    call_history_store.record(
        endpoint=endpoint,
        model=model,
        status=status,
        http_status=http_status,
        stream=stream,
        duration_ms=duration_ms,
        ttft_ms=ttft_ms,
        account_id=acc_id or "",
        account_name=acc_name,
        auth_user=auth_user,
        tier=tier,
        usage=usage,
        finish_reason=finish_reason,
        error_message=error_message,
        cooldown_seconds=cooldown_seconds,
        limit_unit=limit_unit,
        limit_value=limit_value,
        dimension=dimension,
    )


def record_request_rotator_event(
    event: Literal["auth_error", "rate_limited", "error", "success"],
    *,
    model: str,
    request_ctx: SessionContext | None,
    usage: dict[str, object] | None = None,
    daily: bool = False,
    quota_info: QuotaErrorInfo | None = None,
    record_event: RecordEventFn | None = None,
) -> None:
    """只记录本次请求的当前代际账号，未知或已删除来源不影响新活跃账号。"""
    emit_event = record_event or account_orchestrator.record_rotator_event
    if request_ctx is None:
        emit_event(event, model=model, usage=usage, daily=daily, quota_info=quota_info)
        return
    if not request_ctx.auth_file:
        return
    account, account_id = request_account(request_ctx)
    rotator = runtime_state.rotator
    if (
        account is None
        or account_id is None
        or rotator is None
        or not is_request_generation_current(request_ctx)
    ):
        return
    if daily or quota_info is not None:
        emit_event(
            event,
            model=model,
            usage=usage,
            account_id=account_id,
            daily=daily,
            quota_info=quota_info,
        )
    else:
        emit_event(event, model=model, usage=usage, account_id=account_id)


def is_prepared_binding_current(prepared: PreparedRequest) -> bool:
    """重放缓存签名时核对绑定账户的启用状态、代际、登录索引与订阅权益。"""
    account_svc = runtime_state.account_service
    if account_svc is None:
        return True
    ctx = prepared.ctx
    if ctx is None or not ctx.auth_file:
        return False
    acc_id = Path(ctx.auth_file).parent.name
    account = account_svc.get_account(acc_id)
    if (
        account is None
        or not account.enabled
        or not is_request_generation_current(ctx)
        or ctx.auth_user != account.auth_user
    ):
        return False
    return cookie_parser.normalize_benefit_tier(
        ctx.tier
    ) == cookie_parser.normalize_benefit_tier(account.tier)


async def prepare_content_request(
    client: AIStudioClient,
    normalized: NormalizedGeminiRequest,
    prepared: PreparedRequest | None,
    *,
    force_recreate_signer: bool = False,
    ctx: SessionContext | None = None,
) -> PreparedRequest:
    """显式持有本次签名快照，普通与流式请求共用相同的上下文绑定。"""
    if prepared is not None and not force_recreate_signer:
        if is_prepared_binding_current(prepared):
            return prepared
        logger.info("缓存签名的账户绑定已变化，重新准备请求")
    if isinstance(ctx, SessionContext):
        return await client.prepare_request(
            model=normalized.model,
            contents=normalized.contents,
            system_instruction_content=normalized.system_instruction,
            tools=normalized.tools,
            tool_config=normalized.tool_config,
            safety_settings=normalized.safety_settings,
            temperature=normalized.temperature,
            top_p=normalized.top_p,
            top_k=normalized.top_k,
            max_tokens=normalized.max_tokens,
            generation_config_overrides=normalized.generation_config_overrides,
            force_recreate_signer=force_recreate_signer,
            ctx=ctx,
        )
    return await client.prepare_request(
        model=normalized.model,
        contents=normalized.contents,
        system_instruction_content=normalized.system_instruction,
        tools=normalized.tools,
        tool_config=normalized.tool_config,
        safety_settings=normalized.safety_settings,
        temperature=normalized.temperature,
        top_p=normalized.top_p,
        top_k=normalized.top_k,
        max_tokens=normalized.max_tokens,
        generation_config_overrides=normalized.generation_config_overrides,
        force_recreate_signer=force_recreate_signer,
    )


class Auth403RetryManager:
    """403 阶梯重试管理器：前 2 次重放，后 2 次重新签名，最后 1 次切号。"""

    def __init__(self, max_retries: int = AUTH_403_MAX_RETRIES) -> None:
        self.count: int = 0
        self.max_retries: int = max_retries
        self.current_prepared: PreparedRequest | None = None
        self.pinned_ctx: SessionContext | None = None
        self.force_recreate_signer: bool = False

    def resolve_pinned_context(self, client: AIStudioClient) -> SessionContext | None:
        """校验并在重签阶段刷新 pinned_ctx，账号被禁用/换代/改级后立即失效。"""
        ctx = self.pinned_ctx
        if ctx is None:
            return None
        account_svc = runtime_state.account_service
        if account_svc is not None and ctx.auth_file:
            acc_id = Path(ctx.auth_file).parent.name
            acc = account_svc.get_account(acc_id)
            if (
                acc is None
                or not acc.enabled
                or not account_svc.is_cookie_generation_current(acc_id, ctx.cookie_id)
                or ctx.auth_user != acc.auth_user
                or cookie_parser.normalize_benefit_tier(ctx.tier)
                != cookie_parser.normalize_benefit_tier(acc.tier)
            ):
                self.pinned_ctx = None
                self.current_prepared = None
                return None
            session = getattr(client, "session", None)
            active_ctx = (
                getattr(session, "active_context", None)
                if session is not None
                else None
            )
            if (
                isinstance(active_ctx, SessionContext)
                and active_ctx.auth_file == ctx.auth_file
                and active_ctx.cookie_id == ctx.cookie_id
                and active_ctx.cookies
            ):
                ctx.cookies.update(active_ctx.cookies)
            else:
                disk_cookies = cookie_parser.load_cookies_from_auth_file(ctx.auth_file)
                if disk_cookies:
                    ctx.cookies.update(disk_cookies)
        return ctx

    @staticmethod
    def _diagnostic_context(
        client: AIStudioClient,
        prepared: PreparedRequest | None,
        request_ctx: SessionContext | None,
    ) -> str:
        outer_ua = cookie_parser.DEFAULT_BROWSER_USER_AGENT
        pool_state = ""
        if prepared is not None and isinstance(prepared.headers, dict):
            outer_ua = str(prepared.headers.get("User-Agent") or outer_ua)
        session = getattr(client, "session", None)
        signer = getattr(session, "_signer", None) if session is not None else None
        if signer is not None:
            pool_state = str(getattr(signer, "last_pool_state", "") or "")
        acc, acc_id = request_account(request_ctx)
        auth_user = (
            acc.auth_user
            if acc is not None
            else (request_ctx.auth_user if request_ctx is not None else "0")
        )
        return (
            f"account={acc_id or 'unknown'}(u/{auth_user}), "
            f"signer=local_ipc, pool={pool_state or 'unknown'}, "
            f"ua={outer_ua[:48] or 'default'}"
        )

    async def handle_403(
        self,
        exc: Exception,
        *,
        model: str,
        client: AIStudioClient,
        request_ctx: SessionContext | None = None,
        has_yielded_data: bool = False,
        switch_account: SwitchAccountFn | None = None,
        record_event: RecordEventFn | None = None,
    ) -> bool:
        do_switch = switch_account or account_orchestrator.try_switch_account
        if request_ctx is None and self.current_prepared is not None:
            request_ctx = self.current_prepared.ctx
        if not is_request_generation_current(request_ctx):
            self.current_prepared = None
            self.pinned_ctx = None
            if not has_yielded_data:
                return True
            raise HTTPException(
                503, detail="Request credentials were replaced."
            ) from exc
        if has_yielded_data:
            raise HTTPException(
                403, detail={"message": str(exc), "type": "auth_error"}
            ) from exc

        diag = self._diagnostic_context(client, self.current_prepared, request_ctx)
        self.count += 1
        record_request_rotator_event(
            "auth_error",
            model=model,
            request_ctx=request_ctx,
            record_event=record_event,
        )

        if self.count <= 2:
            self.force_recreate_signer = False
            logger.warning(
                "HTTP 403 重试 (%d/2 重放): model=%s, %s",
                self.count,
                model,
                diag,
            )
            return True

        if self.count <= 4:
            self.current_prepared = None
            self.pinned_ctx = request_ctx
            if self.count == 3:
                account_svc = runtime_state.account_service
                active_acc, _ = request_account(request_ctx)
                if (
                    account_svc is not None
                    and active_acc is not None
                    and hasattr(account_svc, "rotate_account_cookies")
                ):
                    try:
                        session = getattr(client, "session", None)
                        result = await account_svc.rotate_account_cookies(
                            active_acc.id, session, respect_backoff=True
                        )
                        if result.get(
                            "stale"
                        ) is True or not is_request_generation_current(request_ctx):
                            self.pinned_ctx = None
                            return True
                    except Exception:
                        pass
            self.force_recreate_signer = self.count == 3
            logger.warning(
                "HTTP 403 重试 (%d/2 重签): model=%s, force_recreate=%s, %s",
                self.count - 2,
                model,
                self.force_recreate_signer,
                diag,
            )
            return True

        if self.count == 5:
            self.current_prepared = None
            self.pinned_ctx = None
            self.force_recreate_signer = True
            _, failed_id = request_account(request_ctx)
            if await do_switch(
                model=model,
                failed_account_id=failed_id,
                expected_cookie_id=request_ctx.cookie_id if request_ctx else None,
            ):
                logger.warning(
                    "HTTP 403 切换备用账号重试: model=%s, %s",
                    model,
                    diag,
                )
                return True
            logger.error(
                "HTTP 403 且无可用备用账号，停止重试: model=%s, %s", model, diag
            )
            runtime_state.record(model, "errors")
            raise HTTPException(
                403, detail={"message": str(exc), "type": "auth_error"}
            ) from exc

        runtime_state.record(model, "errors")
        raise HTTPException(
            403, detail={"message": str(exc), "type": "auth_error"}
        ) from exc


async def handle_attempt_exception(
    exc: Exception,
    *,
    attempt: int,
    model_path: str,
    normalized_model: str | None,
    request_ctx: SessionContext | None = None,
    has_yielded_data: bool = False,
    endpoint: str = "generateContent",
    stream: bool = False,
    duration_ms: float = 0.0,
    switch_account: SwitchAccountFn | None = None,
    record_event: RecordEventFn | None = None,
) -> bool:
    """Handle per-attempt error classification and account switching."""
    do_switch = switch_account or account_orchestrator.try_switch_account
    target_model = normalized_model or model_path
    if isinstance(exc, StaleSessionError):
        if not has_yielded_data:
            logger.info("请求凭据代际已更新，重新准备请求: model=%s", target_model)
            return True
        raise HTTPException(503, detail="Request credentials were replaced.") from exc
    account_svc = runtime_state.account_service
    active_acc, failed_id = request_account(request_ctx)
    if isinstance(exc, AuthError) and not is_request_generation_current(request_ctx):
        if not has_yielded_data:
            logger.info("忽略旧 Cookie 代际的认证结果: account=%s", failed_id)
            return True
        raise HTTPException(503, detail="Request credentials were replaced.") from exc

    if isinstance(exc, ValueError):
        raise HTTPException(
            400, detail={"message": str(exc), "type": "bad_request"}
        ) from exc

    if isinstance(exc, HTTPException):
        raise exc

    max_retries = effective_max_retries()

    if isinstance(exc, RegionNotSupportedError):
        runtime_state.record(target_model, "errors")
        record_call_history(
            endpoint=endpoint,
            model=target_model,
            status="error",
            http_status=403,
            request_ctx=request_ctx,
            stream=stream,
            duration_ms=duration_ms,
            error_message=str(exc),
        )
        logger.warning(
            "出口节点地区受限 (未禁用账号 %s): model=%s, %s",
            failed_id or "unknown",
            target_model,
            exc,
        )
        raise HTTPException(
            403, detail={"message": str(exc), "type": "region_not_supported"}
        ) from exc

    if isinstance(exc, SessionExpiredError):
        if not has_yielded_data and account_svc is not None and active_acc is not None:
            try:
                auth_path = account_svc.get_account_auth_path(active_acc.id)
                cdict = (
                    cookie_parser.load_cookies_from_auth_file(auth_path)
                    if auth_path
                    else {}
                )
                before_ts = cdict.get("__Secure-1PSIDTS", "")
                if cdict:
                    alive, _ = await cookie_parser.probe_aistudio_session(cdict)
                    if not is_request_generation_current(request_ctx):
                        return True
                    if alive and hasattr(account_svc, "rotate_account_cookies"):
                        session = (
                            runtime_state.client.session
                            if runtime_state.client
                            else None
                        )
                        rot_res = await account_svc.rotate_account_cookies(
                            active_acc.id, session, respect_backoff=True
                        )
                        if rot_res.get(
                            "stale"
                        ) is True or not is_request_generation_current(request_ctx):
                            return True
                        new_cookies = rot_res.get("cookies")
                        after_ts = (
                            new_cookies.get("__Secure-1PSIDTS", "")
                            if isinstance(new_cookies, dict)
                            else ""
                        )
                        updated_names = rot_res.get("updated")
                        rotated_any = bool(
                            (after_ts and after_ts != before_ts)
                            or (isinstance(updated_names, list) and updated_names)
                        )
                        if rot_res.get("ok") and rotated_any:
                            logger.info(
                                "账号 %s 触发 401 后完成 Cookie 轮换，原地重试",
                                active_acc.id,
                            )
                            return True
            except Exception as rot_err:
                logger.debug("401 Cookie 轮换探测异常: %s", rot_err)

        if not is_request_generation_current(request_ctx):
            return True
        logger.warning("账号登录态已失效: account=%s, %s", failed_id, exc)
        if (
            not has_yielded_data
            and attempt < max_retries - 1
            and await do_switch(
                model=target_model,
                failed_account_id=failed_id,
                is_session_expired=True,
                expected_cookie_id=request_ctx.cookie_id if request_ctx else None,
            )
        ):
            logger.info("已切换账号重试 (%d/%d)", attempt + 1, max_retries)
            return True
        if (
            failed_id
            and runtime_state.rotator is not None
            and is_request_generation_current(request_ctx)
        ):
            runtime_state.rotator.record_session_expired(failed_id, model=target_model)
        runtime_state.record(target_model, "errors")
        record_call_history(
            endpoint=endpoint,
            model=target_model,
            status="error",
            http_status=401,
            request_ctx=request_ctx,
            stream=stream,
            duration_ms=duration_ms,
            error_message=str(exc),
        )
        raise HTTPException(
            401,
            detail={
                "message": "All accounts have expired sessions. Please import fresh cookies.",
                "type": "auth_error",
            },
        ) from exc

    if isinstance(exc, (AccountVerificationRequiredError, AccountRestrictedError)):
        if not is_request_generation_current(request_ctx):
            if not has_yielded_data:
                logger.info("忽略旧 Cookie 代际的验证/受限结果: account=%s", failed_id)
                return True
            raise HTTPException(
                503, detail="Request credentials were replaced."
            ) from exc
        record_request_rotator_event(
            "auth_error",
            model=target_model,
            request_ctx=request_ctx,
            record_event=record_event,
        )
        if account_svc is not None and failed_id:
            disabled = account_svc.toggle_account_enabled(failed_id, False)
            auth_u = (
                active_acc.auth_user
                if active_acc is not None
                else (request_ctx.auth_user if request_ctx is not None else "0")
            )
            reason = (
                "需要身份验证"
                if isinstance(exc, AccountVerificationRequiredError)
                else "服务受限"
            )
            logger.error(
                "账号 %s (u/%s) %s，已自动禁用 (disabled=%s): %s",
                failed_id,
                auth_u,
                reason,
                disabled is not None and not disabled.enabled,
                exc,
            )
        if (
            not has_yielded_data
            and attempt < max_retries - 1
            and await do_switch(
                model=target_model,
                failed_account_id=failed_id,
                expected_cookie_id=request_ctx.cookie_id if request_ctx else None,
            )
        ):
            logger.info("已切换账号重试 (%d/%d)", attempt + 1, max_retries)
            return True
        runtime_state.record(target_model, "errors")
        record_call_history(
            endpoint=endpoint,
            model=target_model,
            status="error",
            http_status=403,
            request_ctx=request_ctx,
            stream=stream,
            duration_ms=duration_ms,
            error_message=str(exc),
        )
        raise HTTPException(
            403, detail={"message": str(exc), "type": "auth_error"}
        ) from exc

    if isinstance(exc, AuthError):
        logger.warning("账号权限被拒绝 (HTTP 403): %s", exc)
        record_request_rotator_event(
            "auth_error",
            model=target_model,
            request_ctx=request_ctx,
            record_event=record_event,
        )
        runtime_state.record(target_model, "errors")
        record_call_history(
            endpoint=endpoint,
            model=target_model,
            status="error",
            http_status=403,
            request_ctx=request_ctx,
            stream=stream,
            duration_ms=duration_ms,
            error_message=str(exc),
        )
        raise HTTPException(
            403, detail={"message": str(exc), "type": "auth_error"}
        ) from exc

    if isinstance(exc, UsageLimitExceeded):
        upstream_detail = clean_upstream_error_message(str(exc))
        quota_info = exc.quota_info or parse_quota_error_info(upstream_detail, str(exc))
        is_daily_msg = quota_info.is_daily or is_daily_quota_message(upstream_detail)
        runtime_state.record(target_model, "rate_limited")
        record_request_rotator_event(
            "rate_limited",
            model=target_model,
            request_ctx=request_ctx,
            daily=is_daily_msg,
            quota_info=quota_info,
            record_event=record_event,
        )
        cooldown_applied = active_account_cooldown_remaining(failed_id, target_model)
        if cooldown_applied <= 0 and quota_info.retry_after_seconds:
            cooldown_applied = quota_info.retry_after_seconds
        record_call_history(
            endpoint=endpoint,
            model=target_model,
            status="rate_limited",
            http_status=429,
            request_ctx=request_ctx,
            stream=stream,
            duration_ms=duration_ms,
            error_message=upstream_detail,
            cooldown_seconds=round(cooldown_applied) if cooldown_applied > 0 else None,
            limit_unit=quota_info.unit,
            limit_value=quota_info.limit,
            dimension=quota_info.dimension,
        )
        logger.warning(
            "账号触发 429 限流: model=%s, dimension=%s, daily=%s, unit=%s, limit=%s, retry_after=%s, cooldown=%ds, metric=%s, detail=%s",
            target_model,
            quota_info.dimension,
            is_daily_msg,
            quota_info.unit,
            quota_info.limit if quota_info.limit is not None else "-",
            f"{quota_info.retry_after_seconds:.2f}s"
            if quota_info.retry_after_seconds is not None
            else "-",
            round(cooldown_applied),
            quota_info.metric or "-",
            upstream_detail,
        )
        if (
            not has_yielded_data
            and attempt < max_retries - 1
            and await do_switch(model=target_model, failed_account_id=failed_id)
        ):
            logger.warning(
                "触发 429 限流，切换账号重试 (%d/%d): model=%s",
                attempt + 1,
                max_retries,
                target_model,
            )
            return True
        cooldown_remaining = cooldown_applied
        is_daily_quota = (
            is_daily_msg or cooldown_remaining > SHORT_RATE_LIMIT_COOLDOWN_SECONDS
        )
        if (
            quota_info.retry_after_seconds
            and quota_info.retry_after_seconds > SHORT_RATE_LIMIT_COOLDOWN_SECONDS
        ):
            retry_secs = max(1, round(cooldown_remaining))
            message = (
                f"Rate limit exceeded (HTTP 429, cooldown={retry_secs}s): "
                f"{upstream_detail or 'upstream usage limit reached'}"
            )
        elif is_daily_quota:
            message = (
                f"All accounts reached daily quota for model '{target_model}'. "
                "Quota resets at 00:00 PST."
            )
        else:
            retry_hint = (
                f"retry after ~{max(1, int(cooldown_remaining + 0.99))}s"
                if cooldown_remaining > 0
                else "retry shortly"
            )
            limit_hint = (
                f" (limit={quota_info.limit}/{quota_info.unit})"
                if quota_info.limit is not None and quota_info.unit in ("minute", "day")
                else ""
            )
            message = (
                f"Rate limit exceeded{limit_hint} (HTTP 429, {retry_hint}): "
                f"{upstream_detail or 'upstream quota exhausted'}"
            )
        logger.warning(
            "模型 %s 所有账号均在冷却中 (cooldown_remaining=%ds, daily_quota=%s)",
            target_model,
            int(cooldown_remaining),
            is_daily_quota,
        )
        headers = (
            {"Retry-After": str(max(1, int(cooldown_remaining + 0.99)))}
            if cooldown_remaining > 0
            else None
        )
        raise HTTPException(
            429,
            detail={"message": message, "type": "rate_limit_exceeded"},
            headers=headers,
        ) from exc

    if (
        isinstance(exc, RequestError)
        and exc.status == 204
        and not has_yielded_data
        and attempt < max_retries - 1
    ):
        logger.warning(
            "收到上游 204 空响应，立即重试 (%d/%d)", attempt + 1, max_retries
        )
        return True

    if (
        is_transient_rpc_error(exc)
        and not has_yielded_data
        and attempt < max_retries - 1
    ):
        logger.warning(
            "上游 404 路由抖动，立即重试 (%d/%d): %s",
            attempt + 1,
            max_retries,
            clean_upstream_error_message(str(exc)),
        )
        return True

    if is_transport_error(exc):
        if not has_yielded_data and attempt < max_retries - 1:
            logger.warning(
                "传输或签名异常，切换账号重试 (%d/%d): %s",
                attempt + 1,
                max_retries,
                exc,
            )
            if await do_switch(model=target_model, failed_account_id=failed_id):
                logger.info("已切换账号重试 (%d/%d)", attempt + 1, max_retries)
                return True
        runtime_state.record(target_model, "errors")
        record_request_rotator_event(
            "error",
            model=target_model,
            request_ctx=request_ctx,
            record_event=record_event,
        )
        record_call_history(
            endpoint=endpoint,
            model=target_model,
            status="error",
            http_status=502,
            request_ctx=request_ctx,
            stream=stream,
            duration_ms=duration_ms,
            error_message=str(exc),
        )
        logger.warning("上游传输中断 (502): %s", exc)
        raise HTTPException(
            502, detail={"message": str(exc), "type": "upstream_error"}
        ) from exc

    if isinstance(exc, RequestError):
        clean_msg = clean_upstream_error_message(str(exc))
        status_code = exc.status if exc.status > 0 else 500
        if status_code == 503:
            # 谷畜高负载 503 仍计入账号当日使用次数（即使后续切号重试成功）
            record_request_rotator_event(
                "error",
                model=target_model,
                request_ctx=request_ctx,
                record_event=record_event,
            )
        if status_code in (500, 502, 503, 504):
            if not has_yielded_data and attempt < max_retries - 1:
                logger.warning(
                    "上游临时服务端错误 (HTTP %d)，切换账号重试 (%d/%d): %s",
                    status_code,
                    attempt + 1,
                    max_retries,
                    clean_msg,
                )
                if await do_switch(model=target_model, failed_account_id=failed_id):
                    return True
            runtime_state.record(target_model, "errors")
            if status_code != 503:
                record_request_rotator_event(
                    "error",
                    model=target_model,
                    request_ctx=request_ctx,
                    record_event=record_event,
                )
        error_type = (
            "bad_request"
            if status_code == 400
            else "not_found"
            if status_code == 404
            else "upstream_error"
        )
        record_call_history(
            endpoint=endpoint,
            model=target_model,
            status="error",
            http_status=status_code,
            request_ctx=request_ctx,
            stream=stream,
            duration_ms=duration_ms,
            error_message=clean_msg,
        )
        logger.warning(
            "上游返回请求错误: status=%d, message=%s", status_code, clean_msg
        )
        raise HTTPException(
            status_code, detail={"message": clean_msg, "type": error_type}
        ) from exc

    if isinstance(exc, AistudioError):
        runtime_state.record(target_model, "errors")
        record_request_rotator_event(
            "error",
            model=target_model,
            request_ctx=request_ctx,
            record_event=record_event,
        )
        record_call_history(
            endpoint=endpoint,
            model=target_model,
            status="error",
            http_status=500,
            request_ctx=request_ctx,
            stream=stream,
            duration_ms=duration_ms,
            error_message=str(exc),
        )
        logger.warning("服务端处理异常: %s", exc)
        raise HTTPException(
            500, detail={"message": str(exc), "type": "server_error"}
        ) from exc

    runtime_state.record(target_model, "errors")
    record_request_rotator_event(
        "error",
        model=target_model,
        request_ctx=request_ctx,
        record_event=record_event,
    )
    record_call_history(
        endpoint=endpoint,
        model=target_model,
        status="error",
        http_status=500,
        request_ctx=request_ctx,
        stream=stream,
        duration_ms=duration_ms,
        error_message=str(exc),
    )
    logger.error("请求处理发生未捕获异常: %s", exc)
    logger.debug("异常堆栈详情:", exc_info=True)
    raise HTTPException(
        500, detail={"message": str(exc), "type": "server_error"}
    ) from exc
