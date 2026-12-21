"""动态模型发现与元数据获取服务。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from aistudio_api.infrastructure.gateway.session import GatewaySession

from aistudio_api.infrastructure.account.cookie_codec import (
    build_makersuite_headers,
    filter_minimal_cookies,
)
from aistudio_api.infrastructure.account.credential_cache import (
    load_cookies_from_auth_file,
)
from aistudio_api.infrastructure.config import (
    get_configured_paid_model_rules,
    matches_rule_mapping,
)
from aistudio_api.infrastructure.utils.logger import get_logger

from .fallback_models import _FALLBACK_MODELS
from .model_wire_parser import (
    _parse_quota_models as _wire_parse_quota_models,
    _parse_raw_models as _wire_parse_raw_models,
)

logger = get_logger("model_discovery")

__all__ = [
    "ModelDiscoveryService",
    "model_discovery",
]


class ModelDiscoveryService:
    """动态获取 Google AI Studio 支持的模型列表（带缓存与保底）。"""

    def __init__(self, cache_ttl_seconds: int = 600) -> None:
        self._cache_ttl = cache_ttl_seconds
        self._cached_models: list[dict[str, object]] = []
        self._cached_by_id: dict[str, dict[str, object]] = {}
        self._last_fetched_at: float = 0.0
        self._is_fallback: bool = False
        self._quota_family_map: dict[str, str] = {}
        self._quota_family_members: dict[str, tuple[str, ...]] = {}
        self._lock = asyncio.Lock()
        self._http_client: httpx.AsyncClient | None = None

    def _rebuild_model_index(self) -> None:
        idx: dict[str, dict[str, object]] = {}
        for model_info in self._cached_models:
            model_raw_id = str(model_info.get("id") or model_info.get("name") or "")
            clean = model_raw_id.removeprefix("models/").lower()
            if clean:
                idx.setdefault(clean, model_info)
            raw_aliases = model_info.get("aliases")
            if isinstance(raw_aliases, list):
                for alias in raw_aliases:
                    clean_alias = str(alias).removeprefix("models/").lower()
                    if clean_alias:
                        idx.setdefault(clean_alias, model_info)
        self._cached_by_id = idx

    def _get_http_client(self) -> httpx.AsyncClient:
        from aistudio_api.config import settings

        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(
                timeout=10.0, proxy=settings.proxy_url, http2=True
            )
        return self._http_client

    async def close(self) -> None:
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
            self._http_client = None

    def invalidate_cache(self) -> None:
        """Clear cached upstream model list so next discovery uses updated account/tier."""
        self._last_fetched_at = 0.0
        self._is_fallback = False

    async def get_models(
        self,
        *,
        force_refresh: bool = False,
        cookies: dict[str, str] | None = None,
        auth_user: str = "0",
        session: GatewaySession | None = None,
    ) -> list[dict[str, object]]:
        """获取可用模型列表。"""
        now = time.time()
        if (
            not force_refresh
            and not self._is_fallback
            and self._cached_models
            and (now - self._last_fetched_at < self._cache_ttl)
        ):
            return self._cached_models

        async with self._lock:
            # 双重检查
            if (
                not force_refresh
                and not self._is_fallback
                and self._cached_models
                and (time.time() - self._last_fetched_at < self._cache_ttl)
            ):
                return self._cached_models
            candidates: list[tuple[dict[str, str], str, str]] = []
            if cookies:
                candidates.append((cookies, auth_user, "Free"))
            else:
                try:
                    from aistudio_api.infrastructure.account.account_store import (
                        AccountStore,
                    )

                    store = AccountStore()
                    seen_tiers: set[str] = set()
                    active = store.get_active_account()
                    ordered = [active] if active and active.enabled else []
                    for acc in store.list_accounts():
                        if acc.enabled and (not active or acc.id != active.id):
                            ordered.append(acc)
                    for acc in ordered:
                        if acc is None:
                            continue
                        t_key = (getattr(acc, "tier", "Free") or "Free").strip()
                        if t_key in seen_tiers and len(candidates) >= 1:
                            continue
                        apath = store.get_auth_path_optional(
                            acc.id, require_exists=True
                        )
                        if not apath:
                            continue
                        cdict = load_cookies_from_auth_file(apath)
                        if cdict:
                            seen_tiers.add(t_key)
                            candidates.append((cdict, acc.auth_user or "0", t_key))
                except Exception as exc:
                    logger.debug("扫描账号凭据用于模型发现失败: %s", exc)
                if not candidates:
                    auth_file = (
                        getattr(session, "_auth_file", None)
                        if session is not None
                        else None
                    )
                    if auth_file:
                        cdict = load_cookies_from_auth_file(auth_file)
                        if cdict:
                            eff_u = (
                                session.get_current_auth_user()
                                if session is not None
                                and hasattr(session, "get_current_auth_user")
                                else auth_user
                            )
                            eff_t = (
                                session.get_current_tier()
                                if session is not None
                                and hasattr(session, "get_current_tier")
                                else "Free"
                            )
                            candidates.append((cdict, eff_u, eff_t))

            if candidates:
                merged_by_id: dict[str, dict[str, object]] = {}
                first_quota_cred: tuple[dict[str, str], str, str] | None = None

                async def _fetch_candidate(
                    cdict: dict[str, str], u_idx: str, tier_val: str
                ) -> tuple[tuple[dict[str, str], str, str], list[dict[str, object]]]:
                    try:
                        return (
                            (cdict, u_idx, tier_val),
                            await self._fetch_via_http(cdict, u_idx, tier=tier_val),
                        )
                    except Exception as e:
                        logger.debug("拉取模型列表失败 (tier=%s): %s", tier_val, e)
                        return (cdict, u_idx, tier_val), []

                batch_results = await asyncio.gather(
                    *(_fetch_candidate(c, u, t) for c, u, t in candidates)
                )
                for cred, fetched in batch_results:
                    if not fetched:
                        continue
                    if first_quota_cred is None:
                        first_quota_cred = cred
                    for m in fetched:
                        mid = str(m.get("id") or "")
                        if mid and mid not in merged_by_id:
                            merged_by_id[mid] = m
                if merged_by_id:
                    models = list(merged_by_id.values())
                    self._cached_models = models
                    self._rebuild_model_index()
                    self._last_fetched_at = time.time()
                    self._is_fallback = False
                    logger.info("已更新上游模型列表: count=%d", len(models))
                    if first_quota_cred is not None:
                        try:
                            await self._fetch_quota_models_via_http(
                                first_quota_cred[0],
                                first_quota_cred[1],
                                tier=first_quota_cred[2],
                            )
                        except Exception as qe:
                            logger.debug("拉取配额分组列表失败: %s", qe)
                    return models
            if not self._cached_models:
                self._cached_models = [dict(m) for m in _FALLBACK_MODELS]
                self._rebuild_model_index()
                self._last_fetched_at = time.time()
                self._is_fallback = True

            return self._cached_models

    async def get_model_by_id(
        self, model_id: str, session: GatewaySession | None = None
    ) -> Mapping[str, object] | None:
        """根据 model_id 或模型别名获取单个模型元数据（含保底匹配）。"""
        discovered = await self.get_models(session=session)
        clean_target = model_id.removeprefix("models/")
        for model_info in discovered:
            model_raw_id = str(model_info.get("id") or model_info.get("name") or "")
            model_clean_id = model_raw_id.removeprefix("models/")
            if model_clean_id == clean_target:
                return model_info
            raw_aliases = model_info.get("aliases")
            if isinstance(raw_aliases, list) and clean_target in raw_aliases:
                return model_info
        for model_info in _FALLBACK_MODELS:
            model_raw_id = str(model_info.get("id") or model_info.get("name") or "")
            model_clean_id = model_raw_id.removeprefix("models/")
            if model_clean_id == clean_target:
                return model_info
        return None

    def get_cached_model_info(self, model_id: str) -> Mapping[str, object] | None:
        """同步查询已缓存的模型元数据（不触发网络请求）。"""
        clean_target = model_id.removeprefix("models/").lower()
        if not self._cached_models:
            return None
        if self._cached_by_id:
            hit = self._cached_by_id.get(clean_target)
            if hit is not None:
                return hit
        for model_info in self._cached_models:
            model_raw_id = str(model_info.get("id") or model_info.get("name") or "")
            if model_raw_id.removeprefix("models/").lower() == clean_target:
                return model_info
            raw_aliases = model_info.get("aliases")
            if isinstance(raw_aliases, list) and any(
                str(a).lower() == clean_target for a in raw_aliases
            ):
                return model_info
        return None

    def resolve_quota_family(self, model_id: str) -> str:
        """解析模型所属的上游共享配额桶标识；未知时返回规范化模型名。"""
        clean = model_id.strip().removeprefix("models/").lower()
        return self._quota_family_map.get(clean, clean)

    def get_quota_family_siblings(self, model_id: str) -> tuple[str, ...]:
        """返回与目标模型共享同一上游配额桶的模型列表（含自身）。"""
        clean = model_id.strip().removeprefix("models/").lower()
        if not clean:
            return ()
        family = self._quota_family_map.get(clean)
        if not family:
            return (clean,)
        members = self._quota_family_members.get(family)
        if not members:
            return (clean,)
        return members

    def is_model_allowed_for_tier(self, model_id: str, tier: str | None) -> bool:
        """根据 config.yaml 付费规则以及缓存的 ListModels accessModes 判断指定订阅等级是否可访问该模型。"""
        from aistudio_api.infrastructure.account.benefit_tier import (
            normalize_benefit_tier,
        )

        req_tiers = self.get_required_tiers(model_id)
        if req_tiers:
            norm_tier = normalize_benefit_tier(tier).lower()
            allowed = {normalize_benefit_tier(t).lower() for t in req_tiers}
            return norm_tier in allowed
        info = self.get_cached_model_info(model_id)
        if not info:
            return True
        raw_modes = info.get("accessModes")
        if not isinstance(raw_modes, list) or not raw_modes:
            return True
        norm_tier = normalize_benefit_tier(tier).lower()
        is_pro_or_ultra = norm_tier in ("pro", "ultra", "ultra_20x")
        is_ultra_tier = norm_tier in ("ultra", "ultra_20x")
        for mode in raw_modes:
            if mode == 3 and is_pro_or_ultra:
                return True
            if mode == 4 and is_ultra_tier:
                return True
        # 如果 accessModes 只包含 1 (Paid API key) 且不含 3/4，对所有网页端等级放行尝试
        return all(m not in (3, 4) for m in raw_modes)

    def is_paid_model(self, model_id: str) -> bool:
        """判定目标模型是否为付费模型（由 config.yaml 的 paid_model_rules 严格驱动，结合 upstream accessModes）。"""
        clean_m = model_id.removeprefix("models/").lower()
        rules = get_configured_paid_model_rules()
        for rule_cfg in rules.values():
            if isinstance(rule_cfg, dict) and matches_rule_mapping(clean_m, rule_cfg):
                return True

        info = self.get_cached_model_info(clean_m)
        if info:
            if info.get("paid") is True:
                return True
            modes = info.get("accessModes")
            if isinstance(modes, list) and any(m in (3, 4) for m in modes):
                return True
            codes = info.get("capabilityCodes")
            if isinstance(codes, list) and 20 in codes:
                return True
        return False

    def get_required_tiers(self, model_id: str) -> list[str]:
        """获取目标模型所允许调用的账号层级列表（由 upstream accessModes 与 config.yaml 共同驱动）。"""
        clean_m = model_id.removeprefix("models/").lower()
        info = self.get_cached_model_info(clean_m)
        if info:
            modes = info.get("accessModes")
            if isinstance(modes, list) and 4 in modes and 3 not in modes:
                return ["Ultra", "Ultra_20X"]

        rules = get_configured_paid_model_rules()
        for rule_cfg in rules.values():
            if isinstance(rule_cfg, dict) and matches_rule_mapping(clean_m, rule_cfg):
                req = rule_cfg.get("required_tiers")
                if isinstance(req, list) and req:
                    return [str(t) for t in req]

        if info:
            modes = info.get("accessModes")
            if isinstance(modes, list) and 3 in modes:
                return ["Pro", "Ultra", "Ultra_20X"]
        return []

    async def _fetch_via_http(
        self,
        cookies: dict[str, str],
        auth_user: str,
        *,
        tier: str = "Free",
    ) -> list[dict[str, object]]:
        """通过 HTTP 客户端携带 SAPISIDHASH 拉取。"""
        headers = build_makersuite_headers(
            filter_minimal_cookies(cookies) or cookies,
            auth_user=auth_user or "0",
            tier=tier,
            include_visit_id=True,
        )
        url = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/ListModels"
        client = self._get_http_client()
        resp = await client.post(url, headers=headers, content="[]")
        if resp.status_code == 200:
            return self._parse_raw_models(resp.json())
        return []

    async def _fetch_quota_models_via_http(
        self,
        cookies: dict[str, str],
        auth_user: str,
        *,
        tier: str = "Free",
    ) -> dict[str, str]:
        """通过 ListQuotaModels RPC 拉取上游共享配额桶映射。"""
        headers = build_makersuite_headers(
            filter_minimal_cookies(cookies) or cookies,
            auth_user=auth_user or "0",
            tier=tier,
            include_visit_id=True,
        )
        url = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/ListQuotaModels"
        client = self._get_http_client()
        resp = await client.post(url, headers=headers, content="[]")
        if resp.status_code == 200:
            return self._parse_quota_models(resp.json())
        return {}

    def _parse_quota_models(self, raw_data: object) -> dict[str, str]:
        """解析 ListQuotaModels 响应，建立 model_id <-> quota_family 映射。"""
        family_map, family_members = _wire_parse_quota_models(raw_data)
        if family_map:
            self._quota_family_map = family_map
            self._quota_family_members = family_members
            logger.debug(
                "已同步上游配额分组: families=%d, models=%d",
                len(self._quota_family_members),
                len(family_map),
            )
        return family_map

    def _parse_raw_models(self, raw_data: object) -> list[dict[str, object]]:
        """解析 Google ListModels 的原始 protobuf 数组结构。"""
        return _wire_parse_raw_models(raw_data)


# 单例实例
model_discovery = ModelDiscoveryService()
