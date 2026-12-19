"""Gemini streaming SSE response builder and thought-signature buffering."""

from __future__ import annotations

import time
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from dataclasses import dataclass, field

from fastapi.responses import StreamingResponse

from aistudio_api.api.schemas import GeminiGenerateContentRequest
from aistudio_api.api.sse import (
    RequestStreamingResponse,
    format_sse_error,
    format_sse_event,
    format_sse_usage,
    iter_events_with_keepalive,
)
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
from aistudio_api.application.chat_service import (
    NormalizedGeminiRequest,
    normalize_gemini_request,
)
from aistudio_api.application.error_classifier import to_gemini_finish_reason
from aistudio_api.application.retry_context import (
    RecordEventFn,
    SwitchAccountFn,
    effective_max_retries,
    prepare_content_request,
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
from aistudio_api.domain.models import ThoughtSignatureEvent
from aistudio_api.infrastructure.config import is_gemini4_model
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.gateway.wire_parser import (
    is_terminal_wire_finish_reason,
)
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("api.gemini")


class _ThoughtSignatureBuffer:
    """Stateful accumulator preserving standalone thought-signature affinity."""

    def __init__(self) -> None:
        self.value: ThoughtSignatureEvent | str | None = None

    def replace(
        self,
        raw_sig: object,
        *,
        model_version: str,
        response_id: str | None,
    ) -> str | None:
        flushed = self.flush(model_version=model_version, response_id=response_id)
        self.value = (
            raw_sig if isinstance(raw_sig, ThoughtSignatureEvent) else str(raw_sig)
        )
        return flushed

    def prepare_for_event(
        self,
        event_type: str,
        *,
        model_version: str,
        response_id: str | None,
    ) -> tuple[str | None, str | None]:
        """Return ``(pre_flush_chunk, attach_sig)`` for the next content event."""
        if not self.value:
            return None, None
        attach_sig = str(self.value)
        if isinstance(self.value, ThoughtSignatureEvent) and self.value.standalone:
            is_thinking_target = event_type in ("thinking", "reasoning_images")
            incompatible_affinity = self.value.thought != is_thinking_target or (
                self.value.empty_text_carrier
                and event_type in ("tool_calls", "candidate_part")
            )
            if incompatible_affinity:
                sig_chunk = self.flush(
                    model_version=model_version, response_id=response_id
                )
                return sig_chunk, None
        return None, attach_sig

    def consume(self) -> None:
        self.value = None

    def flush(
        self,
        *,
        model_version: str,
        response_id: str | None,
    ) -> str | None:
        if not self.value:
            return None
        pending = self.value
        self.value = None
        return format_sse_event(
            "thought_signature",
            pending,
            model_version=model_version,
            response_id=response_id,
        )


@dataclass
class _StreamAttemptState:
    has_yielded_data: bool = False
    final_usage: dict[str, object] | None = None
    final_finish_reason: str = "STOP"
    latest_response_id: str | None = None
    saw_terminal_finish_reason: bool = False
    ttft_ms: float | None = None
    sig_buffer: _ThoughtSignatureBuffer = field(default_factory=_ThoughtSignatureBuffer)


async def _iter_single_stream_attempt(
    *,
    events: AsyncGenerator[tuple[str, object | None], None],
    normalized: NormalizedGeminiRequest,
    state: _StreamAttemptState,
    stream_start_time: float,
) -> AsyncGenerator[str, None]:
    async for event_type, text in iter_events_with_keepalive(events):
        if event_type == "_keepalive":
            yield ": keepalive\n\n"
            continue
        if event_type == "usage":
            state.final_usage = text if isinstance(text, dict) else None
            continue
        if event_type == "finish_reason":
            if is_terminal_wire_finish_reason(text):
                state.saw_terminal_finish_reason = True
                state.final_finish_reason = (
                    to_gemini_finish_reason(text)
                    if isinstance(text, int)
                    else str(text)
                )
            continue
        if event_type == "response_id":
            state.latest_response_id = str(text)
            continue
        if event_type == "thought_signature":
            flushed = state.sig_buffer.replace(
                text,
                model_version=normalized.model,
                response_id=state.latest_response_id,
            )
            if flushed:
                state.has_yielded_data = True
                yield flushed
            continue
        if event_type == "done":
            continue

        sig_chunk, attach_sig = state.sig_buffer.prepare_for_event(
            event_type,
            model_version=normalized.model,
            response_id=state.latest_response_id,
        )
        if sig_chunk:
            state.has_yielded_data = True
            yield sig_chunk
        chunk = format_sse_event(
            event_type,
            text,
            model_version=normalized.model,
            response_id=state.latest_response_id,
            thought_signature=attach_sig,
            function_name_map=normalized.function_name_map,
        )
        if chunk:
            state.sig_buffer.consume()
            if not state.has_yielded_data:
                state.ttft_ms = (time.perf_counter() - stream_start_time) * 1000
                logger.info(
                    "流式首包到达: model=%s, ttft=%.1fms",
                    normalized.model,
                    state.ttft_ms,
                )
            state.has_yielded_data = True
            yield chunk

    trailing = state.sig_buffer.flush(
        model_version=normalized.model,
        response_id=state.latest_response_id,
    )
    if trailing:
        state.has_yielded_data = True
        yield trailing


def _record_stream_success(
    *,
    normalized: NormalizedGeminiRequest | None,
    model_path: str,
    request_ctx: SessionContext | None,
    state: _StreamAttemptState,
    stream_start_time: float,
    record_event: RecordEventFn,
) -> str:
    target_model = normalized.model if normalized else model_path
    record_request_rotator_event(
        "success",
        model=target_model,
        request_ctx=request_ctx,
        usage=state.final_usage,
        record_event=record_event,
    )
    elapsed_total_ms = (time.perf_counter() - stream_start_time) * 1000
    if normalized is not None:
        runtime_state.record(
            normalized.model,
            "success",
            usage=state.final_usage,
            finish_reason=state.final_finish_reason,
        )
        record_call_history(
            endpoint="streamGenerateContent",
            model=normalized.model,
            status="success",
            http_status=200,
            request_ctx=request_ctx,
            stream=True,
            duration_ms=elapsed_total_ms,
            ttft_ms=state.ttft_ms,
            usage=state.final_usage,
            finish_reason=state.final_finish_reason,
        )
    pt = state.final_usage.get("prompt_tokens") if state.final_usage else 0
    ct = state.final_usage.get("completion_tokens") if state.final_usage else 0
    logger.info(
        "流式完成: model=%s, 耗时=%.1fms, finish=%s, in=%s, out=%s",
        target_model,
        elapsed_total_ms,
        state.final_finish_reason,
        pt,
        ct,
    )
    return target_model


def build_gemini_streaming_response(
    *,
    client: AIStudioClient,
    req: GeminiGenerateContentRequest,
    model_path: str,
    ensure_account_fn: Callable[..., object] | None = None,
    switch_account_fn: SwitchAccountFn | None = None,
    record_event_fn: RecordEventFn | None = None,
    normalize_request_fn: Callable[
        [GeminiGenerateContentRequest, str], NormalizedGeminiRequest
    ]
    | None = None,
    handle_exception_fn: Callable[..., object] | None = None,
) -> StreamingResponse:
    ensure_fn = ensure_account_fn or ensure_active_account
    switch_fn = switch_account_fn or try_switch_account
    record_fn = record_event_fn or record_rotator_event
    normalize_fn = normalize_request_fn or normalize_gemini_request
    handle_exc_fn = handle_exception_fn or handle_attempt_exception

    async def stream_with_retries() -> AsyncGenerator[str, None]:
        normalized: NormalizedGeminiRequest | None = None
        request_ctx: SessionContext | None = None
        stream_start_time = time.perf_counter()
        try:
            logger.info("流式请求: model=%s, 轮数=%d", model_path, len(req.contents))
            state = _StreamAttemptState()
            stream_completed = False
            last_stream_error: Exception | None = None
            auth_manager = Auth403RetryManager()
            max_retries = effective_max_retries()
            total_attempts = max_retries + AUTH_403_MAX_RETRIES
            ordinary_attempt = 0
            normalized = normalize_fn(req, model_path)

            for stream_attempt in range(total_attempts):
                if ordinary_attempt >= max_retries:
                    break
                state = _StreamAttemptState()
                last_stream_error = None
                attempt_start = time.perf_counter()
                inflight_acc_id: str | None = None
                try:
                    ensured_ctx = await ensure_fn(stream_attempt, model=model_path)  # type: ignore[misc]
                    effective_ctx = auth_manager.resolve_pinned_context(client) or (
                        ensured_ctx
                        if isinstance(ensured_ctx, SessionContext)
                        else request_context_snapshot(client)
                    )
                    request_ctx = effective_ctx
                    _, inflight_acc_id = request_account(request_ctx)
                    if inflight_acc_id and runtime_state.rotator is not None:
                        runtime_state.rotator.acquire_inflight(inflight_acc_id)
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
                    async with aclosing(
                        client.stream_generate_content(
                            model=normalized.model, prepared=prepared
                        )
                    ) as events:
                        async for chunk in _iter_single_stream_attempt(
                            events=events,
                            normalized=normalized,
                            state=state,
                            stream_start_time=stream_start_time,
                        ):
                            yield chunk
                    if (
                        is_gemini4_model(normalized.model)
                        and not state.saw_terminal_finish_reason
                    ):
                        raise TransportError(
                            "Gemini 4 stream ended without a terminal finish_reason (incomplete response)"
                        )
                    auth_manager.current_prepared = None
                    stream_completed = True
                    break
                except Exception as exc:
                    last_stream_error = exc
                    if (
                        isinstance(exc, AuthError)
                        and not isinstance(
                            exc,
                            (
                                SessionExpiredError,
                                AccountVerificationRequiredError,
                                AccountRestrictedError,
                            ),
                        )
                        and not state.has_yielded_data
                    ):
                        if await auth_manager.handle_403(
                            exc,
                            model=normalized.model,
                            client=client,
                            request_ctx=request_ctx,
                            has_yielded_data=state.has_yielded_data,
                            switch_account=switch_fn,
                            record_event=record_fn,
                        ):
                            continue
                        raise
                    if await handle_exc_fn(  # type: ignore[misc]
                        exc,
                        attempt=ordinary_attempt,
                        model_path=model_path,
                        normalized_model=normalized.model,
                        request_ctx=request_ctx,
                        has_yielded_data=state.has_yielded_data,
                        endpoint="streamGenerateContent",
                        stream=True,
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

            if not stream_completed and last_stream_error is not None:
                raise last_stream_error
            target_model = _record_stream_success(
                normalized=normalized,
                model_path=model_path,
                request_ctx=request_ctx,
                state=state,
                stream_start_time=stream_start_time,
                record_event=record_fn,
            )
            yield format_sse_usage(
                state.final_usage,
                finish_reason=state.final_finish_reason,
                model_version=target_model,
                response_id=state.latest_response_id,
            )
        except Exception as exc:
            logger.warning("流式生成异常: model=%s, error=%s", model_path, exc)
            yield format_sse_error(exc)

    return RequestStreamingResponse(
        stream_with_retries(),
        media_type="text/event-stream",
    )


__all__ = ["build_gemini_streaming_response"]
