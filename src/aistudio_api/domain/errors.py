"""Domain errors and structured upstream error parsing for AI Studio."""

from __future__ import annotations

import contextlib
import json
import re
import time
from dataclasses import dataclass


class AistudioError(Exception):
    pass


class AuthError(AistudioError):
    pass


class SessionExpiredError(AuthError):
    """明确被 Google 重定向至登录页（Cookie 真正失效）。"""


class AccountVerificationRequiredError(AuthError):
    """账号被 Google 要求完成身份验证 (aistudio.google.com/verify-account)。"""


class AccountRestrictedError(AuthError):
    """账号在 AI Studio 服务受限 (servicerestricted / 账户受限)。"""


class RegionNotSupportedError(AistudioError):
    """当前出口节点地区不受 Google AI Studio 支持（非账号故障，禁止禁用账号）。"""


class StaleSessionError(AistudioError):
    """请求持有的凭据代际已被重新导入替换，重试时不得惩罚当前账号。"""


@dataclass(slots=True)
class QuotaErrorInfo:
    """Structured metadata parsed from an upstream HTTP 429 / RESOURCE_EXHAUSTED payload."""

    metric: str = ""
    limit: int | None = None
    model: str = ""
    description: str = ""
    retry_after_seconds: float | None = None
    unit: str = "unknown"  # "minute" | "day" | "zero" | "unknown"
    dimension: str = "unknown"  # "token" | "request" | "unknown"
    is_daily: bool = False
    is_global: bool = False
    raw_message: str = ""


class UsageLimitExceeded(AistudioError):
    def __init__(
        self,
        message: str = "",
        *,
        quota_info: QuotaErrorInfo | None = None,
    ) -> None:
        self.quota_info = quota_info
        super().__init__(message)


class RequestError(AistudioError):
    def __init__(self, status: int, message: str = ""):
        self.status = status
        super().__init__(f"HTTP {status}: {message}" if message else f"HTTP {status}")


class TransportError(RuntimeError):
    """Upstream HTTP or WAA proof transport failure before completion."""


GRPC_CODE_TO_HTTP: dict[int, int] = {
    1: 499,  # CANCELLED
    2: 500,  # UNKNOWN
    3: 400,  # INVALID_ARGUMENT
    4: 504,  # DEADLINE_EXCEEDED
    5: 404,  # NOT_FOUND
    6: 409,  # ALREADY_EXISTS
    7: 403,  # PERMISSION_DENIED
    8: 429,  # RESOURCE_EXHAUSTED
    9: 400,  # FAILED_PRECONDITION
    10: 409,  # ABORTED
    11: 400,  # OUT_OF_RANGE
    12: 501,  # UNIMPLEMENTED
    13: 500,  # INTERNAL
    14: 503,  # UNAVAILABLE
    15: 500,  # DATA_LOSS
    16: 401,  # UNAUTHENTICATED
}

_METRIC_RE = re.compile(r"Quota exceeded for metric:\s*([^\s,;]+)", re.IGNORECASE)
_LIMIT_RE = re.compile(r"\blimit:\s*(\d+)", re.IGNORECASE)
_MODEL_RE = re.compile(r"\bmodel:\s*([^\s,;]+)", re.IGNORECASE)
_DESC_RE = re.compile(
    r"\bdescription:\s*(.+?)(?=\s*(?:See https?://|Please retry in|\n|$))",
    re.IGNORECASE,
)
_RETRY_IN_RE = re.compile(
    r"Please retry in\s+([0-9]+(?:\.[0-9]+)?)\s*(ms|s|m|h)\b",
    re.IGNORECASE,
)
_NATURAL_DURATION_CLAUSE_RE = re.compile(
    r"(?:resets|retry|try again|available)\s+in\s+([^).;\n]+)",
    re.IGNORECASE,
)
_DURATION_COMPONENT_RE = re.compile(
    r"([0-9]+(?:\.[0-9]+)?)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s|ms)\b",
    re.IGNORECASE,
)
_DURATION_STR_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*(ms|s|m|h)$", re.IGNORECASE)


