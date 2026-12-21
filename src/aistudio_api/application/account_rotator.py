"""Account rotation and sticky dispatch for multi-account management."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from aistudio_api.application.rotator_scoring import (
    build_model_quota_metrics,
    candidate_exhaustion_rate,
    get_eligible_candidates,
    score_candidate,
)
from aistudio_api.application.rotator_stats import (
    AccountModelDailyStats,
    AccountStats,
    get_pacific_date_key,
    normalize_model_key,
)
from aistudio_api.application.rotator_store import (
    load_state_into,
    snapshot_state_payload,
    write_state_file,
)
from aistudio_api.config import resolve_rotator_state_file, settings
from aistudio_api.domain.errors import QuotaErrorInfo
from aistudio_api.infrastructure.config import get_configured_rotator_settings
from aistudio_api.infrastructure.utils.debounced_writer import DebouncedJsonWriter
from aistudio_api.infrastructure.utils.logger import get_logger

if TYPE_CHECKING:
    from aistudio_api.infrastructure.account.account_models import AccountMeta
    from aistudio_api.infrastructure.account.account_store import AccountStore

logger = get_logger("rotator")

__all__ = [
    "AccountRotator",
    "init_rotator",
]


class AccountRotator:
    """账号调度管理器。

    核心流程：
    1. 候选过滤（使能开关、登录态、分组、订阅要求、429 冷却）；
    2. 基于配额消耗比与订阅保护的打分择优；
    3. 业务分组与方案预设。
    """

    def __init__(self, account_store: AccountStore) -> None:
        self._store = account_store
        self._stats: dict[str, AccountStats] = {}
        self._lock = asyncio.Lock()
        self._writer = DebouncedJsonWriter(min_interval=5.0)
        self._dispatch_seq: int = 0
        self._last_dispatch_seq: dict[str, int] = {}
        self._inflight_counts: dict[str, int] = {}
        self._observed_limits: dict[str, dict[str, object]] = {}
        self.load_state()
        self.cleanup_ghost_accounts()
        for account in self._store.list_accounts():
            if account.id not in self._stats:
                self._stats[account.id] = AccountStats(account_id=account.id)

    def load_state(self) -> None:
        """从持久化文件恢复账号统计状态。"""
        load_state_into(self._stats)

    def _snapshot_state_payload(self) -> dict[str, dict[str, object]]:
        return snapshot_state_payload(self._stats)

    @staticmethod
    def _write_state_file(
        state_file: Path, payload: dict[str, dict[str, object]]
    ) -> bool:
        return write_state_file(state_file, payload)

    @property
    def _save_task(self) -> asyncio.Task[None] | None:
        return self._writer.task

    @_save_task.setter
    def _save_task(self, value: asyncio.Task[None] | None) -> None:
        self._writer.task = value

    @property
    def _last_saved_time(self) -> float:
        return self._writer.last_saved_time

    @_last_saved_time.setter
    def _last_saved_time(self, value: float) -> None:
        self._writer.last_saved_time = value

    def save_state(self) -> None:
        """持久化保存账号调度与统计状态。"""
        if not settings.persist_rotator:
            return
        self._writer.flush_sync(
            resolve_rotator_state_file,
            self._snapshot_state_payload,
            self._write_state_file,
        )

    def _schedule_debounced_save(self, delay: float = 2.0) -> None:
        if not settings.persist_rotator:
            return
        self._writer.schedule(
            path_fn=resolve_rotator_state_file,
            snapshot_fn=self._snapshot_state_payload,
            write_fn=self._write_state_file,
            delay=delay,
        )

    def acquire_inflight(self, account_id: str) -> None:
        if account_id:
            self._inflight_counts[account_id] = (
                self._inflight_counts.get(account_id, 0) + 1
            )

    def release_inflight(self, account_id: str) -> None:
        if account_id and account_id in self._inflight_counts:
            rem = self._inflight_counts[account_id] - 1
            if rem <= 0:
                self._inflight_counts.pop(account_id, None)
            else:
                self._inflight_counts[account_id] = rem

    def get_observed_limits(self) -> dict[str, dict[str, object]]:
        return {k: dict(v) for k, v in self._observed_limits.items()}

    def get_account_stats(self, account_id: str) -> AccountStats | None:
        """获取指定账号的统计对象。"""
        stats = self._stats.get(account_id)
        if stats is None and any(
            a.id == account_id for a in self._store.list_accounts()
        ):
            stats = AccountStats(account_id=account_id)
            self._stats[account_id] = stats
        return stats

    def is_account_available(self, account_id: str, model: str | None = None) -> bool:
        """检查指定账号在特定模型下是否可用（遵循使能开关、登录态与真 429 冷却）。"""
        account = self._store.get_account(account_id)
        if not account or not account.enabled:
            return False
        stats = self.get_account_stats(account_id)
        return bool(stats and stats.is_available(model))

    @staticmethod
    def build_model_quota_metrics(
        tier: str,
        model_key: str,
        m_stats: AccountModelDailyStats,
        now: float | None = None,
    ) -> dict[str, object]:
        """Compute normalized quota usage percentages and cooldown snapshot for one account+model."""
        return build_model_quota_metrics(tier, model_key, m_stats, now=now)

    def get_all_stats(self) -> dict[str, dict[str, object]]:
        """获取所有账号的运行透视与配额状态。"""
        result: dict[str, dict[str, object]] = {}
        current_la = get_pacific_date_key()
        now = time.time()

        for account in self._store.list_accounts():
            stats = self._stats.get(account.id, AccountStats(account_id=account.id))
            stats._check_date_reset(current_la)
            tier_str = getattr(account, "tier", "Free") or "Free"

            today_models_data: dict[str, dict[str, object]] = {}
            model_cooldowns_dict: dict[str, int] = {}
            today_total_requests = 0
            today_total_tokens = 0

            for m_key, m_stats in stats.daily_models.items():
                today_total_requests += m_stats.requests
                today_total_tokens += m_stats.total_tokens
                metrics = self.build_model_quota_metrics(
                    tier_str, m_key, m_stats, now=now
                )
                rem_cd = int(str(metrics["cooldown_remaining"]))
                if rem_cd > 0:
                    model_cooldowns_dict[m_key] = rem_cd

                today_models_data[m_key] = {
                    "requests": m_stats.requests,
                    "success": m_stats.success,
                    "rate_limited": m_stats.rate_limited,
                    "errors": m_stats.errors,
                    "prompt_tokens": m_stats.prompt_tokens,
                    "completion_tokens": m_stats.completion_tokens,
                    "reasoning_tokens": m_stats.reasoning_tokens,
                    "cached_tokens": m_stats.cached_tokens,
                    "total_tokens": m_stats.total_tokens,
                    **metrics,
                    "drip_mode": m_stats.drip_mode,
                    "is_available": rem_cd == 0,
                    "last_limit_unit": m_stats.last_limit_unit,
                    "last_limit_dimension": m_stats.last_limit_dimension,
                    "last_limit_value": m_stats.last_limit_value,
                    "last_limit_metric": m_stats.last_limit_metric,
                    "last_limit_reason": m_stats.last_limit_reason,
                }
            active_dims = [
                m.last_limit_dimension
                for m in stats.daily_models.values()
                if m.cooldown_until > time.time() and m.last_limit_dimension
            ]
            result[account.id] = {
                "name": account.name,
                "email": account.email,
                "auth_user": account.auth_user,
                "tier": tier_str,
                "enabled": account.enabled,
                "group": account.group,
                "notes": account.notes,
                "requests": stats.total_requests,
                "success": stats.total_success,
                "rate_limited": stats.total_rate_limited,
                "errors": stats.total_errors,
                "today_total_requests": today_total_requests,
                "today_total_tokens": today_total_tokens,
                "last_used": (
                    datetime.fromtimestamp(stats.last_used, tz=UTC).isoformat()
                    if stats.last_used
                    else None
                ),
                "last_rate_limited": (
                    datetime.fromtimestamp(stats.last_rate_limited, tz=UTC).isoformat()
                    if stats.last_rate_limited
                    else None
                ),
                "is_available": account.enabled and stats.is_available(),
                "session_expired": stats.session_expired,
                "auth_errors": stats.auth_errors,
                "cooldown_remaining": (
                    max(model_cooldowns_dict.values(), default=0)
                    if not stats.session_expired
                    else 0
                ),
                "last_limit_dimension": active_dims[0] if active_dims else "",
                "model_cooldowns": model_cooldowns_dict,
                "today_models": today_models_data,
                # 保持前端现有组件向下读取容错
                "model_requests": {
                    m: s.requests for m, s in stats.daily_models.items()
                },
                "model_rate_limited": {
                    m: s.rate_limited for m, s in stats.daily_models.items()
                },
                "model_drip_mode": {
                    m: s.drip_mode for m, s in stats.daily_models.items()
                },
            }
        return result

    def _get_eligible_candidates(
        self,
        model: str | None = None,
        required_tiers: tuple[str, ...] | list[str] | None = None,
        active_groups: tuple[str, ...] | list[str] | None = None,
    ) -> list[tuple[AccountMeta, AccountStats]]:
        """过滤可用账号候选（使能开关、登录态、分组、订阅准入、429 冷却）。"""
        return get_eligible_candidates(
            self._store.list_accounts(),
            self._stats,
            model=model,
            required_tiers=required_tiers,
            active_groups=active_groups,
        )

    @staticmethod
    def _candidate_exhaustion_rate(
        account: AccountMeta,
        stats: AccountStats,
        model: str | None,
    ) -> float:
        return candidate_exhaustion_rate(account, stats, model)

    def _score_candidate(
        self,
        account: AccountMeta,
        stats: AccountStats,
        model: str | None,
        current_account_id: str | None,
        *,
        has_under_threshold_alt: bool = True,
        rot_cfg: dict[str, object] | None = None,
    ) -> float:
        """评估候选账号权重，综合考虑配额使用率、订阅层级、错误历史与空闲时间，选择成本最低的可用账号。"""
        return score_candidate(
            account,
            stats,
            model,
            current_account_id,
            inflight_count=self._inflight_counts.get(account.id, 0),
            has_under_threshold_alt=has_under_threshold_alt,
            rot_cfg=rot_cfg,
        )

    def record_dispatched(self, account_id: str) -> None:
        """记录最近一次分派顺序，确保 round_robin 在并发或同分场景下轮流分发。"""
        self._dispatch_seq += 1
        self._last_dispatch_seq[account_id] = self._dispatch_seq

    def clear_auth_errors(self, account_id: str) -> None:
        """清除指定账号的 403 惩罚权重，不影响其按模型的 429 冷却状态。"""
        stats = self._stats.get(account_id)
        if stats is None:
            return
        stats.clear_auth_errors()
        self._schedule_debounced_save(0.5)

    async def get_next_account(
        self,
        model: str | None = None,
        current_account_id: str | None = None,
        failed_account_id: str | None = None,
        required_tiers: tuple[str, ...] | list[str] | None = None,
        active_groups: tuple[str, ...] | list[str] | None = None,
        *,
        is_session_expired: bool = False,
    ) -> AccountMeta | None:
        """通过硬性过滤与软配额打分挑选最佳就绪账号。"""
        async with self._lock:
            rot_cfg = get_configured_rotator_settings()
            strategy = str(rot_cfg.get("strategy") or "sticky").strip().lower()
            bonus_val = float(str(rot_cfg["stickiness_bonus"]))
            stick_threshold = float(str(rot_cfg["stickiness_threshold"]))
            # O(1) fast path for sticky healthy active account without enumerating/scoring whole pool
            if (
                strategy == "sticky"
                and bonus_val > 0
                and current_account_id
                and current_account_id != failed_account_id
                and not active_groups
            ):
                cur_acc = self._store.get_account(current_account_id)
                if (
                    cur_acc is not None
                    and isinstance(getattr(cur_acc, "id", None), str)
                    and cur_acc.id == current_account_id
                    and isinstance(getattr(cur_acc, "enabled", None), bool)
                    and cur_acc.enabled
                ):
                    from aistudio_api.infrastructure.account.benefit_tier import (
                        normalize_benefit_tier,
                    )
                    from aistudio_api.infrastructure.gateway.model_discovery import (
                        model_discovery,
                    )

                    cur_tier_norm = normalize_benefit_tier(cur_acc.tier).lower()
                    tier_ok = (
                        cur_tier_norm
                        in {normalize_benefit_tier(t).lower() for t in required_tiers}
                        if required_tiers
                        else (
                            not model
                            or model_discovery.is_model_allowed_for_tier(
                                model, cur_acc.tier
                            )
                        )
                    )
                    if tier_ok:
                        cur_stats = self._stats.setdefault(
                            cur_acc.id, AccountStats(account_id=cur_acc.id)
                        )
                        if (
                            cur_stats.is_available(model)
                            and cur_stats.auth_errors == 0
                            and not cur_stats.get_model_daily(model).drip_mode
                            and self._candidate_exhaustion_rate(
                                cur_acc, cur_stats, model
                            )
                            < stick_threshold
                        ):
                            return cur_acc

            candidates = self._get_eligible_candidates(
                model=model,
                required_tiers=required_tiers,
                active_groups=active_groups,
            )
            if not candidates:
                return None

            # 过滤失败账号
            valid_candidates = [
                (a, s)
                for a, s in candidates
                if not (failed_account_id and a.id == failed_account_id)
            ]
            if not valid_candidates:
                if is_session_expired:
                    return None
                # 单账号重置刷新场景
                if failed_account_id:
                    for a, _ in candidates:
                        if a.id == failed_account_id:
                            return a
                return candidates[0][0]

            has_under_threshold_alt = any(
                a.id != current_account_id
                and self._candidate_exhaustion_rate(a, s, model) < stick_threshold
                for a, s in valid_candidates
            )
            if strategy == "sticky" and bonus_val > 0 and current_account_id:
                current_item = next(
                    ((a, s) for a, s in valid_candidates if a.id == current_account_id),
                    None,
                )
                if current_item is not None:
                    cur_acc, cur_stats = current_item
                    cur_m_stats = cur_stats.get_model_daily(model)
                    cur_exh = self._candidate_exhaustion_rate(cur_acc, cur_stats, model)
                    cur_healthy = (
                        cur_stats.auth_errors == 0 and not cur_m_stats.drip_mode
                    )
                    if cur_healthy and (
                        cur_exh < stick_threshold or not has_under_threshold_alt
                    ):
                        return cur_acc

            # 多维软打分选优；round_robin 时附加最近分派序号作为均衡轮转决胜键
            best_account, _ = min(
                valid_candidates,
                key=lambda item: (
                    self._score_candidate(
                        item[0],
                        item[1],
                        model,
                        current_account_id,
                        has_under_threshold_alt=has_under_threshold_alt,
                        rot_cfg=rot_cfg,
                    ),
                    self._last_dispatch_seq.get(item[0].id, 0)
                    if strategy != "sticky"
                    else 0,
                ),
            )
            if strategy != "sticky":
                self.record_dispatched(best_account.id)
            if current_account_id and best_account.id != current_account_id:
                logger.debug(
                    "调度选中候选账号: %s -> %s, model=%s, tier=%s",
                    current_account_id,
                    best_account.id,
                    model,
                    best_account.tier,
                )
            return best_account

    def record_success(
        self,
        account_id: str,
        model: str | None = None,
        usage: dict[str, object] | None = None,
    ) -> None:
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].record_success(model, usage=usage)
        self._schedule_debounced_save()

    def record_rate_limited(
        self,
        account_id: str,
        model: str | None = None,
        *,
        daily: bool = False,
        quota_info: QuotaErrorInfo | None = None,
    ) -> None:
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].record_rate_limited(
            model, daily=daily, quota_info=quota_info
        )
        if quota_info is not None and quota_info.limit is not None:
            acc = self._store.get_account(account_id)
            tier_name = getattr(acc, "tier", "Free") if acc is not None else "Free"
            norm_m = normalize_model_key(model or quota_info.model) or "general"
            obs_key = f"{tier_name}:{norm_m}:{quota_info.unit}"
            self._observed_limits[obs_key] = {
                "tier": tier_name,
                "model": norm_m,
                "unit": quota_info.unit,
                "limit": quota_info.limit,
                "metric": quota_info.metric,
                "observed_at": time.time(),
            }
        logger.warning(
            "账号 %s 触发 429 限流: model=%s, daily=%s, unit=%s, limit=%s, retry_after=%s",
            account_id,
            model or "all",
            daily or (quota_info is not None and quota_info.is_daily),
            quota_info.unit if quota_info else "default",
            quota_info.limit if quota_info and quota_info.limit is not None else "-",
            f"{quota_info.retry_after_seconds:.2f}s"
            if quota_info and quota_info.retry_after_seconds is not None
            else "-",
        )
        self._schedule_debounced_save(0.5)

    def record_error(self, account_id: str, model: str | None = None) -> None:
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].record_error(model)
        self._schedule_debounced_save(0.5)

    def record_auth_error(
        self,
        account_id: str,
        model: str | None = None,
    ) -> None:
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].record_auth_error(model)
        logger.warning(
            "账号 %s 触发 HTTP 403",
            account_id,
        )
        self._schedule_debounced_save(0.5)

    def record_session_expired(
        self,
        account_id: str,
        model: str | None = None,
    ) -> None:
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].record_session_expired(model)
        logger.error("账号 %s 登录态失效，已隔离", account_id)
        self._schedule_debounced_save(0.5)

    def clear_cooldown(self, account_id: str, model: str | None = None) -> None:
        """清除指定账号的 429 锁定。"""
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].clear_cooldown(model)
        logger.info("清除账号冷却: account=%s, model=%s", account_id, model)
        self.save_state()

    def clear_all_cooldowns(self) -> None:
        """清除全部账号的所有模型 429 锁定。"""
        for stats in self._stats.values():
            stats.clear_cooldown()
        logger.info("已清除全部账号冷却状态")
        self.save_state()

    def add_account(self, account_id: str) -> None:
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self.save_state()

    def remove_account(self, account_id: str) -> None:
        self._stats.pop(account_id, None)
        self.save_state()

    def cleanup_ghost_accounts(self) -> list[str]:
        """清理已从 AccountStore 中删除但仍残留在 rotator_state 中的幽灵账号。"""
        existing_ids = {a.id for a in self._store.list_accounts()}
        ghost_ids = [
            acc_id for acc_id in list(self._stats.keys()) if acc_id not in existing_ids
        ]
        for gid in ghost_ids:
            self._stats.pop(gid, None)
        if ghost_ids:
            logger.info(
                "清理已删除账号残留状态: count=%d, ids=%s", len(ghost_ids), ghost_ids
            )
            self.save_state()
        return ghost_ids


_rotator: AccountRotator | None = None


def init_rotator(account_store: AccountStore) -> AccountRotator:
    global _rotator
    _rotator = AccountRotator(account_store)
    return _rotator
