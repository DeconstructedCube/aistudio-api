"""Preset persistence, CRUD, snapshot creation, and batch apply mixin for AccountStore."""

from __future__ import annotations

import json
import secrets
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from aistudio_api.infrastructure.account.account_models import AccountPreset, Registry
from aistudio_api.infrastructure.account.account_paths import _safe_account_dir
from aistudio_api.infrastructure.utils.common import atomic_write_json


def _atomic_write_json(path: Path, data: object) -> None:
    atomic_write_json(path, data, compact=True)


def _load_system_presets_from_config() -> list[AccountPreset]:
    """从 config.yaml 读取系统预设方案。"""
    from aistudio_api.infrastructure.config import get_configured_presets

    raw_list = get_configured_presets()
    if not raw_list:
        return []
    now = datetime.now(UTC).isoformat()
    presets = []
    for item in raw_list:
        p = AccountPreset.from_dict(item)
        p.is_system = True
        p.created_at = p.created_at or now
        p.updated_at = now
        presets.append(p)
    return presets


class PresetStoreMixin:
    """Mixin implementing account preset load/save/CRUD/snapshot/apply operations."""

    if TYPE_CHECKING:
        _accounts_dir: Path
        _presets_path: Path
        _presets: dict[str, AccountPreset] | None
        _lock: threading.RLock

        def _load_registry(self) -> Registry: ...
        def _save_registry(self, registry: Registry) -> None: ...

    def _ensure_default_presets(self) -> None:
        if self._presets_path.exists():
            return
        defaults = {p.id: p for p in _load_system_presets_from_config()}
        if defaults:
            self._save_presets(defaults)

    def _load_presets(self) -> dict[str, AccountPreset]:
        with self._lock:
            sys_presets = _load_system_presets_from_config()
            if self._presets is not None:
                for sys_p in sys_presets:
                    if (
                        sys_p.id not in self._presets
                        or self._presets[sys_p.id].is_system
                    ):
                        self._presets[sys_p.id] = sys_p
                return self._presets
            if not self._presets_path.exists():
                defaults = {p.id: p for p in sys_presets}
                if defaults:
                    self._save_presets(defaults)
                self._presets = defaults
                return self._presets
            try:
                raw = json.loads(self._presets_path.read_text(encoding="utf-8"))
                presets: dict[str, AccountPreset] = {}
                if isinstance(raw, dict):
                    for pid, pdata in raw.items():
                        if isinstance(pdata, dict):
                            presets[str(pid)] = AccountPreset.from_dict(pdata)
                for sys_p in sys_presets:
                    if sys_p.id not in presets or presets[sys_p.id].is_system:
                        presets[sys_p.id] = sys_p
                self._presets = presets
            except Exception:
                self._presets = {p.id: p for p in sys_presets}
            return self._presets

    def _save_presets(self, presets: dict[str, AccountPreset]) -> None:
        with self._lock:
            self._presets = presets
            payload = {pid: p.to_dict() for pid, p in presets.items()}
            _atomic_write_json(self._presets_path, payload)

    def list_presets(self) -> list[AccountPreset]:
        """列出所有预设方案。"""
        with self._lock:
            presets = self._load_presets()
            return list(presets.values())

    def get_preset(self, preset_id: str) -> AccountPreset | None:
        """获取单个预设方案。"""
        with self._lock:
            presets = self._load_presets()
            return presets.get(preset_id)

    def save_preset(self, preset: AccountPreset) -> AccountPreset:
        """创建或更新预设方案。"""
        with self._lock:
            presets = self._load_presets()
            now = datetime.now(UTC).isoformat()
            if not preset.created_at:
                preset.created_at = now
            preset.updated_at = now
            presets[preset.id] = preset
            self._save_presets(presets)
            return preset

    def delete_preset(self, preset_id: str) -> bool:
        """删除自定义预设方案（内置方案不可删除）。"""
        with self._lock:
            presets = self._load_presets()
            if preset_id not in presets:
                return False
            if presets[preset_id].is_system:
                raise ValueError("系统内置预设不允许删除")
            del presets[preset_id]
            self._save_presets(presets)
            return True

    def create_snapshot_preset(self, name: str, description: str = "") -> AccountPreset:
        """保存当前所有已启用账号的 ID 列表为预设方案。"""
        with self._lock:
            registry = self._load_registry()
            active_ids = [acc.id for acc in registry.accounts.values() if acc.enabled]
            now = datetime.now(UTC).isoformat()
            pid = f"preset_{secrets.token_hex(4)}"
            preset = AccountPreset(
                id=pid,
                name=name.strip() or "自定义快照方案",
                description=description.strip(),
                action="snapshot",
                account_ids=active_ids,
                is_system=False,
                created_at=now,
                updated_at=now,
            )
            return self.save_preset(preset)

    def apply_preset(
        self, preset_id: str
    ) -> tuple[AccountPreset, list[str], list[str]]:
        """应用预设：根据规则或快照批量更新账号 enabled 状态。"""
        with self._lock:
            preset = self.get_preset(preset_id)
            if preset is None:
                raise ValueError(f"预设方案不存在: {preset_id}")

            registry = self._load_registry()
            enabled_ids: list[str] = []
            disabled_ids: list[str] = []

            for acc in registry.accounts.values():
                should_enable = False
                if preset.action == "enable_all":
                    should_enable = True
                elif preset.action == "disable_all":
                    should_enable = False
                elif preset.action == "snapshot":
                    should_enable = acc.id in preset.account_ids
                elif preset.action == "filter_tier":
                    should_enable = acc.tier in preset.target_tiers
                elif preset.action == "filter_group":
                    should_enable = acc.group in preset.target_groups
                else:
                    should_enable = acc.id in preset.account_ids

                acc.enabled = should_enable
                account_dir = _safe_account_dir(self._accounts_dir, acc.id)
                meta_path = account_dir / "meta.json"
                if meta_path.exists():
                    _atomic_write_json(meta_path, acc.to_dict())

                if should_enable:
                    enabled_ids.append(acc.id)
                else:
                    disabled_ids.append(acc.id)

            # 如果当前活跃账号被禁用了，清除活跃标记以便重新择优激活
            if registry.active_account_id in disabled_ids:
                registry.active_account_id = None

            self._save_registry(registry)
            return preset, enabled_ids, disabled_ids
