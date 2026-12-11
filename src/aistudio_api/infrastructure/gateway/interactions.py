"""Google AI Studio Interactions RPC codec, store, and handlers (/v1beta/interactions)."""

from __future__ import annotations

import base64
import json
import secrets
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import UTC, datetime

from fastapi import HTTPException

from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.gateway.wire_types import AistudioContent, AistudioPart
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("interactions")

MAKERSUITE_BASE = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService"
CREATE_INTERACTION_URL = f"{MAKERSUITE_BASE}/CreateInteraction"
CREATE_INTERACTION_STREAM_URL = f"{MAKERSUITE_BASE}/CreateInteractionStream"
GET_INTERACTION_STREAM_URL = f"{MAKERSUITE_BASE}/GetInteractionStream"
CANCEL_INTERACTION_URL = f"{MAKERSUITE_BASE}/CancelInteraction"


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat().replace("+00:00", "Z")


@dataclass
class InteractionRecord:
    id: str
    model: str
    status: str = "in_progress"  # "in_progress" | "completed" | "failed" | "cancelled"
    outputs: list[dict[str, object]] = field(default_factory=list)
    usage: dict[str, object] | None = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    previous_interaction_id: str | None = None
    upstream_id: str = ""
    history_contents: list[dict[str, object]] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "id": self.id,
            "object": "interaction",
            "model": self.model.removeprefix("models/"),
            "status": self.status,
            "created": _iso_utc(self.created_at),
            "updated": _iso_utc(self.updated_at),
            "outputs": self.outputs,
        }
        if self.previous_interaction_id:
            payload["previous_interaction_id"] = self.previous_interaction_id
        if self.usage:
            payload["usage"] = self.usage
        if self.error:
            payload["error"] = {"message": self.error}
        return payload


class InteractionStore:
    def __init__(self, max_items: int = 256) -> None:
        self._items: dict[str, InteractionRecord] = {}
        self._max_items = max_items

    def put(self, rec: InteractionRecord) -> None:
        if len(self._items) >= self._max_items:
            oldest = min(self._items.values(), key=lambda r: r.updated_at)
            self._items.pop(oldest.id, None)
        self._items[rec.id] = rec

    def get(self, interaction_id: str) -> InteractionRecord | None:
        return self._items.get(interaction_id)

    def delete(self, interaction_id: str) -> bool:
        return self._items.pop(interaction_id, None) is not None


interaction_store = InteractionStore()


def _input_to_gemini_contents(
    raw_input: object, previous: InteractionRecord | None = None
) -> list[dict[str, object]]:
    contents: list[dict[str, object]] = []
    if previous is not None and previous.history_contents:
        contents.extend(previous.history_contents)

    if isinstance(raw_input, str):
        contents.append({"role": "user", "parts": [{"text": raw_input}]})
        return contents
    if isinstance(raw_input, dict):
        raw_input = [raw_input]
    if isinstance(raw_input, list):
        parts: list[dict[str, object]] = []
        for item in raw_input:
            if isinstance(item, str):
                parts.append({"text": item})
            elif isinstance(item, dict):
                if "role" in item and ("content" in item or "parts" in item):
                    if parts:
                        contents.append({"role": "user", "parts": parts})
                        parts = []
                    role = str(item.get("role") or "user")
                    raw_c = item.get("parts") or item.get("content")
                    if isinstance(raw_c, str):
                        contents.append({"role": role, "parts": [{"text": raw_c}]})
                    elif isinstance(raw_c, list):
                        turn_parts: list[dict[str, object]] = []
                        for sub in raw_c:
                            if isinstance(sub, str):
                                turn_parts.append({"text": sub})
                            elif isinstance(sub, dict):
                                turn_parts.append(_convert_interaction_content_part(sub))
                        if turn_parts:
                            contents.append({"role": role, "parts": turn_parts})
                else:
                    parts.append(_convert_interaction_content_part(item))
        if parts:
            contents.append({"role": "user", "parts": parts})
    return contents


def _convert_interaction_content_part(item: dict[str, object]) -> dict[str, object]:
    ctype = str(item.get("type") or "").lower()
    if ctype == "text" or "text" in item:
        return {"text": str(item.get("text") or "")}
    if ctype in ("image", "audio", "video", "document") or "data" in item:
        mime = str(item.get("mime_type") or item.get("mimeType") or "image/png")
        data = str(item.get("data") or "")
        return {"inlineData": {"mimeType": mime, "data": data}}
    if "inlineData" in item or "inline_data" in item:
        return item
    if ctype == "function_call":
        return {
            "functionCall": {
                "name": item.get("name"),
                "args": item.get("arguments") or item.get("args") or {},
                "id": item.get("id"),
            }
        }
    if ctype == "function_result":
        return {
            "functionResponse": {
                "name": item.get("name"),
                "response": item.get("result") or item.get("response") or {},
                "id": item.get("call_id") or item.get("id"),
            }
        }
    return {"text": json.dumps(item, ensure_ascii=False)}


