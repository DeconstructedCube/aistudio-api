"""Shared FastAPI dependencies."""

from __future__ import annotations

import secrets

from fastapi import HTTPException, Request
from starlette.requests import HTTPConnection

from aistudio_api.config import settings
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.utils.logger import get_logger

from .state import runtime_state

logger = get_logger("auth")


def _extract_request_token(request: HTTPConnection) -> str | None:
    # 1. Google Gemini standard query param: ?key=...
    query_key = request.query_params.get("key")
    if query_key and query_key.strip():
        return query_key.strip()

    # 2. Google Gemini standard header: x-goog-api-key
    goog_key = (request.headers.get("x-goog-api-key") or "").strip()
    if goog_key:
        return goog_key

    # 3. Standard x-api-key header
    api_key = (request.headers.get("x-api-key") or "").strip()
    if api_key:
        return api_key

    # 4. Bearer token in Authorization header
    authorization = (request.headers.get("authorization") or "").strip()
    if not authorization:
        return None

    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None

    token = token.strip()
    return token or None


def require_web_auth(request: Request) -> None:
    """保护管理控制台路由 (通过环境变量 AISTUDIO_WEB_PASSWORD 配置密码)。"""
    if not settings.auth_enabled:
        return

    token = _extract_request_token(request)
    if (
        token
        and settings.web_password
        and settings.web_password.strip()
        and secrets.compare_digest(token, settings.web_password)
    ):
        return
    client_ip = request.client.host if request.client else "unknown"
    logger.warning("管理控制台鉴权失败: 客户端=%s", client_ip)
    raise HTTPException(
        status_code=401,
        detail="管理控制台鉴权失败，请输入正确的管理密码",
        headers={"WWW-Authenticate": "Bearer"},
    )


def is_api_key_authorized(conn: HTTPConnection) -> bool:
    """校验 HTTP 或 WebSocket 连接是否携带有效 API Key（未配置任何 Key 时免密放行）。"""
    from aistudio_api.infrastructure.config import get_configured_api_keys

    configured_keys = get_configured_api_keys()
    all_valid_keys = configured_keys | settings.api_keys
    if not all_valid_keys:
        return True

    token = _extract_request_token(conn)
    if not token:
        return False

    if any(
        secrets.compare_digest(token, valid_k) for valid_k in all_valid_keys if valid_k
    ):
        return True
    # 匹配管理密码（管理员具备超级 API 访问权限）
    return bool(
        settings.web_password
        and settings.web_password.strip()
        and secrets.compare_digest(token, settings.web_password)
    )


def require_api_key(request: Request) -> None:
    """保护对外 Gemini API 路由 (通过 config.yaml 中的 api_keys 配置)。"""
    if is_api_key_authorized(request):
        return

    token = _extract_request_token(request)
    client_ip = request.client.host if request.client else "unknown"
    if not token:
        logger.warning("API 鉴权失败: 客户端=%s, 缺少 API Key", client_ip)
        raise HTTPException(
            status_code=401,
            detail={
                "message": "Invalid or missing API key. Pass via 'x-goog-api-key' header, 'key' query parameter, or 'Authorization: Bearer <key>'",
                "type": "authentication_error",
            },
            headers={"WWW-Authenticate": "Bearer"},
        )
    logger.warning("API 鉴权失败: 客户端=%s, API Key 无效", client_ip)
    raise HTTPException(
        status_code=401,
        detail={
            "message": "Invalid API key provided",
            "type": "authentication_error",
        },
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_client() -> AIStudioClient:
    if runtime_state.client is None:
        logger.error("客户端未初始化，无法处理请求")
        raise HTTPException(
            503,
            detail={"message": "Client not initialized", "type": "service_unavailable"},
        )
    return runtime_state.client


def get_account_service():
    if runtime_state.account_service is None:
        logger.error("账号服务未初始化，无法处理请求")
        raise HTTPException(
            503,
            detail={
                "message": "Account service not initialized",
                "type": "service_unavailable",
            },
        )
    return runtime_state.account_service


def get_runtime_state():
    return runtime_state
