"""Candidate eligibility filtering, quota metrics, and scoring helpers."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from aistudio_api.application.rotator_stats import AccountModelDailyStats, AccountStats
from aistudio_api.infrastructure.config import (
    get_configured_rotator_settings,
    resolve_tier_quota_limits,
)

if TYPE_CHECKING:
    from aistudio_api.infrastructure.account.account_models import AccountMeta


def build_model_quota_metrics(
    tier: str,
    model_key: str,
    m_stats: AccountModelDailyStats,
    now: float | None = None,
) -> dict[str, object]:
    """Compute normalized quota usage percentages and cooldown snapshot for one account+model."""
    ts = now if now is not None else time.time()
    limits = resolve_tier_quota_limits(tier, model_key)
    quota = limits.daily_limit
    token_quota = limits.daily_token_limit
    req_pct = round((m_stats.requests / max(1, quota)) * 100, 1)
    tok_pct = (
        round((m_stats.total_tokens / token_quota) * 100, 1)
        if token_quota and token_quota > 0
        else 0.0
    )
    used_pct = max(req_pct, tok_pct)
    rem_cd = (
        max(0, int(m_stats.cooldown_until - ts)) if m_stats.cooldown_until > ts else 0
    )
    return {
        "configured_quota": quota,
        "configured_token_quota": token_quota,
        "quota_used_percent": used_pct,
        "token_quota_used_percent": tok_pct,
        "cooldown_remaining": rem_cd,
        "cooldown_until": (
            datetime.fromtimestamp(m_stats.cooldown_until, tz=UTC).isoformat()
            if rem_cd > 0
            else None
        ),
    }


def get_eligible_candidates(
    accounts: list[AccountMeta],
    stats_map: dict[str, AccountStats],
    model: str | None = None,
    required_tiers: tuple[str, ...] | list[str] | None = None,
    active_groups: tuple[str, ...] | list[str] | None = None,
) -> list[tuple[AccountMeta, AccountStats]]:
    """过滤可用账号候选（使能开关、登录态、分组、订阅准入、429 冷却）。"""
    candidates: list[tuple[AccountMeta, AccountStats]] = []

    from aistudio_api.infrastructure.account.benefit_tier import (
        normalize_benefit_tier,
    )

    allowed_tier_keys = (
        {normalize_benefit_tier(t).lower() for t in required_tiers}
        if required_tiers
        else set()
    )
    for account in accounts:
        # 1. 主开关门禁
        if not account.enabled:
            continue
        # 2. 业务分组过滤
        if active_groups and account.group not in active_groups:
            continue
        # 3. 目标模型显式要求订阅过滤 (如 Pro/Ultra 抢切)
        if (
            allowed_tier_keys
            and normalize_benefit_tier(account.tier).lower() not in allowed_tier_keys
        ):
            continue
        stats = stats_map.setdefault(account.id, AccountStats(account_id=account.id))
        # 4. 登录态与真 429 冷却检查
        if not stats.is_available(model):
            continue

        candidates.append((account, stats))

    # 5. 上游模型能力要求过滤 (如果未传 required_tiers，按模型自身付费规则与 accessModes 过滤)
    if model and candidates and not required_tiers:
        try:
            from aistudio_api.infrastructure.gateway.model_discovery import (
                model_discovery,
            )

            tier_matched = [
                (acc, st)
                for acc, st in candidates
                if model_discovery.is_model_allowed_for_tier(
                    model, getattr(acc, "tier", "Free")
                )
            ]
            if tier_matched or model_discovery.is_paid_model(model):
                return tier_matched
        except Exception:
            pass

    return candidates


def candidate_exhaustion_rate(
    account: AccountMeta,
    stats: AccountStats,
    model: str | None,
) -> float:
    limits = resolve_tier_quota_limits(account.tier, model)
    m_stats = stats.get_model_daily(model)
    req_exhaustion = m_stats.requests / max(1, limits.daily_limit)
    tok_exhaustion = (
        (m_stats.total_tokens / limits.daily_token_limit)
        if limits.daily_token_limit and limits.daily_token_limit > 0
        else 0.0
    )
    return max(req_exhaustion, tok_exhaustion)


def score_candidate(
    account: AccountMeta,
    stats: AccountStats,
    model: str | None,
    current_account_id: str | None,
    *,
    inflight_count: int = 0,
    has_under_threshold_alt: bool = True,
    rot_cfg: dict[str, object] | None = None,
) -> float:
    """评估候选账号权重，综合考虑配额使用率、订阅层级、错误历史与空闲时间，选择成本最低的可用账号。"""
    m_stats = stats.get_model_daily(model)
    req_today = m_stats.requests

    # 1. 配额消耗比 (请求次数与 Token 数取最大消耗比，超额不禁用，仅增加成本分)
    exhaustion_rate = candidate_exhaustion_rate(account, stats, model)
    # 2. 调度配置与加权读取 (严格由 config.yaml 驱动，禁止硬编码与 fallback)
    if rot_cfg is None:
        rot_cfg = get_configured_rotator_settings()
    raw_weights = rot_cfg["tier_weights"]
    if not isinstance(raw_weights, dict):
        raise RuntimeError("rotator 配置缺少 tier_weights 配置块")
    tier_clean = (account.tier or "Free").strip()
    matched_weight = None
    for k, v in raw_weights.items():
        if str(k).lower() == tier_clean.lower():
            matched_weight = float(str(v))
            break
    if matched_weight is None:
        matched_weight = float(str(raw_weights.get("Free", 0.0)))
    tier_weight = matched_weight

    strategy = str(rot_cfg.get("strategy") or "sticky").strip().lower()
    bonus_val = float(str(rot_cfg["stickiness_bonus"]))
    stick_threshold = float(str(rot_cfg["stickiness_threshold"]))
    drip_val = float(str(rot_cfg["drip_penalty"]))

    # 3. 黏性奖励：若启用 sticky 策略且当前账号为活跃账号，在未达阈值或全员均已超阈值时给予减分奖励
    keep_sticky = (
        strategy == "sticky"
        and account.id == current_account_id
        and (exhaustion_rate < stick_threshold or not has_under_threshold_alt)
    )
    stickiness_bonus = -bonus_val if keep_sticky else 0.0
    drip_penalty = drip_val if m_stats.drip_mode else 0.0

    # 5. 错误与空闲时间
    now = time.time()
    idle_minutes = max(0.0, (now - stats.last_used) / 60.0)

    # 综合成本分：得分越低越优先选派
    inflight_penalty = inflight_count * 25.0
    return (
        (exhaustion_rate * 1000.0)
        + (tier_weight * 150.0)
        + (req_today * 5.0)
        + (stats.auth_errors * 200.0)
        + (m_stats.errors * 20.0)
        + inflight_penalty
        + drip_penalty
        + stickiness_bonus
        - min(100.0, idle_minutes * 0.5)
    )
