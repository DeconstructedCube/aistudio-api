"""Account-aware retry exception handling and classification."""

from __future__ import annotations

from typing import Literal, NoReturn

from fastapi import HTTPException

from aistudio_api.api.state import runtime_state
from aistudio_api.application import account_orchestrator
from aistudio_api.application.error_classifier import (
    SHORT_RATE_LIMIT_COOLDOWN_SECONDS,
    active_account_cooldown_remaining,
    clean_upstream_error_message,
    is_daily_quota_message,
)
from aistudio_api.application.retry_context import (
    RecordEventFn,
    SwitchAccountFn,
    effective_max_retries,
    is_request_generation_current,
    record_call_history,
    record_request_rotator_event,
    request_account,
)
from aistudio_api.domain.errors import (
    AccountRestrictedError,
    AccountVerificationRequiredError,
    AistudioError,
    AuthError,
    RegionNotSupportedError,
    RequestError,
    SessionExpiredError,
    StaleSessionError,
    UsageLimitExceeded,
    is_quota_counting_503_payload,
    is_transient_rpc_error,
    is_transport_error,
    parse_quota_error_info,
)
from aistudio_api.infrastructure.account import account_prober, credential_cache
from aistudio_api.infrastructure.account.account_models import AccountMeta
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("api.gemini")

QUOTA_COUNTING_503_HINT = "此 503 高负载错误仍会计入账号额度，已停止自动重试，请耐心等待后再试，不要反复重试。"


def _record_and_raise(
    exc: Exception,
    *,
    model: str,
    http_status: int,
    error_type: str,
    message: str | None = None,
    request_ctx: SessionContext | None,
    endpoint: str,
    stream: bool,
    duration_ms: float,
    record_event: RecordEventFn | None = None,
    record_runtime: bool = True,
    record_rotator: bool = False,
    history_status: Literal["success", "rate_limited", "error"] = "error",
    history_message: str | None = None,
    headers: dict[str, str] | None = None,
) -> NoReturn:
    if record_runtime:
        runtime_state.record(model, "errors")
    if record_rotator:
        record_request_rotator_event(
            "error",
            model=model,
            request_ctx=request_ctx,
            record_event=record_event,
        )
    detail_message = str(exc) if message is None else message
    record_call_history(
        endpoint=endpoint,
        model=model,
        status=history_status,
        http_status=http_status,
        request_ctx=request_ctx,
        stream=stream,
        duration_ms=duration_ms,
        error_message=detail_message if history_message is None else history_message,
    )
    raise HTTPException(
        http_status,
        detail={"message": detail_message, "type": error_type},
        headers=headers,
    ) from exc


async def _try_rotate_cookies_on_401(
    active_acc: AccountMeta | None,
    request_ctx: SessionContext | None,
) -> bool:
    account_svc = runtime_state.account_service
    if account_svc is None or active_acc is None:
        return False
    try:
        auth_path = account_svc.get_account_auth_path(active_acc.id)
        cdict = (
            credential_cache.load_cookies_from_auth_file(auth_path) if auth_path else {}
        )
        before_ts = cdict.get("__Secure-1PSIDTS", "")
        if not cdict:
            return False
        alive, _ = await account_prober.probe_aistudio_session(cdict)
        if not is_request_generation_current(request_ctx):
            return True
        if alive and hasattr(account_svc, "rotate_account_cookies"):
            session = runtime_state.client.session if runtime_state.client else None
            rot_res = await account_svc.rotate_account_cookies(
                active_acc.id, session, respect_backoff=True
            )
            if rot_res.get("stale") is True or not is_request_generation_current(
                request_ctx
            ):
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
    return False


async def _handle_session_expired(
    exc: SessionExpiredError,
    *,
    attempt: int,
    max_retries: int,
    target_model: str,
    active_acc: AccountMeta | None,
    failed_id: str | None,
    request_ctx: SessionContext | None,
    has_yielded_data: bool,
    endpoint: str,
    stream: bool,
    duration_ms: float,
    do_switch: SwitchAccountFn,
) -> bool:
    if not has_yielded_data and await _try_rotate_cookies_on_401(
        active_acc, request_ctx
    ):
        return True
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
    _record_and_raise(
        exc,
        model=target_model,
        http_status=401,
        error_type="auth_error",
        message="All accounts have expired sessions. Please import fresh cookies.",
        history_message=str(exc),
        request_ctx=request_ctx,
        endpoint=endpoint,
        stream=stream,
        duration_ms=duration_ms,
    )


