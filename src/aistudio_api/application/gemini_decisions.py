"""Gemini Decisions API application handler."""

from __future__ import annotations

import time
from collections.abc import Callable

from fastapi import HTTPException

from aistudio_api.api.response_models import (
    GeminiCreateDecisionResponse,
    GeminiDecisionModalityUsage,
    GeminiDecisionUsageResponse,
)
from aistudio_api.api.schemas import GeminiCreateDecisionRequest
from aistudio_api.api.state import runtime_state
from aistudio_api.application.account_orchestrator import (
    ensure_active_account,
    record_rotator_event,
    try_switch_account,
)
from aistudio_api.application.auth_retry import (
    AUTH_403_MAX_RETRIES,
    Auth403RetryManager,
)
from aistudio_api.application.error_classifier import classify_gemini_error_payload
from aistudio_api.application.retry_context import (
    RecordEventFn,
    SwitchAccountFn,
    effective_max_retries,
    is_prepared_binding_current,
    record_call_history,
    record_request_rotator_event,
    request_account,
    request_context_snapshot,
)
from aistudio_api.application.retry_executor import handle_attempt_exception
from aistudio_api.domain.errors import (
    AccountRestrictedError,
    AccountVerificationRequiredError,
    AuthError,
    SessionExpiredError,
    TransportError,
)
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("api.gemini")


async def handle_gemini_decisions(
    req: GeminiCreateDecisionRequest,
    client: AIStudioClient,
    *,
    ensure_account_fn: Callable[..., object] | None = None,
    switch_account_fn: SwitchAccountFn | None = None,
    record_event_fn: RecordEventFn | None = None,
    handle_exception_fn: Callable[..., object] | None = None,
) -> GeminiCreateDecisionResponse:
    ensure_fn = ensure_account_fn or ensure_active_account
    switch_fn = switch_account_fn or try_switch_account
    record_fn = record_event_fn or record_rotator_event
    handle_exc_fn = handle_exception_fn or handle_attempt_exception

    last_error: Exception | None = None
    auth_manager = Auth403RetryManager()
    max_retries = effective_max_retries()
    total_attempts = max_retries + AUTH_403_MAX_RETRIES
    ordinary_attempt = 0
    raw_model = req.model or "gemini-decision-1"
    norm_model = raw_model if raw_model.startswith("models/") else f"models/{raw_model}"
    questions_dict: dict[str, dict[str, object]] = {
        key: val.model_dump(mode="json", exclude_none=True)
        for key, val in req.questions.items()
    }

    for attempt in range(total_attempts):
        if ordinary_attempt >= max_retries:
            break
        request_ctx: SessionContext | None = None
        inflight_acc_id: str | None = None
        attempt_start = time.perf_counter()
        try:
            ensured_ctx = await ensure_fn(attempt, model=norm_model)  # type: ignore[misc]
            effective_ctx = auth_manager.resolve_pinned_context(client) or (
                ensured_ctx
                if isinstance(ensured_ctx, SessionContext)
                else request_context_snapshot(client)
            )
            request_ctx = effective_ctx
            _, inflight_acc_id = request_account(request_ctx)
            if inflight_acc_id and runtime_state.rotator is not None:
                runtime_state.rotator.acquire_inflight(inflight_acc_id)
            logger.info(
                "Decisions 请求: model=%s, questions=%d, 尝试=%d/%d",
                norm_model,
                len(questions_dict),
                attempt + 1,
                total_attempts,
            )
            force_recreate = auth_manager.force_recreate_signer
            auth_manager.force_recreate_signer = False
            prepared = auth_manager.current_prepared
            if (
                prepared is not None
                and not force_recreate
                and not is_prepared_binding_current(prepared)
            ):
                prepared = None
            if prepared is None or force_recreate:
                ctx_arg = (
                    effective_ctx
                    if isinstance(effective_ctx, SessionContext)
                    and effective_ctx.auth_file
                    else None
                )
                prepared = await client.prepare_decision_request(
                    model=norm_model,
                    raw_input=req.input,
                    questions=questions_dict,
                    temperature=req.temperature,
                    force_recreate_signer=force_recreate,
                    ctx=ctx_arg,
                )
            request_ctx = prepared.ctx or effective_ctx
            auth_manager.current_prepared = prepared
            result = await client.create_decision(
                model=norm_model,
                prepared=prepared,
            )
            auth_manager.current_prepared = None

            raw_usage = result.get("usage")
            usage_map = raw_usage if isinstance(raw_usage, dict) else {}
            prompt_tokens = int(str(usage_map.get("total_input_tokens") or 0))
            total_tokens = int(str(usage_map.get("total_tokens") or prompt_tokens))
            rotator_usage: dict[str, object] = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": 0,
                "total_tokens": total_tokens,
            }
            record_request_rotator_event(
                "success",
                model=norm_model,
                request_ctx=request_ctx,
                usage=rotator_usage,
                record_event=record_fn,
            )
            runtime_state.record(
                norm_model,
                "success",
                usage=rotator_usage,
                finish_reason="STOP",
            )
            record_call_history(
                endpoint="createDecision",
                model=norm_model,
                status="success",
                http_status=200,
                request_ctx=request_ctx,
                stream=False,
                duration_ms=(time.perf_counter() - attempt_start) * 1000,
                usage=rotator_usage,
                finish_reason="STOP",
            )
            raw_answers = result.get("answers")
            answers = raw_answers if isinstance(raw_answers, dict) else {}
            raw_mods = usage_map.get("input_tokens_by_modality")
            modalities = [
                GeminiDecisionModalityUsage(
                    modality=str(item.get("modality") or "text"),
                    tokens=int(str(item.get("tokens") or 0)),
                )
                for item in (raw_mods if isinstance(raw_mods, list) else [])
                if isinstance(item, dict)
            ]
            return GeminiCreateDecisionResponse(
                answers=answers,
                usage=GeminiDecisionUsageResponse(
                    total_input_tokens=prompt_tokens,
                    input_tokens_by_modality=modalities,
                    total_output_tokens=0,
                    total_tokens=total_tokens,
                ),
            )
        except Exception as exc:
            last_error = exc
            if isinstance(exc, AuthError) and not isinstance(
                exc,
                (
                    SessionExpiredError,
                    AccountVerificationRequiredError,
                    AccountRestrictedError,
                ),
            ):
                if await auth_manager.handle_403(
                    exc,
                    model=norm_model,
                    client=client,
                    request_ctx=request_ctx,
                    switch_account=switch_fn,
                    record_event=record_fn,
                ):
                    continue
                raise
            if await handle_exc_fn(  # type: ignore[misc]
                exc,
                attempt=ordinary_attempt,
                model_path=norm_model,
                normalized_model=norm_model,
                request_ctx=request_ctx,
                endpoint="createDecision",
                stream=False,
                duration_ms=(time.perf_counter() - attempt_start) * 1000,
            ):
                ordinary_attempt += 1
                auth_manager.current_prepared = None
                auth_manager.pinned_ctx = None
                continue
            raise
        finally:
            if inflight_acc_id and runtime_state.rotator is not None:
                runtime_state.rotator.release_inflight(inflight_acc_id)

    error = last_error or TransportError("Request retry budget exhausted.")
    status_code, message, _ = classify_gemini_error_payload(error)
    raise HTTPException(status_code, detail={"message": message}) from error


__all__ = ["handle_gemini_decisions"]
