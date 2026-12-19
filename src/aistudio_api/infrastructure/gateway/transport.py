"""Direct HTTP streaming and non-streaming transport layer.

Provides high-performance, browserless HTTP communication with Google AI Studio
using connection pooling and chunk streaming.
"""

from __future__ import annotations

import base64
import contextlib
import os
import time
from collections.abc import AsyncGenerator

import httpx

from aistudio_api.config import settings
from aistudio_api.domain.errors import TransportError
from aistudio_api.infrastructure.account.benefit_tier import get_tier_header_value
from aistudio_api.infrastructure.account.cookie_codec import filter_minimal_cookies
from aistudio_api.infrastructure.account.credential_cache import (
    get_cookie_id_from_meta,
)
from aistudio_api.infrastructure.gateway.headers import (
    merge_header_case_insensitive,
)
from aistudio_api.infrastructure.utils.logger import get_logger
from aistudio_api.infrastructure.waa.daemon import (
    LocalSignerProcess,
    get_signer_process,
)

from .h2_keepalive import (
    _build_keepalive_socket_options,
    _install_http2_ping_keepalive,
)
from .transport_auth import (
    _DROPPED_HEADER_NAMES,
    _ensure_authorization_header,
    _extract_proof_from_body,
    _get_active_account_tier,
    _get_auth_cookies,
    _sync_raw_set_cookies,
    _sync_response_cookies,
)

logger = get_logger("transport")

__all__ = [
    "HTTPStreamTransport",
]


