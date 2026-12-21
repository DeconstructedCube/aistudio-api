"""Background maintenance tasks for tier probing and rolling cookie rotation."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

import httpx

from aistudio_api.config import settings
from aistudio_api.infrastructure.account import (
    account_prober,
    cookie_codec,
    credential_cache,
)
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery
from aistudio_api.infrastructure.utils.logger import get_logger

if TYPE_CHECKING:
    from aistudio_api.application.account_rotator import AccountRotator
    from aistudio_api.application.account_service import AccountService
    from aistudio_api.infrastructure.account.account_store import AccountStore
    from aistudio_api.infrastructure.gateway.client import AIStudioClient

logger = get_logger("background")


async def auto_refresh_tiers(
    account_store: AccountStore,
    client: AIStudioClient | None,
    *,
    force: bool = False,
) -> dict[str, int]:
    """Probe missing emails and stale (or all, when force=True) benefit tiers."""
    from aistudio_api.infrastructure.account.account_models import (
        CURRENT_TIER_PROBE_VERSION,
    )

    now_ts = time.time()
    accounts_to_check = [
        a
        for a in account_store.list_accounts()
        if force
        or not a.email
        or (a.tier_checked_at is None)
        or (a.tier_probe_version < CURRENT_TIER_PROBE_VERSION)
        or (now_ts - (a.tier_checked_at or 0) > 86400 * 3)
    ]
    if not accounts_to_check:
        return {"checked": 0, "updated": 0, "upgraded": 0}

    logger.info("校验账号邮箱与订阅等级: 待检测=%d", len(accounts_to_check))
    upgraded_count = 0
    updated_count = 0
    checked_count = 0
    sem = asyncio.Semaphore(4)

    async with httpx.AsyncClient(
        timeout=8.0, proxy=settings.proxy_url, follow_redirects=True, http2=True
    ) as probe_client:

        async def _check_one(a) -> None:
            nonlocal checked_count, updated_count, upgraded_count
            apath = account_store.get_auth_path(a.id)
            if not apath:
                return
            async with sem:
                try:
                    cdict = credential_cache.load_cookies_from_auth_file(apath)
                    if not cdict:
                        return
                    if not a.email:
                        em = await account_prober.probe_account_email(
                            cdict,
                            auth_user=a.auth_user or "0",
                            client=probe_client,
                        )
                        if em:
                            account_store.update_account_email(a.id, em)
                    old_tier = a.tier or "Free"
                    probed_tier = await account_prober.probe_account_benefit_tier(
                        cdict,
                        auth_user=a.auth_user or "0",
                        client=probe_client,
                        default=None,
                    )
                    if probed_tier is None:
                        logger.debug(
                            "账号 %s (u/%s) 订阅等级探测未成功，保留原等级 %s",
                            a.id,
                            a.auth_user,
                            old_tier,
                        )
                        return
                    checked_count += 1
                    resolved_tier = (
                        "Ultra_20X"
                        if old_tier == "Ultra_20X" and probed_tier == "Ultra"
                        else probed_tier
                    )
                    account_store.update_account_tier(
                        a.id, resolved_tier, checked_at=now_ts
                    )
                    active_now = account_store.get_active_account()
                    if (
                        active_now is not None
                        and active_now.id == a.id
                        and client is not None
                        and client.session is not None
                    ):
                        client.session._tier = resolved_tier
                        if client.session.active_context is not None:
                            client.session.active_context.tier = resolved_tier
                    if resolved_tier != old_tier:
                        updated_count += 1
                        if old_tier == "Free" and resolved_tier != "Free":
                            upgraded_count += 1
                        model_discovery.invalidate_cache()
                        logger.info(
                            "账号订阅等级更新: id=%s (u/%s) %s -> %s",
                            a.id,
                            a.auth_user,
                            old_tier,
                            resolved_tier,
                        )
                except Exception as e:
                    logger.debug("账号 %s 订阅检测失败: %s", a.id, e)

        await asyncio.gather(*(_check_one(a) for a in accounts_to_check))

    logger.info(
        "账号校验完成: 已检测=%d, 等级变更=%d, 付费升级=%d",
        checked_count,
        updated_count,
        upgraded_count,
    )
    return {
        "checked": checked_count,
        "updated": updated_count,
        "upgraded": upgraded_count,
    }


async def cookie_rotation_loop(
    account_store: AccountStore,
    account_service: AccountService,
    rotator: AccountRotator,
    client: AIStudioClient,
    *,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """后台定时轮换账号滚动 Cookie (__Secure-1PSIDTS / SIDCC)，间隔 7 分钟。"""
    await sleep_fn(5.0)
    while True:
        try:
            now_ts = time.time()
            seen_anchors: set[tuple[str, str]] = set()
            accounts = account_store.list_accounts()
            async with httpx.AsyncClient(
                timeout=15.0, proxy=settings.proxy_url, follow_redirects=False
            ) as rot_client:
                for acc in accounts:
                    if not acc.enabled:
                        continue
                    st = rotator.get_account_stats(acc.id)
                    if st and st.session_expired:
                        continue
                    last_rot = acc.last_rotated_at or 0.0
                    if last_rot and (now_ts - last_rot < 420.0):
                        continue
                    apath = account_store.get_auth_path(acc.id)
                    if not apath:
                        continue
                    cdict = credential_cache.load_cookies_from_auth_file(apath)
                    if not cdict:
                        continue
                    cookie_id = acc.cookie_id or ""
                    anchor = cookie_codec.compute_session_anchor(cdict)
                    if anchor:
                        session_key = (anchor, cookie_id)
                        if session_key in seen_anchors:
                            continue
                        seen_anchors.add(session_key)
                    before_ts = cdict.get("__Secure-1PSIDTS", "")
                    rot_res = await account_service.rotate_account_cookies(
                        acc.id,
                        client.session,
                        client=rot_client,
                        respect_backoff=True,
                    )
                    if rot_res.get(
                        "stale"
                    ) is True or not account_service.is_cookie_generation_current(
                        acc.id, cookie_id
                    ):
                        continue
                    status_code = rot_res.get("status", 0)
                    if (
                        status_code == 429
                        or rot_res.get("skipped") == "rate_limit_backoff"
                    ):
                        continue
                    if status_code == 401:
                        alive, _ = await account_prober.probe_aistudio_session(
                            cdict, client=rot_client
                        )
                        if not account_service.is_cookie_generation_current(
                            acc.id, cookie_id
                        ):
                            continue
                        if not alive:
                            rotator.record_session_expired(acc.id)
                        continue
                    new_cdict = rot_res.get("cookies")
                    after_ts = (
                        new_cdict.get("__Secure-1PSIDTS", "")
                        if isinstance(new_cdict, dict)
                        else ""
                    )
                    if (
                        status_code == 200
                        and before_ts
                        and after_ts
                        and before_ts == after_ts
                    ):
                        alive, _ = await account_prober.probe_aistudio_session(
                            new_cdict if isinstance(new_cdict, dict) else cdict,
                            client=rot_client,
                        )
                        if not account_service.is_cookie_generation_current(
                            acc.id, cookie_id
                        ):
                            continue
                        if not alive:
                            rotator.record_session_expired(acc.id)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.debug("后台 Cookie 轮换巡检异常: %s", e)
        await sleep_fn(60.0)