def _parse_duration_seconds(value: float, unit: str) -> float:
    u = unit.lower()
    if u == "ms":
        return value / 1000.0
    if u.startswith("d"):
        return value * 86400.0
    if u.startswith("h"):
        return value * 3600.0
    if u.startswith("m"):
        return value * 60.0
    return value


def _parse_natural_duration_seconds(text: str) -> tuple[float | None, bool]:
    """Parse compound phrases like 'resets in 8 hours, 56 minutes' into (seconds, has_hour_or_day)."""
    for clause_match in _NATURAL_DURATION_CLAUSE_RE.finditer(text):
        clause = clause_match.group(1)
        total = 0.0
        matched = False
        has_long_unit = False
        for num_str, unit_str in _DURATION_COMPONENT_RE.findall(clause):
            matched = True
            u_lower = unit_str.lower()
            if u_lower.startswith(("d", "h")):
                has_long_unit = True
            total += _parse_duration_seconds(float(num_str), unit_str)
        if matched and total > 0:
            return total, has_long_unit
    return None, False


def _get_jspb_field(data: object, field_no: int) -> object:
    """Helper to access 1-based Protobuf field from JSPB list or dict representation."""
    if isinstance(data, dict):
        return data.get(field_no) or data.get(str(field_no))
    if isinstance(data, list):
        if not data:
            return None
        has_sparse_tail = isinstance(data[-1], dict)
        positional_len = len(data) - 1 if has_sparse_tail else len(data)
        idx = field_no - 1
        if 0 <= idx < positional_len:
            val = data[idx]
            if val is not None:
                return val
        if has_sparse_tail and isinstance(data[-1], dict):
            return data[-1].get(field_no) or data[-1].get(str(field_no))
    return None


