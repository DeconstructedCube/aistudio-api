from unittest.mock import AsyncMock, MagicMock

import pytest

from aistudio_api.api.responses import (
    to_gemini_parts,
    to_gemini_usage_metadata,
)
from aistudio_api.application.api_service_gemini import (
    classify_gemini_error_payload,
    to_gemini_finish_reason,
)
from aistudio_api.domain.errors import (
    AuthError,
    RequestError,
    SessionExpiredError,
    TransportError,
    UsageLimitExceeded,
)


@pytest.fixture
def ready_stream_client(monkeypatch) -> MagicMock:
    from aistudio_api.application import api_service_gemini as gemini
    from aistudio_api.infrastructure.gateway.client import (
        AIStudioClient,
        PreparedRequest,
    )
    from aistudio_api.infrastructure.gateway.session import SessionContext

    # 协议测试隔离账号调度与外部签名，保留实际请求规范化及 SSE 序列化。
    monkeypatch.setattr(gemini, "ensure_active_account", AsyncMock())
    monkeypatch.setattr(gemini.runtime_state, "account_service", None)
    client = MagicMock(spec=AIStudioClient)
    client.prepare_request = AsyncMock(
        return_value=PreparedRequest(
            url="https://example.test/rpc",
            headers={},
            body="[]",
            ctx=SessionContext(cookies={"SID": "synthetic_sid"}),
        )
    )
    return client


def test_to_gemini_usage_metadata_uses_visible_and_reasoning_tokens():
    assert to_gemini_usage_metadata(
        {
            "prompt_tokens": 9,
            "completion_tokens": 316,
            "total_tokens": 325,
            "completion_tokens_details": {
                "reasoning_tokens": 290,
                "visible_tokens": 26,
            },
        }
    ).model_dump(mode="json") == {
        "promptTokenCount": 9,
        "candidatesTokenCount": 316,
        "thoughtsTokenCount": 290,
        "totalTokenCount": 325,
        "cachedContentTokenCount": None,
    }
    assert to_gemini_usage_metadata(
        {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "total_tokens": 120,
            "cached_tokens": 80,
        }
    ).model_dump(mode="json", exclude_none=True) == {
        "promptTokenCount": 100,
        "candidatesTokenCount": 20,
        "thoughtsTokenCount": 0,
        "totalTokenCount": 120,
        "cachedContentTokenCount": 80,
    }


def test_to_gemini_parts_keeps_function_call_and_response_parts():
    from aistudio_api.domain.models import CandidatePart

    parts = to_gemini_parts(
        [
            CandidatePart(
                kind="function_call",
                payload={"name": "getWeather", "args": {"city": "Shanghai"}},
            ),
            CandidatePart(
                kind="function_response",
                payload={"name": "getWeather", "args": {"temperature": "24C"}},
            ),
        ]
    )

    assert [part.model_dump(mode="json", exclude_none=True) for part in parts] == [
        {"functionCall": {"name": "getWeather", "args": {"city": "Shanghai"}}},
        {
            "functionResponse": {
                "name": "getWeather",
                "response": {"temperature": "24C"},
            }
        },
    ]


def test_to_gemini_parts_can_emit_thought_part():
    from aistudio_api.domain.models import CandidatePart

    assert [
        part.model_dump(mode="json", exclude_none=True)
        for part in to_gemini_parts(
            [
                CandidatePart(
                    kind="thinking", text="思考", has_text=True, thought=True
                ),
                CandidatePart(kind="text", text="答案", has_text=True),
            ]
        )
    ] == [
        {"text": "思考", "thought": True},
        {"text": "答案"},
    ]


def test_to_gemini_parts_can_emit_inline_image_data():
    from aistudio_api.domain.models import CandidatePart, GeneratedImage

    parts = to_gemini_parts(
        [
            CandidatePart(kind="text", text="说明", has_text=True),
            CandidatePart(
                kind="image",
                image=GeneratedImage(mime="image/png", data=b"png-bytes", size=9),
            ),
        ]
    )

    assert [part.model_dump(mode="json", exclude_none=True) for part in parts] == [
        {"text": "说明"},
        {"inlineData": {"mimeType": "image/png", "data": "cG5nLWJ5dGVz"}},
    ]


