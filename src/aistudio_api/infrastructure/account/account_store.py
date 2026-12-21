"""账号存储层，管理多 Google 账号的注册表与 Cookie 凭据。"""

from __future__ import annotations

import json
import shutil
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

from aistudio_api.infrastructure.account.account_models import (
    CURRENT_TIER_PROBE_VERSION,
    AccountMeta,
    AccountPreset,
    Registry,
)
from aistudio_api.infrastructure.account.account_paths import (
    _generate_account_id,
    _resolve_accounts_dir,
    _safe_account_dir,
)
from aistudio_api.infrastructure.account.cookie_sync import (
    sync_sibling_cookies_locked,
    update_account_cookies_locked,
)
from aistudio_api.infrastructure.account.preset_store import PresetStoreMixin
from aistudio_api.infrastructure.utils.common import atomic_write_json

__all__ = [
    "AccountStore",
]


def _atomic_write_json(path: Path, data: object) -> None:
    atomic_write_json(path, data, compact=True)


class AccountStore(PresetStoreMixin):
    """账号存储管理器（线程安全单例，支持原子文件替换）。"""

    _instances: ClassVar[dict[Path, AccountStore]] = {}
    _singleton_lock = threading.Lock()
    _initialized: bool = False

    def __new__(cls, accounts_dir: Path | None = None) -> AccountStore:
        resolved_dir = (accounts_dir or _resolve_accounts_dir()).resolve()
        with cls._singleton_lock:
            instance = cls._instances.get(resolved_dir)
            if instance is None:
                instance = super().__new__(cls)
                instance._init_once(resolved_dir)
                cls._instances[resolved_dir] = instance
            return instance

    def __init__(self, accounts_dir: Path | None = None) -> None:
        # Initialization is executed atomically inside __new__ under _singleton_lock.
        pass

    def _init_once(self, resolved_dir: Path) -> None:
        self._accounts_dir = resolved_dir
        self._registry_path = self._accounts_dir / "registry.json"
        self._presets_path = self._accounts_dir / "presets.json"
        self._registry: Registry | None = None
        self._presets: dict[str, AccountPreset] | None = None
        self._lock = threading.RLock()
        self._ensure_dirs()
        self._ensure_default_presets()
        self._initialized = True

    def _ensure_dirs(self) -> None:
        """确保目录存在。"""
        self._accounts_dir.mkdir(parents=True, exist_ok=True)

    def _load_registry(self) -> Registry:
        """加载注册表（线程安全）。"""
        with self._lock:
            if self._registry is not None:
                return self._registry
            if not self._registry_path.exists():
                self._registry = Registry(accounts={})
                return self._registry
            try:
                data = json.loads(self._registry_path.read_text(encoding="utf-8"))
                self._registry = Registry.from_dict(data)
                reconciled = False
                for acc_id, acc in self._registry.accounts.items():
                    account_dir = self._accounts_dir / acc_id
                    meta_path = account_dir / "meta.json"
                    if meta_path.is_file():
                        try:
                            mdata = json.loads(meta_path.read_text(encoding="utf-8"))
                            if isinstance(mdata, dict):
                                if not acc.email and mdata.get("email"):
                                    acc.email = str(mdata["email"])
                                    reconciled = True
                                if (
                                    (not acc.tier or acc.tier == "Free")
                                    and mdata.get("tier")
                                    and mdata.get("tier") != "Free"
                                ):
                                    acc.tier = str(mdata["tier"])
                                    reconciled = True
                        except Exception as meta_exc:
                            from aistudio_api.infrastructure.utils.logger import (
                                get_logger,
                            )

                            get_logger("account_store").debug(
                                "读取账号 %s meta.json 失败: %s", acc_id, meta_exc
                            )
                if self._sync_sibling_cookies_locked(self._registry):
                    reconciled = True
                if reconciled:
                    _atomic_write_json(self._registry_path, self._registry.to_dict())
            except Exception as exc:
                from aistudio_api.infrastructure.utils.logger import get_logger

                get_logger("account_store").error(
                    "读取账号注册表失败 (%s): %s", self._registry_path, exc
                )
                if self._registry is not None:
                    return self._registry
                try:
                    backup_path = self._registry_path.with_suffix(".json.corrupt")
                    shutil.copy2(self._registry_path, backup_path)
                except OSError as backup_exc:
                    get_logger("account_store").debug(
                        "备份损坏注册表失败 (%s): %s",
                        self._registry_path,
                        backup_exc,
                    )
                self._registry = Registry(accounts={})
            return self._registry

    def _save_registry(self, registry: Registry) -> None:
        """保存注册表（线程安全+原子写入）。"""
        with self._lock:
            self._registry = registry
            _atomic_write_json(self._registry_path, registry.to_dict())

    def list_accounts(self) -> list[AccountMeta]:
        """列出所有账号。"""
        with self._lock:
            registry = self._load_registry()
            return list(registry.accounts.values())

    def _find_registered_account(
        self, registry: Registry, account_id: str
    ) -> AccountMeta | None:
        return registry.accounts.get(account_id)

    def get_account(self, account_id: str) -> AccountMeta | None:
        """获取单个账号。"""
        with self._lock:
            registry = self._load_registry()
            return self._find_registered_account(registry, account_id)

    def is_cookie_generation_current(
        self, account_id: str, cookie_id: str | None
    ) -> bool:
        """校验请求捕获的导入代际，防止旧异步结果写回新凭据。"""
        account = self.get_account(account_id)
        return account is not None and (account.cookie_id or "") == (cookie_id or "")

    def get_active_account(self) -> AccountMeta | None:
        """获取当前活跃账号，若未设置或已被禁用则回退到首个可用账号。"""
        with self._lock:
            registry = self._load_registry()
            if (
                registry.active_account_id
                and registry.active_account_id in registry.accounts
            ):
                active = registry.accounts[registry.active_account_id]
                if active.enabled:
                    return active
            if registry.accounts:
                first_enabled = next(
                    (acc for acc in registry.accounts.values() if acc.enabled),
                    None,
                )
                if first_enabled is not None:
                    registry.active_account_id = first_enabled.id
                    self._save_registry(registry)
                    return first_enabled
            return None

    def get_active_auth_path(self) -> Path | None:
        """获取当前活跃账号的 auth.json 路径。"""
        with self._lock:
            account = self.get_active_account()
            if account is None:
                return None
            return self._accounts_dir / account.id / "auth.json"

    def set_active_account(self, account_id: str) -> AccountMeta | None:
        """设置活跃账号，返回账号元数据或 None（如果不存在）。"""
        with self._lock:
            registry = self._load_registry()
            acc = self._find_registered_account(registry, account_id)
            if acc is None:
                return None
            changed = registry.active_account_id != acc.id
            registry.active_account_id = acc.id
            now = datetime.now(UTC).isoformat()
            acc.last_used = now
            if changed:
                self._save_registry(registry)
            return acc

    def save_account(
        self,
        name: str,
        email: str | None,
        storage_state: dict[str, object],
        account_id: str | None = None,
        auth_user: str = "0",
        cookie_id: str | None = None,
        tier: str | None = None,
        tier_checked_at: float | None = None,
        enabled: bool = True,
        group: str = "default",
        notes: str = "",
    ) -> AccountMeta:
        """保存新账号。tier=None 时保留已存在账号的既有订阅等级，显式传入时按新探测/指定值更新。"""
        from aistudio_api.infrastructure.account.benefit_tier import (
            normalize_benefit_tier,
        )
        from aistudio_api.infrastructure.account.credential_cache import (
            invalidate_auth_cookie_cache,
            invalidate_meta_cache,
        )

        with self._lock:
            registry = self._load_registry()
            now = datetime.now(UTC).isoformat()
            created_at = now
            explicit_tier = normalize_benefit_tier(tier) if tier is not None else None
            authoritative_probe = tier_checked_at is not None
            resolved_tier = explicit_tier or "Free"
            resolved_enabled = enabled
            resolved_group = group or "default"
            resolved_notes = notes

            if account_id is None and email:
                for acc in registry.accounts.values():
                    if acc.email == email and acc.auth_user == auth_user:
                        account_id = acc.id
                        created_at = acc.created_at
                        if (
                            explicit_tier is None
                            or (
                                explicit_tier == "Free"
                                and not authoritative_probe
                                and acc.tier != "Free"
                            )
                        ) and acc.tier:
                            resolved_tier = acc.tier
                        elif explicit_tier == "Ultra" and acc.tier == "Ultra_20X":
                            resolved_tier = "Ultra_20X"
                        if resolved_group == "default" and acc.group:
                            resolved_group = acc.group
                        if not resolved_notes and acc.notes:
                            resolved_notes = acc.notes
                        if not acc.enabled and enabled is True:
                            resolved_enabled = acc.enabled
                        break

            if account_id is not None:
                existing = self._find_registered_account(registry, account_id)
                if existing is not None:
                    account_id = existing.id
                    created_at = existing.created_at
                    if (
                        explicit_tier is None
                        or (
                            explicit_tier == "Free"
                            and not authoritative_probe
                            and existing.tier != "Free"
                        )
                    ) and existing.tier:
                        resolved_tier = existing.tier
                    elif explicit_tier == "Ultra" and existing.tier == "Ultra_20X":
                        resolved_tier = "Ultra_20X"
                    if resolved_group == "default" and existing.group:
                        resolved_group = existing.group
                    if not resolved_notes and existing.notes:
                        resolved_notes = existing.notes
                    if not existing.enabled and enabled is True:
                        resolved_enabled = existing.enabled
            else:
                account_id = _generate_account_id()

            account_dir = _safe_account_dir(self._accounts_dir, account_id)
            safe_id = account_dir.name
            existing_meta = registry.accounts.get(safe_id)
            resolved_checked_at = (
                tier_checked_at
                if tier_checked_at is not None
                else (existing_meta.tier_checked_at if existing_meta else None)
            )
            resolved_probe_version = (
                CURRENT_TIER_PROBE_VERSION
                if tier_checked_at is not None
                else (existing_meta.tier_probe_version if existing_meta else 0)
            )
            meta = AccountMeta(
                id=safe_id,
                name=name,
                email=email,
                created_at=created_at,
                last_used=now,
                auth_user=auth_user,
                cookie_id=cookie_id
                or (existing_meta.cookie_id if existing_meta else None),
                tier=resolved_tier,
                tier_checked_at=resolved_checked_at,
                tier_probe_version=resolved_probe_version,
                last_rotated_at=existing_meta.last_rotated_at
                if existing_meta
                else None,
                enabled=resolved_enabled,
                group=resolved_group,
                notes=resolved_notes,
            )
            account_dir.mkdir(parents=True, exist_ok=True)
            auth_file_path = account_dir / "auth.json"
            _atomic_write_json(auth_file_path, storage_state)
            invalidate_auth_cookie_cache(auth_file_path)
            meta_file = account_dir / "meta.json"
            _atomic_write_json(meta_file, meta.to_dict())
            invalidate_meta_cache(meta_file)
            registry.accounts[safe_id] = meta
            if registry.active_account_id is None:
                registry.active_account_id = safe_id
            self._sync_sibling_cookies_locked(registry, preferred_account_id=safe_id)
            self._save_registry(registry)
            return meta

    def delete_account(self, account_id: str) -> bool:
        """删除账号，返回是否成功。"""
        with self._lock:
            registry = self._load_registry()
            acc = self._find_registered_account(registry, account_id)
            if acc is None:
                return False
            safe_id = acc.id
            # 删除目录
            account_dir = _safe_account_dir(self._accounts_dir, safe_id)
            if account_dir.is_dir():
                shutil.rmtree(account_dir, ignore_errors=True)
            # 从注册表移除
            del registry.accounts[safe_id]
            if registry.active_account_id == safe_id:
                first_enabled = next(
                    (a.id for a in registry.accounts.values() if a.enabled),
                    None,
                )
                registry.active_account_id = first_enabled
            self._save_registry(registry)
            return True

    def _write_meta_and_invalidate(self, acc: AccountMeta) -> None:
        account_dir = _safe_account_dir(self._accounts_dir, acc.id)
        meta_path = account_dir / "meta.json"
        if meta_path.exists():
            _atomic_write_json(meta_path, acc.to_dict())
            from aistudio_api.infrastructure.account.credential_cache import (
                invalidate_meta_cache,
            )

            invalidate_meta_cache(meta_path)

    def update_account(self, account_id: str, name: str) -> AccountMeta | None:
        """更新账号名称。"""
        with self._lock:
            registry = self._load_registry()
            acc = self._find_registered_account(registry, account_id)
            if acc is None:
                return None
            acc.name = name
            self._write_meta_and_invalidate(acc)
            self._save_registry(registry)
            return acc

    def update_account_email(self, account_id: str, email: str) -> bool:
        """更新账号的登录邮箱，并持久化 meta.json 与 registry.json。"""
        with self._lock:
            registry = self._load_registry()
            acc = self._find_registered_account(registry, account_id)
            if acc is None or acc.email == email:
                return False
            acc.email = email
            self._write_meta_and_invalidate(acc)
            self._save_registry(registry)
            return True

    def update_account_tier(
        self, account_id: str, tier: str, checked_at: float | None = None
    ) -> bool:
        """更新账号的订阅权益等级 (Free / Pro / Ultra / Ultra_20X / Plus)，并持久化 meta.json 与 registry.json。"""
        from aistudio_api.infrastructure.account.benefit_tier import (
            normalize_benefit_tier,
        )

        with self._lock:
            registry = self._load_registry()
            acc = self._find_registered_account(registry, account_id)
            if acc is None:
                return False
            clean_tier = normalize_benefit_tier(tier)
            changed = acc.tier != clean_tier
            acc.tier = clean_tier
            if checked_at is not None:
                acc.tier_checked_at = checked_at
                acc.tier_probe_version = CURRENT_TIER_PROBE_VERSION
            self._write_meta_and_invalidate(acc)
            self._save_registry(registry)
            return changed

    def _sync_sibling_cookies_locked(
        self, registry: Registry, preferred_account_id: str | None = None
    ) -> bool:
        """同步共享同一浏览器会话 (SAPISID / SID) 的多登兄弟账号 (u/0..u/N) 的滚动 Cookie。"""
        return sync_sibling_cookies_locked(
            self._accounts_dir, registry, preferred_account_id=preferred_account_id
        )

    def update_account_cookies(
        self,
        account_id: str | None = None,
        *,
        auth_file: str | Path | None = None,
        new_cookies: dict[str, str],
        rotated_at: float | None = None,
        expected_cookie_id: str | None = None,
    ) -> list[str]:
        """将更新后的 Cookie 写回目标账号及其同源多登兄弟账号 (u/0..u/N) 的 auth.json。"""
        if not new_cookies:
            return []

        with self._lock:
            return self._update_account_cookies_locked(
                account_id=account_id,
                auth_file=auth_file,
                new_cookies=new_cookies,
                rotated_at=rotated_at,
                expected_cookie_id=expected_cookie_id,
            )

    def _update_account_cookies_locked(
        self,
        account_id: str | None = None,
        *,
        auth_file: str | Path | None = None,
        new_cookies: dict[str, str],
        rotated_at: float | None = None,
        expected_cookie_id: str | None = None,
    ) -> list[str]:
        registry = self._load_registry()
        return update_account_cookies_locked(
            self._accounts_dir,
            registry,
            self.get_auth_path_optional,
            self._save_registry,
            account_id=account_id,
            auth_file=auth_file,
            new_cookies=new_cookies,
            rotated_at=rotated_at,
            expected_cookie_id=expected_cookie_id,
        )

    def get_auth_path(self, account_id: str) -> Path | None:
        """获取指定账号的 auth.json 路径。"""
        return self.get_auth_path_optional(account_id, require_exists=True)

    def get_auth_path_optional(
        self, account_id: str, *, require_exists: bool = False
    ) -> Path | None:
        """获取指定账号的 auth.json 路径，可选是否要求文件已存在。"""
        with self._lock:
            registry = self._load_registry()
            acc = self._find_registered_account(registry, account_id)
            if acc is None:
                return None
            path = _safe_account_dir(self._accounts_dir, acc.id) / "auth.json"
            if require_exists and not path.exists():
                return None
            return path

    def toggle_account_enabled(
        self, account_id: str, enabled: bool | None = None
    ) -> AccountMeta | None:
        """切换账号的启用/禁用状态。若未指定 enabled 则取反。"""
        with self._lock:
            registry = self._load_registry()
            acc = self._find_registered_account(registry, account_id)
            if acc is None:
                return None
            acc.enabled = not acc.enabled if enabled is None else bool(enabled)
            self._write_meta_and_invalidate(acc)
            self._save_registry(registry)
            return acc

    def update_account_group(self, account_id: str, group: str) -> AccountMeta | None:
        """更新账号所属业务分组。"""
        with self._lock:
            registry = self._load_registry()
            acc = self._find_registered_account(registry, account_id)
            if acc is None:
                return None
            clean_group = str(group or "default").strip() or "default"
            acc.group = clean_group
            self._write_meta_and_invalidate(acc)
            self._save_registry(registry)
            return acc

    def update_account_notes(self, account_id: str, notes: str) -> AccountMeta | None:
        """更新账号运维备注信息。"""
        with self._lock:
            registry = self._load_registry()
            acc = self._find_registered_account(registry, account_id)
            if acc is None:
                return None
            acc.notes = str(notes or "")
            self._write_meta_and_invalidate(acc)
            self._save_registry(registry)
            return acc

    def list_groups(self) -> list[str]:
        """获取当前所有账号中存在的不重复分组列表。"""
        with self._lock:
            registry = self._load_registry()
            groups = {acc.group for acc in registry.accounts.values() if acc.group}
            if "default" not in groups:
                groups.add("default")
            return sorted(groups)

    def batch_toggle_group(self, group: str, enabled: bool) -> list[AccountMeta]:
        """按分组批量启用或禁用账号。"""
        with self._lock:
            registry = self._load_registry()
            modified: list[AccountMeta] = []
            for acc in registry.accounts.values():
                if acc.group == group:
                    acc.enabled = enabled
                    account_dir = _safe_account_dir(self._accounts_dir, acc.id)
                    meta_path = account_dir / "meta.json"
                    if meta_path.exists():
                        _atomic_write_json(meta_path, acc.to_dict())
                    modified.append(acc)
            if modified:
                self._save_registry(registry)
            return modified
