"""Cookie whitelists, multi-format parsing, Set-Cookie merging, and MakerSuite auth headers."""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid

from aistudio_api.infrastructure.account.benefit_tier import get_tier_header_value

DEFAULT_API_KEY = "AIzaSyDdP816MREB3SkjZO04QXbjsigfcI0GWOs"
DEFAULT_EXT_BIN = "CAASAUIwATgEQABQBFgDYgJKUHAAeAGQAQCYAQE="
DEFAULT_ORIGIN = "https://aistudio.google.com"
DEFAULT_USER_AGENT = "grpc-web-javascript/0.1"
DEFAULT_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:159.0) Gecko/20100101 Firefox/159.0"
)

# 外部导入时过滤的遥测与设备绑定 Cookie。
DISCARDABLE_IMPORT_COOKIE_NAMES: frozenset[str] = frozenset(
    {
        "_ga",
        "_gid",
        "_gat",
        "_gcl_au",
        "1P_JAR",
        "DV",
        "AEC",
        "NID",
        "OSID",
        "__Secure-OSID",
    }
)

ACCOUNT_HOST_ONLY_COOKIES: frozenset[str] = frozenset(
    {
        "LSID",
        "__Host-1PLSID",
        "__Host-3PLSID",
        "__Host-GAPS",
        "ACCOUNT_CHOOSER",
    }
)

_ALLOWED_HOST_COOKIES: frozenset[str] = frozenset(
    {
        "__Host-1PLSID",
        "__Host-3PLSID",
        "__Host-GAPS",
    }
)

MINIMAL_COOKIE_WHITELIST: frozenset[str] = frozenset(
    {
        "SID",
        "HSID",
        "SSID",
        "APISID",
        "SAPISID",
        "__Secure-1PSID",
        "__Secure-3PSID",
        "__Secure-1PAPISID",
        "__Secure-3PAPISID",
        "__Secure-1PSIDTS",
        "__Secure-3PSIDTS",
        "SIDCC",
        "__Secure-1PSIDCC",
        "__Secure-3PSIDCC",
    }
)

ROTATE_COOKIE_WHITELIST: frozenset[str] = (
    MINIMAL_COOKIE_WHITELIST | ACCOUNT_HOST_ONLY_COOKIES
)

ROTATING_SESSION_COOKIE_NAMES: tuple[str, ...] = (
    "__Secure-1PSIDTS",
    "__Secure-3PSIDTS",
    "SIDCC",
    "__Secure-1PSIDCC",
    "__Secure-3PSIDCC",
)


def filter_minimal_cookies(
    cookies: dict[str, str], *, include_account_host: bool = False
) -> dict[str, str]:
    """过滤保留核心鉴权 Cookie；默认排除 accounts.google.com 专属 Cookie。"""
    allowed = (
        ROTATE_COOKIE_WHITELIST if include_account_host else MINIMAL_COOKIE_WHITELIST
    )
    return {k: v for k, v in cookies.items() if k in allowed and v}


def compute_session_anchor(cookies: dict[str, str]) -> str:
    """提取浏览器会话锚点（用于识别同一窗口下的多登子账号 u/0..u/N）。"""
    if not cookies:
        return ""
    return (
        cookies.get("SAPISID")
        or cookies.get("__Secure-3PAPISID")
        or cookies.get("__Secure-1PAPISID")
        or cookies.get("SID")
        or cookies.get("__Secure-3PSID")
        or ""
    )


def apply_set_cookies(
    cookies: dict[str, str],
    set_cookie_headers: list[str] | tuple[str, ...],
) -> list[str]:
    """将 HTTP 响应 Set-Cookie 头合并至 cookies 字典，返回发生变更的 Cookie 名称列表。"""
    updated: list[str] = []
    if not set_cookie_headers:
        return updated
    for raw in set_cookie_headers:
        if not raw or not isinstance(raw, str):
            continue
        parts = [s.strip() for s in raw.split(";")]
        if not parts or not parts[0]:
            continue
        nv, attrs = parts[0], parts[1:]
        eq = nv.find("=")
        if eq <= 0:
            continue
        name = nv[:eq].strip()
        val = nv[eq + 1 :].strip()
        if not name or not val or val == "deleted":
            continue
        if name not in ROTATE_COOKIE_WHITELIST:
            continue
        attr_str = "; ".join(attrs)
        if re.search(r"domain=[^;]*gstatic\.com", attr_str, re.IGNORECASE):
            continue
        if re.search(r"expires=[^;]*19[789]\d", attr_str, re.IGNORECASE):
            continue
        if re.search(r"max-age\s*=\s*(?:0|-\d+)", attr_str, re.IGNORECASE):
            continue
        if cookies.get(name) != val:
            cookies[name] = val
            updated.append(name)
    return updated


