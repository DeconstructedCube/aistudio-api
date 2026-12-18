import pytest

from aistudio_api.infrastructure.account.cookie_parser import (
    build_makersuite_headers,
    filter_minimal_cookies,
    parse_cookie_string,
)


def test_parse_cookie_string_keeps_allowed_and_skips_unknown_host_only_cookies():
    state = parse_cookie_string("__Host-GAPS=abc; __Host-OTHER=xyz; SID=sid123")
    cookies = state.get("cookies")
    assert isinstance(cookies, list)
    assert cookies == [
        {"name": "__Host-GAPS", "value": "abc"},
        {"name": "SID", "value": "sid123"},
    ]


def test_filter_minimal_cookies_and_makersuite_headers():
    raw_cookies = {
        "__Host-GAPS": "abc",
        "LSID": "lsid123",
        "SID": "sid123",
        "SAPISID": "sapisid123",
        "OSID": "stale_osid",
    }
    minimal = filter_minimal_cookies(raw_cookies)
    assert minimal == {"SID": "sid123", "SAPISID": "sapisid123"}
    headers = build_makersuite_headers(minimal, auth_user="1", tier="Pro")
    assert headers["X-Goog-AuthUser"] == "1"
    assert headers["X-AIStudio-G1-Tier"] == "TIER1"
    assert "SAPISIDHASH " in headers["Authorization"]
    assert "SID=sid123" in headers["Cookie"]


def test_parse_raw_cookies_json_array_and_netscape():
    from aistudio_api.infrastructure.account.cookie_parser import parse_raw_cookies

    # 1. JSON Array 格式
    json_raw = '[{"name": "SAPISID", "value": "sapisid_val"}, {"name": "SID", "value": "sid_val"}]'
    parsed_json = parse_raw_cookies(json_raw)
    assert parsed_json["SAPISID"] == "sapisid_val"
    assert parsed_json["SID"] == "sid_val"

    # 2. Netscape 7 列 Tab 格式
    netscape_raw = ".google.com\tTRUE\t/\tTRUE\t1788678271\tSAPISID\tnetscape_sapisid\n.google.com\tTRUE\t/\tTRUE\t1788678271\tSID\tnetscape_sid"
    parsed_netscape = parse_raw_cookies(netscape_raw)
    assert parsed_netscape["SAPISID"] == "netscape_sapisid"
    assert parsed_netscape["SID"] == "netscape_sid"


@pytest.mark.asyncio
async def test_model_discovery_parse():
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    raw_mock = [
        [
            [
                "models/gemini-3.7-flash",
                None,
                "0.1",
                "Gemini 3.7 Flash",
                "Flagship flash model",
                1000000,
                8192,
                ["generateContent"],
            ],
            [
                "models/gemini-3.1-flash-image",
                None,
                "0.1",
                "Nano Banana 2",
                "Image model",
                32768,
                4096,
                ["generateContent"],
            ],
        ]
    ]
    parsed = model_discovery._parse_raw_models(raw_mock)
    assert len(parsed) == 2
    assert parsed[0]["id"] == "gemini-3.7-flash"
    assert parsed[0]["category"] == "flash"
    assert parsed[1]["id"] == "gemini-3.1-flash-image"
    assert parsed[1]["category"] == "image"


def test_parse_cookie_string_discards_transient_and_telemetry_cookies():
    raw = (
        "SID=sid_val; SAPISID=sapisid_val; __Secure-1PSID=psid_val; "
        "_ga=GA1.2.123; NID=511=nid_val; SIDCC=sidcc_val; LSID=lsid_val; "
        "__Host-1PLSID=host_lsid; __Host-GAPS=host_gaps; __Host-EXTRA=drop_me; "
        "OSID=stale_osid; __Secure-OSID=stale_sec_osid"
    )
    state = parse_cookie_string(raw, discard_transient=True)
    raw_cookies = state.get("cookies")
    assert isinstance(raw_cookies, list)
    names = {c["name"] for c in raw_cookies if isinstance(c, dict)}
    # Core & rotation credentials must be kept
    assert "SID" in names
    assert "SAPISID" in names
    assert "__Secure-1PSID" in names
    assert "SIDCC" in names
    assert "LSID" in names
    assert "__Host-1PLSID" in names
    assert "__Host-GAPS" in names

    # Stale/transient/tracking cookies must be discarded
    assert "_ga" not in names
    assert "NID" not in names
    assert "__Host-EXTRA" not in names
    assert "OSID" not in names
    assert "__Secure-OSID" not in names


