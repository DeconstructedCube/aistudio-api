"""Gemini SSE event formatting, keepalive wrapper, and ASGI streaming response."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING

from anyio import CancelScope
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from aistudio_api.api.responses import to_gemini_parts, to_gemini_usage_metadata
from aistudio_api.application.error_classifier import classify_gemini_error_payload
from aistudio_api.domain.models import CandidatePart, GeneratedImage

if TYPE_CHECKING:
    from aistudio_api.api.response_models import GeminiGenerateContentResponse

SSE_KEEPALIVE_INTERVAL = 15.0


async def close_generation_task(
    task: asyncio.Task[GeminiGenerateContentResponse],
) -> None:
    """Cancel and await a background generation task safely on response teardown."""
    with CancelScope(shield=True):
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class RequestStreamingResponse(StreamingResponse):
    """在真实 ASGI 生命周期结束时关闭迭代器和非流式生成任务。"""

    def __init__(
        self,
        content: AsyncGenerator[str | bytes, None],
        *,
        media_type: str,
        generation_task: asyncio.Task[GeminiGenerateContentResponse] | None = None,
    ) -> None:
        super().__init__(
            content,
            media_type=media_type,
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
        self._iterator = content
        self._generation_task = generation_task

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                try:
                    await self._iterator.aclose()
                finally:
                    if self._generation_task is not None:
                        await close_generation_task(self._generation_task)


def format_sse_event(
    event_type: str,
    text: object,
    *,
    model_version: str | None = None,
    response_id: str | None = None,
    thought_signature: str | None = None,
    function_name_map: dict[str, str] | None = None,
) -> str | None:
    if not text:
        return None

    candidate_parts: list[CandidatePart] = []
    if event_type == "body":
        candidate_parts.append(
            CandidatePart(
                kind="text",
                text=str(text),
                has_text=True,
                thought_signature=thought_signature or "",
            )
        )
    elif event_type == "thinking":
        candidate_parts.append(
            CandidatePart(
                kind="thinking",
                text=str(text),
                has_text=True,
                thought=True,
                thought_signature=thought_signature or "",
            )
        )
    elif event_type == "tool_calls":
        fc_list = text if isinstance(text, list) else []
        for fc in fc_list:
            if isinstance(fc, dict):
                candidate_parts.append(CandidatePart(kind="function_call", payload=fc))
    elif event_type == "images":
        img_list = text if isinstance(text, list) else []
        for img in img_list:
            if isinstance(img, GeneratedImage):
                candidate_parts.append(CandidatePart(kind="image", image=img))
    elif event_type == "reasoning_images":
        r_img_list = text if isinstance(text, list) else []
        for img in r_img_list:
            if isinstance(img, GeneratedImage):
                candidate_parts.append(
                    CandidatePart(kind="reasoning_image", thought=True, image=img)
                )
    elif event_type == "candidate_part" and isinstance(text, CandidatePart):
        candidate_parts.append(text)
    elif event_type == "thought_signature":
        sig_thought = bool(getattr(text, "thought", False))
        sig_empty_text = bool(getattr(text, "empty_text_carrier", False))
        candidate_parts.append(
            CandidatePart(
                kind="standalone_signature",
                has_text=sig_empty_text,
                thought=sig_thought,
                thought_signature=str(text),
            )
        )
    else:
        return None

    parts = [
        part.model_dump(mode="json", exclude_none=True)
        for part in to_gemini_parts(
            candidate_parts,
            allow_empty_fallback=False,
            function_name_map=function_name_map,
        )
    ]
    if not parts:
        return None
    if thought_signature and event_type in (
        "tool_calls",
        "images",
        "reasoning_images",
        "candidate_part",
    ):
        existing_signature = parts[0].get("thoughtSignature")
        if not existing_signature:
            parts[0]["thoughtSignature"] = thought_signature
        elif existing_signature != thought_signature:
            parts.insert(0, {"thoughtSignature": thought_signature})
    payload: dict[str, object] = {
        "candidates": [{"content": {"role": "model", "parts": parts}, "index": 0}]
    }
    if model_version:
        payload["modelVersion"] = model_version
    if response_id:
        payload["responseId"] = response_id
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def format_sse_usage(
    final_usage: dict[str, object] | None,
    *,
    finish_reason: str = "STOP",
    model_version: str | None = None,
    response_id: str | None = None,
) -> str:
    """Format final completion usage metadata into SSE chunk string."""
    effective_usage = final_usage or {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
    }
    usage_dict = to_gemini_usage_metadata(effective_usage).model_dump(
        mode="json", exclude_none=True
    )
    payload: dict[str, object] = {
        "candidates": [
            {
                "content": {"role": "model", "parts": []},
                "finishReason": finish_reason,
                "index": 0,
            }
        ],
        "usageMetadata": usage_dict,
    }
    if model_version:
        payload["modelVersion"] = model_version
    if response_id:
        payload["responseId"] = response_id
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def format_sse_error(exc: Exception) -> str:
    """Format exception into standard Gemini SSE error chunk."""
    code, msg, status_str = classify_gemini_error_payload(exc)
    return (
        "data: "
        + json.dumps(
            {
                "error": {
                    "code": code,
                    "message": msg,
                    "status": status_str,
                }
            },
            ensure_ascii=False,
        )
        + "\n\n"
    )


async def iter_events_with_keepalive(
    events: AsyncGenerator[tuple[str, object | None], None],
    *,
    interval: float = SSE_KEEPALIVE_INTERVAL,
) -> AsyncGenerator[tuple[str, object | None], None]:
    """Yield upstream events while emitting keepalive ticks on long silent pauses."""
    it = events.__aiter__()

    async def _next_event() -> tuple[str, object | None]:
        return await it.__anext__()

    next_task: asyncio.Task[tuple[str, object | None]] | None = None
    try:
        while True:
            if next_task is None:
                next_task = asyncio.create_task(_next_event())
            try:
                item = await asyncio.wait_for(
                    asyncio.shield(next_task), timeout=interval
                )
                next_task = None
                yield item
            except TimeoutError:
                if next_task.done():
                    next_task = None
                    raise
                yield ("_keepalive", None)
            except StopAsyncIteration:
                next_task = None
                break
    finally:
        if next_task is not None:
            if not next_task.done():
                next_task.cancel()
            await asyncio.gather(next_task, return_exceptions=True)
