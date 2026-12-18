"""Thread-safe YAML configuration repository for config.yaml."""

from __future__ import annotations

import os
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import yaml

from aistudio_api.config import resolve_config_file
from aistudio_api.infrastructure.utils.common import atomic_write_text

from .model_rules import matches_rule_mapping, normalize_model_name


@dataclass(frozen=True)
class TierQuotaLimits:
    daily_limit: int = 20
    daily_token_limit: int | None = None


def default_config() -> dict[str, object]:
    return {
        "logging": {
            "level": "INFO",
            "dump_requests": False,
        },
        "model_defaults": {
            "drop_unsupported_params": False,
            "profiles": [
                {
                    "name": "image_models",
                    "match": {"contains": ["image", "imagen"]},
                    "is_image_model": True,
                    "disable_safety_settings": True,
                },
                {
                    "name": "video_models",
                    "match": {
                        "prefixes": ["veo-"],
                        "contains": ["veo", "omni", "video"],
                    },
                    "disable_safety_settings": True,
                },
                {
                    "name": "gemma_models",
                    "match": {"prefixes": ["gemma-"]},
                    "safety_settings": {
                        "Harassment": 5,
                        "Hate": 5,
                        "Sexually Explicit": 5,
                        "Dangerous Content": 5,
                    },
                },
                {
                    "name": "gemini_models",
                    "match": {"prefixes": ["gemini-"]},
                    "safety_settings": {
                        "Harassment": 5,
                        "Hate": 5,
                        "Sexually Explicit": 5,
                        "Dangerous Content": 5,
                    },
                    "drop_unsupported_params": True,
                },
            ],
            "models": {},
        },
        "rotator": {
            "max_retries": 5,
            "strategy": "sticky",
            "stickiness_bonus": 400.0,
            "stickiness_threshold": 0.8,
            "drip_penalty": 500.0,
            "tier_weights": {
                "Free": 0.0,
                "Plus": 0.5,
                "Pro": 1.0,
                "Ultra": 2.0,
                "Ultra_20X": 3.0,
            },
            "cooldowns": {
                "rate_limited_short": 60,
                "rate_limited_drip": 300,
                "rate_limited_drip_extended": 600,
            },
        },
        "paid_model_rules": {
            "ultra_required": {
                "contains": ["veo", "ultra", "omni", "carbon"],
                "required_tiers": ["Ultra", "Ultra_20X"],
            },
            "pro_required": {
                "contains": ["neon", "image", "imagen", "gemini-3.1-pro"],
                "required_tiers": ["Pro", "Ultra", "Ultra_20X"],
            },
        },
        "tier_quotas": {
            "Free": {
                "hydrogen_models": {
                    "match": {"contains": ["hydrogen"]},
                    "daily_limit": 50,
                    "daily_token_limit": 10_000_000,
                },
                "flash_models": {
                    "match": {"contains": ["flash"]},
                    "daily_limit": 50,
                    "daily_token_limit": 5_000_000,
                },
                "decision_models": {
                    "match": {"contains": ["decision"]},
                    "daily_limit": 200,
                },
                "pro_models": {"match": {"contains": ["pro"]}, "daily_limit": 10},
                "default_limit": 20,
            },
            "Plus": {
                "hydrogen_models": {
                    "match": {"contains": ["hydrogen"]},
                    "daily_limit": 50,
                    "daily_token_limit": 10_000_000,
                },
                "flash_models": {
                    "match": {"contains": ["flash"]},
                    "daily_limit": 100,
                    "daily_token_limit": 10_000_000,
                },
                "decision_models": {
                    "match": {"contains": ["decision"]},
                    "daily_limit": 300,
                },
                "pro_models": {"match": {"contains": ["pro"]}, "daily_limit": 30},
                "default_limit": 50,
            },
            "Pro": {
                "hydrogen_models": {
                    "match": {"contains": ["hydrogen"]},
                    "daily_limit": 100,
                    "daily_token_limit": 25_000_000,
                },
                "neon_models": {
                    "match": {"contains": ["neon"]},
                    "daily_limit": 50,
                    "daily_token_limit": 15_000_000,
                },
                "image_models": {
                    "match": {"contains": ["image", "imagen"]},
                    "daily_limit": 50,
                },
                "flash_models": {
                    "match": {"contains": ["flash"]},
                    "daily_limit": 150,
                    "daily_token_limit": 25_000_000,
                },
                "decision_models": {
                    "match": {"contains": ["decision"]},
                    "daily_limit": 500,
                },
                "pro_models": {
                    "match": {"contains": ["pro"]},
                    "daily_limit": 50,
                    "daily_token_limit": 13_000_000,
                },
                "default_limit": 50,
            },
            "Ultra": {
                "hydrogen_models": {
                    "match": {"contains": ["hydrogen"]},
                    "daily_limit": 200,
                },
                "neon_models": {
                    "match": {"contains": ["neon"]},
                    "daily_limit": 200,
                },
                "carbon_models": {
                    "match": {"contains": ["carbon"]},
                    "daily_limit": 200,
                },
                "image_models": {
                    "match": {"contains": ["image", "imagen"]},
                    "daily_limit": 200,
                },
                "video_models": {"match": {"contains": ["veo"]}, "daily_limit": 50},
                "flash_models": {"match": {"contains": ["flash"]}, "daily_limit": 200},
                "decision_models": {
                    "match": {"contains": ["decision"]},
                    "daily_limit": 1000,
                },
                "pro_models": {"match": {"contains": ["pro"]}, "daily_limit": 100},
                "default_limit": 200,
            },
            "Ultra_20X": {
                "hydrogen_models": {
                    "match": {"contains": ["hydrogen"]},
                    "daily_limit": 200,
                },
                "neon_models": {
                    "match": {"contains": ["neon"]},
                    "daily_limit": 200,
                },
                "carbon_models": {
                    "match": {"contains": ["carbon"]},
                    "daily_limit": 200,
                },
                "image_models": {
                    "match": {"contains": ["image", "imagen"]},
                    "daily_limit": 200,
                },
                "video_models": {"match": {"contains": ["veo"]}, "daily_limit": 50},
                "flash_models": {"match": {"contains": ["flash"]}, "daily_limit": 200},
                "decision_models": {
                    "match": {"contains": ["decision"]},
                    "daily_limit": 1000,
                },
                "pro_models": {"match": {"contains": ["pro"]}, "daily_limit": 100},
                "default_limit": 200,
            },
            "overrides": {},
        },
        "account_presets": [
            {
                "id": "preset_all",
                "name": "全部启用 (最大并发)",
                "description": "激活所有可用账号，提供最充沛的并发与负载池",
                "action": "enable_all",
                "is_system": True,
            },
            {
                "id": "preset_paid_only",
                "name": "纯高阶付费池 (Plus/Pro/Ultra)",
                "description": "仅激活具有付费权益的账号，全力保障高阶模型调用",
                "action": "filter_tier",
                "target_tiers": ["Plus", "Pro", "Ultra", "Ultra_20X"],
                "is_system": True,
            },
            {
                "id": "preset_ultra_only",
                "name": "旗舰专属池 (Ultra 独占)",
                "description": "仅激活 Ultra 顶级算力账号，保障最顶尖模型调用",
                "action": "filter_tier",
                "target_tiers": ["Ultra", "Ultra_20X"],
                "is_system": True,
            },
            {
                "id": "preset_free_only",
                "name": "纯免费节能池 (Free)",
                "description": "仅激活 Free 等级账号，用于日常普通模型测试",
                "action": "filter_tier",
                "target_tiers": ["Free"],
                "is_system": True,
            },
            {
                "id": "preset_production",
                "name": "生产专属集群 (Production)",
                "description": "仅激活 group 标记为 production 的核心业务账号",
                "action": "filter_group",
                "target_groups": ["production"],
                "is_system": True,
            },
        ],
    }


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


