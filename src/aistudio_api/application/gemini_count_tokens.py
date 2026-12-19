"""Gemini countTokens application handler."""

from __future__ import annotations

import time
from collections.abc import Callable

from fastapi import HTTPException

from aistudio_api.api.response_models import GeminiCountTokensResponse
from aistudio_api.api.schemas import (
    GeminiCountTokensRequest,
    GeminiGenerateContentRequest,
)
from aistudio_api.application.account_orchestrator import ensure_active_account
from aistudio_api.application.chat_service import (
    NormalizedGeminiRequest,
    normalize_gemini_request,
)
from aistudio_api.application.error_classifier import classify_gemini_error_payload
from aistudio_api.application.retry_context import (
    effective_max_retries,
    record_call_history,
    request_context_snapshot,
)
from aistudio_api.application.retry_executor import handle_attempt_exception
from aistudio_api.domain.errors import TransportError
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.gateway.wire_types import AistudioGenerationConfig


async def handle_gemini_count_tokens(
    model_path: str,
    req: GeminiCountTokensRequest,
    client: AIStudioClient,
    *,
    ensure_account_fn: Callable[..., object] | None = None,
    normalize_request_fn: Callable[
        [GeminiGenerateContentRequest, str], NormalizedGeminiRequest
    ]
    | None = None,
    handle_exception_fn: Callable[..., object] | None = None,
) -> GeminiCountTokensResponse:
    ensure_fn = ensure_account_fn or ensure_active_account
    normalize_fn = normalize_request_fn or normalize_gemini_request
    handle_exc_fn = handle_exception_fn or handle_attempt_exception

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

    normalized = normalize_fn(effective_req, model_path)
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
    max_retries = effective_max_retries()
    for attempt in range(max_retries):
        attempt_start = time.perf_counter()
        ensured_ctx = await ensure_fn(attempt, model=normalized.model)  # type: ignore[misc]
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
            if await handle_exc_fn(  # type: ignore[misc]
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


__all__ = ["handle_gemini_count_tokens"]
