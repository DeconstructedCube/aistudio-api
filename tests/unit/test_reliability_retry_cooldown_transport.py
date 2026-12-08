"""Unit tests for single-account 5xx backoff, 429 retry-after cooldown, pre-stream preflight, and transport fixes."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import HTTPException

from aistudio_api.api import app as app_module
from aistudio_api.api.dependencies import get_client, require_api_key
from aistudio_api.api.state import runtime_state
from aistudio_api.application import (
    account_orchestrator as orchestrator,
    api_service_gemini as gemini,
)
from aistudio_api.application.account_rotator import AccountRotator
from aistudio_api.application.account_service import AccountService
from aistudio_api.domain.errors import RequestError, TransportError
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.session import GatewaySession, SessionContext
from aistudio_api.infrastructure.gateway.transport import (
    HTTPStreamTransport,
    _redact_proxy_url,
)


async def _setup_pool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tiers: list[str],
):
    store = AccountStore(accounts_dir=tmp_path / "accounts")
    service = AccountService(store)
    accounts = []
    for idx, tier in enumerate(tiers):
        acc = service.save_account_from_cookies(
            name=f"Acc {idx}",
            email=f"acc{idx}@example.test",
            storage_state={"cookies": [{"name": "SID", "value": f"sid_{idx}"}]},
            cookie_id=f"cid_{idx}",
            tier=tier,
        )
        accounts.append(acc)
    session = GatewaySession()
    await service.activate_account(accounts[0].id, session)
    rotator = AccountRotator(store)

    client = MagicMock(spec=AIStudioClient)
    client.session = session
    monkeypatch.setattr(runtime_state, "account_service", service)
    monkeypatch.setattr(runtime_state, "rotator", rotator)
    monkeypatch.setattr(runtime_state, "client", client)
    monkeypatch.setattr(runtime_state, "record", MagicMock())
    monkeypatch.setattr(orchestrator, "_last_switch_time", 0.0)
    return service, session, rotator, client, accounts


def test_parse_retry_after_seconds() -> None:
    msg_a = "You exceeded your current quota. Please retry in 29.870716987s."
    msg_b = "Quota exceeded. Please retry in 16.233565021s."
    parsed_a = gemini.parse_retry_after_seconds(msg_a)
    parsed_b = gemini.parse_retry_after_seconds(msg_b)
    assert parsed_a is not None and abs(parsed_a - 31.370716987) < 1e-6
    assert parsed_b is not None and abs(parsed_b - 17.733565021) < 1e-6
    assert gemini.parse_retry_after_seconds("No retry hint here") is None
    assert gemini.parse_retry_after_seconds("Please retry in 0s.") is None


def test_rotator_honors_retry_after_seconds_and_preserves_escalation(
    tmp_path: Path,
) -> None:
    store = AccountStore(accounts_dir=tmp_path / "accounts")
    service = AccountService(store)
    acc = service.save_account_from_cookies(
        name="Primary",
        email="primary@example.test",
        storage_state={"cookies": [{"name": "SID", "value": "sid_0"}]},
        cookie_id="cid_0",
        tier="Ultra",
    )
    rotator = AccountRotator(store)

    rotator.record_rate_limited(
        acc.id, model="models/gemini-4-hydrogen", retry_after_seconds=17.7
    )
    stats = rotator.get_account_stats(acc.id)
    assert stats is not None
    rem1 = stats.get_cooldown_remaining("models/gemini-4-hydrogen")
    assert 14.0 <= rem1 <= 18.5

    rotator.record_rate_limited(
        acc.id, model="models/gemini-4-hydrogen", retry_after_seconds=None
    )
    rem2 = stats.get_cooldown_remaining("models/gemini-4-hydrogen")
    assert 55.0 <= rem2 <= 61.0

    # 3rd rate-limit escalates to drip mode (>= 300s) even if retry_after_seconds is small
    rotator.record_rate_limited(
        acc.id, model="models/gemini-4-hydrogen", retry_after_seconds=15.0
    )
    rem3 = stats.get_cooldown_remaining("models/gemini-4-hydrogen")
    assert rem3 >= 290.0


@pytest.mark.asyncio
async def test_single_account_503_caps_retries_and_applies_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, session, _rotator, _client, accounts = await _setup_pool(
        tmp_path, monkeypatch, ["Ultra"]
    )
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    monkeypatch.setattr(gemini.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(gemini.random, "uniform", lambda a, b: 0.25)
    monkeypatch.delenv("AISTUDIO_SAME_ACCOUNT_5XX_MAX_RETRIES", raising=False)
    monkeypatch.delenv("AISTUDIO_SAME_ACCOUNT_5XX_BACKOFF_BASE_SECONDS", raising=False)

    auth_path = service.get_account_auth_path(accounts[0].id)
    assert auth_path is not None
    ctx = SessionContext(
        auth_file=str(auth_path),
        auth_user="0",
        cookie_id="cid_0",
    )
    exc = RequestError(503, "This model is currently experiencing high demand.")

    # Attempt 0 -> retry with 2.0 + 0.25 = 2.25s backoff
    assert (
        await gemini.handle_attempt_exception(
            exc,
            attempt=0,
            model_path="models/gemini-4-hydrogen",
            normalized_model="models/gemini-4-hydrogen",
            request_ctx=ctx,
        )
        is True
    )
    # Attempt 1 -> retry with 4.0 + 0.25 = 4.25s backoff
    assert (
        await gemini.handle_attempt_exception(
            exc,
            attempt=1,
            model_path="models/gemini-4-hydrogen",
            normalized_model="models/gemini-4-hydrogen",
            request_ctx=ctx,
        )
        is True
    )
    # Attempt 2 -> cap reached (2 retries = 3 total attempts), raises HTTPException 503
    with pytest.raises(HTTPException) as raised:
        await gemini.handle_attempt_exception(
            exc,
            attempt=2,
            model_path="models/gemini-4-hydrogen",
            normalized_model="models/gemini-4-hydrogen",
            request_ctx=ctx,
        )
    assert raised.value.status_code == 503
    assert sleep_calls == [2.25, 4.25]
    assert session.is_ready is True


@pytest.mark.asyncio
async def test_multi_account_503_switches_without_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _session, _rotator, _client, accounts = await _setup_pool(
        tmp_path, monkeypatch, ["Ultra", "Ultra"]
    )
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    monkeypatch.setattr(gemini.asyncio, "sleep", fake_sleep)
    auth_path = service.get_account_auth_path(accounts[0].id)
    assert auth_path is not None
    ctx = SessionContext(
        auth_file=str(auth_path),
        auth_user="0",
        cookie_id="cid_0",
    )
    exc = RequestError(503, "Service temporarily overloaded")

    assert (
        await gemini.handle_attempt_exception(
            exc,
            attempt=0,
            model_path="models/gemini-4-hydrogen",
            normalized_model="models/gemini-4-hydrogen",
            request_ctx=ctx,
        )
        is True
    )
    assert sleep_calls == []
    active = service.get_active_account()
    assert active is not None and active.id == accounts[1].id


@pytest.mark.asyncio
async def test_gemini_stream_preflight_returns_http_429_before_sse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _service, _session, rotator, fake_client, accounts = await _setup_pool(
        tmp_path, monkeypatch, ["Ultra"]
    )
    rotator.record_rate_limited(
        accounts[0].id, model="models/gemini-4-hydrogen", retry_after_seconds=22.0
    )
    app_module.app.dependency_overrides[require_api_key] = lambda: "test-key"
    app_module.app.dependency_overrides[get_client] = lambda: fake_client
    try:
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            resp = await client.post(
                "/v1beta/models/gemini-4-hydrogen:streamGenerateContent?alt=sse",
                json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
            )
    finally:
        app_module.app.dependency_overrides.pop(require_api_key, None)
        app_module.app.dependency_overrides.pop(get_client, None)

    assert resp.status_code == 429
    assert "Retry-After" in resp.headers
    assert int(resp.headers["Retry-After"]) >= 1
    assert "text/event-stream" not in resp.headers.get("content-type", "")


@pytest.mark.asyncio
async def test_transport_keepalive_expiry_and_proxy_redaction(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _redact_proxy_url(None) == "none"
    assert _redact_proxy_url("http://127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert (
        _redact_proxy_url("http://user:s3cr3t@proxy.example.net:31337")
        == "http://***@proxy.example.net:31337"
    )
    assert (
        _redact_proxy_url("socks5://user:p@ss@[::1]:1080") == "socks5://***@[::1]:1080"
    )

    transport = HTTPStreamTransport(
        proxy_url="http://alice:topsecret@proxy.example:31337"
    )
    client = await transport._get_client()
    try:
        assert client._transport._pool._keepalive_expiry == 20.0
    finally:
        await client.aclose()

    class _FailingClient:
        is_closed = False

        async def post(self, *args, **kwargs):
            raise httpx.RemoteProtocolError("Server disconnected")

        def build_request(self, *args, **kwargs):
            return object()

        async def send(self, *args, **kwargs):
            raise httpx.RemoteProtocolError("Server disconnected")

        async def aclose(self) -> None:
            self.is_closed = True

    monkeypatch.setattr(
        transport, "_get_client", AsyncMock(return_value=_FailingClient())
    )
    with caplog.at_level(logging.WARNING, logger="aistudio.transport"):
        with pytest.raises(TransportError):
            await transport.send_request(
                url="https://example.invalid/GenerateContent",
                headers={},
                body="{}",
                cookies={},
            )
        events = [
            ev
            async for ev in transport.send_streaming_request(
                url="https://example.invalid/StreamGenerateContent",
                headers={},
                body="{}",
                cookies={},
            )
        ]
    assert events and events[-1][0] == "error"
    combined = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "topsecret" not in combined
    assert "alice" not in combined
    assert "http://***@proxy.example:31337" in combined
