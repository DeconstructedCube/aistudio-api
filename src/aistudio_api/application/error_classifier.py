"""Upstream error classification, message sanitization, and Gemini finishReason mapping."""

from __future__ import annotations

import re

from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError

from aistudio_api.api.state import runtime_state
from aistudio_api.domain.errors import (
    AistudioError,
    AuthError,
    RegionNotSupportedError,
    RequestError,
    SessionExpiredError,
    StaleSessionError,
    TransportError,
    UsageLimitExceeded,
    parse_upstream_grpc_error,
)

SHORT_RATE_LIMIT_COOLDOWN_SECONDS = 600

WIRE_TO_GEMINI_FINISH_REASON: dict[int, str] = {
    0: "FINISH_REASON_UNSPECIFIED",
    1: "STOP",
    2: "MAX_TOKENS",
    3: "SAFETY",
    4: "RECITATION",
    5: "OTHER",
    6: "LANGUAGE",
    7: "BLOCKLIST",
    8: "PROHIBITED_CONTENT",
    9: "SPII",
    10: "MALFORMED_FUNCTION_CALL",
    11: "IMAGE_SAFETY",
    12: "UNEXPECTED_TOOL_CALL",
    13: "TOO_MANY_TOOL_CALLS",
    14: "IMAGE_PROHIBITED_CONTENT",
    15: "IMAGE_OTHER",
    16: "NO_IMAGE",
    17: "IMAGE_RECITATION",
    18: "MISSING_THOUGHT_SIGNATURE",
}

_HTTP_STATUS_MAP = {
    400: "INVALID_ARGUMENT",
    401: "UNAUTHENTICATED",
    403: "PERMISSION_DENIED",
    404: "NOT_FOUND",
    429: "RESOURCE_EXHAUSTED",
    500: "INTERNAL",
    502: "UNAVAILABLE",
    503: "UNAVAILABLE",
    504: "DEADLINE_EXCEEDED",
}


def to_gemini_finish_reason(wire_code: int | str | None) -> str:
    if wire_code is None:
        return "STOP"
    if isinstance(wire_code, str):
        clean = wire_code.strip().upper()
        if not clean:
            return "STOP"
        if clean.isdigit():
            code_num = int(clean)
            if code_num == 22:
                return "STOP"
            return WIRE_TO_GEMINI_FINISH_REASON.get(
                code_num, "FINISH_REASON_UNSPECIFIED"
            )
        return clean
    if wire_code == 22:
        return "STOP"
    return WIRE_TO_GEMINI_FINISH_REASON.get(wire_code, "FINISH_REASON_UNSPECIFIED")


def clean_upstream_error_message(raw_msg: str) -> str:
    """Extract a clean, readable error message from Google/JSPB upstream error strings."""
    if not raw_msg:
        return ""
    text = raw_msg.strip()
    if "[,[" not in text and "[null,[" not in text and not text.startswith("[,"):
        return text
    inner = text
    while True:
        m = re.match(r"^HTTP\s+\d+:\s*(.*)$", inner)
        if m:
            inner = m.group(1).strip()
        else:
            break
    _, msg = parse_upstream_grpc_error(inner)
    return msg or inner


def is_daily_quota_message(message: str) -> bool:
    """判断上游清理后的错误消息是否明确指向“日配额/长周期配额耗尽”。"""
    lowered = (message or "").casefold()
    if any(
        marker in lowered
        for marker in ("daily", "per day", "per_day", "perday", "try again tomorrow")
    ):
        return True
    return "usage limit" in lowered and (
        "resets in" in lowered or "hour" in lowered or "day" in lowered
    )


def active_account_cooldown_remaining(account_id: str | None, model: str) -> float:
    """查询账号在目标模型上的剩余冷却秒数，用于区分瞬时 RPM 限流与日配额耗尽。"""
    if not account_id:
        return 0.0
    rotator = runtime_state.rotator
    if rotator is None:
        return 0.0
    try:
        stats = rotator.get_account_stats(account_id)
        if stats is None:
            return 0.0
        return float(stats.get_cooldown_remaining(model))
    except Exception:
        return 0.0


def classify_gemini_error_payload(exc: Exception) -> tuple[int, str, str]:
    """Extract standard Gemini HTTP status code, message, and status string from an exception."""
    if isinstance(exc, SessionExpiredError):
        return (
            401,
            "All accounts have expired sessions. Please import fresh cookies.",
            "UNAUTHENTICATED",
        )
    if isinstance(exc, RegionNotSupportedError):
        return 403, str(exc), "PERMISSION_DENIED"
    if isinstance(exc, StaleSessionError):
        return 503, str(exc), "UNAVAILABLE"
    if isinstance(exc, AuthError):
        return 403, str(exc), "PERMISSION_DENIED"
    if isinstance(exc, UsageLimitExceeded):
        return 429, str(exc), "RESOURCE_EXHAUSTED"
    if isinstance(exc, (ValueError, RequestValidationError)):
        return 400, str(exc), "INVALID_ARGUMENT"
    if isinstance(exc, HTTPException):
        status = exc.status_code
        detail = exc.detail
        raw_msg = detail.get("message") if isinstance(detail, dict) else detail
        msg = str(raw_msg) if raw_msg is not None else ""
        clean_msg = clean_upstream_error_message(msg)
        return (
            status,
            clean_msg,
            _HTTP_STATUS_MAP.get(status, "INTERNAL" if status >= 500 else "UNKNOWN"),
        )
    if isinstance(exc, RequestError):
        status = exc.status if exc.status > 0 else 500
        clean_msg = clean_upstream_error_message(str(exc))
        return (
            status,
            clean_msg,
            _HTTP_STATUS_MAP.get(status, "INTERNAL" if status >= 500 else "UNKNOWN"),
        )
    if isinstance(exc, TransportError):
        return 502, str(exc), "UNAVAILABLE"
    if isinstance(exc, AistudioError):
        return 500, str(exc), "INTERNAL"
    return 500, str(exc), "INTERNAL"
