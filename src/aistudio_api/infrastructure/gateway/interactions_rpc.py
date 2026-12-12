"""Google AI Studio Interactions MakerSuiteService RPC wire codec and media extractor."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncGenerator

from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.gateway.wire_types import AistudioContent, AistudioPart

MAKERSUITE_BASE = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService"
CREATE_INTERACTION_URL = f"{MAKERSUITE_BASE}/CreateInteraction"
CREATE_INTERACTION_STREAM_URL = f"{MAKERSUITE_BASE}/CreateInteractionStream"
GET_INTERACTION_STREAM_URL = f"{MAKERSUITE_BASE}/GetInteractionStream"
CANCEL_INTERACTION_URL = f"{MAKERSUITE_BASE}/CancelInteraction"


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