class HTTPStreamTransport:
    """Direct HTTP streaming and non-streaming transport layer."""

    def __init__(
        self,
        proxy_url: str | None = None,
        timeout: float = 900.0,
        *,
        ipc_process: LocalSignerProcess | None = None,
        use_ipc: bool = True,
    ) -> None:
        self.proxy_url = proxy_url or settings.proxy_url
        self.timeout = timeout
        self._ipc_process = ipc_process
        self._use_ipc = use_ipc and not bool(
            os.getenv("AISTUDIO_DISABLE_IPC_TRANSPORT")
        )
        self._client: httpx.AsyncClient | None = None
        self._inflight: dict[int, int] = {}
        self._stale_clients: dict[int, httpx.AsyncClient] = {}

    def _resolve_ipc_process(
        self, url: str, request_cookies: dict[str, str]
    ) -> LocalSignerProcess | None:
        if (
            not self._use_ipc
            or self._client is not None
            or not url.startswith(
                "https://alkalimakersuite-pa.clients6.google.com/$rpc/"
            )
        ):
            return None
        min_cookies = filter_minimal_cookies(request_cookies)
        if not min_cookies:
            return None
        if self._ipc_process is not None:
            return self._ipc_process
        proc = get_signer_process()
        return proc if proc.is_running else None

    async def close(self) -> None:
        client = self._client
        self._client = None
        stale = list(self._stale_clients.values())
        self._stale_clients.clear()
        self._inflight.clear()
        if client is not None and not client.is_closed:
            await client.aclose()
        for old in stale:
            if old is not client and not old.is_closed:
                with contextlib.suppress(Exception):
                    await old.aclose()

    def _acquire_inflight(self, client: httpx.AsyncClient) -> None:
        cid = id(client)
        self._inflight[cid] = self._inflight.get(cid, 0) + 1

    async def _release_inflight(self, client: httpx.AsyncClient) -> None:
        cid = id(client)
        remaining = self._inflight.get(cid, 1) - 1
        if remaining <= 0:
            self._inflight.pop(cid, None)
            stale = self._stale_clients.pop(cid, None)
            if stale is not None and not stale.is_closed:
                with contextlib.suppress(Exception):
                    await stale.aclose()
        else:
            self._inflight[cid] = remaining

    async def _reset_stale_client(self, client: httpx.AsyncClient) -> None:
        """Detach a real pooled transport client after connection-level failure; close once in-flight requests drain."""
        transport = getattr(client, "_transport", None)
        if not isinstance(transport, httpx.AsyncHTTPTransport):
            return
        if self._client is client:
            self._client = None
        cid = id(client)
        if self._inflight.get(cid, 0) > 1:
            self._stale_clients[cid] = client
            return
        self._stale_clients.pop(cid, None)
        if not client.is_closed:
            with contextlib.suppress(Exception):
                await client.aclose()

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            _install_http2_ping_keepalive()
            transport = httpx.AsyncHTTPTransport(
                proxy=self.proxy_url,
                http2=True,
                limits=httpx.Limits(
                    max_keepalive_connections=20,
                    max_connections=50,
                    keepalive_expiry=60.0,
                ),
                socket_options=_build_keepalive_socket_options(),
            )
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(
                    timeout=None,
                    connect=20.0,
                    read=self.timeout,
                    write=60.0,
                    pool=20.0,
                ),
                transport=transport,
            )
        return self._client

    def _build_ipc_send_params(
        self,
        *,
        url: str,
        headers: dict[str, str],
        body: str,
        auth_user: str,
        tier: str | None,
        request_cookies: dict[str, str],
        stream: bool,
    ) -> dict[str, object]:
        min_cookies = filter_minimal_cookies(request_cookies)
        cookie_header = "; ".join(f"{k}={v}" for k, v in min_cookies.items() if v)
        effective_tier = tier if tier is not None else _get_active_account_tier()
        g1_tier = get_tier_header_value(effective_tier) or ""
        embedded_proof = _extract_proof_from_body(url, body)
        caller_headers: dict[str, str] = {}
        for k, v in headers.items():
            if k.lower() in _DROPPED_HEADER_NAMES or k.lower() == "cookie":
                continue
            merge_header_case_insensitive(caller_headers, str(k), str(v))
        merge_header_case_insensitive(
            caller_headers, "X-Goog-AuthUser", str(auth_user or "0")
        )
        if g1_tier:
            merge_header_case_insensitive(caller_headers, "X-AIStudio-G1-Tier", g1_tier)
        ipc_params: dict[str, object] = {
            "cookies": cookie_header,
            "authUser": int(auth_user) if str(auth_user).isdigit() else 0,
            "g1Tier": g1_tier,
            "url": url,
            "headers": caller_headers,
            "body": body,
            "proofField": 0,
            "proof": embedded_proof,
            "stream": stream,
            "timeoutMs": int(self.timeout * 1000),
        }
        if self.proxy_url:
            ipc_params["proxy"] = self.proxy_url
        return ipc_params

    async def send_request(
        self,
        *,
        url: str,
        headers: dict[str, str],
        body: str,
        auth_user: str = "0",
        tier: str | None = None,
        auth_file: str | None = None,
        cookies: dict[str, str] | None = None,
        expected_cookie_id: str | None = None,
    ) -> tuple[int, bytes]:
        """Execute non-streaming HTTP request directly."""
        t0 = time.perf_counter()
        # 必须在网络等待前捕获 Cookie 与代际，不能用响应到达后的新凭据回填。
        request_cookies = (
            cookies if cookies is not None else (_get_auth_cookies(auth_file) or {})
        )
        cookie_id = (
            expected_cookie_id
            if expected_cookie_id is not None
            else get_cookie_id_from_meta(auth_file)
        )
        ipc_proc = self._resolve_ipc_process(url, request_cookies)
        if ipc_proc is not None:
            ipc_params = self._build_ipc_send_params(
                url=url,
                headers=headers,
                body=body,
                auth_user=auth_user,
                tier=tier,
                request_cookies=request_cookies,
                stream=False,
            )
            data = await ipc_proc.request(
                "rpc.send", ipc_params, timeout=self.timeout + 5.0
            )
            if not data.get("ok"):
                err_msg = str(data.get("error") or "IPC rpc.send failed")
                raise TransportError(f"HTTP request failed: {err_msg}")
            raw_sc = data.get("setCookie")
            if isinstance(raw_sc, list):
                _sync_raw_set_cookies(
                    [str(x) for x in raw_sc if x],
                    auth_file=auth_file,
                    cookies=request_cookies,
                    expected_cookie_id=cookie_id,
                )
            status_code = int(str(data.get("status") or 200))
            b64_body = str(data.get("body") or "")
            raw_bytes = base64.b64decode(b64_body) if b64_body else b""
            return status_code, raw_bytes

        clean_headers = await _ensure_authorization_header(
            headers,
            auth_user=auth_user,
            tier=tier,
            auth_file=auth_file,
            cookies=request_cookies,
        )
        logger.debug(
            "发送请求: url=%s, body_len=%d, u/%s",
            url,
            len(body),
            auth_user,
        )

        client = await self._get_client()
        self._acquire_inflight(client)
        try:
            resp = await client.post(
                url,
                headers=clean_headers,
                content=body.encode("utf-8", errors="replace"),
            )
            _sync_response_cookies(
                resp,
                auth_file=auth_file,
                cookies=request_cookies,
                expected_cookie_id=cookie_id,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000
            logger.debug(
                "请求完成: status=%d, 耗时=%.1fms, 响应长度=%d",
                resp.status_code,
                elapsed_ms,
                len(resp.content),
            )
            return resp.status_code, resp.content
        except Exception as exc:
            err_detail = (
                f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            )
            if isinstance(
                exc,
                (
                    httpx.ConnectTimeout,
                    httpx.ConnectError,
                    httpx.PoolTimeout,
                    httpx.RemoteProtocolError,
                ),
            ):
                await self._reset_stale_client(client)
            logger.error(
                "HTTP 请求失败: url=%s, proxy=%s, error=%s",
                url,
                self.proxy_url or "none",
                err_detail,
            )
            raise TransportError(f"HTTP request failed: {err_detail}") from exc
        finally:
            await self._release_inflight(client)

    async def send_streaming_request(
        self,
        *,
        url: str,
        headers: dict[str, str],
        body: str,
        auth_user: str = "0",
        tier: str | None = None,
        auth_file: str | None = None,
        cookies: dict[str, str] | None = None,
        expected_cookie_id: str | None = None,
    ) -> AsyncGenerator[tuple[str, object], None]:
        """Stream HTTP response chunks directly."""
        # 必须在网络等待前捕获 Cookie 与代际，不能用响应到达后的新凭据回填。
        request_cookies = (
            cookies if cookies is not None else (_get_auth_cookies(auth_file) or {})
        )
        cookie_id = (
            expected_cookie_id
            if expected_cookie_id is not None
            else get_cookie_id_from_meta(auth_file)
        )
        ipc_proc = self._resolve_ipc_process(url, request_cookies)
        if ipc_proc is not None:
            ipc_params = self._build_ipc_send_params(
                url=url,
                headers=headers,
                body=body,
                auth_user=auth_user,
                tier=tier,
                request_cookies=request_cookies,
                stream=True,
            )
            try:
                async for ev in ipc_proc.stream_request(
                    "rpc.send", ipc_params, timeout=self.timeout + 5.0
                ):
                    ev_type = str(ev.get("event") or "")
                    if ev_type == "response":
                        raw_sc = ev.get("setCookie")
                        if isinstance(raw_sc, list):
                            _sync_raw_set_cookies(
                                [str(x) for x in raw_sc if x],
                                auth_file=auth_file,
                                cookies=request_cookies,
                                expected_cookie_id=cookie_id,
                            )
                        yield ("status", int(str(ev.get("status") or 200)))
                    elif ev_type == "chunk":
                        raw_chunk = ev.get("data")
                        if isinstance(raw_chunk, str) and raw_chunk:
                            if ev.get("encoding") == "utf8":
                                yield ("chunk", raw_chunk.encode("utf-8"))
                            else:
                                yield ("chunk", base64.b64decode(raw_chunk))
                    elif ev_type == "error" or not ev.get("ok", True):
                        err_msg = str(ev.get("error") or "IPC stream failed")
                        yield ("error", err_msg)
                        return
                    elif ev_type == "done":
                        return
            except Exception as exc:
                err_detail = (
                    f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                )
                yield ("error", err_detail)
            return

        clean_headers = await _ensure_authorization_header(
            headers,
            auth_user=auth_user,
            tier=tier,
            auth_file=auth_file,
            cookies=request_cookies,
        )
        logger.debug("建立流式请求: url=%s, u/%s", url, auth_user)

        client = await self._get_client()
        self._acquire_inflight(client)

        resp = None
        try:
            req = client.build_request(
                "POST",
                url,
                headers=clean_headers,
                content=body.encode("utf-8", errors="replace"),
            )
            resp = await client.send(req, stream=True)
            _sync_response_cookies(
                resp,
                auth_file=auth_file,
                cookies=request_cookies,
                expected_cookie_id=cookie_id,
            )
            yield ("status", resp.status_code)

            if resp.status_code != 200:
                err_body = await resp.aread()
                yield ("chunk", err_body)
                return

            async for chunk in resp.aiter_bytes():
                if chunk:
                    yield ("chunk", chunk)

        except Exception as exc:
            err_detail = (
                f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            )
            if isinstance(
                exc,
                (
                    httpx.ConnectTimeout,
                    httpx.ConnectError,
                    httpx.PoolTimeout,
                    httpx.RemoteProtocolError,
                ),
            ):
                await self._reset_stale_client(client)
            logger.warning(
                "流式传输异常 (proxy=%s): %s",
                self.proxy_url or "none",
                err_detail,
            )
            yield ("error", err_detail)
        finally:
            try:
                if resp is not None:
                    await resp.aclose()
            finally:
                await self._release_inflight(client)
