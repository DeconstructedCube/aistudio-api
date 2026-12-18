"""HTTP middlewares for request logging/dumping and SPA navigation."""

from __future__ import annotations

import secrets
import time
from pathlib import Path

from fastapi import Request
from fastapi.responses import FileResponse

from aistudio_api.api.state import runtime_state
from aistudio_api.infrastructure.utils.logger import (
    dump_request_exchange,
    get_current_request_account,
    get_logger,
    is_dump_requests_enabled,
    is_dump_to_file_enabled,
    set_current_request_account,
)

logger = get_logger("server")


def safe_log_path(path: str) -> str:
    if path.startswith("/api-keys/") and len(path) > len("/api-keys/") + 8:
        raw_k = path[len("/api-keys/") :]
        return f"/api-keys/{raw_k[:8]}..."
    return path


async def logging_and_dump_middleware(request: Request, call_next):
    """统一请求生命周期日志与请求转储 (DEBUG) 中间件。"""
    start_time = time.perf_counter()
    path = request.url.path
    log_path = safe_log_path(path)
    is_static = path.startswith(("/static", "/assets")) or path in ("/favicon.ico",)
    console_dump = is_dump_requests_enabled() and not is_static
    file_dump = is_dump_to_file_enabled() and not is_static
    dump_enabled = console_dump or file_dump

    req_id = ""
    body_text = None
    client_str = ""
    headers_dict = None
    query_dict = None
    req_model: str | None = None
    if path.startswith(("/v1beta/models/", "/v1/models/")):
        req_model = (
            path.removeprefix("/v1beta/models/")
            .removeprefix("/v1/models/")
            .split(":", 1)[0]
            or None
        )
    elif path in ("/v1beta/decisions", "/v1/decisions"):
        req_model = "gemini-decision-1"

    if dump_enabled:
        req_id = f"req_{secrets.token_hex(4)}"
        client_str = (
            f"{request.client.host}:{request.client.port}"
            if request.client
            else "unknown"
        )
        headers_dict = dict(request.headers)
        query_dict = dict(request.query_params)
        try:
            body_bytes = await request.body()
            body_text = body_bytes.decode("utf-8", errors="replace")
        except Exception:
            body_text = "(failed to read request body)"

    set_current_request_account(None, None)
    try:
        response = await call_next(request)
    except Exception as exc:
        elapsed_ms = (time.perf_counter() - start_time) * 1000
        ctx_acc_id, ctx_auth_user = get_current_request_account()
        active_acc = (
            runtime_state.account_service.get_active_account()
            if runtime_state.account_service
            else None
        )
        if dump_enabled:
            dump_request_exchange(
                req_id=req_id,
                method=request.method,
                url=str(request.url),
                client=client_str,
                headers=headers_dict or {},
                query_params=query_dict or {},
                body_text=body_text,
                status_code=500,
                elapsed_ms=elapsed_ms,
                response_text=f"Internal Server Error (Exception: {exc})",
                model=req_model,
                account_id=ctx_acc_id or (active_acc.id if active_acc else None),
                auth_user=ctx_auth_user
                or (active_acc.auth_user if active_acc else None),
                error_detail=str(exc),
                emit_console=console_dump,
            )
        else:
            logger.error(
                "HTTP %s %s -> 500 (%.1fms, %s)",
                request.method,
                log_path,
                elapsed_ms,
                exc,
            )
        raise exc

    elapsed_ms = (time.perf_counter() - start_time) * 1000
    content_type = response.headers.get("content-type", "")
    is_event_stream = "text/event-stream" in content_type
    is_streaming_resp = (
        is_event_stream or response.headers.get("x-accel-buffering", "").lower() == "no"
    )

    if dump_enabled:
        ctx_acc_id, ctx_auth_user = get_current_request_account()
        active_acc = (
            runtime_state.account_service.get_active_account()
            if runtime_state.account_service
            else None
        )
        req_acc_id = ctx_acc_id or (active_acc.id if active_acc else None)
        req_auth_user = ctx_auth_user or (active_acc.auth_user if active_acc else None)
        orig_iterator = response.body_iterator
        captured_chunks: list[bytes] = []
        captured_size = 0
        total_size = 0
        max_capture_bytes = 512 * 1024

        async def _tee_stream():
            nonlocal captured_size, total_size
            stream_err: str | None = None
            try:
                async for chunk in orig_iterator:
                    raw_chunk = (
                        chunk
                        if isinstance(chunk, bytes)
                        else str(chunk).encode("utf-8")
                    )
                    total_size += len(raw_chunk)
                    if captured_size < max_capture_bytes:
                        remaining = max_capture_bytes - captured_size
                        captured_chunks.append(raw_chunk[:remaining])
                        captured_size += len(raw_chunk[:remaining])
                    yield chunk
            except Exception as stream_exc:
                stream_err = str(stream_exc)
                raise
            finally:
                total_ms = (time.perf_counter() - start_time) * 1000
                resp_text = b"".join(captured_chunks).decode("utf-8", errors="replace")
                if total_size > max_capture_bytes:
                    resp_text += f"\n... [truncated dump at {max_capture_bytes} of {total_size} bytes]"
                s_acc_id, s_auth_user = get_current_request_account()
                dump_request_exchange(
                    req_id=req_id,
                    method=request.method,
                    url=str(request.url),
                    client=client_str,
                    headers=headers_dict or {},
                    query_params=query_dict or {},
                    body_text=body_text,
                    status_code=response.status_code,
                    elapsed_ms=total_ms,
                    response_headers=dict(response.headers),
                    response_text=resp_text
                    or ("(empty stream)" if is_streaming_resp else ""),
                    is_stream=is_event_stream,
                    model=req_model,
                    account_id=s_acc_id or req_acc_id,
                    auth_user=s_auth_user or req_auth_user,
                    error_detail=stream_err,
                    emit_console=console_dump,
                )

        response.body_iterator = _tee_stream()
        if not console_dump:
            logger.info(
                "HTTP %s %s -> %d (%.1fms)",
                request.method,
                log_path,
                response.status_code,
                elapsed_ms,
            )
    elif not is_static:
        logger.info(
            "HTTP %s %s -> %d (%.1fms)",
            request.method,
            log_path,
            response.status_code,
            elapsed_ms,
        )

    return response


async def spa_navigation_middleware(
    request: Request,
    call_next,
    *,
    index_html_path: Path,
):
    """统一处理前端 SPA 单页应用导航：浏览器页面直达/刷新响应 index.html，API 请求直通 JSON。"""
    accept = request.headers.get("accept", "")
    is_html_nav = (
        request.method == "GET"
        and "text/html" in accept
        and "application/json" not in accept
    )
    is_api = request.url.path.startswith(
        (
            "/api",
            "/v1beta",
            "/v1",
            "/ws",
            "/auth",
            "/assets",
            "/static",
            "/health",
            "/stats",
            "/rotation",
            "/config",
            "/api-keys",
        )
    )
    is_accounts_spa = request.url.path in ("/accounts", "/accounts/")
    if is_html_nav and (is_accounts_spa or not is_api) and index_html_path.is_file():
        response = FileResponse(index_html_path)
        response.headers["Vary"] = "Accept"
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )
        return response

    response = await call_next(request)

    if request.url.path.startswith(("/accounts", "/api/accounts")) or is_html_nav:
        existing_vary = response.headers.get("Vary")
        if existing_vary:
            if "Accept" not in [v.strip() for v in existing_vary.split(",")]:
                response.headers["Vary"] = f"{existing_vary}, Accept"
        else:
            response.headers["Vary"] = "Accept"
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )

    return response
