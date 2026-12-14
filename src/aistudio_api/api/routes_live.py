"""Gemini Live WebSocket API (/ws/google.ai.generativelanguage.{version}.GenerativeService.BidiGenerateContent).

Bridges standard Gemini BidiGenerateContent JSON WebSocket frames to Google AI Studio's
WebChannel endpoint (`webchannel-alkalimakersuite-pa.clients6.google.com/v1/bidiGenerateContent`)
using fresh WAA proof (field 6) + SAPISIDHASH authentication.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from aistudio_api.api.state import runtime_state
from aistudio_api.application.account_orchestrator import ensure_active_account
from aistudio_api.config import settings
from aistudio_api.infrastructure.account.cookie_parser import (
    build_makersuite_headers,
    filter_minimal_cookies,
)
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.gateway.wire_types import AistudioContent, AistudioPart
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("routes.live")
router = APIRouter()

WEBCHANNEL_BIDI_URL = (
    "https://webchannel-alkalimakersuite-pa.clients6.google.com/v1/bidiGenerateContent"
)


def _check_ws_api_key(ws: WebSocket) -> bool:
    if not settings.api_keys:
        return True
    key = (
        ws.query_params.get("key")
        or ws.headers.get("x-goog-api-key")
        or ws.headers.get("authorization", "").removeprefix("Bearer ").strip()
    )
    return bool(key and key in settings.api_keys)


def _parse_webchannel_frames(buf: str) -> tuple[list[object], str]:
    """Parse Google WebChannel length-prefixed JSON envelopes (`<len>\\n<json>`)."""
    frames: list[object] = []
    pos = 0
    total = len(buf)
    while pos < total:
        while pos < total and buf[pos] in "\r\n ":
            pos += 1
        if pos >= total:
            break
        nl = buf.find("\n", pos)
        if nl == -1:
            break
        len_str = buf[pos:nl].strip()
        if not len_str.isdigit():
            # Try parsing raw JSON line
            try:
                frames.append(json.loads(buf[pos:nl]))
                pos = nl + 1
                continue
            except Exception:
                pos = nl + 1
                continue
        frame_len = int(len_str)
        body_start = nl + 1
        body_end = body_start + frame_len
        if body_end > total:
            break
        raw_frame = buf[body_start:body_end]
        pos = body_end
        with contextlib.suppress(Exception):
            frames.append(json.loads(raw_frame))
    return frames, buf[pos:]


class WebChannelBidiBridge:
    """Manages one WebChannel handshake + backchannel GET + forwardchannel POST loop."""

    def __init__(self, *, ctx: SessionContext, model: str, proof: str) -> None:
        self.ctx = ctx
        self.model = model if model.startswith("models/") else f"models/{model}"
        self.proof = proof
        self.sid = ""
        self.gsessionid = ""
        self.rid = secrets.randbelow(80000) + 10000
        self.aid = 0
        self.ofs = 0
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout=None, connect=20.0, read=120.0, write=30.0),
            proxy=settings.proxy_url,
            http2=True,
        )

    def _headers(self) -> dict[str, str]:
        hdrs = build_makersuite_headers(
            filter_minimal_cookies(self.ctx.cookies) or self.ctx.cookies,
            auth_user=self.ctx.auth_user or "0",
            tier=self.ctx.tier,
            include_visit_id=True,
        )
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        return hdrs

    async def open_and_send_setup(self, setup_msg: dict[str, object]) -> None:
        """Initiate WebChannel session with BidiGenerateContentSetup + WAA proof."""
        setup_payload = dict(setup_msg)
        setup_payload.setdefault("model", self.model)
        # Attach WAA proof into setup envelope for MakerSuite WebChannel
        envelope = {"setup": setup_payload, "waaProof": self.proof}
        query = urlencode(
            {
                "VER": "8",
                "RID": str(self.rid),
                "CVER": "22",
                "X-HTTP-Session-Id": "gsessionid",
                "$httpHeaders": "X-Goog-Api-Key:"
                + self._headers().get("X-Goog-Api-Key", ""),
            }
        )
        form = urlencode(
            {
                "count": "1",
                "ofs": str(self.ofs),
                "req0___data__": json.dumps(envelope, separators=(",", ":")),
            }
        )
        self.rid += 1
        self.ofs += 1
        resp = await self._client.post(
            f"{WEBCHANNEL_BIDI_URL}?{query}",
            headers=self._headers(),
            content=form.encode("utf-8"),
        )
        if resp.status_code != 200:
            raise RuntimeError(
                f"WebChannel handshake failed (HTTP {resp.status_code}): {resp.text[:240]}"
            )
        self.gsessionid = resp.headers.get("x-http-session-id", "")
        frames, _ = _parse_webchannel_frames(resp.text)
        for frame in frames:
            if isinstance(frame, list):
                for entry in frame:
                    if (
                        isinstance(entry, list)
                        and len(entry) >= 2
                        and isinstance(entry[1], list)
                        and entry[1]
                        and entry[1][0] == "c"
                        and len(entry[1]) >= 2
                    ):
                        self.sid = str(entry[1][1])
                        self.aid = int(entry[0]) if isinstance(entry[0], int) else 0
        if not self.sid:
            raise RuntimeError("WebChannel handshake did not return SID")

    async def send_client_message(self, msg: dict[str, object]) -> None:
        if not self.sid:
            return
        params: dict[str, str] = {
            "VER": "8",
            "SID": self.sid,
            "RID": str(self.rid),
            "AID": str(self.aid),
        }
        if self.gsessionid:
            params["gsessionid"] = self.gsessionid
        form = urlencode(
            {
                "count": "1",
                "ofs": str(self.ofs),
                "req0___data__": json.dumps(msg, separators=(",", ":")),
            }
        )
        self.rid += 1
        self.ofs += 1
        resp = await self._client.post(
            f"{WEBCHANNEL_BIDI_URL}?{urlencode(params)}",
            headers=self._headers(),
            content=form.encode("utf-8"),
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"WebChannel forward error (HTTP {resp.status_code}): {resp.text[:200]}"
            )

    async def read_server_messages(self, ws: WebSocket) -> None:
        """Stream WebChannel backchannel GET frames back to the WebSocket client."""
        while self.sid:
            params: dict[str, str] = {
                "VER": "8",
                "SID": self.sid,
                "RID": "rpc",
                "AID": str(self.aid),
                "CI": "0",
                "TYPE": "xmlhttp",
            }
            if self.gsessionid:
                params["gsessionid"] = self.gsessionid
            url = f"{WEBCHANNEL_BIDI_URL}?{urlencode(params)}"
            buf = ""
            async with self._client.stream("GET", url, headers=self._headers()) as resp:
                if resp.status_code != 200:
                    raise RuntimeError(
                        f"WebChannel backchannel failed (HTTP {resp.status_code})"
                    )
                async for chunk in resp.aiter_text():
                    if not chunk:
                        continue
                    buf += chunk
                    frames, buf = _parse_webchannel_frames(buf)
                    for frame in frames:
                        if not isinstance(frame, list):
                            continue
                        for entry in frame:
                            if not isinstance(entry, list) or len(entry) < 2:
                                continue
                            if isinstance(entry[0], int):
                                self.aid = max(self.aid, entry[0])
                            payload = entry[1]
                            if (
                                isinstance(payload, list)
                                and payload
                                and payload[0] == "stop"
                            ):
                                return
                            if isinstance(payload, dict):
                                await ws.send_json(payload)
                            elif (
                                isinstance(payload, list)
                                and len(payload) >= 2
                                and isinstance(payload[1], dict)
                            ):
                                await ws.send_json(payload[1])

    async def close(self) -> None:
        if self.sid:
            with contextlib.suppress(Exception):
                params = {
                    "VER": "8",
                    "SID": self.sid,
                    "RID": str(self.rid),
                    "TYPE": "terminate",
                }
                if self.gsessionid:
                    params["gsessionid"] = self.gsessionid
                await self._client.post(
                    f"{WEBCHANNEL_BIDI_URL}?{urlencode(params)}",
                    headers=self._headers(),
                    content=b"",
                )
        await self._client.aclose()


@router.websocket(
    "/ws/google.ai.generativelanguage.{version}.GenerativeService.BidiGenerateContent"
)
async def bidi_generate_content_ws(websocket: WebSocket, version: str) -> None:
    """Gemini Live BidiGenerateContent WebSocket proxy."""
    if not _check_ws_api_key(websocket):
        await websocket.close(code=1008, reason="Unauthorized API key")
        return

    await websocket.accept()
    logger.info("Gemini Live WebSocket 已连接: version=%s", version)

    bridge: WebChannelBidiBridge | None = None
    reader_task: asyncio.Task[None] | None = None

    try:
        raw_first = await websocket.receive_text()
        first_msg = json.loads(raw_first)
        if not isinstance(first_msg, dict) or "setup" not in first_msg:
            await websocket.send_json(
                {"error": {"code": 400, "message": "First frame must contain 'setup'"}}
            )
            await websocket.close(code=1003)
            return

        setup = first_msg["setup"]
        if not isinstance(setup, dict):
            await websocket.close(code=1003)
            return
        model = str(setup.get("model") or "models/gemini-4-live").strip()
        client = runtime_state.client
        if client is None:
            await websocket.send_json(
                {"error": {"code": 503, "message": "Gateway client not initialized"}}
            )
            await websocket.close(code=1011)
            return

        ensured = await ensure_active_account(0, model=model)
        ctx = (
            ensured
            if isinstance(ensured, SessionContext)
            else await client.session.ensure_ready()
        )
        proof = await client.session.generate_snapshot(
            [AistudioContent(role="user", parts=[AistudioPart(text="")])],
            ctx=ctx,
            model=model,
        )
        bridge = WebChannelBidiBridge(ctx=ctx, model=model, proof=proof)
        await bridge.open_and_send_setup(setup)
        await websocket.send_json({"setupComplete": {}})

        reader_task = asyncio.create_task(bridge.read_server_messages(websocket))
        while True:
            raw_msg = await websocket.receive_text()
            msg = json.loads(raw_msg)
            if isinstance(msg, dict):
                await bridge.send_client_message(msg)
    except WebSocketDisconnect:
        logger.debug("Gemini Live WebSocket 客户端断开连接")
    except Exception as exc:
        logger.warning("Gemini Live WebSocket 会话异常: %s", exc)
        with contextlib.suppress(Exception):
            await websocket.send_json({"error": {"code": 502, "message": str(exc)}})
            await websocket.close(code=1011)
    finally:
        if reader_task is not None and not reader_task.done():
            reader_task.cancel()
            with contextlib.suppress(BaseException):
                await reader_task
        if bridge is not None:
            await bridge.close()
