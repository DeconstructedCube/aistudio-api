"""验证 Decisions 重试预算、回放重校验及通用失败边界。"""

from __future__ import annotations

from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from aistudio_api.application import api_service_gemini as gemini
from aistudio_api.domain.errors import (
    AuthError,
    SessionExpiredError,
    TransportError,
    UsageLimitExceeded,
)
from aistudio_api.infrastructure.gateway.client import PreparedRequest

from ._auxiliary_helpers import (
    _account_service,
    _context,
    _decision_request,
    _decision_success,
    _invoke,
    ready_client,
)

__all__ = ["ready_client"]


@pytest.mark.asyncio
async def test_decision_403_does_not_consume_ordinary_retry_budget(
    ready_client: MagicMock,
) -> None:
    ready_client.create_decision.side_effect = [
        AuthError("permission denied"),
        AuthError("permission denied"),
        *[
            TransportError("temporary connection failure")
            for _ in range(gemini.MAX_RETRIES - 1)
        ],
        _decision_success(),
    ]

    response = await gemini.handle_gemini_decisions(_decision_request(), ready_client)

    assert response.answers["damaged"]["noul"] == 0.9
    assert ready_client.create_decision.await_count == gemini.MAX_RETRIES + 2
    assert (
        cast(AsyncMock, gemini.try_switch_account).await_count == gemini.MAX_RETRIES - 1
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [UsageLimitExceeded("short rate limit"), SessionExpiredError("expired")],
)
async def test_decision_ordinary_failures_stop_at_ordinary_budget(
    ready_client: MagicMock, error: Exception
) -> None:
    ready_client.create_decision.side_effect = error

    with pytest.raises(HTTPException) as raised:
        await gemini.handle_gemini_decisions(_decision_request(), ready_client)

    assert ready_client.create_decision.await_count == gemini.MAX_RETRIES
    assert raised.value.status_code == gemini.classify_gemini_error_payload(error)[0]


@pytest.mark.asyncio
async def test_decision_interleaved_retry_exhaustion_preserves_transport_error(
    ready_client: MagicMock,
) -> None:
    ready_client.create_decision.side_effect = [
        error
        for _ in range(gemini.MAX_RETRIES)
        for error in (
            AuthError("permission denied"),
            TransportError("final connection failure"),
        )
    ]

    with pytest.raises(HTTPException) as raised:
        await gemini.handle_gemini_decisions(_decision_request(), ready_client)

    assert raised.value.status_code == 502
    assert ready_client.create_decision.await_count == 2 * gemini.MAX_RETRIES


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [SessionExpiredError("expired"), UsageLimitExceeded("short rate limit")]
)
async def test_count_tokens_retry_exhaustion_preserves_last_failure(
    ready_client: MagicMock, failure: Exception
) -> None:
    ready_client.count_tokens.side_effect = failure

    with pytest.raises(HTTPException) as raised:
        await _invoke("count_tokens", ready_client)

    assert ready_client.count_tokens.await_count == gemini.MAX_RETRIES
    assert raised.value.status_code == gemini.classify_gemini_error_payload(failure)[0]


@pytest.mark.asyncio
async def test_decision_403_staircase_remains_bounded(ready_client: MagicMock) -> None:
    ready_client.create_decision.side_effect = AuthError("permission denied")

    with pytest.raises(HTTPException) as raised:
        await gemini.handle_gemini_decisions(_decision_request(), ready_client)

    assert raised.value.status_code == 403
    assert ready_client.create_decision.await_count == gemini.AUTH_403_MAX_RETRIES + 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed", ["account", "enabled", "cookie_id", "auth_user", "tier"]
)
async def test_decision_replay_revalidates_cached_account_context(
    ready_client: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    changed: str,
) -> None:
    service, first, second, active = _account_service()
    monkeypatch.setattr(gemini.runtime_state, "account_service", service)
    original = PreparedRequest(
        url="https://example.test/decision",
        headers={},
        body="old-signed-body",
        ctx=_context(tmp_path, first),
    )
    refreshed: list[PreparedRequest] = []

    async def prepare(**_kwargs: object) -> PreparedRequest:
        if not refreshed:
            prepared = original
        else:
            prepared = PreparedRequest(
                url=original.url,
                headers={},
                body="new-signed-body",
                ctx=_context(tmp_path, active[0]),
            )
        refreshed.append(prepared)
        return prepared

    calls = 0

    async def create(**kwargs: object) -> dict[str, object]:
        nonlocal calls
        calls += 1
        if calls == 1:
            if changed == "account":
                active[0] = second
            elif changed == "enabled":
                first.enabled = False
            elif changed == "cookie_id":
                first.cookie_id = "new-cookie-generation"
            elif changed == "auth_user":
                first.auth_user = "2"
            else:
                first.tier = "Pro"
            raise AuthError("permission denied")
        if changed == "account":
            # Global active account change does not invalidate an active per-request lease
            assert kwargs["prepared"] is original
        else:
            assert kwargs["prepared"] is not original
        return _decision_success()

    ready_client.prepare_decision_request.side_effect = prepare
    ready_client.create_decision.side_effect = create

    response = await gemini.handle_gemini_decisions(_decision_request(), ready_client)

    assert response.answers["damaged"]["noul"] == 0.9
    expected_prepares = 1 if changed == "account" else 2
    assert ready_client.prepare_decision_request.await_count == expected_prepares
    assert ready_client.create_decision.await_count == 2


@pytest.mark.asyncio
async def test_decision_current_cached_request_is_replayed(
    ready_client: MagicMock,
) -> None:
    ready_client.create_decision.side_effect = [
        AuthError("permission denied"),
        _decision_success(),
    ]

    response = await gemini.handle_gemini_decisions(_decision_request(), ready_client)

    assert response.answers["damaged"]["noul"] == 0.9
    assert ready_client.prepare_decision_request.await_count == 1
    first, second = ready_client.create_decision.await_args_list
    assert first.kwargs["prepared"] is second.kwargs["prepared"]