def _normalize_api_key_entries(raw_keys: object) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    if isinstance(raw_keys, list):
        for k in raw_keys:
            if isinstance(k, dict):
                key_val = str(k.get("key") or "").strip()
                name_val = str(k.get("name") or "API Key").strip()
                created_val = str(k.get("created_at") or "").strip()
                if key_val:
                    items.append(
                        {"key": key_val, "name": name_val, "created_at": created_val}
                    )
            elif isinstance(k, str) and k.strip():
                items.append({"key": k.strip(), "name": "API Key", "created_at": ""})
    elif isinstance(raw_keys, str):
        for line in raw_keys.splitlines():
            for part in line.split(","):
                s = part.strip()
                if s:
                    items.append({"key": s, "name": "API Key", "created_at": ""})
    return items


def get_configured_api_key_items(
    config_path: str | os.PathLike[str] | None = None,
) -> list[dict[str, str]]:
    """获取 config.yaml 中配置的结构化 API Key 列表（含备注名与创建时间）。"""
    resolved_path = resolve_config_file(config_path)
    path_key = str(resolved_path.resolve())
    with _CONFIG_LOCK:
        mtime = config_mtime_ns(resolved_path)
        cached = _API_KEYS_CACHE.get(path_key)
        if cached is not None and cached[0] == mtime:
            return list(cached[2])

        config = load_yaml_config(resolved_path)
        items = _normalize_api_key_entries(config.get("api_keys"))
        keys_set = frozenset(item["key"] for item in items if item.get("key"))
        _API_KEYS_CACHE[path_key] = (mtime, keys_set, items)
        return list(items)


