"""HTTP 403 tiered retry manager (replay -> resign -> account switch)."""

from __future__ import annotations

from pathlib import Path

from fastapi import HTTPException

from aistudio_api.api.state import runtime_state
from aistudio_api.application import account_orchestrator
from aistudio_api.application.retry_context import (
    RecordEventFn,
    SwitchAccountFn,
    is_request_generation_current,
    record_request_rotator_event,
    request_account,
)
from aistudio_api.infrastructure.account import (
    benefit_tier,
    cookie_codec,
    credential_cache,
)
from aistudio_api.infrastructure.gateway.client import (
    AIStudioClient,
    PreparedRequest,
)
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("api.gemini")

AUTH_403_MAX_RETRIES = 5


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
                or benefit_tier.normalize_benefit_tier(ctx.tier)
                != benefit_tier.normalize_benefit_tier(acc.tier)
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
                disk_cookies = credential_cache.load_cookies_from_auth_file(
                    ctx.auth_file
                )
                if disk_cookies:
                    ctx.cookies.update(disk_cookies)
        return ctx

    @staticmethod
    def _diagnostic_context(
        client: AIStudioClient,
        prepared: PreparedRequest | None,
        request_ctx: SessionContext | None,
    ) -> str:
        outer_ua = cookie_codec.DEFAULT_BROWSER_USER_AGENT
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
                    except Exception as rot_exc:
                        logger.debug("403 重签阶段轮换 Cookie 失败: %s", rot_exc)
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


__all__ = [
    "AUTH_403_MAX_RETRIES",
    "Auth403RetryManager",
]