async def _handle_verification_or_restricted(
    exc: AccountVerificationRequiredError | AccountRestrictedError,
    *,
    attempt: int,
    max_retries: int,
    target_model: str,
    active_acc: AccountMeta | None,
    failed_id: str | None,
    request_ctx: SessionContext | None,
    has_yielded_data: bool,
    endpoint: str,
    stream: bool,
    duration_ms: float,
    do_switch: SwitchAccountFn,
    record_event: RecordEventFn | None,
) -> bool:
    if not is_request_generation_current(request_ctx):
        if not has_yielded_data:
            logger.info("忽略旧 Cookie 代际的验证/受限结果: account=%s", failed_id)
            return True
        raise HTTPException(503, detail="Request credentials were replaced.") from exc
    record_request_rotator_event(
        "auth_error",
        model=target_model,
        request_ctx=request_ctx,
        record_event=record_event,
    )
    account_svc = runtime_state.account_service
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
    _record_and_raise(
        exc,
        model=target_model,
        http_status=403,
        error_type="auth_error",
        request_ctx=request_ctx,
        endpoint=endpoint,
        stream=stream,
        duration_ms=duration_ms,
    )


def _handle_auth_error(
    exc: AuthError,
    *,
    target_model: str,
    request_ctx: SessionContext | None,
    endpoint: str,
    stream: bool,
    duration_ms: float,
    record_event: RecordEventFn | None,
) -> NoReturn:
    logger.warning("账号权限被拒绝 (HTTP 403): %s", exc)
    record_request_rotator_event(
        "auth_error",
        model=target_model,
        request_ctx=request_ctx,
        record_event=record_event,
    )
    _record_and_raise(
        exc,
        model=target_model,
        http_status=403,
        error_type="auth_error",
        request_ctx=request_ctx,
        endpoint=endpoint,
        stream=stream,
        duration_ms=duration_ms,
    )


async def _handle_rate_limit(
    exc: UsageLimitExceeded,
    *,
    attempt: int,
    max_retries: int,
    target_model: str,
    failed_id: str | None,
    request_ctx: SessionContext | None,
    has_yielded_data: bool,
    endpoint: str,
    stream: bool,
    duration_ms: float,
    do_switch: SwitchAccountFn,
    record_event: RecordEventFn | None,
) -> bool:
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


async def _handle_transport_error(
    exc: Exception,
    *,
    attempt: int,
    max_retries: int,
    target_model: str,
    failed_id: str | None,
    request_ctx: SessionContext | None,
    has_yielded_data: bool,
    endpoint: str,
    stream: bool,
    duration_ms: float,
    do_switch: SwitchAccountFn,
    record_event: RecordEventFn | None,
) -> bool:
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
    logger.warning("上游传输中断 (502): %s", exc)
    _record_and_raise(
        exc,
        model=target_model,
        http_status=502,
        error_type="upstream_error",
        request_ctx=request_ctx,
        endpoint=endpoint,
        stream=stream,
        duration_ms=duration_ms,
        record_event=record_event,
        record_rotator=True,
    )


