"""解析 Google 账号 Cookie（支持 JSON 数组、Netscape 格式与 Header KV），并提供多账号探活。"""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import httpx

from aistudio_api.infrastructure.utils.common import mask_email
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("cookie_parser")

DEFAULT_API_KEY = "AIzaSyDdP816MREB3SkjZO04QXbjsigfcI0GWOs"
DEFAULT_EXT_BIN = "CAASAUIwATgEQABQBFgDYgJKUHAAeAGQAQCYAQE="
DEFAULT_ORIGIN = "https://aistudio.google.com"
DEFAULT_USER_AGENT = "grpc-web-javascript/0.1"
DEFAULT_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:159.0) Gecko/20100101 Firefox/159.0"
)

BENEFIT_TIER_TO_NAME: dict[int, str] = {
    0: "Free",
    1: "Pro",
    2: "Ultra",
    3: "Plus",
}

BENEFIT_TIER_TO_HEADER: dict[str, str] = {
    "Pro": "TIER1",
    "Ultra": "TIER2",
    "Ultra_20X": "TIER2",
    "Plus": "TIER0",
}

_CANONICAL_TIERS: dict[str, str] = {
    "free": "Free",
    "tier0": "Free",
    "plus": "Plus",
    "ai plus": "Plus",
    "google ai plus": "Plus",
    "pro": "Pro",
    "tier1": "Pro",
    "ai pro": "Pro",
    "google ai pro": "Pro",
    "ultra": "Ultra",
    "tier2": "Ultra",
    "ai ultra": "Ultra",
    "google ai ultra": "Ultra",
    "ultra_20x": "Ultra_20X",
    "ultra 20x": "Ultra_20X",
    "ultra20x": "Ultra_20X",
}


def normalize_benefit_tier(tier: str | None) -> str:
    """Normalize benefit tier string into canonical name (Free / Plus / Pro / Ultra / Ultra_20X)."""
    if not tier:
        return "Free"
    return _CANONICAL_TIERS.get(tier.strip().lower(), "Free")


def _parse_tier_scalar(val: object) -> str | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return BENEFIT_TIER_TO_NAME.get(int(val))
    if isinstance(val, str):
        stripped = val.strip()
        if not stripped:
            return None
        if stripped.isdigit():
            return BENEFIT_TIER_TO_NAME.get(int(stripped))
        low = stripped.lower()
        if low in _CANONICAL_TIERS:
            return _CANONICAL_TIERS[low]
    return None


def normalize_sparse_jspb(raw_text: str) -> str:
    """Strip XSSI prefix and fill omitted JSPB array holes ([, / ,, / ,]) with null outside strings."""
    text = raw_text.strip().removeprefix(")]}'").strip()
    if "," not in text:
        return text
    out: list[str] = []
    in_string = False
    escaped = False
    prev_token = ""
    for ch in text:
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            prev_token = ch
            out.append(ch)
            continue
        if ch == "," and prev_token in ("[", ","):
            out.append("null,")
            prev_token = ","
            continue
        if ch == "]" and prev_token == ",":
            out.append("null]")
            prev_token = "]"
            continue
        if not ch.isspace():
            prev_token = ch
        out.append(ch)
    return "".join(out)


def parse_benefit_tier_response(raw_data: object) -> str:
    """解析 GetAiStudioBenefitTier 响应数组为标准权益名称 (Free / Pro / Ultra / Plus)。"""
    if isinstance(raw_data, str):
        text = normalize_sparse_jspb(raw_data)
        try:
            raw_data = json.loads(text)
        except Exception:
            return "Free"
    if isinstance(raw_data, dict):
        for key in ("benefitTier", "benefit_tier", "tier", "g1Tier"):
            parsed = _parse_tier_scalar(raw_data.get(key))
            if parsed is not None:
                return parsed
        return "Free"
    if not isinstance(raw_data, list) or not raw_data:
        return "Free"
    first = raw_data[0]
    parsed = _parse_tier_scalar(first)
    if parsed is not None:
        return parsed
    # 兼容嵌套单层数组 [[1]]；当 raw_data[0] 为 null 时 Field 1 为默认 0 (Free)，
    # raw_data[1] 为 Field 2 布尔标志，绝不能当作权益枚举。
    if isinstance(first, list) and first:
        nested = _parse_tier_scalar(first[0])
        if nested is not None:
            return nested
    return "Free"