@pytest.mark.asyncio
async def test_import_bundle_flow(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from aistudio_api.api import routes_accounts
    from aistudio_api.api.routes_accounts import ImportBundleRequest, import_bundle
    from aistudio_api.application.account_service import AccountService
    from aistudio_api.infrastructure.account.account_store import AccountStore

    monkeypatch.setattr(
        routes_accounts, "probe_account_benefit_tier", AsyncMock(return_value="Free")
    )
    monkeypatch.setattr(
        routes_accounts,
        "probe_account_email",
        AsyncMock(return_value="mock@example.com"),
    )
    store = AccountStore(accounts_dir=tmp_path / "accounts")
    svc = AccountService(store)

    bundle_content = """{
      "version": 1,
      "accounts": [
        {
          "name": "Work Profile",
          "email": "work@example.com",
          "cookies": "SID=work_sid; SAPISID=work_sapisid",
          "auth_user": "0"
        },
        {
          "name": "Personal Profile",
          "email": "personal@example.com",
          "cookies": "SID=pers_sid; SAPISID=pers_sapisid",
          "auth_user": "1"
        }
      ]
    }"""

    req = ImportBundleRequest(content=bundle_content)
    res = await import_bundle(req, account_service=svc)

    assert res.imported_count == 2
    assert len(res.accounts) == 2
    assert res.accounts[0].name == "Work Profile"
    assert res.accounts[0].email == "work@example.com"
    assert res.accounts[1].name == "Personal Profile"
    assert res.accounts[1].auth_user == "1"

    # 验证磁盘持久化有效
    persisted = svc.list_accounts()
    assert len(persisted) == 2
    assert svc.get_active_account() is not None


def test_mask_email():
    """测试邮箱地址脱敏处理。"""
    from aistudio_api.infrastructure.utils.common import mask_email

    assert mask_email("user123@gmail.com") == "u***3@gmail.com"
    assert mask_email("ab@gmail.com") == "a***@gmail.com"
    assert mask_email("a@gmail.com") == "a***@gmail.com"
    assert mask_email(None) == ""
    assert mask_email("not_an_email") == "not_an_email"


def test_update_account_email(tmp_path):
    """测试自动识别并更新账号邮箱。"""
    from aistudio_api.infrastructure.account.account_store import AccountStore

    store = AccountStore(accounts_dir=tmp_path / "accounts_test")
    acc = store.save_account(
        name="Test",
        email=None,
        storage_state={"cookies": []},
    )
    assert acc.email is None

    updated = store.update_account_email(acc.id, "real_user@gmail.com")
    assert updated is True

    reloaded = store.get_account(acc.id)
    assert reloaded is not None
    assert reloaded.email == "real_user@gmail.com"

    # 重复更新相同邮箱返回 False
    assert store.update_account_email(acc.id, "real_user@gmail.com") is False


def test_parse_benefit_tier_and_update_account_tier(tmp_path):
    """测试 GetAiStudioBenefitTier 响应解析、请求头映射及账号等级持久化。"""
    from aistudio_api.infrastructure.account.account_store import AccountStore
    from aistudio_api.infrastructure.account.cookie_parser import (
        get_tier_header_value,
        parse_benefit_tier_response,
    )

    assert parse_benefit_tier_response("[]") == "Free"
    assert parse_benefit_tier_response("[null]") == "Free"
    assert parse_benefit_tier_response("[0]") == "Free"
    assert parse_benefit_tier_response(")]}'\n[1]") == "Pro"
    assert parse_benefit_tier_response([2]) == "Ultra"
    assert parse_benefit_tier_response([3]) == "Plus"

    assert get_tier_header_value("Free") is None
    assert get_tier_header_value("Pro") == "TIER1"
    assert get_tier_header_value("Ultra") == "TIER2"
    assert get_tier_header_value("Plus") == "TIER0"
    assert get_tier_header_value("Ultra_20X") == "TIER2"
    assert get_tier_header_value("ultra_20x") == "TIER2"

    store = AccountStore(accounts_dir=tmp_path / "accounts_tier_test")
    acc = store.save_account(
        name="Tier Test",
        email="tier@gmail.com",
        storage_state={"cookies": []},
    )
    assert acc.tier == "Free"
    assert store.update_account_tier(acc.id, "Pro") is True
    reloaded = store.get_account(acc.id)
    assert reloaded is not None
    assert reloaded.tier == "Pro"
    assert store.update_account_tier(acc.id, "Pro") is False
    assert store.update_account_tier(acc.id, "Ultra_20X") is True
    reloaded_u20 = store.get_account(acc.id)
    assert reloaded_u20 is not None
    assert reloaded_u20.tier == "Ultra_20X"


def test_parse_emails_from_ogs_html_and_meta_reconciliation(tmp_path):
    """测试 Google OGS/AI Studio HTML 邮箱提取以及 meta.json 与 registry.json 自动对齐。"""
    import json

    from aistudio_api.infrastructure.account.account_store import AccountStore
    from aistudio_api.infrastructure.account.cookie_parser import (
        parse_emails_from_ogs_html,
    )

    sample_html = (
        '{"oPEP7c":"user0@gmail.com"} '
        '<a data-au="1" data-email="user1@gmail.com"></a> '
        '<a data-email="user2@gmail.com" data-au="2"></a>'
    )
    emails = parse_emails_from_ogs_html(sample_html, "0")
    assert emails == {
        "0": "user0@gmail.com",
        "1": "user1@gmail.com",
        "2": "user2@gmail.com",
    }

    # 验证当 meta.json 被外部更新了 email 与 tier，而 registry.json 仍为旧值时，加载自动对齐
    acc_dir = tmp_path / "accounts_reconcile"
    store = AccountStore(accounts_dir=acc_dir)
    acc = store.save_account(
        name="Reconcile Test",
        email=None,
        storage_state={"cookies": []},
    )
    meta_path = acc_dir / acc.id / "meta.json"
    meta_data = json.loads(meta_path.read_text(encoding="utf-8"))
    meta_data["email"] = "reconciled@gmail.com"
    meta_data["tier"] = "Pro"
    meta_path.write_text(json.dumps(meta_data), encoding="utf-8")

    # 模拟重新加载注册表
    store._registry = None
    reloaded = store.get_account(acc.id)
    assert reloaded is not None
    assert reloaded.email == "reconciled@gmail.com"
    assert reloaded.tier == "Pro"


@pytest.mark.asyncio
async def test_delete_cookie_group_migrates_active_account(tmp_path):
    """测试批量删除包含当前活跃账号的 Cookie 组时，正确切换活跃账号与网关会话。"""
    from unittest.mock import AsyncMock, MagicMock

    from aistudio_api.api.routes_accounts import delete_cookie_group
    from aistudio_api.api.state import RuntimeState
    from aistudio_api.application.account_service import AccountService
    from aistudio_api.infrastructure.account.account_store import AccountStore

    store = AccountStore(accounts_dir=tmp_path / "accounts_grp_test")
    svc = AccountService(store)

    # 创建属于 group1 的两个子账号 (u/0 和 u/1)
    acc1 = svc.save_account_from_cookies(
        name="Acc1",
        email="acc1@gmail.com",
        storage_state={"cookies": []},
        auth_user="0",
        cookie_id="group_test_123",
    )
    svc.save_account_from_cookies(
        name="Acc2",
        email="acc2@gmail.com",
        storage_state={"cookies": []},
        auth_user="1",
        cookie_id="group_test_123",
    )
    # 创建属于 group2 的备用账号
    acc3 = svc.save_account_from_cookies(
        name="Acc3",
        email="acc3@gmail.com",
        storage_state={"cookies": []},
        auth_user="0",
        cookie_id="group_test_456",
    )

    svc.set_active_account(acc1.id)
    active_before = svc.get_active_account()
    assert active_before is not None and active_before.id == acc1.id

    mock_session = MagicMock()
    mock_session.switch_auth = AsyncMock()
    mock_client = MagicMock()
    mock_client.session = mock_session

    state = RuntimeState(
        client=mock_client,
        account_service=svc,
    )

    # 删除 group_test_123 (包含当前 active 的 acc1)
    res = await delete_cookie_group(
        cookie_id="group_test_123",
        account_service=svc,
        runtime_state=state,
    )
    assert res == {"deleted": 2}

    # 活跃账号应当自动切换至剩余账号 acc3
    new_active = svc.get_active_account()
    assert new_active is not None
    assert new_active.id == acc3.id
    # 且触发了 gateway_session.switch_auth
    assert mock_session.switch_auth.called


@pytest.mark.asyncio
async def test_probe_import_activates_first_account_and_registers_in_rotator(
    monkeypatch,
):
    """Verify probe_and_import registers accounts in rotator and activates first account when registry was empty (PR #1 & Issue #7)."""
    from unittest.mock import AsyncMock, MagicMock

    from aistudio_api.api.routes_accounts import (
        ProbeAndImportRequest,
        probe_and_import,
    )
    from aistudio_api.infrastructure.account import cookie_parser
    from aistudio_api.infrastructure.account.account_store import AccountMeta

    imported = AccountMeta(
        id="acc_new",
        name="New u/0",
        email="new@gmail.com",
        created_at="2026-09-27T00:00:00+00:00",
        auth_user="0",
        cookie_id="cookie_new",
    )
    account_service = MagicMock()
    account_service.get_active_account.return_value = None
    account_service.batch_import_accounts.return_value = [imported]
    account_service.activate_account = AsyncMock(return_value=imported)

    gateway_session = MagicMock()
    rotator = MagicMock()
    runtime_state = MagicMock()
    runtime_state.client.session = gateway_session
    runtime_state.rotator = rotator

    monkeypatch.setattr(
        cookie_parser,
        "probe_google_accounts_infinite",
        AsyncMock(return_value=[{"auth_user": "0", "status_code": 200}]),
    )

    response = await probe_and_import(
        ProbeAndImportRequest(cookies="SAPISID=test-value"),
        account_service=account_service,
        runtime_state=runtime_state,
    )

    assert response.imported_count == 1
    rotator.add_account.assert_called_once_with("acc_new")
    rotator.clear_cooldown.assert_called_once_with("acc_new")
    account_service.activate_account.assert_awaited_once_with(
        "acc_new", gateway_session
    )


def test_apply_set_cookies_and_filter_host_only():
    from aistudio_api.infrastructure.account.cookie_parser import (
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
    from aistudio_api.infrastructure.account.account_store import AccountStore
    from aistudio_api.infrastructure.account.cookie_parser import (
        load_cookies_from_auth_file,
        probe_aistudio_session,
        rotate_google_cookies,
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
    from aistudio_api.api.routes_accounts import (
        ImportBundleRequest,
        UpdateTierRequest,
        import_bundle,
        update_account_tier_manual,
    )
    from aistudio_api.application.account_service import AccountService
    from aistudio_api.infrastructure.account.account_store import AccountStore
    from aistudio_api.infrastructure.account.cookie_parser import (
        normalize_benefit_tier,
        parse_benefit_tier_response,
        parse_raw_cookies,
    )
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

    # 5. Fallback models include gemini-4-hydrogen & gemini-decision-2, and omit retired gemini-4-argon
    fallback = await model_discovery.get_models(force_refresh=True)
    fallback_ids = {m.get("id") for m in fallback}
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
