"""Async Google account probing, email extraction, benefit tier RPC, and cookie rotation."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from aistudio_api.infrastructure.account.benefit_tier import (
    parse_benefit_tier_response,
)
from aistudio_api.infrastructure.account.cookie_codec import (
    DEFAULT_BROWSER_USER_AGENT,
    apply_set_cookies,
    build_makersuite_headers,
    filter_minimal_cookies,
    parse_raw_cookies,
)
from aistudio_api.infrastructure.utils.common import mask_email
from aistudio_api.infrastructure.utils.logger import get_logger

if TYPE_CHECKING:
    import httpx

logger = get_logger("account_prober")


def parse_emails_from_ogs_html(
    html_text: str, default_auth_user: str = "0"
) -> dict[str, str]:
    """从 Google OGS Widget 或 AI Studio HTML 中提取 u/{index} 对应的真实邮箱字典。"""
    mapping: dict[str, str] = {}
    if not html_text:
        return mapping
    m_primary = re.search(r'"oPEP7c"\s*:\s*"([^"@\s]+@[^"\s]+)"', html_text)
    if m_primary:
        mapping[str(default_auth_user)] = m_primary.group(1).strip().lower()
    for m in re.finditer(
        r'data-au="(\d+)"\s+data-email="([^"@\s]+@[^"\s]+)"', html_text
    ):
        mapping[m.group(1)] = m.group(2).strip().lower()
    for m in re.finditer(
        r'data-email="([^"@\s]+@[^"\s]+)"\s+data-au="(\d+)"', html_text
    ):
        mapping[m.group(2)] = m.group(1).strip().lower()
    return mapping


async def probe_account_emails_map(
    raw_or_dict: object,
    auth_user: str = "0",
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, str]:
    """通过 Google OneGoogleWidget / AI Studio 页面探测全部已登录子账号的邮箱映射。"""
    cookie_dict = (
        raw_or_dict
        if isinstance(raw_or_dict, dict)
        and all(isinstance(v, str) for v in raw_or_dict.values())
        else parse_raw_cookies(raw_or_dict)
    )
    if not cookie_dict:
        return {}

    import httpx

    from aistudio_api.config import settings

    u_index = str(auth_user or "0")
    cookie_header = "; ".join(f"{k}={v}" for k, v in cookie_dict.items())
    headers = {
        "User-Agent": DEFAULT_BROWSER_USER_AGENT,
        "Cookie": cookie_header,
    }

    async def _do_fetch(http_client: httpx.AsyncClient) -> dict[str, str]:
        resp = await http_client.get(
            f"https://ogs.google.com/u/{u_index}/widget/account",
            headers=headers,
        )
        if resp.status_code == 200:
            emails = parse_emails_from_ogs_html(resp.text, u_index)
            if emails:
                return emails
        resp_ai = await http_client.get(
            f"https://aistudio.google.com/u/{u_index}/prompts/new_chat",
            headers=headers,
        )
        if resp_ai.status_code == 200:
            return parse_emails_from_ogs_html(resp_ai.text, u_index)
        return {}

    try:
        if client is not None:
            return await _do_fetch(client)
        async with httpx.AsyncClient(
            timeout=8.0, proxy=settings.proxy_url, follow_redirects=True
        ) as new_client:
            return await _do_fetch(new_client)
    except Exception as e:
        logger.debug("探测子账号 u/%s 邮箱失败: %s", u_index, e)
    return {}


async def probe_account_email(
    raw_or_dict: object,
    auth_user: str = "0",
    *,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    """探测单个指定 auth_user 的登录邮箱。"""
    u_index = str(auth_user or "0")
    emails_map = await probe_account_emails_map(
        raw_or_dict, auth_user=u_index, client=client
    )
    if u_index in emails_map:
        return emails_map[u_index]
    if u_index != "0":
        root_map = await probe_account_emails_map(
            raw_or_dict, auth_user="0", client=client
        )
        if u_index in root_map:
            return root_map[u_index]
    return None


async def probe_account_benefit_tier(
    raw_or_dict: object,
    auth_user: str = "0",
    *,
    client: httpx.AsyncClient | None = None,
    default: str | None = "Free",
) -> str | None:
    """通过 GetAiStudioBenefitTier RPC 探测指定子账号的订阅权益等级。"""
    cookie_dict = (
        raw_or_dict
        if isinstance(raw_or_dict, dict)
        and all(isinstance(v, str) for v in raw_or_dict.values())
        else parse_raw_cookies(raw_or_dict)
    )
    if not cookie_dict:
        return default

    import httpx

    from aistudio_api.config import settings

    u_index = str(auth_user or "0")
    rpc_cookies = filter_minimal_cookies(cookie_dict) or cookie_dict
    headers = build_makersuite_headers(
        rpc_cookies,
        auth_user=u_index,
        include_visit_id=True,
    )
    tier_url = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/GetAiStudioBenefitTier"
    try:
        if client is not None:
            resp = await client.post(tier_url, headers=headers, content="[]")
            if resp.status_code == 200:
                return parse_benefit_tier_response(resp.text)
            logger.warning(
                "探测子账号 u/%s 权益等级返回 HTTP %d: %s",
                u_index,
                resp.status_code,
                resp.text[:160],
            )
            return default
        async with httpx.AsyncClient(
            timeout=10.0, proxy=settings.proxy_url, http2=True
        ) as new_cli:
            resp = await new_cli.post(tier_url, headers=headers, content="[]")
            if resp.status_code == 200:
                return parse_benefit_tier_response(resp.text)
            logger.warning(
                "探测子账号 u/%s 权益等级返回 HTTP %d: %s",
                u_index,
                resp.status_code,
                resp.text[:160],
            )
    except Exception as e:
        logger.warning("探测子账号 u/%s 权益等级失败: %s", u_index, e)
    return default


async def probe_aistudio_session(
    raw_or_dict: object,
    *,
    client: httpx.AsyncClient | None = None,
    user_agent: str | None = None,
) -> tuple[bool, str]:
    """探测 AI Studio 登录会话是否仍然存活。

    访问 https://aistudio.google.com/（不跟随重定向）：
    - 200 OK：会话存活 -> (True, "ok")
    - 302 跳转至 /welcome 或 ServiceLogin：会话已登出/失效 -> (False, "signed_out")
    - 其他状态或网络抖动：默认视为存活，避免误杀有效凭据。
    """
    cookie_dict = (
        raw_or_dict
        if isinstance(raw_or_dict, dict)
        and all(isinstance(v, str) for v in raw_or_dict.values())
        else parse_raw_cookies(raw_or_dict)
    )
    min_cookies = filter_minimal_cookies(cookie_dict)
    if not min_cookies:
        return False, "no_cookies"

    import httpx

    from aistudio_api.config import settings

    cookie_header = "; ".join(f"{k}={v}" for k, v in min_cookies.items())
    headers = {
        "Cookie": cookie_header,
        "User-Agent": user_agent or DEFAULT_BROWSER_USER_AGENT,
    }

    async def _do_probe(http_client: httpx.AsyncClient) -> tuple[bool, str]:
        resp = await http_client.get(
            "https://aistudio.google.com/",
            headers=headers,
            follow_redirects=False,
        )
        if 300 <= resp.status_code < 400:
            loc = resp.headers.get("location") or ""
            if re.search(
                r"/welcome\b|ServiceLogin|accounts\.google\.com", loc, re.IGNORECASE
            ):
                return False, "signed_out"
            return True, "redirect"
        if resp.status_code == 200:
            return True, "ok"
        return True, f"http_{resp.status_code}"

    try:
        if client is not None:
            return await _do_probe(client)
        async with httpx.AsyncClient(
            timeout=10.0, proxy=settings.proxy_url, follow_redirects=False
        ) as new_client:
            return await _do_probe(new_client)
    except Exception as e:
        return True, f"probe_error:{e}"


async def rotate_google_cookies(
    cookies: dict[str, str],
    *,
    client: httpx.AsyncClient | None = None,
    user_agent: str | None = None,
    timeout: float = 15.0,
) -> dict[str, object]:
    """调用 accounts.google.com/RotateCookies 刷新短效滚动凭据 (__Secure-1PSIDTS / SIDCC)。

    若调用成功，原地更新传入的 cookies 字典并返回 {"ok": True, "status": 200, "updated": [...]}。
    """
    if not cookies:
        return {"ok": False, "status": 0, "updated": []}

    has_rotation_seed = any(
        cookies.get(k)
        for k in (
            "LSID",
            "__Host-1PLSID",
            "__Host-3PLSID",
            "__Secure-1PSIDTS",
            "__Secure-3PSIDTS",
        )
    )
    if not has_rotation_seed:
        return {"ok": False, "status": 0, "updated": [], "skipped": "missing_seed"}

    import httpx

    from aistudio_api.config import settings

    rotate_cookies_map = filter_minimal_cookies(cookies, include_account_host=True)
    cookie_header = "; ".join(f"{k}={v}" for k, v in rotate_cookies_map.items())
    if not cookie_header:
        return {"ok": False, "status": 0, "updated": []}

    effective_ua = user_agent or DEFAULT_BROWSER_USER_AGENT
    headers = {
        "Cookie": cookie_header,
        "User-Agent": effective_ua,
        "Content-Type": "application/json",
        "Origin": "https://accounts.google.com",
        "Referer": "https://accounts.google.com/RotateCookiesPage",
    }
    body = '[null,"-1234567890",0]'

    async def _do_rotate(http_client: httpx.AsyncClient) -> dict[str, object]:
        resp = await http_client.post(
            "https://accounts.google.com/RotateCookies",
            headers=headers,
            content=body,
        )
        set_cookies = resp.headers.get_list("set-cookie")
        updated = apply_set_cookies(cookies, set_cookies)
        return {
            "ok": resp.status_code == 200,
            "status": resp.status_code,
            "updated": updated,
        }

    try:
        if client is not None:
            return await _do_rotate(client)
        async with httpx.AsyncClient(
            timeout=timeout, proxy=settings.proxy_url
        ) as new_client:
            return await _do_rotate(new_client)
    except Exception as e:
        logger.debug("请求 RotateCookies 失败: %s", e)
        return {"ok": False, "status": 0, "updated": [], "error": str(e)}


async def probe_google_accounts_infinite(
    raw_or_dict: object,
    *,
    max_fails_in_a_row: int = 1,
) -> list[dict[str, object]]:
    """一路向下探测多账号登录索引（u/0, u/1, u/2...），直到探测失败为止。

    Returns:
        有效账号列表，例如 [{"auth_user": "0", "status_code": 200, "name": "Google Account (u/0)"}, ...]
    """
    cookie_dict = parse_raw_cookies(raw_or_dict)
    if not cookie_dict:
        return []
    min_cookies = filter_minimal_cookies(cookie_dict)
    rpc_cookies = min_cookies or cookie_dict

    import httpx

    from aistudio_api.config import settings

    valid_accounts: list[dict[str, object]] = []

    auth_user_idx = 0
    consecutive_failures = 0
    async with httpx.AsyncClient(
        timeout=10.0, proxy=settings.proxy_url, http2=True
    ) as client:
        emails_map = await probe_account_emails_map(
            cookie_dict, auth_user="0", client=client
        )
        max_known_email_idx = max(
            (int(k) for k in emails_map if k.isdigit()),
            default=-1,
        )
        while True:
            u_index = str(auth_user_idx)
            headers = build_makersuite_headers(
                rpc_cookies,
                auth_user=u_index,
                include_visit_id=True,
            )
            url = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/ListModels"
            try:
                resp = await client.post(url, headers=headers, content="[]")
                # 200 (OK), 400 (Bad Request on param but authed), 403 (Forbidden/Permission/Quota) 均表示此账号 Session 存在
                # 401 表示该 auth_user 未登录或 Session 无效
                if resp.status_code in (200, 400, 403):
                    consecutive_failures = 0
                    probed_tier = await probe_account_benefit_tier(
                        rpc_cookies,
                        auth_user=u_index,
                        client=client,
                        default=None,
                    )
                    detected_tier = probed_tier or "Free"
                    detected_email = emails_map.get(u_index)
                    if not detected_email:
                        try:
                            extra_map = await probe_account_emails_map(
                                cookie_dict, auth_user=u_index, client=client
                            )
                            emails_map.update(extra_map)
                            detected_email = emails_map.get(u_index)
                        except Exception:
                            pass
                    valid_accounts.append(
                        {
                            "auth_user": u_index,
                            "status_code": resp.status_code,
                            "name": f"Google Account (u/{u_index})",
                            "email": detected_email,
                            "tier": probed_tier,
                            "tier_probed": probed_tier is not None,
                        }
                    )
                    logger.info(
                        "探活子账号 u/%s 成功: 状态码=%d, 邮箱=%s, 等级=%s",
                        u_index,
                        resp.status_code,
                        mask_email(detected_email) if detected_email else "无",
                        detected_tier,
                    )
                elif resp.status_code == 401:
                    consecutive_failures += 1
                    logger.debug("子账号 u/%s 未授权 (HTTP 401)", u_index)
                else:
                    consecutive_failures += 1
                    logger.debug(
                        "子账号 u/%s 探活返回 HTTP %d", u_index, resp.status_code
                    )
            except Exception as e:
                consecutive_failures += 1
                logger.debug("子账号 u/%s 探活请求异常: %s", u_index, e)

            if (
                consecutive_failures >= max_fails_in_a_row
                and auth_user_idx >= max_known_email_idx
            ):
                break

            auth_user_idx += 1

    return valid_accounts
