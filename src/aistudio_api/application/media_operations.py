"""Imagen :predict and Omni video :predictLongRunning + /operations handlers."""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
import time
from dataclasses import dataclass, field

from fastapi import HTTPException

from aistudio_api.application.account_orchestrator import (
    ensure_active_account,
    record_rotator_event,
)
from aistudio_api.domain.errors import (
    SessionExpiredError,
    TransportError,
    classify_error,
    is_html_payload,
    is_login_redirect_payload,
)
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.interactions import (
    decode_base64_media_from_interaction_raw,
    send_upstream_interaction_stream,
)
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.gateway.wire_types import AistudioContent, AistudioPart
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("media_ops")

GENERATE_IMAGE_URL = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/GenerateImage"


@dataclass
class LongRunningOperation:
    name: str
    model: str
    done: bool = False
    created_at: float = field(default_factory=time.time)
    media_bytes: bytes = b""
    mime_type: str = "video/mp4"
    error_code: int | None = None
    error_message: str | None = None

    def to_dict(self, *, base_url: str = "") -> dict[str, object]:
        payload: dict[str, object] = {
            "name": self.name,
            "done": self.done,
        }
        if self.done:
            if self.error_message:
                payload["error"] = {
                    "code": self.error_code or 500,
                    "message": self.error_message,
                }
            else:
                op_id = self.name.rsplit("/", 1)[-1]
                prefix = base_url.rstrip("/")
                uri = f"{prefix}/v1beta/operations/{op_id}/content"
                payload["response"] = {
                    "@type": "type.googleapis.com/google.ai.generativelanguage.v1beta.PredictLongRunningResponse",
                    "generateVideoResponse": {
                        "generatedSamples": [
                            {
                                "video": {
                                    "uri": uri,
                                    "mimeType": self.mime_type,
                                }
                            }
                        ]
                    },
                }
        return payload


class OperationStore:
    def __init__(self, max_items: int = 64) -> None:
        self._ops: dict[str, LongRunningOperation] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._max_items = max_items

    def create(self, model: str) -> LongRunningOperation:
        if len(self._ops) >= self._max_items:
            oldest = min(self._ops.values(), key=lambda x: x.created_at)
            self._ops.pop(oldest.name, None)
        op_id = secrets.token_hex(12)
        op = LongRunningOperation(name=f"operations/{op_id}", model=model)
        self._ops[op.name] = op
        return op

    def get(self, op_id: str) -> LongRunningOperation | None:
        clean = op_id.strip().lstrip("/")
        if not clean.startswith("operations/"):
            clean = f"operations/{clean}"
        return self._ops.get(clean)

    def track_task(self, task: asyncio.Task[None]) -> None:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)


operation_store = OperationStore()


def _extract_imagen_predictions(raw_text: str) -> list[dict[str, object]]:
    clean = raw_text.strip()
    if clean.startswith(")]}'"):
        clean = clean[4:].lstrip()
    try:
        parsed = json.loads(clean)
    except Exception as exc:
        raise TransportError(f"Invalid GenerateImage response: {exc}") from exc

    predictions: list[dict[str, object]] = []

    def _walk(node: object) -> None:
        if isinstance(node, list):
            if (
                len(node) >= 2
                and isinstance(node[0], str)
                and node[0].startswith("image/")
                and isinstance(node[1], str)
                and len(node[1]) > 32
            ):
                predictions.append(
                    {"mimeType": node[0], "bytesBase64Encoded": node[1]}
                )
                return
            for item in node:
                _walk(item)

    _walk(parsed)
    return predictions


