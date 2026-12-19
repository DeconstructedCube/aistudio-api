import pytest


def test_apply_set_cookies_and_filter_host_only():
    from aistudio_api.infrastructure.account.cookie_codec import (
        apply_set_cookies,
        filter_minimal_cookies,
    )

    cookies = {
        "SID": "sid_1",
        "SAPISID": "sapisid_1",
        "LSID": "lsid_1",
        "__Host-1PLSID": "h_lsid_1",
        "__Secure-1PSIDTS": "old_ts",
    }
    # Default RPC filter excludes LSID & __Host-*
    rpc_cookies = filter_minimal_cookies(cookies, include_account_host=False)
    assert "LSID" not in rpc_cookies
    assert "__Host-1PLSID" not in rpc_cookies
    assert rpc_cookies["__Secure-1PSIDTS"] == "old_ts"

    # RotateCookies filter includes LSID & __Host-1PLSID
    rot_cookies = filter_minimal_cookies(cookies, include_account_host=True)
    assert rot_cookies["LSID"] == "lsid_1"
    assert rot_cookies["__Host-1PLSID"] == "h_lsid_1"

    set_cookie_headers = [
        "__Secure-1PSIDTS=new_ts_val; Path=/; Domain=.google.com; Secure; HttpOnly",
        "SIDCC=new_sidcc_val; Path=/; Domain=.google.com; Secure",
        "__Secure-3PSIDTS=deleted; Expires=Thu, 01-Jan-1970 00:00:01 GMT; Path=/",
        "NID=ignore_gstatic; Domain=.gstatic.com; Path=/",
        "_ga=ignore_non_whitelist; Path=/",
    ]
    updated = apply_set_cookies(cookies, set_cookie_headers)
    assert set(updated) == {"__Secure-1PSIDTS", "SIDCC"}
    assert cookies["__Secure-1PSIDTS"] == "new_ts_val"
    assert cookies["SIDCC"] == "new_sidcc_val"
    assert "_ga" not in cookies


