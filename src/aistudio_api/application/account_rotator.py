"""Account rotation and sticky dispatch for multi-account management."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from aistudio_api.config import resolve_rotator_state_file, settings
from aistudio_api.domain.errors import QuotaErrorInfo
from aistudio_api.infrastructure.config import (
    get_configured_rotator_settings,
    normalize_model_name,
    resolve_tier_quota_limits,
)
from aistudio_api.infrastructure.utils.common import atomic_write_json
from aistudio_api.infrastructure.utils.logger import get_logger

if TYPE_CHECKING:
    from aistudio_api.infrastructure.account.account_store import (
        AccountMeta,
        AccountStore,
    )

logger = get_logger("rotator")


def _load_pacific_tz() -> ZoneInfo | None:
    try:
        return ZoneInfo("America/Los_Angeles")
    except Exception:
        return None


_PACIFIC_TZ: ZoneInfo | None = _load_pacific_tz()


def get_pacific_date_key(ts: float | None = None) -> str:
    """获取美西太平洋时间（America/Los_Angeles）日期键值 YYYY-MM-DD。"""
    if _PACIFIC_TZ is not None:
        dt = datetime.fromtimestamp(ts or time.time(), tz=_PACIFIC_TZ)
        return dt.strftime("%Y-%m-%d")
    dt = datetime.fromtimestamp((ts or time.time()) - 28800, tz=UTC)
    return dt.strftime("%Y-%m-%d")


def get_seconds_until_pacific_midnight() -> float:
    """获取距离下一次美西太平洋时间午夜 00:00 的秒数。"""
    if _PACIFIC_TZ is not None:
        now_dt = datetime.now(_PACIFIC_TZ)
        tomorrow_dt = (now_dt + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return max(0.0, (tomorrow_dt - now_dt).total_seconds())
    # 保底计算
    now = time.time()
    pacific_offset = -28800  # UTC-8
    now_pacific = now + pacific_offset
    seconds_in_day = 86400
    remaining = seconds_in_day - (int(now_pacific) % seconds_in_day)
    return float(remaining)


def normalize_model_key(model: str | None) -> str | None:
    """统一模型标识（去除 models/ 前缀并转小写），确保单模型统计准确隔离。"""
    if not model:
        return None
    return normalize_model_name(model)


@dataclass(slots=True)
class AccountModelDailyStats:
    """单账号在特定模型当天的统计数据。"""

    requests: int = 0
    success: int = 0
    rate_limited: int = 0
    errors: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int = 0
    last_used: float = 0.0
    cooldown_until: float = 0.0
    drip_mode: bool = False
    last_limit_metric: str = ""
    last_limit_value: int | None = None
    last_limit_unit: str = ""
    last_limit_dimension: str = ""
    last_limit_reason: str = ""
    last_limit_retry_after: float | None = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> AccountModelDailyStats:
        def _as_int(v: object) -> int:
            try:
                return int(str(v)) if v is not None else 0
            except (ValueError, TypeError):
                return 0

        def _as_float(v: object) -> float:
            try:
                return float(str(v)) if v is not None else 0.0
            except (ValueError, TypeError):
                return 0.0

        return cls(
            requests=_as_int(data.get("requests")),
            success=_as_int(data.get("success")),
            rate_limited=_as_int(data.get("rate_limited")),
            errors=_as_int(data.get("errors")),
            prompt_tokens=_as_int(data.get("prompt_tokens")),
            completion_tokens=_as_int(data.get("completion_tokens")),
            reasoning_tokens=_as_int(data.get("reasoning_tokens")),
            cached_tokens=_as_int(data.get("cached_tokens")),
            total_tokens=_as_int(data.get("total_tokens")),
            last_used=_as_float(data.get("last_used")),
            cooldown_until=_as_float(data.get("cooldown_until")),
            drip_mode=bool(data.get("drip_mode")),
            last_limit_metric=str(data.get("last_limit_metric") or ""),
            last_limit_value=_as_int(data["last_limit_value"])
            if data.get("last_limit_value") is not None
            else None,
            last_limit_unit=str(data.get("last_limit_unit") or ""),
            last_limit_dimension=str(data.get("last_limit_dimension") or ""),
            last_limit_reason=str(data.get("last_limit_reason") or ""),
            last_limit_retry_after=_as_float(data["last_limit_retry_after"])
            if data.get("last_limit_retry_after") is not None
            else None,
        )


@dataclass
class AccountStats:
    """账号多维透视与运行调度统计（按 Account x Model x Date 原生划分）。"""

    account_id: str
    total_requests: int = 0
    total_success: int = 0
    total_rate_limited: int = 0
    total_errors: int = 0
    auth_errors: int = 0
    last_used: float = 0.0
    last_rate_limited: float = 0.0
    last_auth_error: float = 0.0
    session_expired: bool = False
    last_session_expired: float = 0.0
    daily_date_la: str = ""
    daily_models: dict[str, AccountModelDailyStats] = field(default_factory=dict)

    # 快捷属性，保持调用方代码简洁
    @property
    def requests(self) -> int:
        return self.total_requests

    @requests.setter
    def requests(self, val: int) -> None:
        self.total_requests = val

    @property
    def success(self) -> int:
        return self.total_success

    @success.setter
    def success(self, val: int) -> None:
        self.total_success = val

    @property
    def rate_limited(self) -> int:
        return self.total_rate_limited

    @rate_limited.setter
    def rate_limited(self, val: int) -> None:
        self.total_rate_limited = val

    @property
    def errors(self) -> int:
        return self.total_errors

    @errors.setter
    def errors(self, val: int) -> None:
        self.total_errors = val

    def _check_date_reset(self, current_la: str) -> None:
        """若跨入新的一天（美西 00:00 PST），自动清零今日模型统计，但保留未到期的显式 429 冷却锁定。"""
        if not self.daily_date_la:
            self.daily_date_la = current_la
            return
        if self.daily_date_la < current_la:
            now = time.time()
            preserved: dict[str, AccountModelDailyStats] = {}
            for m_key, m_stats in self.daily_models.items():
                if (
                    m_stats.last_limit_retry_after is not None
                    and m_stats.last_limit_retry_after > 0
                    and m_stats.cooldown_until > now
                ):
                    preserved[m_key] = AccountModelDailyStats(
                        cooldown_until=m_stats.cooldown_until,
                        drip_mode=m_stats.drip_mode,
                        last_limit_metric=m_stats.last_limit_metric,
                        last_limit_value=m_stats.last_limit_value,
                        last_limit_unit=m_stats.last_limit_unit,
                        last_limit_dimension=m_stats.last_limit_dimension,
                        last_limit_reason=m_stats.last_limit_reason,
                        last_limit_retry_after=m_stats.last_limit_retry_after,
                    )
            self.daily_models = preserved
            self.daily_date_la = current_la

    def get_model_daily(self, model: str | None) -> AccountModelDailyStats:
        """获取或创建指定模型在当天的统计对象。"""
        current_la = get_pacific_date_key()
        self._check_date_reset(current_la)
        norm_m = normalize_model_key(model) or "general"
        if norm_m not in self.daily_models:
            self.daily_models[norm_m] = AccountModelDailyStats()
        return self.daily_models[norm_m]

    def _quota_siblings(self, model: str | None) -> tuple[str, ...]:
        if not model:
            return ()
        norm_m = normalize_model_key(model)
        if not norm_m:
            return ()
        try:
            from aistudio_api.infrastructure.gateway.model_discovery import (
                model_discovery,
            )

            siblings = model_discovery.get_quota_family_siblings(norm_m)
            if siblings:
                return siblings
        except Exception:
            pass
        return (norm_m,)

    def is_available(self, model: str | None = None) -> bool:
        """检查账号在指定模型下是否可用（软限额超标不禁用，仅上游真 429 冷却与登录态失效不可用）。"""
        now = time.time()
        if self.session_expired:
            return False
        current_la = get_pacific_date_key(now)
        self._check_date_reset(current_la)

        global_stats = self.daily_models.get("general")
        if global_stats and global_stats.cooldown_until > now:
            return False
        if model:
            for key in self._quota_siblings(model):
                m_stats = self.daily_models.get(key)
                if m_stats and m_stats.cooldown_until > now:
                    return False

        return True

    def get_cooldown_remaining(self, model: str | None = None) -> float:
        """获取距离配额刷新的剩余秒数。"""
        now = time.time()
        current_la = get_pacific_date_key(now)
        self._check_date_reset(current_la)
        if self.session_expired:
            return 0.0
        global_cd = 0.0
        global_stats = self.daily_models.get("general")
        if global_stats and global_stats.cooldown_until > now:
            global_cd = global_stats.cooldown_until - now
        if model:
            max_cd = global_cd
            for key in self._quota_siblings(model):
                m_stats = self.daily_models.get(key)
                if m_stats and m_stats.cooldown_until > now:
                    max_cd = max(max_cd, m_stats.cooldown_until - now)
            return max_cd
        return max(
            (
                m_stats.cooldown_until - now
                for m_stats in self.daily_models.values()
                if m_stats.cooldown_until > now
            ),
            default=0.0,
        )

    def record_success(
        self, model: str | None = None, usage: dict[str, object] | None = None
    ) -> None:
        now = time.time()
        self.total_requests += 1
        self.total_success += 1
        self.last_used = now
        self.auth_errors = 0

        m_stats = self.get_model_daily(model)
        m_stats.requests += 1
        m_stats.success += 1
        m_stats.last_used = now
        m_stats.cooldown_until = 0.0
        m_stats.last_limit_reason = ""
        m_stats.last_limit_retry_after = None
        if not m_stats.drip_mode:
            m_stats.rate_limited = 0
        if model:
            for key in self._quota_siblings(model):
                sib_stats = self.daily_models.get(key)
                if sib_stats is not None:
                    sib_stats.cooldown_until = 0.0
                    sib_stats.last_limit_reason = ""
                    sib_stats.last_limit_retry_after = None
                    if not sib_stats.drip_mode:
                        sib_stats.rate_limited = 0

        if usage:
            pt = int(str(usage.get("prompt_tokens") or 0))
            ct = int(str(usage.get("completion_tokens") or 0))
            tt = int(str(usage.get("total_tokens") or 0))
            details = usage.get("completion_tokens_details")
            rt = 0
            if isinstance(details, dict):
                rt = int(str(details.get("reasoning_tokens") or 0))
            cached = int(str(usage.get("cached_tokens") or 0))
            m_stats.prompt_tokens += pt
            m_stats.completion_tokens += ct
            m_stats.reasoning_tokens += rt
            m_stats.cached_tokens += cached
            m_stats.total_tokens += tt if tt else (pt + ct)

    def record_rate_limited(
        self,
        model: str | None = None,
        *,
        daily: bool = False,
        quota_info: QuotaErrorInfo | None = None,
    ) -> None:
        now = time.time()
        self.total_requests += 1
        self.total_rate_limited += 1
        self.last_rate_limited = now
        cooldown_seconds = get_seconds_until_pacific_midnight()

        target_key = (
            "general" if (quota_info is not None and quota_info.is_global) else model
        )
        m_stats = self.get_model_daily(target_key)
        m_stats.requests += 1
        m_stats.rate_limited += 1
        m_stats.last_used = now
        if quota_info is not None:
            if quota_info.metric:
                m_stats.last_limit_metric = quota_info.metric
            if quota_info.limit is not None:
                m_stats.last_limit_value = quota_info.limit
            if quota_info.unit:
                m_stats.last_limit_unit = quota_info.unit
            if quota_info.dimension and quota_info.dimension != "unknown":
                m_stats.last_limit_dimension = quota_info.dimension
            reason_text = (
                quota_info.description or quota_info.raw_message or ""
            ).strip()
            if reason_text:
                m_stats.last_limit_reason = reason_text[:240]
            if (
                quota_info.retry_after_seconds is not None
                and quota_info.retry_after_seconds > 0
            ):
                m_stats.last_limit_retry_after = quota_info.retry_after_seconds

        rot_cfg = get_configured_rotator_settings()
        cooldowns = rot_cfg["cooldowns"]
        if not isinstance(cooldowns, dict):
            raise RuntimeError("rotator 配置缺少 cooldowns 配置块")
        cd_short = float(str(cooldowns["rate_limited_short"]))
        cd_drip = float(str(cooldowns["rate_limited_drip"]))
        cd_drip_ext = float(str(cooldowns["rate_limited_drip_extended"]))

        explicit_retry = (
            quota_info.retry_after_seconds
            if quota_info is not None
            and quota_info.retry_after_seconds is not None
            and quota_info.retry_after_seconds > 0
            else None
        )
        effective_daily = daily or (quota_info is not None and quota_info.is_daily)
        if explicit_retry is not None and (
            effective_daily
            or explicit_retry > 120.0
            or (quota_info is not None and quota_info.unit in ("day", "zero"))
        ):
            # 上游已返回明确重置时长（如 "resets in 8 hours, 56 minutes"），严格按该时长禁用。
            if effective_daily or explicit_retry >= 300.0:
                m_stats.drip_mode = True
            effective_cooldown = max(1.0, explicit_retry)
        elif effective_daily:
            m_stats.drip_mode = True
            effective_cooldown = max(1.0, cooldown_seconds)
        elif quota_info is not None and quota_info.unit == "minute":
            raw_retry = (
                (explicit_retry + 0.5) if explicit_retry is not None else cd_short
            )
            effective_cooldown = min(
                max(1.0, raw_retry), 120.0, max(1.0, cooldown_seconds)
            )
        elif quota_info is not None and quota_info.unit == "zero":
            effective_cooldown = min(max(60.0, cd_drip_ext), max(1.0, cooldown_seconds))
        elif quota_info is not None and quota_info.unit == "unknown":
            escalate_steps = (60.0, 300.0, 900.0, 1800.0, 3600.0)
            idx = min(max(0, m_stats.rate_limited - 1), len(escalate_steps) - 1)
            base_cd = escalate_steps[idx]
            if explicit_retry is not None:
                base_cd = max(base_cd, explicit_retry + 0.5)
            if idx >= 2:
                m_stats.drip_mode = True
            effective_cooldown = min(base_cd, max(1.0, cooldown_seconds))
        else:
            is_drip = m_stats.drip_mode
            limit_count = m_stats.rate_limited
            if is_drip:
                cooldown_duration = cd_drip if limit_count <= 4 else cd_drip_ext
            elif limit_count <= 2:
                cooldown_duration = cd_short
            else:
                m_stats.drip_mode = True
                cooldown_duration = cd_drip
            effective_cooldown = min(cooldown_duration, max(1.0, cooldown_seconds))
        m_stats.cooldown_until = now + effective_cooldown

    def record_error(self, model: str | None = None) -> None:
        now = time.time()
        self.total_requests += 1
        self.total_errors += 1
        self.last_used = now
        m_stats = self.get_model_daily(model)
        m_stats.requests += 1
        m_stats.errors += 1
        m_stats.last_used = now

    def record_auth_error(self, model: str | None = None) -> None:
        now = time.time()
        self.total_requests += 1
        self.total_errors += 1
        self.auth_errors += 1
        self.last_auth_error = now
        self.last_used = now
        m_stats = self.get_model_daily(model)
        m_stats.requests += 1
        m_stats.errors += 1

    def record_session_expired(self, model: str | None = None) -> None:
        now = time.time()
        self.total_requests += 1
        self.total_errors += 1
        self.auth_errors += 1
        self.session_expired = True
        self.last_session_expired = now
        self.last_auth_error = now
        self.last_used = now
        m_stats = self.get_model_daily(model)
        m_stats.requests += 1
        m_stats.errors += 1

    def clear_auth_errors(self) -> None:
        """仅清除 403 认证错误惩罚，保留按模型的 429 冷却与登录失效标记。"""
        self.auth_errors = 0

    def clear_cooldown(self, model: str | None = None) -> None:
        """清除冷却锁定；仅在全账户重置 (model=None) 时清除认证惩罚与失效锁定。"""
        if model:
            for key in self._quota_siblings(model):
                if key in self.daily_models:
                    st = self.daily_models[key]
                    st.cooldown_until = 0.0
                    st.rate_limited = 0
                    st.drip_mode = False
                    st.last_limit_reason = ""
                    st.last_limit_retry_after = None
        else:
            self.auth_errors = 0
            self.session_expired = False
            self.last_session_expired = 0.0
            for st in self.daily_models.values():
                st.cooldown_until = 0.0
                st.rate_limited = 0
                st.drip_mode = False
                st.last_limit_reason = ""
                st.last_limit_retry_after = None

    def to_dict(self) -> dict[str, object]:
        return {
            "account_id": self.account_id,
            "total_requests": self.total_requests,
            "total_success": self.total_success,
            "total_rate_limited": self.total_rate_limited,
            "total_errors": self.total_errors,
            "auth_errors": self.auth_errors,
            "last_used": self.last_used,
            "last_rate_limited": self.last_rate_limited,
            "last_auth_error": self.last_auth_error,
            "session_expired": self.session_expired,
            "last_session_expired": self.last_session_expired,
            "daily_date_la": self.daily_date_la,
            "daily_models": {
                m: m_stats.to_dict() for m, m_stats in self.daily_models.items()
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> AccountStats:
        def _as_int(v: object) -> int:
            try:
                return int(str(v)) if v is not None else 0
            except (ValueError, TypeError):
                return 0

        def _as_float(v: object) -> float:
            try:
                return float(str(v)) if v is not None else 0.0
            except (ValueError, TypeError):
                return 0.0

        raw_daily = data.get("daily_models")
        daily_models: dict[str, AccountModelDailyStats] = {}
        if isinstance(raw_daily, dict):
            for m, m_data in raw_daily.items():
                if isinstance(m_data, dict):
                    daily_models[str(m)] = AccountModelDailyStats.from_dict(m_data)

        # 兼容旧版本保存的扁平字段
        tot_req = _as_int(data.get("total_requests") or data.get("requests"))
        tot_succ = _as_int(data.get("total_success") or data.get("success"))
        tot_limit = _as_int(data.get("total_rate_limited") or data.get("rate_limited"))
        tot_err = _as_int(data.get("total_errors") or data.get("errors"))

        old_model_reqs = data.get("model_requests")
        old_model_cds = data.get("model_cooldowns")
        old_model_rates = data.get("model_rate_limited")
        old_model_drips = data.get("model_drip_mode")
        if not daily_models and (
            isinstance(old_model_reqs, dict)
            or isinstance(old_model_cds, dict)
            or isinstance(old_model_rates, dict)
            or isinstance(old_model_drips, dict)
        ):
            all_keys: set[str] = set()
            for source in (
                old_model_reqs,
                old_model_cds,
                old_model_rates,
                old_model_drips,
            ):
                if isinstance(source, dict):
                    all_keys.update(str(k) for k in source)
            for m_k in all_keys:
                daily_models[str(m_k)] = AccountModelDailyStats(
                    requests=_as_int(old_model_reqs.get(m_k))
                    if isinstance(old_model_reqs, dict)
                    else 0,
                    rate_limited=_as_int(old_model_rates.get(m_k))
                    if isinstance(old_model_rates, dict)
                    else 0,
                    cooldown_until=_as_float(old_model_cds.get(m_k))
                    if isinstance(old_model_cds, dict)
                    else 0.0,
                    drip_mode=bool(old_model_drips.get(m_k))
                    if isinstance(old_model_drips, dict)
                    else False,
                )
        return cls(
            account_id=str(data.get("account_id") or ""),
            total_requests=tot_req,
            total_success=tot_succ,
            total_rate_limited=tot_limit,
            total_errors=tot_err,
            auth_errors=_as_int(data.get("auth_errors")),
            last_used=_as_float(data.get("last_used")),
            last_rate_limited=_as_float(data.get("last_rate_limited")),
            last_auth_error=_as_float(data.get("last_auth_error")),
            session_expired=bool(data.get("session_expired")),
            last_session_expired=_as_float(data.get("last_session_expired")),
            daily_date_la=str(data.get("daily_date_la") or get_pacific_date_key()),
            daily_models=daily_models,
        )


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
        self._last_saved_time: float = 0.0
        self._save_task: asyncio.Task[None] | None = None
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
        if not settings.persist_rotator:
            return
        state_file = resolve_rotator_state_file()
        if not state_file.is_file():
            return
        try:
            raw = state_file.read_text(encoding="utf-8")
            data = json.loads(raw)
            if isinstance(data, dict):
                for acc_id, item in data.items():
                    if isinstance(item, dict):
                        self._stats[str(acc_id)] = AccountStats.from_dict(item)
                logger.info(
                    "加载账号统计: path=%s, 数量=%d",
                    state_file,
                    len(self._stats),
                )
        except Exception as e:
            logger.warning("读取账号统计失败 (%s): %s", state_file, e)

    def save_state(self) -> None:
        """持久化保存账号调度与统计状态。"""
        if not settings.persist_rotator:
            return
        state_file = resolve_rotator_state_file()
        try:
            payload = {acc_id: stats.to_dict() for acc_id, stats in self._stats.items()}
            atomic_write_json(state_file, payload)
            self._last_saved_time = time.time()
        except Exception as e:
            logger.warning("保存账号统计失败 (%s): %s", state_file, e)

    def _schedule_debounced_save(self, delay: float = 2.0) -> None:
        if not settings.persist_rotator:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.save_state()
            return

        now = time.time()
        if now - self._last_saved_time >= 5.0:
            if self._save_task is None or self._save_task.done():
                self._save_task = loop.create_task(asyncio.to_thread(self.save_state))
            return

        if self._save_task is not None and not self._save_task.done():
            return

        async def _delayed() -> None:
            await asyncio.sleep(delay)
            await asyncio.to_thread(self.save_state)

        self._save_task = loop.create_task(_delayed())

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
            max(0, int(m_stats.cooldown_until - ts))
            if m_stats.cooldown_until > ts
            else 0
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
        accounts = self._store.list_accounts()
        candidates: list[tuple[AccountMeta, AccountStats]] = []

        from aistudio_api.infrastructure.account.cookie_parser import (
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
                and normalize_benefit_tier(account.tier).lower()
                not in allowed_tier_keys
            ):
                continue
            stats = self._stats.setdefault(
                account.id, AccountStats(account_id=account.id)
            )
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

    @staticmethod
    def _candidate_exhaustion_rate(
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
        m_stats = stats.get_model_daily(model)
        req_today = m_stats.requests

        # 1. 配额消耗比 (请求次数与 Token 数取最大消耗比，超额不禁用，仅增加成本分)
        exhaustion_rate = self._candidate_exhaustion_rate(account, stats, model)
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
        inflight_penalty = self._inflight_counts.get(account.id, 0) * 25.0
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
                    from aistudio_api.infrastructure.account.cookie_parser import (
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