def _extract_grpc_details(raw_response: str) -> tuple[float | None, dict[str, str]]:
    """Extract RetryInfo seconds and ErrorInfo/QuotaFailure/GeminiApiErrorDetails metadata from JSPB/JSON details."""
    retry_secs: float | None = None
    metadata: dict[str, str] = {}
    if not raw_response:
        return retry_secs, metadata

    from aistudio_api.infrastructure.account.cookie_parser import (
        normalize_sparse_jspb,
    )

    text = normalize_sparse_jspb(raw_response)
    try:
        data = json.loads(text)
    except Exception:
        return retry_secs, metadata

    def _walk(obj: object) -> None:
        nonlocal retry_secs
        if isinstance(obj, list):
            if len(obj) >= 2 and isinstance(obj[0], str):
                type_url = obj[0]
                if "RetryInfo" in type_url:
                    payload = obj[1] if len(obj) == 2 else obj
                    if isinstance(payload, list) and payload:
                        first = payload[0]
                        if isinstance(first, (int, float)) and not isinstance(
                            first, bool
                        ):
                            nanos = (
                                payload[1]
                                if len(payload) > 1
                                and isinstance(payload[1], (int, float))
                                else 0
                            )
                            retry_secs = float(first) + float(nanos) / 1e9
                        elif isinstance(first, str):
                            m = _DURATION_STR_RE.match(first.strip())
                            if m:
                                retry_secs = _parse_duration_seconds(
                                    float(m.group(1)), m.group(2)
                                )
                elif (
                    "ErrorInfo" in type_url
                    and len(obj) >= 4
                    and isinstance(obj[3], list)
                ):
                    for pair in obj[3]:
                        if (
                            isinstance(pair, list)
                            and len(pair) >= 2
                            and isinstance(pair[0], str)
                            and pair[1] is not None
                        ):
                            metadata[pair[0]] = str(pair[1])
                elif (
                    "QuotaFailure" in type_url
                    and len(obj) >= 2
                    and isinstance(obj[1], list)
                ):
                    for viol in obj[1]:
                        if isinstance(viol, list) and len(viol) >= 2:
                            if isinstance(viol[0], str) and viol[0]:
                                metadata.setdefault("subject", viol[0])
                            if isinstance(viol[1], str) and viol[1]:
                                metadata.setdefault("description", viol[1])
                elif "GeminiApiErrorDetails" in type_url:
                    metadata.setdefault("gemini_error_details", "1")
                    payload = (
                        obj[1]
                        if len(obj) == 2 and isinstance(obj[1], (list, dict))
                        else obj
                    )
                    # Field 29 (violations container / KCb)
                    field_29 = _get_jspb_field(payload, 29)
                    if field_29 is not None:
                        violations = _get_jspb_field(field_29, 1) or field_29
                        if isinstance(violations, list):
                            for viol in violations:
                                subj = _get_jspb_field(viol, 1)
                                desc = _get_jspb_field(viol, 2)
                                q_metric = _get_jspb_field(viol, 4)
                                q_period = _get_jspb_field(viol, 5)
                                if isinstance(q_metric, str) and q_metric:
                                    metadata.setdefault("quota_metric", q_metric)
                                if isinstance(q_period, str) and q_period:
                                    metadata.setdefault("quota_period", q_period)
                                if isinstance(subj, str) and subj:
                                    metadata.setdefault("subject", subj)
                                if isinstance(desc, str) and desc:
                                    metadata.setdefault("description", desc)
                    # Field 33 (Timestamp [seconds, nanos] or float)
                    field_33 = _get_jspb_field(payload, 33)
                    if isinstance(field_33, list) and field_33:
                        sec = field_33[0]
                        nanos = field_33[1] if len(field_33) > 1 else 0
                        if isinstance(sec, (int, float)) and not isinstance(sec, bool):
                            ts = float(sec) + (
                                float(nanos) / 1e9
                                if isinstance(nanos, (int, float))
                                else 0.0
                            )
                            if ts > 1e9:
                                retry_secs = max(0.0, ts - time.time())
                                metadata["reset_timestamp"] = str(ts)
                            elif ts > 0:
                                retry_secs = ts
                    elif isinstance(field_33, (int, float)) and not isinstance(
                        field_33, bool
                    ):
                        ts = float(field_33)
                        if ts > 1e9:
                            retry_secs = max(0.0, ts - time.time())
                            metadata["reset_timestamp"] = str(ts)
                        elif ts > 0:
                            retry_secs = ts
            for item in obj:
                _walk(item)
        elif isinstance(obj, dict):
            if "retryDelay" in obj and isinstance(obj["retryDelay"], str):
                m = _DURATION_STR_RE.match(obj["retryDelay"].strip())
                if m:
                    retry_secs = _parse_duration_seconds(float(m.group(1)), m.group(2))
            for k in ("quota_metric", "quota_limit", "quota_unit", "model"):
                if k in obj and obj[k] is not None:
                    metadata[k] = str(obj[k])
            for val in obj.values():
                _walk(val)

    _walk(data)
    return retry_secs, metadata