def get_tier_header_value(tier: str | None) -> str | None:
    """根据账号权益等级返回对应的 X-AIStudio-G1-Tier 请求头取值。"""
    if not tier:
        return None
    clean = normalize_benefit_tier(tier)
    return BENEFIT_TIER_TO_HEADER.get(clean)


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


_META_CACHE: dict[Path, tuple[int, int, dict[str, object]]] = {}
_AUTH_COOKIE_CACHE: dict[Path, tuple[int, int, dict[str, str]]] = {}


def invalidate_meta_cache(auth_file: str | Path | None = None) -> None:
    """Clear meta cache globally or for a specific auth_file / meta.json path."""
    if auth_file is None:
        _META_CACHE.clear()
    else:
        try:
            p = Path(auth_file).resolve()
            meta_path = p if p.name == "meta.json" else (p.parent / "meta.json")
            _META_CACHE.pop(meta_path, None)
        except Exception:
            _META_CACHE.clear()


def invalidate_auth_cookie_cache(auth_file: str | Path | None = None) -> None:
    """Clear cached auth.json cookies globally or for a specific path."""
    if auth_file is None:
        _AUTH_COOKIE_CACHE.clear()
    else:
        try:
            _AUTH_COOKIE_CACHE.pop(Path(auth_file).resolve(), None)
        except Exception:
            _AUTH_COOKIE_CACHE.clear()


def _read_meta_dict(auth_file: str | Path | None) -> dict[str, object]:
    """Read meta.json adjacent to auth_file with (mtime_ns, size) caching."""
    if not auth_file:
        return {}
    try:
        p = Path(auth_file)
        meta_path = p if p.name == "meta.json" else (p.parent / "meta.json")
        st = meta_path.stat()
        cached = _META_CACHE.get(meta_path)
        if (
            cached is not None
            and cached[0] == st.st_mtime_ns
            and cached[1] == st.st_size
        ):
            return cached[2]
        parsed = json.loads(meta_path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            if len(_META_CACHE) > 512:
                _META_CACHE.clear()
            _META_CACHE[meta_path] = (st.st_mtime_ns, st.st_size, parsed)
            return parsed
    except Exception:
        pass
    return {}


def get_auth_user_from_meta(auth_file: str | Path | None) -> str:
    """Read auth_user index from meta.json adjacent to auth_file."""
    meta = _read_meta_dict(auth_file)
    return str(meta.get("auth_user") or "0") if meta else "0"


def get_cookie_id_from_meta(auth_file: str | Path | None) -> str:
    """读取导入代际；旧版元数据缺少 cookie_id 时使用空串。"""
    meta = _read_meta_dict(auth_file)
    return str(meta.get("cookie_id") or "") if meta else ""


def get_tier_from_meta(auth_file: str | Path | None) -> str:
    """Read benefit tier from meta.json adjacent to auth_file."""
    meta = _read_meta_dict(auth_file)
    return normalize_benefit_tier(str(meta.get("tier") or "Free")) if meta else "Free"


def load_cookies_from_auth_file(auth_file: str | Path | None) -> dict[str, str]:
    """Read cookies from auth_file into a name-value dictionary with (mtime_ns, size) caching."""
    if not auth_file:
        return {}
    path = Path(auth_file)
    try:
        resolved = path.resolve()
        st = resolved.stat()
    except OSError:
        return {}
    cached = _AUTH_COOKIE_CACHE.get(resolved)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return dict(cached[2])
    try:
        data = json.loads(resolved.read_text(encoding="utf-8"))
        cookies = data.get("cookies") or []
        parsed_map: dict[str, str] = {}
        if isinstance(cookies, list):
            parsed_map = {
                str(c.get("name") or ""): str(c.get("value") or "")
                for c in cookies
                if isinstance(c, dict) and c.get("name")
            }
        elif isinstance(cookies, dict):
            parsed_map = {str(k): str(v) for k, v in cookies.items() if k}
        if len(_AUTH_COOKIE_CACHE) > 512:
            _AUTH_COOKIE_CACHE.clear()
        _AUTH_COOKIE_CACHE[resolved] = (st.st_mtime_ns, st.st_size, parsed_map)
        return dict(parsed_map)
    except Exception as e:
        logger.warning("读取 Cookie 文件失败 (%s): %s", auth_file, e)
    return {}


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
