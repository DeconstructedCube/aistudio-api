"""Gemini-compatible application service handlers."""

from __future__ import annotations

import asyncio
import json
import time

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from aistudio_api.api.response_models import (
    GeminiCandidateResponse,
    GeminiContentResponse,
    GeminiCountTokensResponse,
    GeminiCreateDecisionResponse,
    GeminiGenerateContentResponse,
)
from aistudio_api.api.responses import to_gemini_parts, to_gemini_usage_metadata
from aistudio_api.api.schemas import (
    GeminiCountTokensRequest,
    GeminiCreateDecisionRequest,
    GeminiGenerateContentRequest,
)
from aistudio_api.api.sse import (
    RequestStreamingResponse,
    close_generation_task,
)
from aistudio_api.api.state import runtime_state
from aistudio_api.application.account_orchestrator import (
    MAX_RETRIES,
    ensure_active_account,
    record_rotator_event,
    try_switch_account,
)
from aistudio_api.application.auth_retry import (
    AUTH_403_MAX_RETRIES,
    Auth403RetryManager,
)
from aistudio_api.application.chat_service import normalize_gemini_request
from aistudio_api.application.error_classifier import (
    classify_gemini_error_payload,
    clean_upstream_error_message,
    to_gemini_finish_reason,
)
from aistudio_api.application.gemini_count_tokens import (
    handle_gemini_count_tokens as _handle_gemini_count_tokens,
)
from aistudio_api.application.gemini_decisions import (
    handle_gemini_decisions as _handle_gemini_decisions,
)
from aistudio_api.application.gemini_streaming import build_gemini_streaming_response
from aistudio_api.application.retry_context import (
    effective_max_retries,
    prepare_content_request,
    record_call_history,
    record_request_rotator_event,
    request_account,
    request_context_snapshot,
)
from aistudio_api.application.retry_executor import (
    handle_attempt_exception as _handle_attempt_exception,
)
from aistudio_api.domain.errors import (
    AccountRestrictedError,
    AccountVerificationRequiredError,
    AuthError,
    SessionExpiredError,
    TransportError,
)
from aistudio_api.infrastructure.config import is_gemini4_model
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.gateway.wire_parser import (
    is_terminal_wire_finish_reason,
)
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("api.gemini")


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
) -> bool:
    return await _handle_attempt_exception(
        exc,
        attempt=attempt,
        model_path=model_path,
        normalized_model=normalized_model,
        request_ctx=request_ctx,
        has_yielded_data=has_yielded_data,
        endpoint=endpoint,
        stream=stream,
        duration_ms=duration_ms,
        switch_account=try_switch_account,
        record_event=record_rotator_event,
    )