def parse_quota_error_info(
    raw_msg: str,
    raw_body: str = "",
    retry_after_header: str | None = None,
) -> QuotaErrorInfo:
    """Parse structured quota metric, limit, model, unit, and retry delay from 429 payloads."""
    retry_from_details, meta = _extract_grpc_details(raw_body or raw_msg)
    text = f"{raw_msg}\n{raw_body}".strip()

    metric = meta.get("quota_metric", "")
    if not metric:
        m_metric = _METRIC_RE.search(text)
        if m_metric:
            metric = m_metric.group(1).strip().rstrip(".,;")

    limit: int | None = None
    if meta.get("quota_limit", "").isdigit():
        limit = int(meta["quota_limit"])
    else:
        m_limit = _LIMIT_RE.search(text)
        if m_limit:
            limit = int(m_limit.group(1))

    model = meta.get("model", "")
    if not model:
        m_model = _MODEL_RE.search(text)
        if m_model:
            model = m_model.group(1).strip().rstrip(".,;")

    description = meta.get("description", "")
    if not description:
        m_desc = _DESC_RE.search(text)
        if m_desc:
            description = m_desc.group(1).strip()

    retry_after_seconds: float | None = retry_from_details
    has_long_duration_unit = False
    if retry_after_seconds is None:
        m_retry = _RETRY_IN_RE.search(text)
        if m_retry:
            retry_after_seconds = _parse_duration_seconds(
                float(m_retry.group(1)), m_retry.group(2)
            )
    if retry_after_seconds is None:
        nat_secs, has_long_duration_unit = _parse_natural_duration_seconds(text)
        if nat_secs is not None:
            retry_after_seconds = nat_secs
    if retry_after_seconds is None and retry_after_header:
        raw_hdr = retry_after_header.strip()
        with contextlib.suppress(ValueError):
            retry_after_seconds = float(raw_hdr)

    quota_unit_meta = meta.get("quota_unit", "")
    quota_period_meta = meta.get("quota_period", "")
    haystack = " ".join(
        (metric, description, quota_unit_meta, quota_period_meta, raw_msg)
    ).casefold()

    # Dimension classification: "token" | "request" | "unknown"
    dimension = "unknown"
    if (
        "token" in metric.casefold()
        or "tokens" in haystack
        or "token" in description.casefold()
    ):
        dimension = "token"
    elif (
        "request" in metric.casefold()
        or "requests" in haystack
        or "request" in description.casefold()
    ):
        dimension = "request"

    is_minute_marker = "perminute" in quota_period_meta.casefold() or any(
        marker in haystack
        for marker in (
            "per minute",
            "per_minute",
            "perminute",
            "per_min",
            "/min",
            "requests per minute",
            "tokens per minute",
        )
    )
    is_daily = (
        "perday" in quota_period_meta.casefold()
        or "reset_timestamp" in meta
        or (
            meta.get("gemini_error_details") == "1"
            and bool(metric)
            and not is_minute_marker
        )
        or any(
            marker in haystack
            for marker in (
                "daily",
                "per day",
                "per_day",
                "perday",
                "/day",
                "try again tomorrow",
            )
        )
        or has_long_duration_unit
        or (
            "usage limit" in haystack
            and retry_after_seconds is not None
            and retry_after_seconds >= 300.0
        )
        or (retry_after_seconds is not None and retry_after_seconds >= 3600.0)
    )
    is_minute = is_minute_marker and not is_daily

    is_global = (
        "_global" in metric.casefold() or "perprojectperuser" in metric.casefold()
    ) and ("per_model" not in metric.casefold() and "permodel" not in metric.casefold())

    if limit == 0:
        unit = "zero"
    elif is_daily:
        unit = "day"
    elif is_minute or (
        retry_after_seconds is not None and 0 < retry_after_seconds <= 120.0
    ):
        unit = "minute"
    else:
        unit = "unknown"

    return QuotaErrorInfo(
        metric=metric,
        limit=limit,
        model=model.removeprefix("models/"),
        description=description,
        retry_after_seconds=retry_after_seconds,
        unit=unit,
        dimension=dimension,
        is_daily=is_daily,
        is_global=is_global,
        raw_message=raw_msg,
    )


def parse_upstream_grpc_error(raw_response: str) -> tuple[int | None, str]:
    """Parse Google JSPB/JSON error structures into (grpc_code, message)."""
    if not raw_response:
        return None, ""
    from aistudio_api.infrastructure.account.cookie_parser import (
        normalize_sparse_jspb,
    )

    text = raw_response.strip()
    normalized = normalize_sparse_jspb(text)

    try:
        data = json.loads(normalized)
        if isinstance(data, list):

            def _find_grpc(obj: object) -> tuple[int | None, str] | None:
                if isinstance(obj, list):
                    if (
                        len(obj) >= 2
                        and isinstance(obj[0], int)
                        and isinstance(obj[1], str)
                        and obj[1]
                    ):
                        return obj[0], obj[1]
                    for item in obj:
                        res = _find_grpc(item)
                        if res is not None:
                            return res
                elif isinstance(obj, dict):
                    err = obj.get("error")
                    if isinstance(err, dict) and "message" in err:
                        code = err.get("code")
                        return (
                            int(code) if isinstance(code, (int, float)) else None
                        ), str(err["message"])
                return None

            found = _find_grpc(data)
            if found is not None:
                return found
    except Exception:
        pass

    return None, text


def is_html_payload(text: str, content_type: str = "") -> bool:
    """检测上游响应是否为 HTML 页面（边缘风控拦截页或登录跳转页）。"""
    ct_lower = content_type.lower()
    if "text/html" in ct_lower or "application/xhtml" in ct_lower:
        return True
    head = text.lstrip()[:120].lower()
    return head.startswith(("<!doctype html", "<html"))