def test_classify_gemini_error_payload():
    """Verify exception mapping to Gemini HTTP status and reason code."""
    assert classify_gemini_error_payload(SessionExpiredError("expired")) == (
        401,
        "All accounts have expired sessions. Please import fresh cookies.",
        "UNAUTHENTICATED",
    )
    assert classify_gemini_error_payload(AuthError("auth forbidden")) == (
        403,
        "auth forbidden",
        "PERMISSION_DENIED",
    )
    assert classify_gemini_error_payload(UsageLimitExceeded("quota exceeded")) == (
        429,
        "quota exceeded",
        "RESOURCE_EXHAUSTED",
    )
    assert classify_gemini_error_payload(ValueError("invalid input")) == (
        400,
        "invalid input",
        "INVALID_ARGUMENT",
    )
    assert classify_gemini_error_payload(RequestError(429, "rate limit")) == (
        429,
        "HTTP 429: rate limit",
        "RESOURCE_EXHAUSTED",
    )
    # JSPB bracket array error from upstream Google MakerSuite
    jspb_400 = 'HTTP 400: [,[3,"Invalid value (), Unexpected list for single non-message field.",[["type.googleapis.com/google.rpc.BadRequest"]]]]'
    assert classify_gemini_error_payload(RequestError(400, jspb_400)) == (
        400,
        "Invalid value (), Unexpected list for single non-message field.",
        "INVALID_ARGUMENT",
    )
    assert classify_gemini_error_payload(
        TransportError("streaming request failed: Failed to fetch")
    ) == (
        502,
        "streaming request failed: Failed to fetch",
        "UNAVAILABLE",
    )


def test_to_gemini_finish_reason_mappings():
    assert to_gemini_finish_reason(None) == "STOP"
    assert to_gemini_finish_reason(1) == "STOP"
    assert to_gemini_finish_reason(5) == "OTHER"
    assert to_gemini_finish_reason(6) == "LANGUAGE"
    assert to_gemini_finish_reason(15) == "IMAGE_OTHER"
    assert to_gemini_finish_reason(16) == "NO_IMAGE"
    assert to_gemini_finish_reason(17) == "IMAGE_RECITATION"
    assert to_gemini_finish_reason(18) == "MISSING_THOUGHT_SIGNATURE"


def test_clean_upstream_error_message():
    from aistudio_api.application.api_service_gemini import clean_upstream_error_message

    assert clean_upstream_error_message("") == ""
    assert clean_upstream_error_message("Normal plain error") == "Normal plain error"
    assert (
        clean_upstream_error_message("HTTP 429: rate limit") == "HTTP 429: rate limit"
    )
    jspb_nested = 'HTTP 400: [,[3,"Please enable tool_config.include_server_side_tool_invocations to use Built-in tools with Function calling.",[["type.googleapis.com/details"]]]]'
    assert (
        clean_upstream_error_message(jspb_nested)
        == "Please enable tool_config.include_server_side_tool_invocations to use Built-in tools with Function calling."
    )
    jspb_404 = 'HTTP 404: [,[5,"Requested entity was not found."]]'
    assert clean_upstream_error_message(jspb_404) == "Requested entity was not found."


@pytest.mark.asyncio
async def test_handle_attempt_exception_retries_ambiguous_rpc_404_in_place():
    from fastapi import HTTPException

    from aistudio_api.application.api_service_gemini import handle_attempt_exception

    # 1. Ambiguous RPC 404 error should be retried in-place without raising
    ambiguous_err = RequestError(
        404,
        "Ambiguous request for service '' and method '/GenerativeService.StreamGenerateContent'. Please use fully qualified (unique) service and method names to call this method.",
    )
    should_retry = await handle_attempt_exception(
        ambiguous_err,
        attempt=0,
        model_path="gemini-3.7-flash",
        normalized_model="models/gemini-3.7-flash",
        has_yielded_data=False,
    )
    assert should_retry is True

    # 2. Other legitimate 404 errors (e.g. model not found) MUST NOT be retried
    other_404 = RequestError(404, "Model 'models/nonexistent' not found.")
    with pytest.raises(HTTPException) as exc_info:
        await handle_attempt_exception(
            other_404,
            attempt=0,
            model_path="nonexistent",
            normalized_model="models/nonexistent",
            has_yielded_data=False,
        )
    assert exc_info.value.status_code == 404

    # 3. If data has already been yielded to the client, retry MUST NOT happen
    with pytest.raises(HTTPException):
        await handle_attempt_exception(
            ambiguous_err,
            attempt=0,
            model_path="gemini-3.7-flash",
            normalized_model="models/gemini-3.7-flash",
            has_yielded_data=True,
        )