async def _do_generate_content(
    model_path: str,
    req: GeminiGenerateContentRequest,
    client: AIStudioClient,
) -> GeminiGenerateContentResponse:
    last_error: Exception | None = None
    auth_manager = Auth403RetryManager()
    max_retries = effective_max_retries()
    total_attempts = max_retries + AUTH_403_MAX_RETRIES
    ordinary_attempt = 0
    normalized = normalize_gemini_request(req, model_path)

    for attempt in range(total_attempts):
        if ordinary_attempt >= max_retries:
            break
        request_ctx: SessionContext | None = None
        inflight_acc_id: str | None = None
        attempt_start = time.perf_counter()
        try:
            ensured_ctx = await ensure_active_account(attempt, model=model_path)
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
                "非流式请求: model=%s, 轮数=%d, 尝试=%d/%d",
                normalized.model,
                len(req.contents),
                attempt + 1,
                total_attempts,
            )
            force_recreate = auth_manager.force_recreate_signer
            auth_manager.force_recreate_signer = False
            prepared = await prepare_content_request(
                client,
                normalized,
                auth_manager.current_prepared,
                force_recreate_signer=force_recreate,
                ctx=effective_ctx,
            )
            request_ctx = prepared.ctx or effective_ctx
            auth_manager.current_prepared = prepared
            output = await client.generate_content(
                model=normalized.model, prepared=prepared
            )
            auth_manager.current_prepared = None

            raw_fr = output.candidates[0].finish_reason if output.candidates else None
            if is_gemini4_model(
                normalized.model
            ) and not is_terminal_wire_finish_reason(raw_fr):
                raise TransportError(
                    f"Gemini 4 non-streaming response ended without a terminal finish_reason (got {raw_fr!r})"
                )
            final_fr = to_gemini_finish_reason(raw_fr)
            record_request_rotator_event(
                "success",
                model=normalized.model,
                request_ctx=request_ctx,
                usage=output.usage,
                record_event=record_rotator_event,
            )
            runtime_state.record(
                normalized.model,
                "success",
                usage=output.usage,
                finish_reason=final_fr,
            )
            record_call_history(
                endpoint="generateContent",
                model=normalized.model,
                status="success",
                http_status=200,
                request_ctx=request_ctx,
                stream=False,
                duration_ms=(time.perf_counter() - attempt_start) * 1000,
                usage=output.usage,
                finish_reason=final_fr,
            )
            pt = output.usage.get("prompt_tokens") if output.usage else 0
            ct = output.usage.get("completion_tokens") if output.usage else 0
            logger.info(
                "非流式完成: model=%s, finish=%s, in=%s, out=%s",
                normalized.model,
                final_fr,
                pt,
                ct,
            )
            cand = output.candidates[0] if output.candidates else None
            return GeminiGenerateContentResponse(
                candidates=[
                    GeminiCandidateResponse(
                        content=GeminiContentResponse(
                            parts=to_gemini_parts(
                                cand.parts if cand else [],
                                function_name_map=normalized.function_name_map,
                            ),
                        ),
                        finishReason=final_fr,
                        index=0,
                    )
                ],
                usageMetadata=to_gemini_usage_metadata(output.usage),
                modelVersion=normalized.model,
                responseId=output.response_id or None,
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
                target_m = normalized.model if normalized else model_path
                if await auth_manager.handle_403(
                    exc,
                    model=target_m,
                    client=client,
                    request_ctx=request_ctx,
                    switch_account=try_switch_account,
                    record_event=record_rotator_event,
                ):
                    continue
                raise
            if await handle_attempt_exception(
                exc,
                attempt=ordinary_attempt,
                model_path=model_path,
                normalized_model=normalized.model if normalized else None,
                request_ctx=request_ctx,
                endpoint="generateContent",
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


def _build_gemini_streaming_response(
    *,
    client: AIStudioClient,
    req: GeminiGenerateContentRequest,
    model_path: str,
) -> StreamingResponse:
    return build_gemini_streaming_response(
        client=client,
        req=req,
        model_path=model_path,
        ensure_account_fn=ensure_active_account,
        switch_account_fn=try_switch_account,
        record_event_fn=record_rotator_event,
        normalize_request_fn=normalize_gemini_request,
        handle_exception_fn=handle_attempt_exception,
    )


async def handle_gemini_generate_content(
    model_path: str,
    req: GeminiGenerateContentRequest,
    client: AIStudioClient,
    *,
    stream: bool,
):
    if stream:
        return _build_gemini_streaming_response(
            client=client, req=req, model_path=model_path
        )
    gen_task = asyncio.create_task(_do_generate_content(model_path, req, client))
    try:
        return await asyncio.wait_for(asyncio.shield(gen_task), timeout=10.0)
    except asyncio.CancelledError:
        await close_generation_task(gen_task)
        raise
    except TimeoutError:
        logger.info(
            "非流式请求耗时超过 10s，激活 HTTP 换行保活流: model=%s", model_path
        )

        async def keepalive_stream():
            try:
                yield b"\n"
                while not gen_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(gen_task), timeout=10.0)
                        break
                    except TimeoutError:
                        yield b"\n"
                res = await gen_task
                yield res.model_dump_json(by_alias=True, exclude_none=True).encode(
                    "utf-8"
                )
            except Exception as exc:
                code, msg, status_str = classify_gemini_error_payload(exc)
                err_payload = {
                    "error": {
                        "code": code,
                        "message": msg,
                        "status": status_str,
                    }
                }
                yield json.dumps(err_payload, ensure_ascii=False).encode("utf-8")
            finally:
                await close_generation_task(gen_task)

        return RequestStreamingResponse(
            keepalive_stream(),
            media_type="application/json",
            generation_task=gen_task,
        )


async def handle_gemini_decisions(
    req: GeminiCreateDecisionRequest,
    client: AIStudioClient,
) -> GeminiCreateDecisionResponse:
    return await _handle_gemini_decisions(
        req,
        client,
        ensure_account_fn=ensure_active_account,
        switch_account_fn=try_switch_account,
        record_event_fn=record_rotator_event,
        handle_exception_fn=handle_attempt_exception,
    )


async def handle_gemini_count_tokens(
    model_path: str,
    req: GeminiCountTokensRequest,
    client: AIStudioClient,
) -> GeminiCountTokensResponse:
    return await _handle_gemini_count_tokens(
        model_path,
        req,
        client,
        ensure_account_fn=ensure_active_account,
        normalize_request_fn=normalize_gemini_request,
        handle_exception_fn=handle_attempt_exception,
    )


__all__ = [
    "AUTH_403_MAX_RETRIES",
    "MAX_RETRIES",
    "Auth403RetryManager",
    "classify_gemini_error_payload",
    "clean_upstream_error_message",
    "handle_attempt_exception",
    "handle_gemini_count_tokens",
    "handle_gemini_decisions",
    "handle_gemini_generate_content",
    "to_gemini_finish_reason",
]
