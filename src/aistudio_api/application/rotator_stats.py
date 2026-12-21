"""Pacific timezone helpers and per-account daily statistics models."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from aistudio_api.domain.errors import QuotaErrorInfo
from aistudio_api.infrastructure.config import (
    get_configured_rotator_settings,
    normalize_model_name,
)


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
