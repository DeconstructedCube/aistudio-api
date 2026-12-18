"""Gemini-compatible application service handlers."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import aclosing

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from aistudio_api.api.response_models import (
    GeminiCandidateResponse,
    GeminiContentResponse,
    GeminiCountTokensResponse,
    GeminiCreateDecisionResponse,
    GeminiDecisionModalityUsage,
    GeminiDecisionUsageResponse,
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
    format_sse_error,
    format_sse_event,
    format_sse_usage,
    iter_events_with_keepalive,
)
from aistudio_api.api.state import runtime_state
from aistudio_api.application.account_orchestrator import (
    MAX_RETRIES,
    ensure_active_account,
    get_max_retries,
    record_rotator_event,
    try_switch_account,
)
from aistudio_api.application.chat_service import normalize_gemini_request
from aistudio_api.application.error_classifier import (
    classify_gemini_error_payload,
    clean_upstream_error_message,
    to_gemini_finish_reason,
)
from aistudio_api.application.retry_executor import (
    AUTH_403_MAX_RETRIES,
    Auth403RetryManager,
    handle_attempt_exception as _handle_attempt_exception,
    is_prepared_binding_current,
    prepare_content_request,
    record_call_history,
    record_request_rotator_event,
    request_account,
    request_context_snapshot,
)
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
from aistudio_api.infrastructure.gateway.wire_types import AistudioGenerationConfig
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("api.gemini")


def _effective_max_retries() -> int:
    if MAX_RETRIES != 5:
        return max(1, int(MAX_RETRIES))
    return get_max_retries()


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
    max_retries = _effective_max_retries()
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


def _build_gemini_streaming_response(
    *,
    client: AIStudioClient,
    req: GeminiGenerateContentRequest,
    model_path: str,
) -> StreamingResponse:
    async def stream_with_retries():
        normalized = None
        request_ctx: SessionContext | None = None
        stream_start_time = time.perf_counter()
        try:
            logger.info(
                "流式请求: model=%s, 轮数=%d",
                model_path,
                len(req.contents),
            )
            final_usage: dict[str, object] | None = None
            final_finish_reason: str = "STOP"
            latest_response_id: str | None = None
            buffered_thought_sig: ThoughtSignatureEvent | str | None = None
            saw_terminal_finish_reason = False
            stream_completed = False
            ttft_ms: float | None = None
            last_stream_error: Exception | None = None
            auth_manager = Auth403RetryManager()
            max_retries = _effective_max_retries()
            total_attempts = max_retries + AUTH_403_MAX_RETRIES
            ordinary_attempt = 0
            normalized = normalize_gemini_request(req, model_path)
            for stream_attempt in range(total_attempts):
                if ordinary_attempt >= max_retries:
                    break
                has_yielded_data = False
                last_stream_error = None
                final_usage = None
                final_finish_reason = "STOP"
                latest_response_id = None
                buffered_thought_sig = None
                saw_terminal_finish_reason = False
                attempt_start = time.perf_counter()
                ttft_ms = None
                inflight_acc_id: str | None = None
                try:
                    ensured_ctx = await ensure_active_account(
                        stream_attempt, model=model_path
                    )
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
                        async for event_type, text in iter_events_with_keepalive(
                            events
                        ):
                            if event_type == "_keepalive":
                                yield ": keepalive\n\n"
                                continue
                            if event_type == "usage":
                                final_usage = text if isinstance(text, dict) else None
                            elif event_type == "finish_reason":
                                if is_terminal_wire_finish_reason(text):
                                    saw_terminal_finish_reason = True
                                    final_finish_reason = (
                                        to_gemini_finish_reason(text)
                                        if isinstance(text, int)
                                        else str(text)
                                    )
                            elif event_type == "response_id":
                                latest_response_id = str(text)
                            elif event_type == "thought_signature":
                                if buffered_thought_sig:
                                    chunk = format_sse_event(
                                        "thought_signature",
                                        buffered_thought_sig,
                                        model_version=normalized.model,
                                        response_id=latest_response_id,
                                    )
                                    if chunk:
                                        has_yielded_data = True
                                        yield chunk
                                buffered_thought_sig = (
                                    text
                                    if isinstance(text, ThoughtSignatureEvent)
                                    else str(text)
                                )
                            elif event_type == "done":
                                continue
                            else:
                                attach_sig: str | None = (
                                    str(buffered_thought_sig)
                                    if buffered_thought_sig
                                    else None
                                )
                                if (
                                    isinstance(
                                        buffered_thought_sig, ThoughtSignatureEvent
                                    )
                                    and buffered_thought_sig.standalone
                                ):
                                    is_thinking_target = event_type in (
                                        "thinking",
                                        "reasoning_images",
                                    )
                                    incompatible_affinity = (
                                        buffered_thought_sig.thought
                                        != is_thinking_target
                                        or (
                                            buffered_thought_sig.empty_text_carrier
                                            and event_type
                                            in ("tool_calls", "candidate_part")
                                        )
                                    )
                                    if incompatible_affinity:
                                        sig_chunk = format_sse_event(
                                            "thought_signature",
                                            buffered_thought_sig,
                                            model_version=normalized.model,
                                            response_id=latest_response_id,
                                        )
                                        buffered_thought_sig = None
                                        attach_sig = None
                                        if sig_chunk:
                                            has_yielded_data = True
                                            yield sig_chunk
                                chunk = format_sse_event(
                                    event_type,
                                    text,
                                    model_version=normalized.model,
                                    response_id=latest_response_id,
                                    thought_signature=attach_sig,
                                    function_name_map=normalized.function_name_map,
                                )
                                if chunk:
                                    buffered_thought_sig = None
                                    if not has_yielded_data:
                                        ttft_ms = (
                                            time.perf_counter() - stream_start_time
                                        ) * 1000
                                        logger.info(
                                            "流式首包到达: model=%s, ttft=%.1fms",
                                            normalized.model,
                                            ttft_ms,
                                        )
                                    has_yielded_data = True
                                    yield chunk
                    if buffered_thought_sig:
                        chunk = format_sse_event(
                            "thought_signature",
                            buffered_thought_sig,
                            model_version=normalized.model,
                            response_id=latest_response_id,
                        )
                        buffered_thought_sig = None
                        if chunk:
                            has_yielded_data = True
                            yield chunk
                    if (
                        is_gemini4_model(normalized.model)
                        and not saw_terminal_finish_reason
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
                        and not has_yielded_data
                    ):
                        target_m = normalized.model if normalized else model_path
                        if await auth_manager.handle_403(
                            exc,
                            model=target_m,
                            client=client,
                            request_ctx=request_ctx,
                            has_yielded_data=has_yielded_data,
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
                        has_yielded_data=has_yielded_data,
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
            target_model = normalized.model if normalized else model_path
            record_request_rotator_event(
                "success",
                model=target_model,
                request_ctx=request_ctx,
                usage=final_usage,
                record_event=record_rotator_event,
            )
            elapsed_total_ms = (time.perf_counter() - stream_start_time) * 1000
            if normalized is not None:
                runtime_state.record(
                    normalized.model,
                    "success",
                    usage=final_usage,
                    finish_reason=final_finish_reason,
                )
                record_call_history(
                    endpoint="streamGenerateContent",
                    model=normalized.model,
                    status="success",
                    http_status=200,
                    request_ctx=request_ctx,
                    stream=True,
                    duration_ms=elapsed_total_ms,
                    ttft_ms=ttft_ms,
                    usage=final_usage,
                    finish_reason=final_finish_reason,
                )
            pt = final_usage.get("prompt_tokens") if final_usage else 0
            ct = final_usage.get("completion_tokens") if final_usage else 0
            logger.info(
                "流式完成: model=%s, 耗时=%.1fms, finish=%s, in=%s, out=%s",
                target_model,
                elapsed_total_ms,
                final_finish_reason,
                pt,
                ct,
            )
            yield format_sse_usage(
                final_usage,
                finish_reason=final_finish_reason,
                model_version=target_model,
                response_id=latest_response_id,
            )
        except Exception as exc:
            logger.warning("流式生成异常: model=%s, error=%s", model_path, exc)
            yield format_sse_error(exc)

    return RequestStreamingResponse(
        stream_with_retries(),
        media_type="text/event-stream",
    )


async def handle_gemini_decisions(
    req: GeminiCreateDecisionRequest,
    client: AIStudioClient,
) -> GeminiCreateDecisionResponse:
    last_error: Exception | None = None
    auth_manager = Auth403RetryManager()
    max_retries = _effective_max_retries()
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
            ensured_ctx = await ensure_active_account(attempt, model=norm_model)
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
                record_event=record_rotator_event,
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
                    switch_account=try_switch_account,
                    record_event=record_rotator_event,
                ):
                    continue
                raise
            if await handle_attempt_exception(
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


async def handle_gemini_count_tokens(
    model_path: str,
    req: GeminiCountTokensRequest,
    client: AIStudioClient,
) -> GeminiCountTokensResponse:
    if req.generateContentRequest is not None:
        effective_req = req.generateContentRequest
    elif req.contents is not None:
        effective_req = GeminiGenerateContentRequest(
            contents=req.contents,
            systemInstruction=req.systemInstruction,
            tools=req.tools,
        )
    else:
        raise HTTPException(
            400,
            detail={
                "message": "contents or generateContentRequest is required",
                "type": "bad_request",
            },
        )

    normalized = normalize_gemini_request(effective_req, model_path)
    count_gc: AistudioGenerationConfig | None = None
    if (
        normalized.generation_config_overrides
        and normalized.generation_config_overrides.get("media_resolution") is not None
    ):
        count_gc = AistudioGenerationConfig()
        count_gc.media_resolution = normalized.generation_config_overrides[
            "media_resolution"
        ]
    last_error: Exception | None = None
    max_retries = _effective_max_retries()
    for attempt in range(max_retries):
        attempt_start = time.perf_counter()
        ensured_ctx = await ensure_active_account(attempt, model=normalized.model)
        request_ctx = (
            ensured_ctx
            if isinstance(ensured_ctx, SessionContext)
            else request_context_snapshot(client)
        )
        try:
            count_kwargs: dict[str, object] = {
                "model": normalized.model,
                "contents": normalized.contents,
            }
            if normalized.system_instruction is not None:
                count_kwargs["system_instruction"] = normalized.system_instruction
            if normalized.tools is not None:
                count_kwargs["tools"] = normalized.tools
            if count_gc is not None:
                count_kwargs["generation_config"] = count_gc
            if isinstance(ensured_ctx, SessionContext):
                count_kwargs["ctx"] = ensured_ctx
            res = await client.count_tokens(**count_kwargs)  # type: ignore[arg-type]
            raw_cached = res.get("cachedContentTokenCount")
            cached_count = (
                int(str(raw_cached))
                if raw_cached is not None and not isinstance(raw_cached, bool)
                else None
            )
            raw_details = res.get("promptTokensDetails")
            details = (
                [d for d in raw_details if isinstance(d, dict)]
                if isinstance(raw_details, list)
                else None
            )
            total_tok = int(str(res.get("totalTokens") or 0))
            record_call_history(
                endpoint="countTokens",
                model=normalized.model,
                status="success",
                http_status=200,
                request_ctx=request_ctx,
                stream=False,
                duration_ms=(time.perf_counter() - attempt_start) * 1000,
                usage={
                    "prompt_tokens": total_tok,
                    "completion_tokens": 0,
                    "total_tokens": total_tok,
                },
            )
            return GeminiCountTokensResponse(
                totalTokens=total_tok,
                cachedContentTokenCount=cached_count,
                promptTokensDetails=details,
            )
        except Exception as exc:
            last_error = exc
            if await handle_attempt_exception(
                exc,
                attempt=attempt,
                model_path=model_path,
                normalized_model=normalized.model,
                request_ctx=request_ctx,
                endpoint="countTokens",
                stream=False,
                duration_ms=(time.perf_counter() - attempt_start) * 1000,
            ):
                continue
            raise

    error = last_error or TransportError("Request retry budget exhausted.")
    status_code, message, _ = classify_gemini_error_payload(error)
    raise HTTPException(status_code, detail={"message": message}) from error


__all__ = [
    "AUTH_403_MAX_RETRIES",
    "Auth403RetryManager",
    "classify_gemini_error_payload",
    "clean_upstream_error_message",
    "format_sse_error",
    "format_sse_event",
    "format_sse_usage",
    "handle_attempt_exception",
    "handle_gemini_count_tokens",
    "handle_gemini_decisions",
    "handle_gemini_generate_content",
    "to_gemini_finish_reason",
]
