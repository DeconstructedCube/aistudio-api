"""AI Studio benefit tier constants, normalization, and RPC response parsing."""

from __future__ import annotations

import json

from aistudio_api.domain.jspb_utils import normalize_sparse_jspb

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
