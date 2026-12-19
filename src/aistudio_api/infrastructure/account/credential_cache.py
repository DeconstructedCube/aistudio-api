"""Thread-safe mtime/size-keyed caches for account meta.json and auth.json cookies."""

from __future__ import annotations

import json
import threading
from pathlib import Path

from aistudio_api.infrastructure.account.benefit_tier import normalize_benefit_tier
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("credential_cache")

_CACHE_LOCK = threading.RLock()
_META_CACHE: dict[Path, tuple[int, int, dict[str, object]]] = {}
_AUTH_COOKIE_CACHE: dict[Path, tuple[int, int, dict[str, str]]] = {}


def invalidate_meta_cache(auth_file: str | Path | None = None) -> None:
    """Clear meta cache globally or for a specific auth_file / meta.json path."""
    with _CACHE_LOCK:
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
    with _CACHE_LOCK:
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
        with _CACHE_LOCK:
            cached = _META_CACHE.get(meta_path)
            if (
                cached is not None
                and cached[0] == st.st_mtime_ns
                and cached[1] == st.st_size
            ):
                return cached[2]
        parsed = json.loads(meta_path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            with _CACHE_LOCK:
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
    with _CACHE_LOCK:
        cached = _AUTH_COOKIE_CACHE.get(resolved)
        if (
            cached is not None
            and cached[0] == st.st_mtime_ns
            and cached[1] == st.st_size
        ):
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
        with _CACHE_LOCK:
            if len(_AUTH_COOKIE_CACHE) > 512:
                _AUTH_COOKIE_CACHE.clear()
            _AUTH_COOKIE_CACHE[resolved] = (st.st_mtime_ns, st.st_size, parsed_map)
        return dict(parsed_map)
    except Exception as e:
        logger.warning("读取 Cookie 文件失败 (%s): %s", auth_file, e)
    return {}