@pytest.mark.asyncio
async def test_build_gemini_streaming_response_passes_requested_model(
    ready_stream_client,
):
    from aistudio_api.api.schemas import (
        GeminiContent,
        GeminiGenerateContentRequest,
        GeminiPart,
    )
    from aistudio_api.application.api_service_gemini import (
        _build_gemini_streaming_response,
    )

    passed_model = None

    async def fake_stream_generate_content(*args, **kwargs):
        nonlocal passed_model
        passed_model = kwargs.get("model")
        yield ("chunk", b"data: test")
        yield ("finish_reason", "STOP")

    mock_client = ready_stream_client
    mock_client.stream_generate_content = MagicMock(
        side_effect=fake_stream_generate_content
    )

    req = GeminiGenerateContentRequest(
        contents=[GeminiContent(role="user", parts=[GeminiPart(text="hello")])]
    )
    resp = _build_gemini_streaming_response(
        client=mock_client,
        req=req,
        model_path="gemini-2.5-pro",
    )

    chunks = [chunk async for chunk in resp.body_iterator]
    assert len(chunks) > 0
    assert passed_model == "models/gemini-2.5-pro"


@pytest.mark.asyncio
async def test_streaming_metadata_event_does_not_block_failover(ready_stream_client):
    """验证在仅接收到 thought_signature 等内部元数据事件时发生异常，不会误判为已发送数据而阻断重试。"""
    from aistudio_api.api.schemas import (
        GeminiContent,
        GeminiGenerateContentRequest,
        GeminiPart,
    )
    from aistudio_api.application.api_service_gemini import (
        _build_gemini_streaming_response,
    )
    from aistudio_api.domain.errors import RequestError

    attempt_count = 0

    async def fake_stream_generate_content(*args, **kwargs):
        nonlocal attempt_count
        attempt_count += 1
        if attempt_count == 1:
            # 首次尝试：仅产生内部元数据事件，尚未发出实际正文 chunk，随即遇到 204/抖动异常
            yield ("thought_signature", "sig_early")
            raise RequestError(204, "No content")
        # 第二次尝试：正常流式输出
        yield ("body", "Hello world after retry")
        yield ("finish_reason", "STOP")

    mock_client = ready_stream_client
    mock_client.stream_generate_content = MagicMock(
        side_effect=fake_stream_generate_content
    )

    req = GeminiGenerateContentRequest(
        contents=[GeminiContent(role="user", parts=[GeminiPart(text="hello")])]
    )
    resp = _build_gemini_streaming_response(
        client=mock_client,
        req=req,
        model_path="gemini-3.7-flash",
    )

    chunks = [chunk async for chunk in resp.body_iterator]
    # 验证重试成功完成
    assert attempt_count == 2
    assert any("Hello world after retry" in str(c) for c in chunks)