def get_configured_api_keys(
    config_path: str | os.PathLike[str] | None = None,
) -> frozenset[str]:
    """获取 config.yaml 中配置的所有有效 API Key 集合。"""
    resolved_path = resolve_config_file(config_path)
    path_key = str(resolved_path.resolve())
    with _CONFIG_LOCK:
        mtime = config_mtime_ns(resolved_path)
        cached = _API_KEYS_CACHE.get(path_key)
        if cached is not None and cached[0] == mtime:
            return cached[1]
        items = get_configured_api_key_items(config_path)
        return frozenset(item["key"] for item in items if item.get("key"))


def add_configured_api_key(
    *,
    name: str,
    key: str | None = None,
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """Thread-safely append a new API key entry to config.yaml. Raises ValueError on duplicate."""
    resolved = resolve_config_file(config_path)
    new_key = (
        key.strip() if key and key.strip() else f"sk-aistudio-{secrets.token_hex(16)}"
    )
    created_at = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    clean_name = name.strip() if name.strip() else "API Key"

    with _CONFIG_LOCK:
        parsed = _read_raw_parsed(resolved)
        existing_items = _normalize_api_key_entries(parsed.get("api_keys"))
        if any(item["key"] == new_key for item in existing_items):
            raise ValueError("该 API Key 已存在")
        new_entry = {"name": clean_name, "key": new_key, "created_at": created_at}
        existing_items.append(new_entry)
        parsed["api_keys"] = existing_items
        _write_parsed_yaml(resolved, parsed)
        return new_entry


def delete_configured_api_key(
    key_value: str,
    config_path: str | os.PathLike[str] | None = None,
) -> bool:
    """Thread-safely remove an API key from config.yaml."""
    resolved = resolve_config_file(config_path)
    with _CONFIG_LOCK:
        if not resolved.exists():
            return False
        parsed = _read_raw_parsed(resolved)
        existing_items = _normalize_api_key_entries(parsed.get("api_keys"))
        new_list = [item for item in existing_items if item["key"] != key_value]
        if len(new_list) == len(existing_items):
            return False
        parsed["api_keys"] = new_list
        _write_parsed_yaml(resolved, parsed)
        return True


def update_configured_api_key_name(
    key_value: str,
    new_name: str,
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, str] | None:
    """Thread-safely update the note/name of an API key in config.yaml."""
    resolved = resolve_config_file(config_path)
    clean_name = new_name.strip() if new_name.strip() else "API Key"
    with _CONFIG_LOCK:
        if not resolved.exists():
            return None
        parsed = _read_raw_parsed(resolved)
        existing_items = _normalize_api_key_entries(parsed.get("api_keys"))
        updated_item: dict[str, str] | None = None
        for item in existing_items:
            if item["key"] == key_value:
                item["name"] = clean_name
                updated_item = dict(item)
                break
        if updated_item is None:
            return None
        parsed["api_keys"] = existing_items
        _write_parsed_yaml(resolved, parsed)
        return updated_item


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


def _parse_positive_int(raw: object, fallback: int) -> int:
    if isinstance(raw, bool):
        return fallback
    try:
        val = int(str(raw))
        return val if val > 0 else fallback
    except (ValueError, TypeError):
        return fallback


def _parse_optional_positive_int(
    raw: object, fallback: int | None = None
) -> int | None:
    if raw is None or isinstance(raw, bool):
        return fallback
    try:
        val = int(str(raw))
        return val if val > 0 else fallback
    except (ValueError, TypeError):
        return fallback


def resolve_tier_quota_limits(
    tier: str | None,
    model: str | None,
    config_path: str | os.PathLike[str] | None = None,
) -> TierQuotaLimits:
    """计算指定账号层级在目标模型上的每日请求次数与 Token 软额度限制。"""
    normalized_model = normalize_model_name(model) if model else ""
    quotas = get_configured_tier_quotas(config_path)

    clean_tier = (tier or "Free").strip()
    if clean_tier not in quotas or clean_tier == "overrides":
        matched_key = next(
            (k for k in quotas if k != "overrides" and k.lower() == clean_tier.lower()),
            None,
        )
        if matched_key:
            clean_tier = matched_key
        elif "Free" in quotas:
            clean_tier = "Free"
        else:
            clean_tier = next((k for k in quotas if k != "overrides"), "Free")

    tier_rules = quotas.get(clean_tier)
    base_limits = TierQuotaLimits(daily_limit=20, daily_token_limit=None)
    if isinstance(tier_rules, dict):
        default_limit = _parse_positive_int(tier_rules.get("default_limit"), 20)
        default_token_limit = _parse_optional_positive_int(
            tier_rules.get("default_token_limit")
        )
        base_limits = TierQuotaLimits(
            daily_limit=default_limit,
            daily_token_limit=default_token_limit,
        )
        if normalized_model:
            for rule_key, rule_data in tier_rules.items():
                if rule_key in (
                    "default_limit",
                    "default_token_limit",
                ) or not isinstance(rule_data, dict):
                    continue
                raw_match = rule_data.get("match")
                if isinstance(raw_match, dict) and matches_rule_mapping(
                    normalized_model, raw_match
                ):
                    rule_daily = _parse_positive_int(
                        rule_data.get("daily_limit"), default_limit
                    )
                    rule_token = (
                        _parse_optional_positive_int(rule_data.get("daily_token_limit"))
                        if "daily_token_limit" in rule_data
                        else default_token_limit
                    )
                    base_limits = TierQuotaLimits(
                        daily_limit=rule_daily,
                        daily_token_limit=rule_token,
                    )
                    break

    raw_overrides = quotas.get("overrides")
    if normalized_model and isinstance(raw_overrides, dict):
        for m_key, val in raw_overrides.items():
            if normalize_model_name(str(m_key)) == normalized_model:
                if isinstance(val, dict):
                    ov_daily = (
                        _parse_positive_int(
                            val.get("daily_limit"), base_limits.daily_limit
                        )
                        if "daily_limit" in val
                        else base_limits.daily_limit
                    )
                    ov_token = (
                        _parse_optional_positive_int(val.get("daily_token_limit"))
                        if "daily_token_limit" in val
                        else base_limits.daily_token_limit
                    )
                    return TierQuotaLimits(
                        daily_limit=ov_daily,
                        daily_token_limit=ov_token,
                    )
                ov_scalar = _parse_optional_positive_int(val)
                if ov_scalar is not None:
                    return TierQuotaLimits(
                        daily_limit=ov_scalar,
                        daily_token_limit=base_limits.daily_token_limit,
                    )

    return base_limits


def resolve_tier_quota(
    tier: str | None,
    model: str | None,
    config_path: str | os.PathLike[str] | None = None,
) -> int:
    """计算指定账号层级在目标模型上的每日软额度限制。"""
    return resolve_tier_quota_limits(tier, model, config_path=config_path).daily_limit


def get_default_config_sections() -> dict[str, object]:
    """返回内置默认配置的核心可配置区块，供前端重置与表单初始化使用。"""
    defaults = default_config()
    return {
        "model_defaults": defaults.get("model_defaults", {}),
        "tier_quotas": defaults.get("tier_quotas", {}),
        "paid_model_rules": defaults.get("paid_model_rules", {}),
        "rotator": defaults.get("rotator", {}),
    }


def validate_config_sections(parsed: dict[str, object]) -> None:
    """校验关键配置段结构合法性，防止非法数值或类型写入 config.yaml。"""

    def _is_pos_int(v: object) -> bool:
        return isinstance(v, int) and not isinstance(v, bool) and v > 0

    def _is_nonneg_num(v: object) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0

    if "tier_quotas" in parsed and parsed["tier_quotas"] is not None:
        tq = parsed["tier_quotas"]
        if not isinstance(tq, dict):
            raise ValueError("tier_quotas 必须是字典结构")
        for tier_key, tier_val in tq.items():
            if tier_key == "overrides":
                if tier_val is None:
                    continue
                if not isinstance(tier_val, dict):
                    raise ValueError("tier_quotas.overrides 必须是字典结构")
                for ov_k, ov_v in tier_val.items():
                    if isinstance(ov_v, dict):
                        if (
                            "daily_limit" in ov_v
                            and ov_v["daily_limit"] is not None
                            and not _is_pos_int(ov_v["daily_limit"])
                        ):
                            raise ValueError(
                                f"tier_quotas.overrides.{ov_k}.daily_limit 必须是正整数"
                            )
                        if (
                            "daily_token_limit" in ov_v
                            and ov_v["daily_token_limit"] is not None
                            and not _is_pos_int(ov_v["daily_token_limit"])
                        ):
                            raise ValueError(
                                f"tier_quotas.overrides.{ov_k}.daily_token_limit 必须是正整数或 null"
                            )
                    elif not _is_pos_int(ov_v):
                        raise ValueError(
                            f"tier_quotas.overrides.{ov_k} 必须是正整数或包含 daily_limit 的对象"
                        )
                continue
            if not isinstance(tier_val, dict):
                raise ValueError(f"tier_quotas.{tier_key} 必须是字典结构")
            if (
                "default_limit" in tier_val
                and tier_val["default_limit"] is not None
                and not _is_pos_int(tier_val["default_limit"])
            ):
                raise ValueError(f"tier_quotas.{tier_key}.default_limit 必须是正整数")
            if (
                "default_token_limit" in tier_val
                and tier_val["default_token_limit"] is not None
                and not _is_pos_int(tier_val["default_token_limit"])
            ):
                raise ValueError(
                    f"tier_quotas.{tier_key}.default_token_limit 必须是正整数或 null"
                )
            for rule_key, rule_val in tier_val.items():
                if rule_key in ("default_limit", "default_token_limit"):
                    continue
                if not isinstance(rule_val, dict):
                    raise ValueError(
                        f"tier_quotas.{tier_key}.{rule_key} 必须是规则对象"
                    )
                if "daily_limit" in rule_val and not _is_pos_int(
                    rule_val["daily_limit"]
                ):
                    raise ValueError(
                        f"tier_quotas.{tier_key}.{rule_key}.daily_limit 必须是正整数"
                    )
                if (
                    "daily_token_limit" in rule_val
                    and rule_val["daily_token_limit"] is not None
                    and not _is_pos_int(rule_val["daily_token_limit"])
                ):
                    raise ValueError(
                        f"tier_quotas.{tier_key}.{rule_key}.daily_token_limit 必须是正整数或 null"
                    )

    if "paid_model_rules" in parsed and parsed["paid_model_rules"] is not None:
        pmr = parsed["paid_model_rules"]
        if not isinstance(pmr, dict):
            raise ValueError("paid_model_rules 必须是字典结构")
        for r_key, r_val in pmr.items():
            if not isinstance(r_val, dict):
                raise ValueError(f"paid_model_rules.{r_key} 必须是字典结构")
            req_tiers = r_val.get("required_tiers")
            if not isinstance(req_tiers, list) or not all(
                isinstance(t, str) and t.strip() for t in req_tiers
            ):
                raise ValueError(
                    f"paid_model_rules.{r_key}.required_tiers 必须是非空字符串列表"
                )

    if "rotator" in parsed and parsed["rotator"] is not None:
        rot = parsed["rotator"]
        if not isinstance(rot, dict):
            raise ValueError("rotator 必须是字典结构")
        for num_field in (
            "max_retries",
            "stickiness_bonus",
            "stickiness_threshold",
            "drip_penalty",
        ):
            if num_field in rot and not _is_nonneg_num(rot[num_field]):
                raise ValueError(f"rotator.{num_field} 必须是非负数字")
        if "stickiness_threshold" in rot:
            thresh = float(str(rot["stickiness_threshold"]))
            if thresh > 1.0:
                raise ValueError("rotator.stickiness_threshold 必须在 0.0 ~ 1.0 之间")
        if "tier_weights" in rot:
            tw = rot["tier_weights"]
            if not isinstance(tw, dict) or not all(
                isinstance(v, (int, float)) and not isinstance(v, bool)
                for v in tw.values()
            ):
                raise ValueError("rotator.tier_weights 必须是数字映射字典")
        if "cooldowns" in rot:
            cds = rot["cooldowns"]
            if not isinstance(cds, dict) or not all(
                _is_nonneg_num(v) for v in cds.values()
            ):
                raise ValueError("rotator.cooldowns 必须是非负数字映射字典")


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