@pytest.mark.asyncio
async def test_rotate_google_cookies_and_sibling_sync(tmp_path):
    import httpx

    from aistudio_api.application.account_service import AccountService
    from aistudio_api.infrastructure.account.account_prober import (
        probe_aistudio_session,
        rotate_google_cookies,
    )
    from aistudio_api.infrastructure.account.account_store import AccountStore
    from aistudio_api.infrastructure.account.credential_cache import (
        load_cookies_from_auth_file,
    )
    from aistudio_api.infrastructure.gateway.session import (
        GatewaySession,
        SessionContext,
    )

    # 1. Missing rotation seed skips call cleanly
    res_skip = await rotate_google_cookies({"SID": "s1", "SAPISID": "sap1"})
    assert res_skip["ok"] is False
    assert res_skip.get("skipped") == "missing_seed"

    # 2. Mock RotateCookies endpoint & session probe
    def mock_handler(request: httpx.Request) -> httpx.Response:
        if "RotateCookies" in str(request.url):
            assert "LSID=lsid_shared" in request.headers.get("cookie", "")
            return httpx.Response(
                200,
                headers=[
                    (
                        "Set-Cookie",
                        "__Secure-1PSIDTS=rotated_ts_999; Path=/; Domain=.google.com; Secure; HttpOnly",
                    ),
                    (
                        "Set-Cookie",
                        "SIDCC=rotated_sidcc_888; Path=/; Domain=.google.com",
                    ),
                ],
                content=b'[null,"-1234567890"]',
            )
        if str(request.url) == "https://aistudio.google.com/":
            if "dead_sid" in request.headers.get("cookie", ""):
                return httpx.Response(
                    302,
                    headers={"Location": "https://aistudio.google.com/welcome"},
                )
            return httpx.Response(200, text="<html>AI Studio</html>")
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(mock_handler))
    try:
        # Test session liveness probe
        alive_ok, reason_ok = await probe_aistudio_session(
            {"SID": "live_sid", "SAPISID": "sap1"}, client=mock_client
        )
        assert alive_ok is True
        assert reason_ok == "ok"

        alive_dead, reason_dead = await probe_aistudio_session(
            {"SID": "dead_sid", "SAPISID": "sap1"}, client=mock_client
        )
        assert alive_dead is False
        assert reason_dead == "signed_out"

        # Test multi-account sibling synchronization on rotation
        store = AccountStore(accounts_dir=tmp_path / "accounts_rot_sync")
        svc = AccountService(store)

        # u/0 has LSID, u/1 shares the same SAPISID session anchor
        acc_u0 = svc.save_account_from_cookies(
            name="Account u/0",
            email="u0@gmail.com",
            storage_state={
                "cookies": [
                    {"name": "SID", "value": "shared_sid"},
                    {"name": "SAPISID", "value": "shared_sapisid"},
                    {"name": "LSID", "value": "lsid_shared"},
                    {"name": "__Secure-1PSIDTS", "value": "initial_ts"},
                ]
            },
            auth_user="0",
            cookie_id="cid_shared",
        )
        acc_u1 = svc.save_account_from_cookies(
            name="Account u/1",
            email="u1@gmail.com",
            storage_state={
                "cookies": [
                    {"name": "SID", "value": "shared_sid"},
                    {"name": "SAPISID", "value": "shared_sapisid"},
                ]
            },
            auth_user="1",
            cookie_id="cid_shared",
        )

        session = GatewaySession()
        u1_auth_path = store.get_auth_path(acc_u1.id)
        assert u1_auth_path is not None
        session.set_ready_context(
            SessionContext(
                auth_user="1",
                auth_file=str(u1_auth_path),
                cookies=load_cookies_from_auth_file(u1_auth_path),
                cookie_id="cid_shared",
            )
        )

        # Rotate via u/1 (which borrows LSID from sibling u/0 and updates both u/0 and u/1 + active session!)
        rot_result = await svc.rotate_account_cookies(
            acc_u1.id, session=session, client=mock_client
        )
        assert rot_result["ok"] is True
        updated_list = rot_result.get("updated")
        assert isinstance(updated_list, list) and "__Secure-1PSIDTS" in updated_list

        # Verify both u/0 and u/1 on disk received the rotated cookies
        u0_cookies = load_cookies_from_auth_file(store.get_auth_path(acc_u0.id))
        u1_cookies = load_cookies_from_auth_file(store.get_auth_path(acc_u1.id))
        assert u0_cookies["__Secure-1PSIDTS"] == "rotated_ts_999"
        assert u1_cookies["__Secure-1PSIDTS"] == "rotated_ts_999"
        assert u0_cookies["SIDCC"] == "rotated_sidcc_888"
        assert u1_cookies["SIDCC"] == "rotated_sidcc_888"

        # Verify active in-memory session context was updated immediately
        assert session.active_context is not None
        assert session.active_context.cookies["__Secure-1PSIDTS"] == "rotated_ts_999"
    finally:
        await mock_client.aclose()