def is_login_redirect_payload(text: str) -> bool:
    """检测响应文本是否包含 Google 登录页或欢迎页重定向特征。"""
    lower = text[:2000].lower()
    return (
        "servicelogin" in lower
        or "accounts.google.com/v3/signin" in lower
        or "aistudio.google.com/welcome" in lower
    )


def is_account_verification_required_payload(text: str) -> bool:
    """检测上游错误是否要求账号先通过身份验证才能继续使用 Gemini API。"""
    if not text:
        return False
    lower = text.lower()
    return (
        "must be verified" in lower
        or "aistudio.google.com/verify-account" in lower
        or "docs/verification#verify-account" in lower
    )


def is_account_restricted_payload(text: str) -> bool:
    """检测响应或 WAA 诊断是否表明账号被 AI Studio 账户级服务限制拦截。"""
    if not text:
        return False
    lower = text.lower()
    return "servicerestricted" in lower or "myaccount.google.com/restrictions" in lower


def is_region_restricted_payload(text: str) -> bool:
    """检测响应或 WAA 诊断是否表明当前出口 IP/节点地区不受支持。"""
    if not text:
        return False
    lower = text.lower()
    return (
        "available-regions" in lower
        or "不支持当前出口地区或账户" in text
        or "user location is not supported" in lower
        or "location is not supported for the api use" in lower
    )


def classify_error(
    status: int,
    body: str,
    content_type: str = "",
    headers: dict[str, str] | None = None,
) -> AistudioError | TransportError:
    if is_login_redirect_payload(body):
        return SessionExpiredError("登录态已失效: 被重定向至 Google 登录页")
    grpc_code, msg = parse_upstream_grpc_error(body)
    clean_msg = msg or body[:200]
    if is_region_restricted_payload(clean_msg) or is_region_restricted_payload(body):
        return RegionNotSupportedError(
            f"当前出口节点地区受限 (HTTP {status}): {clean_msg}"
        )
    if grpc_code == 8 or status == 429:
        retry_hdr = None
        if headers:
            for k, v in headers.items():
                if k.lower() == "retry-after":
                    retry_hdr = v
                    break
        q_info = parse_quota_error_info(clean_msg, body, retry_after_header=retry_hdr)
        return UsageLimitExceeded(f"配额耗尽: {clean_msg}", quota_info=q_info)
    if grpc_code == 16 or status == 401:
        return SessionExpiredError(f"认证失效 (HTTP 401): {clean_msg}")
    if grpc_code == 7 or status == 403:
        if is_account_verification_required_payload(
            clean_msg
        ) or is_account_verification_required_payload(body):
            return AccountVerificationRequiredError(
                f"账号需要身份验证 (HTTP 403): {clean_msg}"
            )
        if is_account_restricted_payload(clean_msg) or is_account_restricted_payload(
            body
        ):
            return AccountRestrictedError(f"账号服务受限 (HTTP 403): {clean_msg}")
        return AuthError(f"权限被拒绝 (HTTP 403): {clean_msg}")
    if is_html_payload(body, content_type):
        return TransportError(f"上游返回 HTML 错误页 (HTTP {status})")
    effective_status = GRPC_CODE_TO_HTTP.get(grpc_code, status) if grpc_code else status
    return RequestError(effective_status, clean_msg)


def is_transient_rpc_error(exc: Exception) -> bool:
    """识别 Google 上游偶发且完全随机的 RPC 路由 404 (Ambiguous request for service)。"""
    if isinstance(exc, RequestError) and exc.status == 404:
        err = str(exc).lower()
        return "ambiguous request for service" in err and "generatecontent" in err
    return False


def is_transport_error(exc: Exception) -> bool:
    """识别由于传输中断、签名超时或连接异常引起的网关传输故障。"""
    if isinstance(exc, (TransportError, TimeoutError)):
        return True
    if isinstance(exc, RuntimeError):
        err = str(exc).lower()
        return any(
            k in err
            for k in (
                "timeout",
                "closed",
                "aborted",
                "snapshot",
                "connection",
            )
        )
    return False
