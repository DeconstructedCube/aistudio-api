"""Sibling multi-login cookie synchronization and generation-guarded cookie updates."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from aistudio_api.infrastructure.account.account_models import AccountMeta, Registry
from aistudio_api.infrastructure.account.account_paths import _safe_account_dir
from aistudio_api.infrastructure.utils.common import atomic_write_json


def _atomic_write_json(path: Path, data: object) -> None:
    atomic_write_json(path, data, compact=True)


def sync_sibling_cookies_locked(
    accounts_dir: Path,
    registry: Registry,
    preferred_account_id: str | None = None,
) -> bool:
    """同步共享同一浏览器会话 (SAPISID / SID) 的多登兄弟账号 (u/0..u/N) 的滚动 Cookie。"""
    from aistudio_api.infrastructure.account.cookie_codec import (
        ROTATING_SESSION_COOKIE_NAMES,
        compute_session_anchor,
    )
    from aistudio_api.infrastructure.account.credential_cache import (
        invalidate_auth_cookie_cache,
        invalidate_meta_cache,
        load_cookies_from_auth_file,
    )

    preferred_anchor = ""
    if preferred_account_id is not None:
        preferred_path = (
            _safe_account_dir(accounts_dir, preferred_account_id) / "auth.json"
        )
        preferred_anchor = compute_session_anchor(
            load_cookies_from_auth_file(preferred_path)
        )
    groups: dict[tuple[str, str], list[tuple[AccountMeta, Path, dict[str, str]]]] = {}
    for acc_id, acc in registry.accounts.items():
        try:
            auth_path = _safe_account_dir(accounts_dir, acc_id) / "auth.json"
        except ValueError:
            continue
        if not auth_path.is_file():
            continue
        cdict = load_cookies_from_auth_file(auth_path)
        if not cdict:
            continue
        anchor = compute_session_anchor(cdict)
        if not anchor:
            continue
        # 加载时按导入代际隔离；手动导入才允许新快照优先同步同会话。
        generation = "" if anchor == preferred_anchor else (acc.cookie_id or "")
        groups.setdefault((anchor, generation), []).append((acc, auth_path, cdict))

    meta_changed = False
    for group in groups.values():
        if len(group) <= 1:
            continue
        # 按是否存在 __Secure-1PSIDTS 以及最近轮换时间排序（最旧在前，最新在后，后者覆盖前者）
        group.sort(
            key=lambda item: (
                # 手动导入的快照优先于继承的旧轮换时间，不能被兄弟账号回滚。
                item[0].id == preferred_account_id,
                1
                if (item[2].get("__Secure-1PSIDTS") or item[2].get("__Secure-3PSIDTS"))
                else 0,
                item[0].last_rotated_at or 0.0,
                item[0].last_used or "",
            )
        )
        best_cookies: dict[str, str] = {}
        max_rotated = 0.0
        for acc, _, cdict in group:
            for k, v in cdict.items():
                if v:
                    best_cookies[k] = v
            if acc.last_rotated_at and acc.last_rotated_at > max_rotated:
                max_rotated = acc.last_rotated_at

        for acc, auth_path, cdict in group:
            merged = dict(cdict)
            updated = False
            for k, v in best_cookies.items():
                if (
                    k not in merged or k in ROTATING_SESSION_COOKIE_NAMES
                ) and merged.get(k) != v:
                    merged[k] = v
                    updated = True
            if updated:
                payload = {
                    "cookies": [{"name": k, "value": v} for k, v in merged.items() if v]
                }
                _atomic_write_json(auth_path, payload)
                invalidate_auth_cookie_cache(auth_path)
            if max_rotated > 0 and acc.last_rotated_at != max_rotated:
                acc.last_rotated_at = max_rotated
                meta_path = auth_path.parent / "meta.json"
                if meta_path.exists():
                    _atomic_write_json(meta_path, acc.to_dict())
                    invalidate_meta_cache(meta_path)
                meta_changed = True
    return meta_changed


def update_account_cookies_locked(
    accounts_dir: Path,
    registry: Registry,
    get_auth_path_optional: Callable[..., Path | None],
    save_registry: Callable[[Registry], None],
    account_id: str | None = None,
    *,
    auth_file: str | Path | None = None,
    new_cookies: dict[str, str],
    rotated_at: float | None = None,
    expected_cookie_id: str | None = None,
) -> list[str]:
    """Write updated cookies to the target account and its same-session siblings."""
    from aistudio_api.infrastructure.account.cookie_codec import (
        compute_session_anchor,
    )
    from aistudio_api.infrastructure.account.credential_cache import (
        invalidate_auth_cookie_cache,
        invalidate_meta_cache,
        load_cookies_from_auth_file,
    )

    target_id = account_id
    if not target_id and auth_file:
        try:
            p = Path(auth_file).resolve()
            cand_id = p.parent.name
            if cand_id in registry.accounts:
                target_id = cand_id
            elif p.is_file():
                if expected_cookie_id is not None:
                    from aistudio_api.infrastructure.account.credential_cache import (
                        get_cookie_id_from_meta,
                    )

                    if get_cookie_id_from_meta(p) != expected_cookie_id:
                        return []
                cur = load_cookies_from_auth_file(p)
                merged = {**cur, **{k: v for k, v in new_cookies.items() if v}}
                if merged != cur:
                    _atomic_write_json(
                        p,
                        {
                            "cookies": [
                                {"name": k, "value": v} for k, v in merged.items() if v
                            ]
                        },
                    )
                    invalidate_auth_cookie_cache(p)
                return []
        except Exception:
            pass

    target_acc = registry.accounts.get(target_id) if target_id else None
    target_cid = target_acc.cookie_id if target_acc else None
    if expected_cookie_id is not None and (
        target_acc is None or (target_cid or "") != expected_cookie_id
    ):
        return []
    anchor = compute_session_anchor(new_cookies)
    if not anchor and target_id:
        t_path = get_auth_path_optional(target_id, require_exists=True)
        if t_path:
            anchor = compute_session_anchor(load_cookies_from_auth_file(t_path))

    updated_ids: list[str] = []
    meta_changed = False

    for acc_id, acc in registry.accounts.items():
        try:
            apath = _safe_account_dir(accounts_dir, acc_id) / "auth.json"
        except ValueError:
            continue
        if not apath.is_file():
            continue
        cur_cookies = load_cookies_from_auth_file(apath)
        cur_anchor = compute_session_anchor(cur_cookies)

        is_target = bool(target_id and acc_id == target_id)
        is_same_cid = bool(target_cid and acc.cookie_id == target_cid)
        is_same_anchor = bool(anchor and cur_anchor == anchor)
        if not (is_target or is_same_cid or is_same_anchor):
            continue
        # 带代际的异步回写仅同步同一导入批次，不能覆盖单独重导的兄弟账号。
        if (
            expected_cookie_id is not None
            and (acc.cookie_id or "") != expected_cookie_id
        ):
            continue

        merged = dict(cur_cookies)
        cookie_changed = False
        for k, v in new_cookies.items():
            if v and merged.get(k) != v:
                merged[k] = v
                cookie_changed = True

        if cookie_changed:
            _atomic_write_json(
                apath,
                {"cookies": [{"name": k, "value": v} for k, v in merged.items() if v]},
            )
            invalidate_auth_cookie_cache(apath)
            updated_ids.append(acc_id)

        if rotated_at is not None and acc.last_rotated_at != rotated_at:
            acc.last_rotated_at = rotated_at
            meta_path = apath.parent / "meta.json"
            if meta_path.exists():
                _atomic_write_json(meta_path, acc.to_dict())
                invalidate_meta_cache(meta_path)
            meta_changed = True

    if meta_changed:
        save_registry(registry)
    return updated_ids
