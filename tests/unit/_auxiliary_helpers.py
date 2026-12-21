"""Shared helpers and fixtures for Decisions and CountTokens lifecycle tests."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from aistudio_api.api.schemas import (
    GeminiCountTokensRequest,
    GeminiCreateDecisionRequest,
)
from aistudio_api.application import api_service_gemini as gemini
from aistudio_api.application.account_service import AccountService
from aistudio_api.infrastructure.account.account_models import AccountMeta
from aistudio_api.infrastructure.gateway.client import AIStudioClient, PreparedRequest
from aistudio_api.infrastructure.gateway.session import GatewaySession, SessionContext


def _decision_request() -> GeminiCreateDecisionRequest:
    return GeminiCreateDecisionRequest.model_validate(
        {
            "input": "A cracked cup.",
            "questions": {
                "damaged": {"type": "noul", "instructions": "Is it damaged?"}
            },
        }
    )


def _count_request() -> GeminiCountTokensRequest:
    return GeminiCountTokensRequest.model_validate(
        {"contents": [{"role": "user", "parts": [{"text": "Count these tokens."}]}]}
    )


def _decision_success() -> dict[str, object]:
    return {
        "answers": {"damaged": {"type": "noul", "noul": 0.9}},
        "usage": {"total_input_tokens": 3, "total_tokens": 3},
    }


@pytest.fixture
def ready_client(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    # 只替代账号就绪及上游请求边界，使用真实业务处理器与响应模型。
    monkeypatch.setattr(gemini, "ensure_active_account", AsyncMock())
    monkeypatch.setattr(gemini, "try_switch_account", AsyncMock(return_value=True))
    monkeypatch.setattr(gemini, "record_rotator_event", MagicMock())
    monkeypatch.setattr(gemini.runtime_state, "record", MagicMock())
    monkeypatch.setattr(gemini.runtime_state, "account_service", None)
    monkeypatch.setattr(gemini.runtime_state, "rotator", None)
    client = MagicMock(spec=AIStudioClient)
    client.session = MagicMock(spec=GatewaySession)
    client.session.active_context = SessionContext(cookies={"SID": "synthetic_sid"})
    client.prepare_decision_request = AsyncMock(
        return_value=PreparedRequest(
            url="https://example.test/decision",
            headers={},
            body="[]",
            ctx=client.session.active_context,
        )
    )
    client.create_decision = AsyncMock(return_value=_decision_success())
    client.count_tokens = AsyncMock(return_value={"totalTokens": 3})
    return client


def _account_service() -> tuple[MagicMock, AccountMeta, AccountMeta, list[AccountMeta]]:
    accounts = {
        name: AccountMeta(
            id=name,
            name=name,
            email=None,
            created_at="2026-11-15",
            cookie_id="cookie-" + name,
        )
        for name in ("account-a", "account-b")
    }
    first = accounts["account-a"]
    second = accounts["account-b"]
    active = [first]
    service = MagicMock(spec=AccountService)
    service.get_active_account.side_effect = lambda: active[0]
    service.get_account.side_effect = accounts.get
    service.get_account_auth_path.return_value = None
    service.is_cookie_generation_current.side_effect = lambda account_id, cookie_id: (
        accounts[account_id].cookie_id == cookie_id
    )
    service.rotate_account_cookies = AsyncMock(return_value={"ok": False})
    return service, first, second, active


def _context(tmp_path: Path, account: AccountMeta) -> SessionContext:
    return SessionContext(
        auth_file=str(tmp_path / account.id / "auth.json"),
        auth_user=account.auth_user,
        tier=account.tier,
        cookie_id=account.cookie_id or "",
        cookies={"SID": "synthetic_sid"},
    )


async def _invoke(kind: str, client: AIStudioClient) -> object:
    if kind == "decisions":
        return await gemini.handle_gemini_decisions(_decision_request(), client)
    return await gemini.handle_gemini_count_tokens(
        "gemini-3.8-flash", _count_request(), client
    )
