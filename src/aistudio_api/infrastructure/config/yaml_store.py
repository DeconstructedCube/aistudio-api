"""Thread-safe YAML configuration repository for config.yaml."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from pathlib import Path

import yaml

from aistudio_api.config import resolve_config_file
from aistudio_api.infrastructure.utils.common import atomic_write_text

from .api_key_store import (
    add_configured_api_key,
    delete_configured_api_key,
    get_configured_api_key_items,
    get_configured_api_keys,
    update_configured_api_key_name,
)
from .config_validator import validate_config_sections
from .defaults import default_config, get_default_config_sections
from .tier_quota_resolver import (
    TierQuotaLimits,
    resolve_tier_quota,
    resolve_tier_quota_limits,
)

__all__ = [
    "TierQuotaLimits",
    "add_configured_api_key",
    "config_mtime_ns",
    "delete_configured_api_key",
    "get_configured_api_key_items",
    "get_configured_api_keys",
    "get_configured_logging_settings",
    "get_configured_paid_model_rules",
    "get_configured_presets",
    "get_configured_rotator_settings",
    "get_configured_tier_quotas",
    "get_default_config_sections",
    "invalidate_config_cache",
    "load_yaml_config",
    "read_raw_yaml_text",
    "register_cache_invalidation_hook",
    "resolve_tier_quota",
    "resolve_tier_quota_limits",
    "save_raw_yaml_text",
    "update_configured_api_key_name",
    "update_configured_logging_settings",
    "validate_config_sections",
]

_CONFIG_LOCK = threading.RLock()
_CONFIG_CACHE: dict[str, tuple[int, dict[str, object]]] = {}
_API_KEYS_CACHE: dict[str, tuple[int, frozenset[str], list[dict[str, str]]]] = {}
_INVALIDATION_HOOKS: list[Callable[[], None]] = []


def register_cache_invalidation_hook(hook: Callable[[], None]) -> None:
    with _CONFIG_LOCK:
        if hook not in _INVALIDATION_HOOKS:
            _INVALIDATION_HOOKS.append(hook)


def config_mtime_ns(config_path: Path) -> int:
    try:
        return config_path.stat().st_mtime_ns if config_path.exists() else 0
    except OSError:
        return 0


def invalidate_config_cache() -> None:
    """Clear in-memory configuration and API keys cache."""
    with _CONFIG_LOCK:
        _CONFIG_CACHE.clear()
        _API_KEYS_CACHE.clear()
        for hook in _INVALIDATION_HOOKS:
            hook()


def load_yaml_config(config_path: Path) -> dict[str, object]:
    if not config_path.exists():
        return default_config()

    path_key = str(config_path.resolve())
    with _CONFIG_LOCK:
        mtime = config_mtime_ns(config_path)
        cached = _CONFIG_CACHE.get(path_key)
        if cached is not None and cached[0] == mtime:
            return cached[1]

        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        if not isinstance(loaded, dict):
            loaded = {}
        def_config = default_config()
        merged: dict[str, object] = dict(def_config)
        merged.update(loaded)
        for section_key in ("model_defaults", "logging"):
            def_sec = def_config.get(section_key)
            load_sec = loaded.get(section_key)
            if isinstance(def_sec, dict) and isinstance(load_sec, dict):
                sec_merged = dict(def_sec)
                sec_merged.update(load_sec)
                merged[section_key] = sec_merged
        def_rot = def_config.get("rotator")
        load_rot = loaded.get("rotator")
        if isinstance(def_rot, dict) and isinstance(load_rot, dict):
            rot_merged = dict(def_rot)
            rot_merged.update(load_rot)
            for sub_key in ("tier_weights", "cooldowns"):
                def_sub = def_rot.get(sub_key)
                load_sub = load_rot.get(sub_key)
                if isinstance(def_sub, dict):
                    sub_merged = dict(def_sub)
                    if isinstance(load_sub, dict):
                        sub_merged.update(load_sub)
                    rot_merged[sub_key] = sub_merged
            merged["rotator"] = rot_merged
        _CONFIG_CACHE[path_key] = (mtime, merged)
        return merged


def _read_raw_parsed(config_path: Path) -> dict[str, object]:
    content = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    parsed = yaml.safe_load(content) or {}
    return parsed if isinstance(parsed, dict) else {}


def _write_parsed_yaml(config_path: Path, parsed: dict[str, object]) -> None:
    atomic_write_text(
        config_path,
        yaml.dump(parsed, allow_unicode=True, sort_keys=False),
    )
    invalidate_config_cache()


def read_raw_yaml_text(
    config_path: str | os.PathLike[str] | None = None,
) -> str:
    resolved = resolve_config_file(config_path)
    with _CONFIG_LOCK:
        if not resolved.exists():
            return ""
        return resolved.read_text(encoding="utf-8")


def save_raw_yaml_text(
    yaml_content: str,
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object] | None:
    """Parse, validate, atomically persist raw config.yaml text, and invalidate cache."""
    parsed = yaml.safe_load(yaml_content)
    if parsed is not None and not isinstance(parsed, dict):
        raise ValueError("YAML 顶层必须为字典结构")
    if isinstance(parsed, dict):
        validate_config_sections(parsed)
    resolved = resolve_config_file(config_path)
    with _CONFIG_LOCK:
        atomic_write_text(resolved, yaml_content)
        invalidate_config_cache()
    return parsed if isinstance(parsed, dict) else None


def get_configured_logging_settings(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """获取 config.yaml 中配置的 logging 设置。"""
    resolved_path = resolve_config_file(config_path)
    config = load_yaml_config(resolved_path)
    raw_logging = config.get("logging")
    if isinstance(raw_logging, dict):
        return {
            "level": str(raw_logging.get("level") or "INFO").strip().upper(),
            "dump_requests": bool(raw_logging.get("dump_requests", False)),
            "dump_to_file": bool(raw_logging.get("dump_to_file", False)),
            "dump_to_file_configured": "dump_to_file" in raw_logging,
            "dump_dir": str(raw_logging.get("dump_dir") or "").strip(),
        }
    return {
        "level": "INFO",
        "dump_requests": False,
        "dump_to_file": False,
        "dump_to_file_configured": False,
        "dump_dir": "",
    }


def update_configured_logging_settings(
    level: str | None = None,
    dump_requests: bool | None = None,
    dump_to_file: bool | None = None,
    dump_dir: str | None = None,
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """更新 config.yaml 中的 logging 设置并刷新缓存。"""
    resolved_path = resolve_config_file(config_path)
    with _CONFIG_LOCK:
        parsed = _read_raw_parsed(resolved_path)
        raw_logging = parsed.get("logging")
        logging_dict = dict(raw_logging) if isinstance(raw_logging, dict) else {}
        if level is not None:
            logging_dict["level"] = level.strip().upper()
        if dump_requests is not None:
            logging_dict["dump_requests"] = dump_requests
        if dump_to_file is not None:
            logging_dict["dump_to_file"] = dump_to_file
        if dump_dir is not None:
            logging_dict["dump_dir"] = dump_dir

        parsed["logging"] = logging_dict
        _write_parsed_yaml(resolved_path, parsed)
        return logging_dict


def get_configured_tier_quotas(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """获取 config.yaml 中配置的订阅层级软额度规则，若缺失则回退至系统默认配置。"""
    resolved_path = resolve_config_file(config_path)
    config = load_yaml_config(resolved_path)
    raw_quotas = config.get("tier_quotas")
    if isinstance(raw_quotas, dict):
        return raw_quotas
    def_quotas = default_config().get("tier_quotas")
    return def_quotas if isinstance(def_quotas, dict) else {}


def get_configured_presets(
    config_path: str | os.PathLike[str] | None = None,
) -> list[dict[str, object]]:
    """获取 config.yaml 中配置的预设方案列表。"""
    resolved_path = resolve_config_file(config_path)
    config = load_yaml_config(resolved_path)
    raw_presets = config.get("account_presets")
    if isinstance(raw_presets, list):
        return [p for p in raw_presets if isinstance(p, dict)]
    def_presets = default_config().get("account_presets")
    return (
        [p for p in def_presets if isinstance(p, dict)]
        if isinstance(def_presets, list)
        else []
    )


def get_configured_rotator_settings(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """获取 config.yaml 中配置的 rotator 调度策略、打分权重与冷却时间。"""
    resolved_path = resolve_config_file(config_path)
    config = load_yaml_config(resolved_path)
    raw_rotator = config.get("rotator")
    if isinstance(raw_rotator, dict):
        return raw_rotator
    def_rotator = default_config().get("rotator")
    return def_rotator if isinstance(def_rotator, dict) else {}


def get_configured_paid_model_rules(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """获取 config.yaml 中配置的 paid_model_rules 付费模型判定与准入规则。"""
    resolved_path = resolve_config_file(config_path)
    config = load_yaml_config(resolved_path)
    raw_rules = config.get("paid_model_rules")
    if isinstance(raw_rules, dict):
        return raw_rules
    def_rules = default_config().get("paid_model_rules")
    return def_rules if isinstance(def_rules, dict) else {}
