"""Authentication cookie, tier, header, and WAA proof helpers for HTTP transport."""

from __future__ import annotations

import json

import httpx

from aistudio_api.infrastructure.account.benefit_tier import get_tier_header_value
from aistudio_api.infrastructure.account.cookie_codec import (
    apply_set_cookies,
    calculate_sapisid_hash,
    filter_minimal_cookies,
)
from aistudio_api.infrastructure.account.credential_cache import (
    load_cookies_from_auth_file,
)
from aistudio_api.infrastructure.gateway.headers import (
    merge_header_case_insensitive,
)
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("transport")

_PROOF_INDEX_GENERATE_CONTENT = 3
_PROOF_INDEX_DECISION_OR_IMAGE = 2
_PROOF_INDEX_INTERACTION = 1

# 这些头由本层重新计算或由 httpx 自行填充，必须整条剔除后再重建。
_DROPPED_HEADER_NAMES = frozenset(
    {
        "host",
        "content-length",
        "authorization",
        "x-goog-authuser",
        "x-aistudio-g1-tier",
    }
)


def _get_auth_cookies(auth_file: str | None = None) -> dict[str, str] | None:
    """Read credentials from the bound auth_file or active account."""
    if auth_file:
        cookies = load_cookies_from_auth_file(auth_file)
        if cookies:
            return cookies
    try:
        from aistudio_api.infrastructure.account.account_store import AccountStore

        store = AccountStore()
        active = store.get_active_account()
        if not active:
            return None
        auth_path = store.get_auth_path_optional(active.id, require_exists=True)
        if auth_path:
            cookies = load_cookies_from_auth_file(auth_path)
            if cookies:
                return cookies
    except Exception as exc:
        logger.debug("读取认证 Cookie 失败: %s", exc)
    return None


def _get_active_account_tier() -> str:
    """Read active account's subscription tier."""
    try:
        from aistudio_api.infrastructure.account.account_store import AccountStore

        store = AccountStore()
        active = store.get_active_account()
        if active and getattr(active, "tier", None):
            return str(active.tier)
    except Exception as exc:
        logger.debug("读取活跃账号订阅等级失败: %s", exc)
    return "Free"


def _sync_set_cookies(
    set_cookies: list[str] | tuple[str, ...],
    *,
    auth_file: str | None = None,
    cookies: dict[str, str] | None = None,
    expected_cookie_id: str | None = None,
    source: str = "上游",
) -> None:
    """将 Set-Cookie 列表合并回内存与 AccountStore。"""
    if not set_cookies:
        return
    target_map = (
        cookies if cookies is not None else (_get_auth_cookies(auth_file) or {})
    )
    if not target_map:
        return
    updated = apply_set_cookies(target_map, set_cookies)
    if not updated:
        return
    logger.debug("捕获%s Set-Cookie 更新: %s", source, updated)
    try:
        from aistudio_api.infrastructure.account.account_store import AccountStore

        AccountStore().update_account_cookies(
            auth_file=auth_file,
            new_cookies=target_map,
            expected_cookie_id=expected_cookie_id,
        )
    except Exception as e:
        logger.debug("持久化%s Set-Cookie 失败: %s", source, e)


def _sync_response_cookies(
    resp: httpx.Response,
    auth_file: str | None = None,
    cookies: dict[str, str] | None = None,
    expected_cookie_id: str | None = None,
) -> None:
    """捕获上游响应中的 Set-Cookie 并同步回内存与 AccountStore。"""
    _sync_set_cookies(
        resp.headers.get_list("set-cookie"),
        auth_file=auth_file,
        cookies=cookies,
        expected_cookie_id=expected_cookie_id,
        source="上游",
    )


def _sync_raw_set_cookies(
    set_cookies: list[str] | tuple[str, ...],
    auth_file: str | None = None,
    cookies: dict[str, str] | None = None,
    expected_cookie_id: str | None = None,
) -> None:
    """将 IPC 返回的 Set-Cookie 列表合并回内存与 AccountStore。"""
    _sync_set_cookies(
        set_cookies,
        auth_file=auth_file,
        cookies=cookies,
        expected_cookie_id=expected_cookie_id,
        source=" IPC",
    )


def _extract_proof_from_body(url: str, body: str) -> str:
    """Extract pre-minted WAA proof from top-level JSPB array when already embedded."""
    if not body or not body.lstrip().startswith("["):
        return ""
    proof_idx: int | None = None
    if url.endswith("/GenerateContent"):
        proof_idx = _PROOF_INDEX_GENERATE_CONTENT
    elif url.endswith(("/CreateDecision", "/GenerateImage")):
        proof_idx = _PROOF_INDEX_DECISION_OR_IMAGE
    elif url.endswith(
        (
            "/CreateInteraction",
            "/CreateInteractionStream",
            "/GetInteractionStream",
            "/CancelInteraction",
        )
    ):
        proof_idx = _PROOF_INDEX_INTERACTION
    if proof_idx is None:
        return ""
    try:
        arr = json.loads(body)
        if isinstance(arr, list) and len(arr) > proof_idx:
            val = arr[proof_idx]
            if isinstance(val, str) and val.startswith("!"):
                return val
    except (TypeError, ValueError) as exc:
        logger.debug("从请求体提取 WAA proof 失败: %s", exc)
    return ""


async def _ensure_authorization_header(
    headers: dict[str, str],
    auth_user: str = "0",
    tier: str | None = None,
    auth_file: str | None = None,
    cookies: dict[str, str] | None = None,
) -> dict[str, str]:
    """Ensure SAPISIDHASH Authorization, X-Goog-AuthUser, and X-AIStudio-G1-Tier are set."""
    incoming_auth = ""
    for k, v in headers.items():
        if k.lower() == "authorization" and v:
            incoming_auth = str(v)
            break

    # 大小写不敏感累积：HTTP/2 会把同名头压成同一个名字，若字典里残留仅大小写不同的
    # 两个键（如 -bin 与 -Bin），httpx 会把两条都发出去并触发上游 403。
    clean_headers: dict[str, str] = {}
    for k, v in headers.items():
        if k.lower() in _DROPPED_HEADER_NAMES:
            continue
        merge_header_case_insensitive(clean_headers, str(k), str(v))
    merge_header_case_insensitive(
        clean_headers, "X-Goog-AuthUser", str(auth_user or "0")
    )
    effective_tier = tier if tier is not None else _get_active_account_tier()
    tier_header = get_tier_header_value(effective_tier)
    if tier_header:
        merge_header_case_insensitive(clean_headers, "X-AIStudio-G1-Tier", tier_header)

    raw_cookie_dict = cookies or _get_auth_cookies(auth_file)
    cookie_dict = filter_minimal_cookies(raw_cookie_dict) if raw_cookie_dict else None

    if cookie_dict:
        fresh_auth = calculate_sapisid_hash(cookie_dict)
        if fresh_auth:
            merge_header_case_insensitive(clean_headers, "Authorization", fresh_auth)
        elif incoming_auth:
            merge_header_case_insensitive(clean_headers, "Authorization", incoming_auth)
        merge_header_case_insensitive(
            clean_headers,
            "Cookie",
            "; ".join(f"{k}={v}" for k, v in cookie_dict.items() if v),
        )
    elif incoming_auth:
        merge_header_case_insensitive(clean_headers, "Authorization", incoming_auth)

    return clean_headers
