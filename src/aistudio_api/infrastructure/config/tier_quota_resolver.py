"""Tier quota resolution logic backed by config.yaml rules."""

from __future__ import annotations

import os
from dataclasses import dataclass

from .model_rules import matches_rule_mapping, normalize_model_name


@dataclass(frozen=True)
class TierQuotaLimits:
    daily_limit: int = 20
    daily_token_limit: int | None = None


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
    from .yaml_store import get_configured_tier_quotas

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