async def _handle_request_error(
    exc: RequestError,
    *,
    attempt: int,
    max_retries: int,
    target_model: str,
    failed_id: str | None,
    request_ctx: SessionContext | None,
    has_yielded_data: bool,
    endpoint: str,
    stream: bool,
    duration_ms: float,
    do_switch: SwitchAccountFn,
    record_event: RecordEventFn | None,
) -> bool:
    clean_msg = clean_upstream_error_message(str(exc))
    status_code = exc.status if exc.status > 0 else 500
    if status_code == 503 and (
        is_quota_counting_503_payload(clean_msg)
        or is_quota_counting_503_payload(str(exc))
    ):
        # 特定高负载 503 会计入账号当日额度，严禁重试并立刻报错提示用户耐心等待
        message_with_hint = (
            f"{clean_msg} [{QUOTA_COUNTING_503_HINT}]"
            if clean_msg
            else QUOTA_COUNTING_503_HINT
        )
        logger.warning(
            "触发计入额度的 503 高负载错误，已禁止重试并立即报错: model=%s, account=%s, message=%s",
            target_model,
            failed_id or "unknown",
            clean_msg,
        )
        _record_and_raise(
            exc,
            model=target_model,
            http_status=503,
            error_type="upstream_overload",
            message=message_with_hint,
            request_ctx=request_ctx,
            endpoint=endpoint,
            stream=stream,
            duration_ms=duration_ms,
            record_event=record_event,
            record_runtime=True,
            record_rotator=True,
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
    logger.warning("上游返回请求错误: status=%d, message=%s", status_code, clean_msg)
    _record_and_raise(
        exc,
        model=target_model,
        http_status=status_code,
        error_type=error_type,
        message=clean_msg,
        request_ctx=request_ctx,
        endpoint=endpoint,
        stream=stream,
        duration_ms=duration_ms,
        record_runtime=False,
    )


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
        logger.warning(
            "出口节点地区受限 (未禁用账号 %s): model=%s, %s",
            failed_id or "unknown",
            target_model,
            exc,
        )
        _record_and_raise(
            exc,
            model=target_model,
            http_status=403,
            error_type="region_not_supported",
            request_ctx=request_ctx,
            endpoint=endpoint,
            stream=stream,
            duration_ms=duration_ms,
        )

    if isinstance(exc, SessionExpiredError):
        return await _handle_session_expired(
            exc,
            attempt=attempt,
            max_retries=max_retries,
            target_model=target_model,
            active_acc=active_acc,
            failed_id=failed_id,
            request_ctx=request_ctx,
            has_yielded_data=has_yielded_data,
            endpoint=endpoint,
            stream=stream,
            duration_ms=duration_ms,
            do_switch=do_switch,
        )

    if isinstance(exc, (AccountVerificationRequiredError, AccountRestrictedError)):
        return await _handle_verification_or_restricted(
            exc,
            attempt=attempt,
            max_retries=max_retries,
            target_model=target_model,
            active_acc=active_acc,
            failed_id=failed_id,
            request_ctx=request_ctx,
            has_yielded_data=has_yielded_data,
            endpoint=endpoint,
            stream=stream,
            duration_ms=duration_ms,
            do_switch=do_switch,
            record_event=record_event,
        )

    if isinstance(exc, AuthError):
        _handle_auth_error(
            exc,
            target_model=target_model,
            request_ctx=request_ctx,
            endpoint=endpoint,
            stream=stream,
            duration_ms=duration_ms,
            record_event=record_event,
        )

    if isinstance(exc, UsageLimitExceeded):
        return await _handle_rate_limit(
            exc,
            attempt=attempt,
            max_retries=max_retries,
            target_model=target_model,
            failed_id=failed_id,
            request_ctx=request_ctx,
            has_yielded_data=has_yielded_data,
            endpoint=endpoint,
            stream=stream,
            duration_ms=duration_ms,
            do_switch=do_switch,
            record_event=record_event,
        )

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
        return await _handle_transport_error(
            exc,
            attempt=attempt,
            max_retries=max_retries,
            target_model=target_model,
            failed_id=failed_id,
            request_ctx=request_ctx,
            has_yielded_data=has_yielded_data,
            endpoint=endpoint,
            stream=stream,
            duration_ms=duration_ms,
            do_switch=do_switch,
            record_event=record_event,
        )

    if isinstance(exc, RequestError):
        return await _handle_request_error(
            exc,
            attempt=attempt,
            max_retries=max_retries,
            target_model=target_model,
            failed_id=failed_id,
            request_ctx=request_ctx,
            has_yielded_data=has_yielded_data,
            endpoint=endpoint,
            stream=stream,
            duration_ms=duration_ms,
            do_switch=do_switch,
            record_event=record_event,
        )

    if isinstance(exc, AistudioError):
        logger.warning("服务端处理异常: %s", exc)
    else:
        logger.error("请求处理发生未捕获异常: %s", exc)
        logger.debug("异常堆栈详情:", exc_info=True)
    _record_and_raise(
        exc,
        model=target_model,
        http_status=500,
        error_type="server_error",
        request_ctx=request_ctx,
        endpoint=endpoint,
        stream=stream,
        duration_ms=duration_ms,
        record_event=record_event,
        record_rotator=True,
    )


__all__ = [
    "handle_attempt_exception",
]