def _gemini_parts_to_interaction_outputs(
    parts: list[dict[str, object]],
) -> list[dict[str, object]]:
    outputs: list[dict[str, object]] = []
    for p in parts:
        if p.get("thought") is True and p.get("text"):
            outputs.append({"type": "thought", "summary": [{"type": "text", "text": str(p["text"])}]})
        elif p.get("text"):
            outputs.append({"type": "text", "text": str(p["text"])})
        elif isinstance(p.get("inlineData"), dict):
            inline: dict[str, object] = p["inlineData"]  # type: ignore[assignment]
            mime = str(inline.get("mimeType") or "application/octet-stream")
            kind = (
                "image"
                if mime.startswith("image/")
                else "video"
                if mime.startswith("video/")
                else "audio"
                if mime.startswith("audio/")
                else "document"
            )
            outputs.append(
                {
                    "type": kind,
                    "mime_type": mime,
                    "data": str(inline.get("data") or ""),
                }
            )
        elif isinstance(p.get("functionCall"), dict):
            fc: dict[str, object] = p["functionCall"]  # type: ignore[assignment]
            out_fc: dict[str, object] = {
                "type": "function_call",
                "name": fc.get("name"),
                "arguments": fc.get("args") or {},
            }
            if fc.get("id"):
                out_fc["id"] = fc["id"]
            outputs.append(out_fc)
    return outputs


def encode_create_interaction_wire(
    *,
    model: str,
    prompt_text: str,
    snapshot: str,
    background: bool = False,
    system_instruction: str | None = None,
    video_config: dict[str, object] | None = None,
) -> str:
    """Encode MakerSuiteService/CreateInteraction or CreateInteractionStream JSPB payload."""
    norm_model = model if model.startswith("models/") else f"models/{model}"
    # InteractionCreateRequest: [model, snapshot, input, systemInstruction?, config?, background?]
    body: list[object] = [
        norm_model,
        snapshot,
        [[[None, prompt_text]], "user"],
        [[[None, system_instruction]], "user"] if system_instruction else None,
        video_config,
        1 if background else None,
    ]
    while len(body) > 3 and body[-1] is None:
        body.pop()
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False)


async def send_upstream_interaction_stream(
    client: AIStudioClient,
    *,
    model: str,
    prompt: str,
    ctx: SessionContext,
    system_instruction: str | None = None,
    video_config: dict[str, object] | None = None,
) -> AsyncGenerator[tuple[str, object], None]:
    """Send CreateInteractionStream directly to MakerSuiteService for Omni/video models."""
    digest_contents = [AistudioContent(role="user", parts=[AistudioPart(text=prompt)])]
    snapshot = await client.session.generate_snapshot(
        digest_contents, ctx=ctx, model=model
    )
    body = encode_create_interaction_wire(
        model=model,
        prompt_text=prompt,
        snapshot=snapshot,
        background=False,
        system_instruction=system_instruction,
        video_config=video_config,
    )
    headers = client._build_upstream_headers(ctx)
    async for ev in client.session.send_streaming_request(
        body=body,
        url=CREATE_INTERACTION_STREAM_URL,
        headers=headers,
        ctx=ctx,
    ):
        yield ev


