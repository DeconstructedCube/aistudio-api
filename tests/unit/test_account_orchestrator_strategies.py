"""Unit tests for account_orchestrator session drift, strategies, and cooldowns."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from aistudio_api.api.state import runtime_state
from aistudio_api.application.account_orchestrator import (
    ensure_active_account,
    try_switch_account,
)
from aistudio_api.application.account_rotator import AccountRotator
from aistudio_api.application.account_service import AccountService
from aistudio_api.application.rotator_stats import AccountStats
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.session import GatewaySession


async def _prepare_drifting_account_runtime(tmp_path, monkeypatch):
    """建立有效 Cookie 会话，并允许测试单独改变注册表模拟已有漂移。"""
    from aistudio_api.application import account_orchestrator

    store = AccountStore(accounts_dir=tmp_path / "accounts")
    service = AccountService(store)
    first = service.save_account_from_cookies(
        name="会话账号",
        email="first@example.test",
        storage_state={"cookies": [{"name": "SID", "value": "first-cookie"}]},
        cookie_id="generation-first",
    )
    second = service.save_account_from_cookies(
        name="目标账号",
        email="second@example.test",
        storage_state={"cookies": [{"name": "SID", "value": "second-cookie"}]},
        cookie_id="generation-second",
    )
    session = GatewaySession()
    await service.activate_account(first.id, session)
    client = MagicMock(spec=AIStudioClient)
    client.session = session
    rotator = AccountRotator(store)
    monkeypatch.setattr(runtime_state, "account_service", service)
    monkeypatch.setattr(runtime_state, "client", client)
    monkeypatch.setattr(runtime_state, "rotator", rotator)
    monkeypatch.setattr(account_orchestrator, "_last_switch_time", 0.0)
    return service, session, rotator, first, second


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", [0, 1])
@pytest.mark.parametrize("disable_previous", [False, True])
async def test_ensure_active_account_rebinds_drifted_session(
    tmp_path, monkeypatch, attempt, disable_previous
):
    """每次尝试都必须将实际会话同步到注册表目标，包括禁用触发的回退。"""
    service, session, _, first, second = await _prepare_drifting_account_runtime(
        tmp_path, monkeypatch
    )
    if disable_previous:
        service.toggle_account_enabled(first.id, False)
        current = service.get_active_account()
        assert current is not None and current.id == second.id
    else:
        service.set_active_account(second.id)

    await ensure_active_account(attempt=attempt, model="gemini-2.5-flash")

    context = session.active_context
    assert context is not None
    assert context.auth_file == str(service.get_account_auth_path(second.id))
    assert context.cookie_id == second.cookie_id
    assert context.cookies["SID"] == "second-cookie"


@pytest.mark.asyncio
async def test_try_switch_rebinds_metadata_fallback_before_reusing(
    tmp_path, monkeypatch
):
    """注册表回退不等于已完成切号，返回成功前必须实际交接凭据。"""
    service, session, _, first, second = await _prepare_drifting_account_runtime(
        tmp_path, monkeypatch
    )
    service.toggle_account_enabled(first.id, False)
    current = service.get_active_account()
    assert current is not None and current.id == second.id

    assert await try_switch_account(
        model="gemini-2.5-flash", failed_account_id=first.id
    )

    context = session.active_context
    assert context is not None
    assert context.auth_file == str(service.get_account_auth_path(second.id))
    assert context.cookie_id == second.cookie_id


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", [0, 1])
@pytest.mark.parametrize("unavailable_reason", ["disabled", "expired"])
async def test_no_available_accounts_clear_session_and_block_attempt(
    tmp_path, monkeypatch, attempt, unavailable_reason
):
    """全部禁用或失效时立即拒绝新尝试，不能继续保留旧就绪会话。"""
    from fastapi import HTTPException

    service, session, rotator, first, second = await _prepare_drifting_account_runtime(
        tmp_path, monkeypatch
    )
    for account in (first, second):
        if unavailable_reason == "disabled":
            service.toggle_account_enabled(account.id, False)
        else:
            rotator.record_session_expired(account.id)

    with pytest.raises(HTTPException) as exc_info:
        await ensure_active_account(attempt=attempt, model="gemini-2.5-flash")

    assert exc_info.value.status_code == (
        401 if unavailable_reason == "expired" else 503
    )
    assert session.is_ready is False
    assert session.active_context is None or not session.active_context.is_usable()


@pytest.mark.asyncio
async def test_try_switch_without_candidates_clears_disabled_session(
    tmp_path, monkeypatch
):
    """无备用账号的失败切号必须清除已有的禁用会话。"""
    service, session, _, first, second = await _prepare_drifting_account_runtime(
        tmp_path, monkeypatch
    )
    for account in (first, second):
        service.toggle_account_enabled(account.id, False)

    assert not await try_switch_account(failed_account_id=first.id)
    assert session.is_ready is False


@pytest.mark.asyncio
async def test_concurrent_reuse_synchronizes_drifted_session_once(
    tmp_path, monkeypatch
):
    """并发复用先实际修复漂移，再复用具体会话，避免级联重复激活。"""
    service, session, _, first, second = await _prepare_drifting_account_runtime(
        tmp_path, monkeypatch
    )
    service.set_active_account(second.id)
    activation = AsyncMock(wraps=service.activate_account)
    monkeypatch.setattr(service, "activate_account", activation)

    results = await asyncio.gather(
        *(try_switch_account(failed_account_id=first.id) for _ in range(5))
    )

    assert all(results)
    assert activation.await_count == 1
    assert session.active_context is not None
    assert session.active_context.auth_file == str(
        service.get_account_auth_path(second.id)
    )


@pytest.mark.asyncio
async def test_concurrent_reuse_keeps_already_bound_session(tmp_path, monkeypatch):
    """已绑定到健康账号的并发请求可直接复用，无须重新激活。"""
    service, session, _, first, second = await _prepare_drifting_account_runtime(
        tmp_path, monkeypatch
    )
    await service.activate_account(second.id, session)
    original_context = session.active_context
    activation = AsyncMock(wraps=service.activate_account)
    monkeypatch.setattr(service, "activate_account", activation)

    results = await asyncio.gather(
        *(try_switch_account(failed_account_id=first.id) for _ in range(5))
    )

    assert all(results)
    activation.assert_not_awaited()
    assert session.active_context is original_context


@pytest.mark.asyncio
async def test_stale_cookie_result_rebinds_current_generation(tmp_path, monkeypatch):
    """忽略旧认证结果时，成功重试仍必须使用刚导入的 Cookie 代际。"""
    service, session, rotator, _, second = await _prepare_drifting_account_runtime(
        tmp_path, monkeypatch
    )
    await service.activate_account(second.id, session)
    previous_generation = second.cookie_id
    imported = service.save_account_from_cookies(
        name=second.name,
        email=second.email,
        account_id=second.id,
        storage_state={"cookies": [{"name": "SID", "value": "reimported-cookie"}]},
        cookie_id="generation-reimported",
    )

    assert await try_switch_account(
        failed_account_id=second.id,
        expected_cookie_id=previous_generation,
    )

    assert session.active_context is not None
    assert session.active_context.cookie_id == imported.cookie_id
    assert session.active_context.cookies["SID"] == "reimported-cookie"
    stats = rotator.get_account_stats(second.id)
    assert stats is not None and stats.auth_errors == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", [0, 1])
@pytest.mark.parametrize("metadata_change", ["auth_user", "tier"])
async def test_ensure_active_account_refreshes_changed_metadata(
    tmp_path, monkeypatch, attempt, metadata_change
):
    """凭据路径和代际不变时，登录索引或权益变化仍必须更新请求会话。"""
    service, session, _, first, _ = await _prepare_drifting_account_runtime(
        tmp_path, monkeypatch
    )
    original_context = session.active_context
    assert original_context is not None
    if metadata_change == "auth_user":
        service.save_account_from_cookies(
            name=first.name,
            email=first.email,
            account_id=first.id,
            storage_state={"cookies": [{"name": "SID", "value": "first-cookie"}]},
            cookie_id=first.cookie_id,
            auth_user="1",
        )
    else:
        assert service.update_account_tier(first.id, "Pro")

    await ensure_active_account(attempt=attempt, model="gemini-2.5-flash")

    account = service.get_active_account()
    context = session.active_context
    assert account is not None and context is not None
    assert context is not original_context
    assert context.auth_file == original_context.auth_file
    assert context.cookie_id == original_context.cookie_id
    assert context.auth_user == account.auth_user
    assert context.tier == account.tier


@pytest.mark.asyncio
async def test_waiting_expired_request_records_original_account_before_concurrent_reuse(
    tmp_path, monkeypatch
):
    """A 的失效结果等锁期间切到 B，仍须隔离 A 并保留 B 的就绪会话。"""
    import time

    from aistudio_api.application import account_orchestrator

    service, session, rotator, first, second = await _prepare_drifting_account_runtime(
        tmp_path, monkeypatch
    )
    async with account_orchestrator._get_switch_lock():
        pending = asyncio.create_task(
            try_switch_account(
                model="gemini-3.8-flash",
                failed_account_id=first.id,
                is_session_expired=True,
                expected_cookie_id=first.cookie_id,
            )
        )
        await asyncio.sleep(0)
        assert not pending.done()
        await service.activate_account(second.id, session)
        context = session.active_context
        monkeypatch.setattr(account_orchestrator, "_last_switch_time", time.time())

    assert await asyncio.wait_for(pending, timeout=0.5)
    first_stats = rotator.get_account_stats(first.id)
    second_stats = rotator.get_account_stats(second.id)
    assert first_stats is not None and first_stats.session_expired
    assert second_stats is not None and not second_stats.session_expired
    assert session.active_context is context


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_credentials", ["missing_auth", "empty_cookies"])
async def test_invalid_current_credentials_fail_over_to_healthy_account(
    tmp_path, monkeypatch, invalid_credentials
):
    """当前账号无法绑定时仍应使用健康备用账号，测试全程保留凭据文件。"""
    service, session, _, first, second = await _prepare_drifting_account_runtime(
        tmp_path, monkeypatch
    )
    if invalid_credentials == "missing_auth":
        original_auth_path = service.get_account_auth_path
        monkeypatch.setattr(
            service,
            "get_account_auth_path",
            lambda account_id: (
                None if account_id == first.id else original_auth_path(account_id)
            ),
        )
    else:
        service.save_account_from_cookies(
            name=first.name,
            email=first.email,
            account_id=first.id,
            storage_state={"cookies": []},
            cookie_id="empty-cookie-generation",
        )

    await ensure_active_account(attempt=0, model="gemini-3.8-flash")

    account = service.get_active_account()
    context = session.active_context
    assert account is not None and account.id == second.id
    assert context is not None
    assert context.auth_file == str(service.get_account_auth_path(second.id))
    assert context.cookies["SID"] == "second-cookie"


@pytest.mark.asyncio
async def test_all_accounts_rate_limited_returns_429_and_keeps_session(
    tmp_path, monkeypatch
):
    """全员在某模型 429 冷却时应返回 429 与 Retry-After，且不清空其他模型可用的会话。"""
    from fastapi import HTTPException

    _service, session, rotator, first, second = await _prepare_drifting_account_runtime(
        tmp_path, monkeypatch
    )
    rotator.record_rate_limited(first.id, model="gemini-2.5-flash")
    rotator.record_rate_limited(second.id, model="gemini-2.5-flash")

    with pytest.raises(HTTPException) as exc_info:
        await ensure_active_account(attempt=0, model="gemini-2.5-flash")

    assert exc_info.value.status_code == 429
    assert exc_info.value.headers is not None
    assert int(exc_info.value.headers["Retry-After"]) >= 1
    assert session.is_ready is True

    # 其他未限流模型仍可直接复用当前会话
    ctx = await ensure_active_account(attempt=0, model="gemini-2.5-pro")
    assert ctx is not None


@pytest.mark.asyncio
async def test_round_robin_strategy_rotates_accounts_per_request(tmp_path, monkeypatch):
    """round_robin 策略下每次初始请求应均衡轮转可用账号，而非死守当前账号。"""
    from aistudio_api.infrastructure.config import invalidate_config_cache

    cfg = tmp_path / "rr_cfg.yaml"
    cfg.write_text("rotator:\n  strategy: round_robin\n", encoding="utf-8")
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg))
    invalidate_config_cache()
    try:
        service, session, _, first, second = await _prepare_drifting_account_runtime(
            tmp_path, monkeypatch
        )
        ctx1 = await ensure_active_account(attempt=0, model="gemini-3.8-flash")
        assert ctx1 is not None
        first_chosen = service.get_active_account()
        assert first_chosen is not None

        ctx2 = await ensure_active_account(attempt=0, model="gemini-3.8-flash")
        assert ctx2 is not None
        second_chosen = service.get_active_account()
        assert second_chosen is not None
        assert second_chosen.id != first_chosen.id
        assert {first_chosen.id, second_chosen.id} == {first.id, second.id}
        assert session.active_context is ctx2
    finally:
        invalidate_config_cache()


@pytest.mark.asyncio
async def test_sticky_strategy_rotates_when_stickiness_threshold_exceeded(
    tmp_path, monkeypatch
):
    """sticky 策略在当前账号达到 stickiness_threshold 后应自动轮转至更空闲账号。"""
    from aistudio_api.infrastructure.config import invalidate_config_cache

    cfg = tmp_path / "sticky_thresh_cfg.yaml"
    cfg.write_text(
        "rotator:\n  strategy: sticky\n  stickiness_threshold: 0.8\n"
        "tier_quotas:\n  Free:\n    default_limit: 10\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg))
    invalidate_config_cache()
    try:
        service, _, rotator, first, second = await _prepare_drifting_account_runtime(
            tmp_path, monkeypatch
        )
        # 8 / 10 = 0.8 >= stickiness_threshold (0.8)
        for _ in range(8):
            rotator.record_success(first.id, model="custom-model")

        await ensure_active_account(attempt=0, model="custom-model")
        active = service.get_active_account()
        assert active is not None and active.id == second.id
    finally:
        invalidate_config_cache()


@pytest.mark.asyncio
async def test_sticky_strategy_stays_sticky_when_all_accounts_exceed_threshold_and_for_decision_mixed_tiers(
    tmp_path, monkeypatch
):
    """全员超过软阈值或混合 Free/Pro 池调用 decision 模型时，sticky 模式不得退化为每次调用都轮换账号。"""
    from aistudio_api.infrastructure.config import (
        invalidate_config_cache,
        resolve_tier_quota_limits,
    )

    cfg = tmp_path / "sticky_all_over.yaml"
    cfg.write_text(
        "rotator:\n"
        "  strategy: sticky\n"
        "  stickiness_bonus: 400.0\n"
        "  stickiness_threshold: 0.8\n"
        "  tier_weights:\n"
        "    Free: 0.0\n"
        "    Pro: 1.0\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg))
    invalidate_config_cache()
    try:
        assert resolve_tier_quota_limits("Free", "gemini-decision-1").daily_limit == 200
        assert resolve_tier_quota_limits("Pro", "gemini-decision-1").daily_limit == 500

        store = AccountStore(accounts_dir=tmp_path / "accounts_decision_sticky")
        service = AccountService(store)
        pro_acc = service.save_account_from_cookies(
            name="Pro u/0",
            email="pro@example.test",
            storage_state={"cookies": [{"name": "SID", "value": "sid_pro"}]},
            cookie_id="cid_pro",
            tier="Pro",
        )
        free_acc = service.save_account_from_cookies(
            name="Free u/0",
            email="free@example.test",
            storage_state={"cookies": [{"name": "SID", "value": "sid_free"}]},
            cookie_id="cid_free",
            tier="Free",
        )
        session = GatewaySession()
        await service.activate_account(pro_acc.id, session)
        client = MagicMock(spec=AIStudioClient)
        client.session = session
        rotator = AccountRotator(store)
        monkeypatch.setattr(runtime_state, "account_service", service)
        monkeypatch.setattr(runtime_state, "rotator", rotator)
        monkeypatch.setattr(runtime_state, "client", client)

        # 1. Mixed Pro + Free pool: repeated decision calls stay sticky on active Pro account
        for _ in range(50):
            ctx = await ensure_active_account(
                attempt=0, model="models/gemini-decision-1"
            )
            assert ctx is not None
            active = service.get_active_account()
            assert active is not None and active.id == pro_acc.id
            rotator.record_success(pro_acc.id, model="models/gemini-decision-1")

        # 2. All accounts above stickiness_threshold (0.8): must stay sticky until actual 429
        for _ in range(400):
            rotator.record_success(pro_acc.id, model="models/gemini-decision-1")
        for _ in range(180):
            rotator.record_success(free_acc.id, model="models/gemini-decision-1")

        chosen_ids = []
        for _ in range(5):
            ctx = await ensure_active_account(
                attempt=0, model="models/gemini-decision-1"
            )
            assert ctx is not None
            active = service.get_active_account()
            assert active is not None
            chosen_ids.append(active.id)
            rotator.record_success(active.id, model="models/gemini-decision-1")
        assert len(set(chosen_ids)) == 1
    finally:
        invalidate_config_cache()


def test_clear_model_cooldown_preserves_auth_errors_and_session_expired():
    """按模型清除 429 冷却不得误清除账号级的 auth_errors 或 session_expired 状态。"""
    stats = AccountStats(account_id="acc_iso")
    stats.record_rate_limited("gemini-3.8-flash")
    stats.record_auth_error("gemini-3.8-flash")
    stats.record_session_expired("gemini-3.8-flash")

    stats.clear_cooldown("gemini-3.8-flash")
    assert stats.session_expired is True
    assert stats.auth_errors == 2
    assert stats.get_model_daily("gemini-3.8-flash").cooldown_until == 0.0

    stats.clear_cooldown(None)
    assert stats.session_expired is False
    assert stats.auth_errors == 0


def test_daily_quota_429_locks_until_pacific_midnight():
    """明确标记 daily=True 的 429 应立即进入跨天冷却而非仅 60s 短冷却。"""
    stats = AccountStats(account_id="acc_daily")
    stats.record_rate_limited("gemini-3.8-flash", daily=True)
    rem = stats.get_cooldown_remaining("gemini-3.8-flash")
    assert rem > 60.0 or stats.get_model_daily("gemini-3.8-flash").drip_mode is True