async def handle_gemini_predict(
    model_path: str,
    body: dict[str, object],
    client: AIStudioClient,
) -> dict[str, object]:
    """Handle POST /v1beta/{model}:predict (Imagen GenerateImage RPC)."""
    norm_model = (
        model_path if model_path.startswith("models/") else f"models/{model_path}"
    )
    instances = body.get("instances")
    if not isinstance(instances, list) or not instances:
        raise HTTPException(
            400, detail={"message": "instances is required", "type": "bad_request"}
        )
    first = instances[0] if isinstance(instances[0], dict) else {}
    prompt = str(first.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(
            400,
            detail={
                "message": "instances[0].prompt is required",
                "type": "bad_request",
            },
        )
    raw_params = body.get("parameters")
    params: dict[str, object] = raw_params if isinstance(raw_params, dict) else {}
    sample_count = int(str(params.get("sampleCount") or 1))
    aspect_ratio = str(params.get("aspectRatio") or "1:1")
    raw_output_opts = params.get("outputOptions")
    output_opts: dict[str, object] = (
        raw_output_opts if isinstance(raw_output_opts, dict) else {}
    )
    mime_type = str(output_opts.get("mimeType") or "image/png")

    ensured_ctx = await ensure_active_account(0, model=norm_model)
    ctx = (
        ensured_ctx
        if isinstance(ensured_ctx, SessionContext)
        else await client.session.ensure_ready()
    )
    digest_contents = [AistudioContent(role="user", parts=[AistudioPart(text=prompt)])]
    snapshot = await client.session.generate_snapshot(
        digest_contents, ctx=ctx, model=norm_model
    )
    # MakerSuiteService/GenerateImage: [model, [prompt, sampleCount, aspectRatio, mimeType], snapshot]
    wire_body = json.dumps(
        [
            norm_model,
            [prompt, max(1, min(sample_count, 4)), aspect_ratio, mime_type],
            snapshot,
        ],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    headers = client._build_upstream_headers(ctx)
    status, raw = await client.session.send_request(
        body=wire_body,
        url=GENERATE_IMAGE_URL,
        headers=headers,
        ctx=ctx,
    )
    raw_text = raw.decode("utf-8", errors="replace")
    if status != 200:
        err = classify_error(status, raw_text)
        raise HTTPException(
            429 if status == 429 else 404 if status == 404 else status,
            detail={"message": str(err)},
        ) from err
    if is_login_redirect_payload(raw_text):
        raise SessionExpiredError("登录态已失效: 被重定向至 Google 登录页")
    if is_html_payload(raw_text):
        raise TransportError("upstream returned HTML error page on HTTP 200")
    preds = _extract_imagen_predictions(raw_text)
    record_rotator_event("success", model=norm_model)
    return {"predictions": preds}


async def handle_gemini_predict_long_running(
    model_path: str,
    body: dict[str, object],
    client: AIStudioClient,
    *,
    base_url: str = "",
) -> dict[str, object]:
    """Handle POST /v1beta/{model}:predictLongRunning (Omni video generation)."""
    norm_model = (
        model_path if model_path.startswith("models/") else f"models/{model_path}"
    )
    instances = body.get("instances")
    if not isinstance(instances, list) or not instances:
        raise HTTPException(
            400, detail={"message": "instances is required", "type": "bad_request"}
        )
    first = instances[0] if isinstance(instances[0], dict) else {}
    prompt = str(first.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(
            400,
            detail={
                "message": "instances[0].prompt is required",
                "type": "bad_request",
            },
        )
    raw_params = body.get("parameters")
    params: dict[str, object] = raw_params if isinstance(raw_params, dict) else {}
    video_cfg: dict[str, object] = {
        "aspectRatio": str(params.get("aspectRatio") or "16:9"),
        "resolution": str(params.get("resolution") or "720p"),
        "durationSeconds": int(str(params.get("durationSeconds") or 4)),
    }

    ensured_ctx = await ensure_active_account(0, model=norm_model)
    ctx = (
        ensured_ctx
        if isinstance(ensured_ctx, SessionContext)
        else await client.session.ensure_ready()
    )
    op = operation_store.create(norm_model)

    async def _run_video_task() -> None:
        try:
            chunks: list[bytes] = []
            status_code = 0
            async for tag, payload in send_upstream_interaction_stream(
                client,
                model=norm_model,
                prompt=prompt,
                ctx=ctx,
                video_config=video_cfg,
            ):
                if tag == "status":
                    status_code = int(str(payload))
                elif tag == "chunk" and isinstance(payload, bytes):
                    chunks.append(payload)
                elif tag == "error":
                    raise TransportError(str(payload))
            raw_text = b"".join(chunks).decode("utf-8", errors="replace")
            if status_code != 200:
                err = classify_error(status_code or 502, raw_text)
                op.error_code = status_code or 502
                op.error_message = str(err)
            else:
                extracted = decode_base64_media_from_interaction_raw(raw_text)
                if extracted is not None:
                    op.media_bytes, op.mime_type = extracted
                else:
                    # Fallback: try regular generateContent with VIDEO modality
                    from aistudio_api.api.schemas import GeminiGenerateContentRequest
                    from aistudio_api.application.api_service_gemini import (
                        handle_gemini_generate_content,
                    )

                    gem_req = GeminiGenerateContentRequest.model_validate(
                        {
                            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                            "generationConfig": {
                                "responseModalities": ["VIDEO"],
                                "videoConfig": {
                                    "aspectRatio": video_cfg["aspectRatio"],
                                    "resolution": video_cfg["resolution"],
                                    "duration": f"{video_cfg['durationSeconds']}s",
                                },
                            },
                        }
                    )
                    resp = await handle_gemini_generate_content(
                        norm_model, gem_req, client, stream=False
                    )
                    dumped = resp.model_dump(mode="json", exclude_none=True)  # type: ignore[union-attr]
                    cands = dumped.get("candidates") or []
                    found = False
                    if cands and isinstance(cands[0], dict):
                        for p in cands[0].get("content", {}).get("parts", []):
                            inline = p.get("inlineData")
                            if isinstance(inline, dict) and inline.get("data"):
                                op.media_bytes = base64.b64decode(str(inline["data"]))
                                op.mime_type = str(
                                    inline.get("mimeType") or "video/mp4"
                                )
                                found = True
                                break
                    if not found:
                        op.error_code = 502
                        op.error_message = "No video content returned by upstream"
        except Exception as exc:
            logger.warning("Video operation %s failed: %s", op.name, exc)
            op.error_code = 502
            op.error_message = str(exc)
        finally:
            op.done = True

    operation_store.track_task(asyncio.create_task(_run_video_task()))
    return op.to_dict(base_url=base_url)