def _is_google_cookie_domain(domain: str) -> bool:
    clean = domain.strip().lower().lstrip(".")
    if not clean:
        return True
    return clean == "google.com" or clean.endswith(".google.com")


def _cookie_domain_priority(name: str, domain: str) -> int:
    """Score cookie domain specificity so .google.com / aistudio.google.com win over unrelated subdomains."""
    clean = domain.strip().lower().lstrip(".")
    if not clean:
        return 2
    if name in ACCOUNT_HOST_ONLY_COOKIES and clean == "accounts.google.com":
        return 4
    if clean in ("google.com", "aistudio.google.com"):
        return 3
    if clean == "accounts.google.com":
        return 2
    return 1


def _is_cookie_item_expired(item: dict[str, object], now_ts: float) -> bool:
    if item.get("session") is True:
        return False
    raw_exp = item.get("expirationDate", item.get("expires"))
    if isinstance(raw_exp, bool) or raw_exp is None:
        return False
    try:
        exp = float(str(raw_exp))
    except (ValueError, TypeError):
        return False
    return exp > 0 and exp < now_ts


def _extract_json_cookie_list(items: list[object]) -> dict[str, str]:
    now_ts = time.time()
    chosen: dict[str, tuple[int, str]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_name = item.get("name")
        raw_val = item.get("value")
        if not raw_name or raw_val is None:
            continue
        domain = str(item.get("domain") or "").strip()
        if domain and not _is_google_cookie_domain(domain):
            continue
        k = str(raw_name).strip()
        v = str(raw_val).strip()
        if not k or not v:
            continue
        fresh_bonus = 0 if _is_cookie_item_expired(item, now_ts) else 10
        prio = _cookie_domain_priority(k, domain) + fresh_bonus
        prev = chosen.get(k)
        if prev is None or prio >= prev[0]:
            chosen[k] = (prio, v)
    return {k: v for k, (_, v) in chosen.items()}


def parse_raw_cookies(raw: object) -> dict[str, str]:
    """万能 Cookie 解析器，支持：
    1. JSON 数组（EditThisCookie / Cookie-Editor 导出：`[{"name": "...", "value": "..."}, ...]`）
    2. JSON 对象（`{"cookies": [...]}` 或 `{"cookies": {"k": "v"}}`）
    3. Netscape / curl 格式（7 列 Tab 分隔，含 `#HttpOnly_` 前缀）
    4. HTTP 请求头格式（`Cookie: k1=v1; k2=v2` 或带换行的多行键值对）
    """
    parsed: dict[str, str] = {}
    if not raw:
        return parsed

    text = raw.strip() if isinstance(raw, str) else json.dumps(raw)
    text = text.lstrip("\ufeff")

    if re.match(r"^cookie:\s*", text, re.IGNORECASE):
        text = re.sub(r"^cookie:\s*", "", text, flags=re.IGNORECASE)

    # 1. 尝试 JSON 格式
    if text.startswith(("{", "[")):
        try:
            obj = json.loads(text)
            if isinstance(obj, list):
                extracted = _extract_json_cookie_list(obj)
                if extracted:
                    return extracted
            elif isinstance(obj, dict):
                if isinstance(obj.get("cookie"), str):
                    text = obj["cookie"]
                elif isinstance(obj.get("cookies"), str):
                    text = obj["cookies"]
                elif isinstance(obj.get("cookies"), list):
                    extracted = _extract_json_cookie_list(obj["cookies"])
                    if extracted:
                        return extracted
                elif isinstance(obj.get("cookies"), dict):
                    for k, v in obj["cookies"].items():
                        if k and v is not None:
                            parsed[str(k).strip()] = str(v).strip()
                    return parsed
        except Exception:
            pass

    # 2. 按行与分号拆分解析
    lines = re.split(r"[\r\n;]+", text)
    ignored_keys = {
        "domain",
        "path",
        "expires",
        "samesite",
        "secure",
        "httponly",
        "priority",
        "hostonly",
    }
    now_ts = time.time()
    chosen_netscape: dict[str, tuple[int, str]] = {}

    for line in lines:
        trimmed = line.strip()
        if not trimmed:
            continue
        if trimmed.startswith("#HttpOnly_"):
            trimmed = trimmed[len("#HttpOnly_") :]
        elif trimmed.startswith("#"):
            continue

        # Netscape 7 列 Tab 分隔
        if "\t" in trimmed:
            cols = trimmed.split("\t")
            if len(cols) >= 7:
                domain = cols[0].strip()
                if domain and not _is_google_cookie_domain(domain):
                    continue
                fresh_bonus = 10
                try:
                    exp = float(cols[4].strip())
                    if exp > 0 and exp < now_ts:
                        fresh_bonus = 0
                except ValueError:
                    pass
                k = cols[5].strip()
                v = cols[6].strip()
                if k and v and k.lower() not in ignored_keys:
                    prio = _cookie_domain_priority(k, domain) + fresh_bonus
                    prev = chosen_netscape.get(k)
                    if prev is None or prio >= prev[0]:
                        chosen_netscape[k] = (prio, v)
                        parsed[k] = v
                continue
        # 标准 KV：name=value
        if "=" in trimmed:
            k, _, v = trimmed.partition("=")
            k = k.strip()
            v = v.strip()
            k = re.sub(r"^cookie:\s*", "", k, flags=re.IGNORECASE)
            if (v.startswith('"') and v.endswith('"')) or (
                v.startswith("'") and v.endswith("'")
            ):
                v = v[1:-1]
            if k and v and k.lower() not in ignored_keys:
                parsed[k] = v

    return parsed


def calculate_sapisid_hash(
    cookies: dict[str, str], origin: str = DEFAULT_ORIGIN
) -> str:
    """计算 Google SAPISIDHASH 鉴权头部。"""
    sapisid = (
        cookies.get("SAPISID")
        or cookies.get("__Secure-3PAPISID")
        or cookies.get("APISID")
        or ""
    )
    if not sapisid:
        return ""

    ts = int(time.time())

    def calc_hash(val: str) -> str:
        return hashlib.sha1(f"{ts} {val} {origin}".encode()).hexdigest()

    parts = [f"SAPISIDHASH {ts}_{calc_hash(sapisid)}"]
    one = cookies.get("__Secure-1PAPISID") or sapisid
    parts.append(f"SAPISID1PHASH {ts}_{calc_hash(one)}")
    three = cookies.get("__Secure-3PAPISID") or sapisid
    parts.append(f"SAPISID3PHASH {ts}_{calc_hash(three)}")
    return " ".join(parts)


def build_makersuite_headers(
    cookies: dict[str, str] | None = None,
    *,
    auth_user: str = "0",
    tier: str | None = None,
    include_visit_id: bool = False,
) -> dict[str, str]:
    """Build standard Google AI Studio MakerSuiteService RPC headers."""
    headers: dict[str, str] = {
        "Content-Type": "application/json+protobuf",
        "X-User-Agent": DEFAULT_USER_AGENT,
        "X-Goog-Api-Key": DEFAULT_API_KEY,
        "X-Goog-AuthUser": str(auth_user or "0"),
        "X-Goog-Ext-519733851-bin": DEFAULT_EXT_BIN,
        "Origin": DEFAULT_ORIGIN,
        "Referer": f"{DEFAULT_ORIGIN}/",
        "User-Agent": DEFAULT_BROWSER_USER_AGENT,
    }
    if include_visit_id:
        headers["X-AIStudio-Visit-Id"] = f"v1_{uuid.uuid4()}"
    tier_header = get_tier_header_value(tier)
    if tier_header:
        headers["X-AIStudio-G1-Tier"] = tier_header
    if cookies:
        auth_header = calculate_sapisid_hash(cookies)
        if auth_header:
            headers["Authorization"] = auth_header
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items() if v)
    return headers


def parse_cookie_string(
    raw: object, *, discard_transient: bool = True
) -> dict[str, object]:
    """将任意格式 Cookie 解析为紧凑的持久化字典结构 `{"cookies": [{"name": ..., "value": ...}]}`。"""
    cookie_dict = parse_raw_cookies(raw)
    cookies: list[dict[str, str]] = []
    for name, value in cookie_dict.items():
        if name.startswith("__Host-") and name not in _ALLOWED_HOST_COOKIES:
            continue
        if discard_transient and (
            name in DISCARDABLE_IMPORT_COOKIE_NAMES
            or name.startswith(("_ga_", "_gcl_"))
        ):
            continue
        cookies.append({"name": name, "value": value})
    return {"cookies": cookies}