async def handle_create_interaction(
    body: dict[str, object], client: AIStudioClient
) -> object:
    """Handle POST /v1beta/interactions and /v1/interactions."""
    from fastapi.responses import StreamingResponse

    from aistudio_api.api.schemas import GeminiGenerateContentRequest
    from aistudio_api.application.api_service_gemini import (
        handle_gemini_generate_content,
    )

    model = str(body.get("model") or body.get("agent") or "gemini-3.7-flash").strip()
    raw_input = body.get("input")
    if raw_input is None:
        raise HTTPException(
            400, detail={"message": "input is required", "type": "bad_request"}
        )

    prev_id = str(body.get("previous_interaction_id") or "").strip() or None
    prev_rec = interaction_store.get(prev_id) if prev_id else None
    if prev_id and prev_rec is None:
        raise HTTPException(
            404,
            detail={
                "message": f"previous_interaction_id '{prev_id}' not found",
                "type": "not_found",
            },
        )

    contents = _input_to_gemini_contents(raw_input, previous=prev_rec)
    sys_text = body.get("system_instruction")
    gen_req_dict: dict[str, object] = {"contents": contents}
    if isinstance(sys_text, str) and sys_text.strip():
        gen_req_dict["systemInstruction"] = {"role": "user", "parts": [{"text": sys_text}]}
    if isinstance(body.get("generation_config"), dict):
        gen_req_dict["generationConfig"] = body["generation_config"]
    if isinstance(body.get("tools"), list):
        gen_req_dict["tools"] = body["tools"]

    gem_req = GeminiGenerateContentRequest.model_validate(gen_req_dict)
    interaction_id = f"int_{secrets.token_hex(12)}"
    rec = InteractionRecord(
        id=interaction_id,
        model=model,
        status="in_progress",
        previous_interaction_id=prev_id,
        history_contents=list(contents),
    )
    interaction_store.put(rec)

    stream = bool(body.get("stream"))
    if not stream:
        resp = await handle_gemini_generate_content(model, gem_req, client, stream=False)
        dumped = resp.model_dump(mode="json", exclude_none=True)  # type: ignore[union-attr]
        cands = dumped.get("candidates") or []
        raw_parts = (
            cands[0].get("content", {}).get("parts", [])
            if cands and isinstance(cands[0], dict)
            else []
        )
        rec.outputs = _gemini_parts_to_interaction_outputs(raw_parts)
        if raw_parts:
            rec.history_contents.append({"role": "model", "parts": raw_parts})
        usage = dumped.get("usageMetadata")
        if isinstance(usage, dict):
            rec.usage = {
                "total_input_tokens": usage.get("promptTokenCount", 0),
                "total_output_tokens": usage.get("candidatesTokenCount", 0),
                "total_thought_tokens": usage.get("thoughtsTokenCount", 0),
                "total_tokens": usage.get("totalTokenCount", 0),
            }
        rec.status = "completed"
        rec.updated_at = time.time()
        return rec.to_dict()

    sse_resp = await handle_gemini_generate_content(model, gem_req, client, stream=True)

    async def _interaction_sse() -> AsyncGenerator[str, None]:
        yield f"event: interaction.start\ndata: {json.dumps({'event_type': 'interaction.start', 'interaction': rec.to_dict()}, ensure_ascii=False)}\n\n"
        collected_parts: list[dict[str, object]] = []
        async for raw_chunk in sse_resp.body_iterator:  # type: ignore[union-attr]
            text = (
                raw_chunk
                if isinstance(raw_chunk, str)
                else bytes(raw_chunk).decode("utf-8", errors="replace")
            )
            for line in text.splitlines():
                if not line.startswith("data: "):
                    continue
                try:
                    payload = json.loads(line[6:])
                except Exception:
                    continue
                if "error" in payload:
                    rec.status = "failed"
                    rec.error = str(payload["error"].get("message") or "upstream error")
                    rec.updated_at = time.time()
                    yield f"event: error\ndata: {json.dumps({'event_type': 'error', 'error': payload['error']}, ensure_ascii=False)}\n\n"
                    return
                cands = payload.get("candidates") or []
                if cands and isinstance(cands[0], dict):
                    parts = cands[0].get("content", {}).get("parts", [])
                    for p in parts:
                        collected_parts.append(p)
                        for delta in _gemini_parts_to_interaction_outputs([p]):
                            ev = {
                                "event_type": "content.delta",
                                "index": 0,
                                "delta": delta,
                            }
                            yield f"event: content.delta\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                if isinstance(payload.get("usageMetadata"), dict):
                    u = payload["usageMetadata"]
                    rec.usage = {
                        "total_input_tokens": u.get("promptTokenCount", 0),
                        "total_output_tokens": u.get("candidatesTokenCount", 0),
                        "total_thought_tokens": u.get("thoughtsTokenCount", 0),
                        "total_tokens": u.get("totalTokenCount", 0),
                    }
        rec.outputs = _gemini_parts_to_interaction_outputs(collected_parts)
        if collected_parts:
            rec.history_contents.append({"role": "model", "parts": collected_parts})
        rec.status = "completed"
        rec.updated_at = time.time()
        yield f"event: interaction.complete\ndata: {json.dumps({'event_type': 'interaction.complete', 'interaction': rec.to_dict()}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        _interaction_sse(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def decode_base64_media_from_interaction_raw(raw_text: str) -> tuple[bytes, str] | None:
    """Scan raw JSPB response for inline video/image base64 payload."""
    clean = raw_text.strip()
    if clean.startswith(")]}'"):
        clean = clean[4:].lstrip()
    try:
        parsed = json.loads(clean)
    except Exception:
        return None

    def _walk(node: object) -> tuple[bytes, str] | None:
        if isinstance(node, list):
            if (
                len(node) >= 2
                and isinstance(node[0], str)
                and node[0].startswith(("video/", "image/"))
                and isinstance(node[1], str)
                and len(node[1]) > 64
            ):
                try:
                    return base64.b64decode(node[1]), node[0]
                except Exception:
                    pass
            for item in node:
                found = _walk(item)
                if found is not None:
                    return found
        return None

    return _walk(parsed)