@pytest.mark.asyncio
async def test_pro_account_bundle_and_cookie_import_preserves_pro_tier(
    tmp_path, monkeypatch
):
    """Verify importing a Pro account via bundle, Cookie-Editor JSON array, or g1Tier=TIER1 never downgrades to Free."""
    import json
    from unittest.mock import AsyncMock

    from aistudio_api.api import routes_accounts
    from aistudio_api.api.account_schemas import (
        ImportBundleRequest,
        UpdateTierRequest,
    )
    from aistudio_api.api.routes_accounts import (
        import_bundle,
        update_account_tier_manual,
    )
    from aistudio_api.application.account_service import AccountService
    from aistudio_api.infrastructure.account.account_store import AccountStore
    from aistudio_api.infrastructure.account.benefit_tier import (
        normalize_benefit_tier,
        parse_benefit_tier_response,
    )
    from aistudio_api.infrastructure.account.cookie_codec import parse_raw_cookies
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    # 1. Tier normalization & extended response shapes
    assert normalize_benefit_tier("TIER1") == "Pro"
    assert normalize_benefit_tier("TIER2") == "Ultra"
    assert normalize_benefit_tier("Google AI Pro") == "Pro"
    assert parse_benefit_tier_response("[[1]]") == "Pro"
    assert parse_benefit_tier_response("[null, 1]") == "Free"
    assert parse_benefit_tier_response("[null,1,0]") == "Free"
    assert parse_benefit_tier_response("[1,null,0]") == "Pro"
    assert parse_benefit_tier_response('["TIER1"]') == "Pro"

    # Re-importing an existing misclassified Pro account with newly probed Free must correct it to Free
    reimport_store = AccountStore(accounts_dir=tmp_path / "accounts_reimport_tier")
    old_acc = reimport_store.save_account(
        name="Mixed Tier",
        email="free_real@gmail.com",
        storage_state={"cookies": [{"name": "SID", "value": "old_s"}]},
        auth_user="0",
        tier="Pro",
    )
    assert old_acc.tier == "Pro"
    updated_acc = reimport_store.save_account(
        name="Mixed Tier",
        email="free_real@gmail.com",
        storage_state={"cookies": [{"name": "SID", "value": "new_s"}]},
        auth_user="0",
        tier="Free",
        tier_checked_at=123456.0,
    )
    assert updated_acc.id == old_acc.id
    assert updated_acc.tier == "Free"
    assert updated_acc.tier_checked_at == 123456.0
    assert updated_acc.tier_probe_version == 2
    # Omitting tier (tier=None) still preserves existing tier
    preserved_acc = reimport_store.save_account(
        name="Mixed Tier",
        email="free_real@gmail.com",
        storage_state={"cookies": [{"name": "SID", "value": "new_s2"}]},
        auth_user="0",
        tier=None,
    )
    assert preserved_acc.tier == "Free"

    # 2. Netscape #HttpOnly_ prefix and domain priority
    netscape_httponly = (
        "#HttpOnly_.google.com\tTRUE\t/\tTRUE\t0\t__Secure-1PSID\tgood_psid\n"
        ".google.com\tTRUE\t/\tTRUE\t0\tSAPISID\tgood_sapisid"
    )
    parsed_ns = parse_raw_cookies(netscape_httponly)
    assert parsed_ns["__Secure-1PSID"] == "good_psid"
    assert parsed_ns["SAPISID"] == "good_sapisid"

    # 3. Bundle import without explicit tier probes upstream and keeps Pro
    monkeypatch.setattr(
        routes_accounts, "probe_account_benefit_tier", AsyncMock(return_value="Pro")
    )
    monkeypatch.setattr(
        routes_accounts,
        "probe_account_email",
        AsyncMock(return_value="pro_user@gmail.com"),
    )
    store = AccountStore(accounts_dir=tmp_path / "accounts_pro_bundle")
    svc = AccountService(store)

    cookie_editor_json = json.dumps(
        [
            {"name": "SAPISID", "value": "sap_pro", "domain": ".google.com"},
            {"name": "SID", "value": "sid_pro", "domain": ".google.com"},
        ]
    )
    res = await import_bundle(
        ImportBundleRequest(content=cookie_editor_json),
        account_service=svc,
    )
    assert res.imported_count == 1
    assert res.accounts[0].tier == "Pro"

    # 4. Manual tier override endpoint updates tier & invalidates model cache
    updated = await update_account_tier_manual(
        account_id=res.accounts[0].id,
        req=UpdateTierRequest(tier="Ultra"),
        account_service=svc,
    )
    assert updated.tier == "Ultra"

    # 5. Fallback models include gemini-helium, gemini-4-hydrogen & gemini-decision-2, and omit retired gemini-4-argon
    fallback = await model_discovery.get_models(force_refresh=True)
    fallback_ids = {m.get("id") for m in fallback}
    assert "gemini-helium" in fallback_ids
    assert "gemini-4-hydrogen" in fallback_ids
    assert "gemini-decision-2" in fallback_ids
    assert "gemini-4-argon" not in fallback_ids


