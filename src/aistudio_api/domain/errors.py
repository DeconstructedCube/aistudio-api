"""Domain errors and structured upstream error parsing for AI Studio."""

from __future__ import annotations

import json

from .jspb_utils import normalize_sparse_jspb
from .quota_error_parser import (
    QuotaErrorInfo,
    _extract_grpc_details,
    _get_jspb_field,
    _parse_duration_seconds,
    _parse_natural_duration_seconds,
    parse_quota_error_info,
)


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


def parse_upstream_grpc_error(raw_response: str) -> tuple[int | None, str]:
    """Parse Google JSPB/JSON error structures into (grpc_code, message)."""
    if not raw_response:
        return None, ""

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


def is_quota_counting_503_payload(text: str) -> bool:
    """识别计入账号额度的上游高负载 503 报错文本。"""
    if not text:
        return False
    lower = text.lower()
    return (
        "this model is currently experiencing high demand" in lower
        or "spikes in demand are usually temporary" in lower
        or "the model is overloaded" in lower
    )


def is_quota_counting_503_error(exc: Exception) -> bool:
    """判断异常是否为需要计入额度且禁止重试的特定高负载 503 错误。"""
    return (
        isinstance(exc, RequestError)
        and exc.status == 503
        and is_quota_counting_503_payload(str(exc))
    )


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


__all__ = [
    "GRPC_CODE_TO_HTTP",
    "AccountRestrictedError",
    "AccountVerificationRequiredError",
    "AistudioError",
    "AuthError",
    "QuotaErrorInfo",
    "RegionNotSupportedError",
    "RequestError",
    "SessionExpiredError",
    "StaleSessionError",
    "TransportError",
    "UsageLimitExceeded",
    "_extract_grpc_details",
    "_get_jspb_field",
    "_parse_duration_seconds",
    "_parse_natural_duration_seconds",
    "classify_error",
    "is_account_restricted_payload",
    "is_account_verification_required_payload",
    "is_html_payload",
    "is_login_redirect_payload",
    "is_quota_counting_503_error",
    "is_quota_counting_503_payload",
    "is_region_restricted_payload",
    "is_transient_rpc_error",
    "is_transport_error",
    "parse_quota_error_info",
    "parse_upstream_grpc_error",
]
