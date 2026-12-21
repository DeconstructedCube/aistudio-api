"""Default YAML configuration loader backed by defaults/config.yaml."""

from __future__ import annotations

import copy
from pathlib import Path

import yaml

_DEFAULTS_FILE = Path(__file__).resolve().parents[4] / "defaults" / "config.yaml"
_cached_defaults: dict[str, object] | None = None


def _minimal_fallback_config() -> dict[str, object]:
    ultra_tier_quotas: dict[str, object] = {
        "hydrogen_models": {
            "match": {"contains": ["hydrogen", "helium"]},
            "daily_limit": 200,
        },
        "neon_models": {"match": {"contains": ["neon"]}, "daily_limit": 200},
        "carbon_models": {"match": {"contains": ["carbon"]}, "daily_limit": 200},
        "image_models": {
            "match": {"contains": ["image", "imagen"]},
            "daily_limit": 200,
        },
        "video_models": {"match": {"contains": ["veo"]}, "daily_limit": 50},
        "flash_models": {"match": {"contains": ["flash"]}, "daily_limit": 200},
        "decision_models": {"match": {"contains": ["decision"]}, "daily_limit": 1000},
        "pro_models": {"match": {"contains": ["pro"]}, "daily_limit": 100},
        "default_limit": 200,
    }
    return {
        "logging": {
            "level": "INFO",
            "dump_requests": False,
            "dump_to_file": False,
            "dump_dir": "dumps",
        },
        "model_defaults": {
            "drop_unsupported_params": False,
            "profiles": [],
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
        "paid_model_rules": {},
        "tier_quotas": {
            "Free": {"default_limit": 20},
            "Plus": {"default_limit": 50},
            "Pro": {"default_limit": 50},
            "Ultra": ultra_tier_quotas,
            "Ultra_20X": copy.deepcopy(ultra_tier_quotas),
            "overrides": {},
        },
        "account_presets": [],
    }


def _load_defaults_template() -> dict[str, object]:
    global _cached_defaults
    if _cached_defaults is not None:
        return _cached_defaults
    try:
        if _DEFAULTS_FILE.is_file():
            loaded = yaml.safe_load(_DEFAULTS_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                template = dict(loaded)
                template.pop("api_keys", None)
                logging_sec = template.get("logging")
                if isinstance(logging_sec, dict):
                    logging_sec.setdefault("level", "INFO")
                    logging_sec.setdefault("dump_requests", False)
                    logging_sec["dump_to_file"] = bool(
                        logging_sec.get("dump_to_file", False)
                    )
                    logging_sec.setdefault("dump_dir", "dumps")
                else:
                    template["logging"] = {
                        "level": "INFO",
                        "dump_requests": False,
                        "dump_to_file": False,
                        "dump_dir": "dumps",
                    }
                tier_quotas = template.get("tier_quotas")
                if isinstance(tier_quotas, dict) and isinstance(
                    tier_quotas.get("Ultra"), dict
                ):
                    tier_quotas["Ultra_20X"] = copy.deepcopy(tier_quotas["Ultra"])
                _cached_defaults = template
                return _cached_defaults
    except Exception:
        pass
    _cached_defaults = _minimal_fallback_config()
    return _cached_defaults


def default_config() -> dict[str, object]:
    """Return a fresh deep copy of the built-in default configuration."""
    return copy.deepcopy(_load_defaults_template())


def get_default_config_sections() -> dict[str, object]:
    """返回内置默认配置的核心可配置区块，供前端重置与表单初始化使用。"""
    defaults = default_config()
    return {
        "model_defaults": defaults.get("model_defaults", {}),
        "tier_quotas": defaults.get("tier_quotas", {}),
        "paid_model_rules": defaults.get("paid_model_rules", {}),
        "rotator": defaults.get("rotator", {}),
    }