@pytest.mark.asyncio
async def test_refresh_all_account_tiers_endpoint_reclassifies_stale_free_account(
    tmp_path, monkeypatch
):
    """POST /api/accounts/refresh-tiers must re-probe all accounts and fix misclassified Pro -> Free."""
    import httpx

    from aistudio_api.api.app import app
    from aistudio_api.api.state import runtime_state
    from aistudio_api.application.account_service import AccountService
    from aistudio_api.config import settings
    from aistudio_api.infrastructure.account.account_store import AccountStore

    store = AccountStore(accounts_dir=tmp_path / "accounts_refresh_all")
    svc = AccountService(store)
    acc_pro = svc.save_account_from_cookies(
        name="Real Pro",
        email="pro@example.test",
        storage_state={"cookies": [{"name": "SID", "value": "s_pro"}]},
        auth_user="0",
        tier="Pro",
    )
    acc_free = svc.save_account_from_cookies(
        name="Wrongly Pro",
        email="free@example.test",
        storage_state={"cookies": [{"name": "SID", "value": "s_free"}]},
        auth_user="0",
        tier="Pro",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        cookie = request.headers.get("cookie", "")
        if "s_pro" in cookie:
            return httpx.Response(200, text="[1,null,0]")
        return httpx.Response(200, text="[null,1,0]")

    real_async_client = httpx.AsyncClient

    class PatchedAsyncClient(real_async_client):
        def __init__(self, *args, **kwargs):
            if "transport" not in kwargs:
                kwargs.pop("proxy", None)
                kwargs.pop("http2", None)
                kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", PatchedAsyncClient)
    # Even when tier_checked_at is fresh (just checked under v1 parser), startup auto_refresh_tiers
    # must still re-probe accounts with tier_probe_version < 2 once after upgrade.
    import time as _time

    from aistudio_api.application.background_tasks import auto_refresh_tiers

    acc_free.tier_checked_at = _time.time()
    acc_free.tier_probe_version = 1
    acc_pro.tier_checked_at = _time.time()
    acc_pro.tier_probe_version = 2
    startup_summary = await auto_refresh_tiers(store, None, force=False)
    assert startup_summary == {"checked": 1, "updated": 1, "upgraded": 0}
    assert store.get_account(acc_free.id).tier == "Free"  # type: ignore[union-attr]
    assert store.get_account(acc_free.id).tier_probe_version == 2  # type: ignore[union-attr]

    # Restore acc_free to Pro to verify manual POST /api/accounts/refresh-tiers force=True
    store.update_account_tier(acc_free.id, "Pro")

    monkeypatch.setattr(settings, "web_password", None)
    from aistudio_api.api.dependencies import get_account_service

    orig_svc = runtime_state.account_service
    orig_client = runtime_state.client
    runtime_state.account_service = svc
    runtime_state.client = None
    app.dependency_overrides[get_account_service] = lambda: svc
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as cli:
            resp = await cli.post("/api/accounts/refresh-tiers")
            assert resp.status_code == 200
            data = resp.json()
            assert data["ok"] is True
            assert data["checked"] == 2
            assert data["updated"] == 1
        assert store.get_account(acc_pro.id).tier == "Pro"  # type: ignore[union-attr]
        assert store.get_account(acc_free.id).tier == "Free"  # type: ignore[union-attr]
    finally:
        app.dependency_overrides.pop(get_account_service, None)
        runtime_state.account_service = orig_svc
        runtime_state.client = orig_client