@pytest.mark.asyncio
async def test_gemini4_missing_terminal_finish_reason_raises_transport_error(
    ready_stream_client,
):
    import json

    from aistudio_api.api.schemas import (
        GeminiContent,
        GeminiGenerateContentRequest,
        GeminiPart,
    )
    from aistudio_api.application import api_service_gemini as gemini
    from aistudio_api.domain.models import Candidate, ModelOutput
    from aistudio_api.infrastructure.gateway.client import (
        AIStudioClient,
        PreparedRequest,
    )
    from aistudio_api.infrastructure.gateway.session import GatewaySession
    from aistudio_api.infrastructure.gateway.streaming import StreamingGateway

    # 1. Non-streaming Gemini 4 without terminal finish_reason -> 502 TransportError
    ready_stream_client.generate_content = AsyncMock(
        return_value=ModelOutput(
            candidates=[Candidate(text="partial text", finish_reason=None)]
        )
    )
    req = GeminiGenerateContentRequest(
        contents=[GeminiContent(role="user", parts=[GeminiPart(text="hi")])]
    )
    with pytest.raises(gemini.HTTPException) as exc_info:
        await gemini._do_generate_content("gemini-4-argon", req, ready_stream_client)
    assert exc_info.value.status_code == 502

    # 2. StreamingGateway Gemini 4 with finish_reason=22 (CONTINUING) -> TransportError
    session = GatewaySession()

    async def fake_incomplete_stream(**_kwargs):
        yield ("status", 200)
        chunk = [[[[[[None, "partial"]], "model"], 22]]]
        yield (
            "chunk",
            (")]}\n" + json.dumps([[chunk]])).replace(")]}", ")]}'").encode("utf-8"),
        )

    session.send_streaming_request = fake_incomplete_stream
    gateway = StreamingGateway(session=session)
    prep = PreparedRequest(url="https://example.test", headers={}, body="[]")
    with pytest.raises(
        TransportError, match=r"without continuation token|terminal finish_reason"
    ):
        async for _ in gateway.stream_chat(request=prep, model="gemini-4-neon"):
            pass

    # 3. StreamingGateway HTTP 200 policy block -> RequestError(400)
    async def fake_policy_stream(**_kwargs):
        yield ("status", 200)
        chunk = [
            [
                [
                    [
                        [
                            [
                                None,
                                "The prompt could not be submitted. This prompt may violate Google's Prohibited Use Policy.",
                            ]
                        ],
                        "model",
                    ],
                    1,
                ]
            ]
        ]
        yield (
            "chunk",
            (")]}\n" + json.dumps([[chunk]])).replace(")]}", ")]}'").encode("utf-8"),
        )

    session.send_streaming_request = fake_policy_stream
    with pytest.raises(RequestError) as req_exc:
        async for _ in gateway.stream_chat(request=prep, model="gemini-3.8-flash"):
            pass
    assert req_exc.value.status == 400

    # 4. Non-streaming AIStudioClient HTTP 200 policy block -> RequestError(400)
    client = AIStudioClient()
    client._session = MagicMock(spec=GatewaySession)
    policy_chunk = [[[[[[None, "The prompt could not be submitted."]], "model"], 1]]]
    client._session.send_request = AsyncMock(
        return_value=(
            200,
            (")]}'\n" + json.dumps([[policy_chunk]])).encode("utf-8"),
        )
    )
    with pytest.raises(RequestError) as client_exc:
        await client.generate_content(model="gemini-3.8-flash", prepared=prep)
    assert client_exc.value.status == 400


@pytest.mark.asyncio
async def test_streaming_thought_signature_carrier_affinity_preserved(
    ready_stream_client,
):
    import json

    from aistudio_api.api.schemas import (
        GeminiContent,
        GeminiGenerateContentRequest,
        GeminiPart,
    )
    from aistudio_api.application import api_service_gemini as gemini
    from aistudio_api.domain.models import ThoughtSignatureEvent

    async def fake_stream(**_kwargs):
        yield (
            "thought_signature",
            ThoughtSignatureEvent(
                "sig_thought_only",
                standalone=True,
                thought=True,
                empty_text_carrier=True,
                end_of_chunk=True,
            ),
        )
        yield (
            "tool_calls",
            [{"name": "getWeather", "args": {"city": "SH"}, "call_id": "c1"}],
        )
        yield ("finish_reason", 1)

    ready_stream_client.stream_generate_content = MagicMock(side_effect=fake_stream)
    req = GeminiGenerateContentRequest(
        contents=[GeminiContent(role="user", parts=[GeminiPart(text="hi")])]
    )
    resp = gemini._build_gemini_streaming_response(
        client=ready_stream_client, req=req, model_path="gemini-4-argon"
    )
    parts = []
    async for raw in resp.body_iterator:
        text = raw if isinstance(raw, str) else bytes(raw).decode("utf-8")
        if text.startswith("data: "):
            data = json.loads(text[6:])
            for cand in data.get("candidates", []):
                parts.extend(cand.get("content", {}).get("parts", []))
    assert parts[0] == {
        "text": "",
        "thought": True,
        "thoughtSignature": "sig_thought_only",
    }
    assert "thoughtSignature" not in parts[1]
    assert parts[1]["functionCall"]["name"] == "getWeather"
