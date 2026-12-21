"""Unit tests covering 429 smart parsing, continuation, full countTokens, schema $ref, long function names, cachedContents, interactions, and live WebChannel framing."""

from __future__ import annotations

import json

import pytest

from aistudio_api.api.responses import to_gemini_parts
from aistudio_api.api.routes_live import _parse_webchannel_frames
from aistudio_api.api.schemas import GeminiGenerateContentRequest
from aistudio_api.application.account_rotator import AccountRotator
from aistudio_api.application.cached_contents import CachedContentStore
from aistudio_api.application.chat_service import normalize_gemini_request
from aistudio_api.application.rotator_stats import AccountStats
from aistudio_api.domain.errors import (
    UsageLimitExceeded,
    classify_error,
    parse_quota_error_info,
)
from aistudio_api.domain.models import CandidatePart
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.gateway.auxiliary_parser import (
    parse_count_tokens_response,
)
from aistudio_api.infrastructure.gateway.client import PreparedRequest
from aistudio_api.infrastructure.gateway.schema_encoder import (
    encode_playground_function_name,
    encode_schema_to_wire,
)
from aistudio_api.infrastructure.gateway.streaming import StreamingGateway
from aistudio_api.infrastructure.gateway.wire_codec import encode_count_tokens_body
from aistudio_api.infrastructure.gateway.wire_parser import parse_response_chunk
from aistudio_api.infrastructure.gateway.wire_types import (
    AistudioContent,
    AistudioPart,
)


def test_parse_429_minute_quota_error_exact_user_example() -> None:
    msg = (
        "配额耗尽: You exceeded your current quota, please check your plan and billing details. "
        "For more information on this error, head to: https://aistudio.google.com/docs/rate-limits. "
        "To monitor your current usage, head to: https://ai.dev/rate-limit.\n"
        "* Quota exceeded for metric: generativelanguage.googleapis.com/generate_requests_per_model_per_user, "
        "limit: 10, model: gemini-4-neon, description: Generate content requests per user per minute limit exceeded. "
        "See https://aistudio.google.com/docs/rate-limits.\n"
        "Please retry in 14.380591984s."
    )
    info = parse_quota_error_info(msg)
    assert (
        info.metric
        == "generativelanguage.googleapis.com/generate_requests_per_model_per_user"
    )
    assert info.limit == 10
    assert info.model == "gemini-4-neon"
    assert info.unit == "minute"
    assert info.is_daily is False
    assert info.is_global is False
    assert info.dimension == "request"
    assert info.retry_after_seconds == pytest.approx(14.380591984)

    exc = classify_error(429, f"[,[8,{json.dumps(msg)}]]")
    assert isinstance(exc, UsageLimitExceeded)
    assert exc.quota_info is not None
    assert exc.quota_info.limit == 10

    stats = AccountStats(account_id="acc_test")
    stats.record_rate_limited("gemini-4-neon", quota_info=info)
    rem = stats.get_cooldown_remaining("gemini-4-neon")
    assert 13.0 <= rem <= 16.5
    m_stats = stats.get_model_daily("gemini-4-neon")
    assert m_stats.drip_mode is False
    assert m_stats.last_limit_value == 10
    assert m_stats.last_limit_unit == "minute"


def test_account_rotator_observes_429_limits(tmp_path) -> None:
    store = AccountStore(accounts_dir=tmp_path / "obs_accounts")
    acc = store.save_account(
        name="Pro Acc",
        email="pro@example.test",
        storage_state={"cookies": [{"name": "SID", "value": "s1"}]},
        tier="Pro",
    )
    rotator = AccountRotator(store)
    info = parse_quota_error_info(
        "* Quota exceeded for metric: generativelanguage.googleapis.com/generate_requests_per_model_per_user, "
        "limit: 10, model: gemini-4-neon, description: Generate content requests per user per minute limit exceeded. "
        "Please retry in 12.5s."
    )
    rotator.record_rate_limited(acc.id, model="models/gemini-4-neon", quota_info=info)
    observed = rotator.get_observed_limits()
    assert "Pro:gemini-4-neon:minute" in observed
    assert observed["Pro:gemini-4-neon:minute"]["limit"] == 10


def test_long_function_name_encoding_and_restoration() -> None:
    long_name = (
        "mcp__super_long_server_namespace__execute_complex_repository_analysis_tool_v2"
    )
    assert len(long_name) > 63
    rev: dict[str, str] = {}
    short = encode_playground_function_name(long_name, reverse_map=rev)
    assert len(short) == 63
    assert rev[short] == long_name

    parts = to_gemini_parts(
        [
            CandidatePart(
                kind="function_call", payload={"name": short, "args": {"a": 1}}
            )
        ],
        function_name_map=rev,
    )
    assert parts[0].functionCall is not None
    assert parts[0].functionCall.name == long_name


def test_schema_defs_ref_resolution_and_required_backfill() -> None:
    schema = {
        "type": "object",
        "$defs": {
            "Item": {
                "type": "object",
                "properties": {"id": {"type": ["integer", "null"]}},
                "required": ["id", "implicit_field"],
            }
        },
        "properties": {
            "item": {"$ref": "#/$defs/Item"},
            "non_null": {"type": "string", "not": {"type": "null"}},
        },
        "required": ["item"],
    }
    wire = encode_schema_to_wire(schema)
    assert wire[0] == 6  # object
    raw_props = wire[6]
    assert isinstance(raw_props, list)
    props: dict[str, list[object]] = {
        str(entry[0]): entry[1]
        for entry in raw_props
        if isinstance(entry, list) and len(entry) >= 2 and isinstance(entry[1], list)
    }
    assert "item" in props
    item_wire = props["item"]
    raw_item_props = item_wire[6]
    assert isinstance(raw_item_props, list)
    item_props = {
        str(entry[0]): entry[1] for entry in raw_item_props if isinstance(entry, list)
    }
    assert "implicit_field" in item_props
    assert props["non_null"][3] is False


def test_youtube_url_video_metadata_and_nano_banana3_image_config() -> None:
    req = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "fileData": {
                                "fileUri": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
                            },
                            "videoMetadata": {
                                "startOffset": "10s",
                                "endOffset": "30s",
                                "fps": 2.0,
                                "videoMode": "AGENTIC",
                            },
                        }
                    ],
                }
            ],
            "generationConfig": {
                "imageConfig": {
                    "aspectRatio": "16:9",
                    "imageSize": "8K",
                    "background": "transparent",
                }
            },
        }
    )
    norm = normalize_gemini_request(req, "gemini-nano-banana-3")
    part_wire = norm.contents[0].parts[0].to_wire()
    assert part_wire[6] == ["https://www.youtube.com/watch?v=dQw4w9WgXcQ"]
    assert norm.generation_config_overrides is not None
    assert norm.generation_config_overrides["output_resolution"] == ["16:9", "8K", 2]


def test_full_count_tokens_encoding_and_system_role_deduction() -> None:
    contents = [AistudioContent(role="user", parts=[AistudioPart(text="hello")])]
    sys_inst = AistudioContent(role="user", parts=[AistudioPart(text="be brief")])
    body, has_sys = encode_count_tokens_body(
        model="gemini-3.8-flash",
        contents=contents,
        system_instruction=sys_inst,
        tools=[[None, [["fn", "desc"]]]],
    )
    assert has_sys is True
    parsed = json.loads(body)
    assert parsed[0] == "models/gemini-3.8-flash"
    assert parsed[1] is None
    assert parsed[2][5] == sys_inst.to_wire()
    assert parsed[2][6] == [[None, [["fn", "desc"]]]]

    res = parse_count_tokens_response(
        ")]}'\n[42, null, null, null, null, [[1, 42]]]",
        has_system_instruction=True,
    )
    assert res["totalTokens"] == 41
    assert res["promptTokensDetails"] == [{"modality": "TEXT", "tokenCount": 41}]


@pytest.mark.asyncio
async def test_streaming_gemini4_output_continuation_merges_rounds() -> None:
    sent_bodies: list[str] = []

    class FakeSession:
        async def send_streaming_request(self, *, body: str, **_kwargs):
            sent_bodies.append(body)
            round_idx = len(sent_bodies) - 1
            yield ("status", 200)
            if round_idx == 0:
                chunk = [
                    [
                        [
                            [[[None, "Part 1 "]], "model"],
                            22,
                            None,
                            None,
                            None,
                            None,
                            None,
                            None,
                            "cont_tok_1",
                        ]
                    ],
                    None,
                    [100, 10, 110],
                ]
            else:
                chunk = [
                    [[[[[None, "Part 2"]], "model"], 1]],
                    None,
                    [100, 5, 105],
                ]
            yield ("chunk", (")]}'\n[[" + json.dumps(chunk) + "]]").encode("utf-8"))

    gw = StreamingGateway(session=FakeSession())  # type: ignore[arg-type]
    initial_body = json.dumps(
        ["models/gemini-4-neon", [], None, [None, None, None, 32768], "!proof"]
    )
    prep = PreparedRequest(
        url="https://example.test",
        headers={},
        body=initial_body,
        model="models/gemini-4-neon",
        snapshot="!proof",
        max_tokens=65536,
    )
    bodies: list[str] = []
    usage = None
    async for ev, val in gw.stream_chat(request=prep, model="models/gemini-4-neon"):
        if ev == "body" and isinstance(val, str):
            bodies.append(val)
        elif ev == "usage":
            usage = val

    assert "".join(bodies) == "Part 1 Part 2"
    assert len(sent_bodies) == 2
    second_wire = json.loads(sent_bodies[1])
    assert second_wire[16] == "cont_tok_1"
    assert second_wire[4] == "!proof"
    assert second_wire[3][3] == 65536
    assert isinstance(usage, dict)
    assert usage["completion_tokens"] == 15


def test_cached_content_store_and_webchannel_frames() -> None:
    store = CachedContentStore()
    entry = store.create(
        model="gemini-3.8-flash",
        contents=[{"role": "user", "parts": [{"text": "context"}]}],
        system_instruction={"role": "user", "parts": [{"text": "sys"}]},
        token_count=123,
        ttl="600s",
    )
    req = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [{"role": "user", "parts": [{"text": "question"}]}],
            "cachedContent": entry.name,
        }
    )
    expanded, tok = store.expand_into_request(req)
    assert tok == 123
    assert len(expanded.contents) == 2
    assert expanded.systemInstruction is not None
    assert expanded.cachedContent is None

    raw = '18\n[[1,["c","sid1"]]]\n'
    frames, rem = _parse_webchannel_frames(raw)
    assert rem == ""
    assert len(frames) == 1


def test_parse_response_chunk_extracts_continuation_token() -> None:
    cand = parse_response_chunk(
        [
            [
                [
                    [[[None, "abc"]], "model"],
                    22,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    "tok_xyz",
                ]
            ]
        ]
    )
    assert cand.continuation_token == "tok_xyz"
    assert cand.finish_reason == 22


@pytest.mark.asyncio
async def test_exact_usage_limit_reset_duration_and_call_history_api(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from aistudio_api.api.app import app
    from aistudio_api.application.account_rotator import AccountRotator
    from aistudio_api.application.call_history import call_history_store
    from aistudio_api.config import settings
    from aistudio_api.domain.errors import UsageLimitExceeded, classify_error
    from aistudio_api.infrastructure.account.account_store import AccountStore

    msg = (
        "You've reached your usage limit for this model "
        "(resets in 8 hours, 56 minutes). Retry with an alternative Gemini model "
        "or upgrade your Google AI plan for higher limits."
    )
    exc = classify_error(429, f"[,[8,{json.dumps(msg)}]]")
    assert isinstance(exc, UsageLimitExceeded)
    assert exc.quota_info is not None
    assert exc.quota_info.retry_after_seconds == pytest.approx(8 * 3600 + 56 * 60)
    assert exc.quota_info.is_daily is True

    store = AccountStore(accounts_dir=tmp_path / "accounts_exact")
    acc = store.save_account(
        name="test",
        email="test@example.com",
        storage_state={"cookies": [{"name": "SID", "value": "s1"}]},
        auth_user="0",
        tier="Pro",
    )
    rotator = AccountRotator(store)
    rotator.record_rate_limited(
        acc.id, model="gemini-4-hydrogen", quota_info=exc.quota_info
    )
    stats = rotator.get_account_stats(acc.id)
    assert stats is not None
    rem = stats.get_cooldown_remaining("gemini-4-hydrogen")
    assert 32150.0 <= rem <= 32165.0

    # Midnight rollover must preserve active explicit cooldown while resetting request counts
    stats.daily_date_la = "2020-01-01"
    stats._check_date_reset("2099-01-01")
    assert stats.get_cooldown_remaining("gemini-4-hydrogen") > 32000.0
    assert stats.daily_models["gemini-4-hydrogen"].requests == 0

    all_stats = rotator.get_all_stats()
    assert "model_cooldowns" in all_stats[acc.id]
    model_cooldowns = all_stats[acc.id]["model_cooldowns"]
    assert isinstance(model_cooldowns, dict)
    assert model_cooldowns["gemini-4-hydrogen"] >= 32000
    today_models = all_stats[acc.id]["today_models"]
    assert isinstance(today_models, dict)
    detail = today_models["gemini-4-hydrogen"]
    assert isinstance(detail, dict)
    assert "resets in 8 hours, 56 minutes" in str(detail["last_limit_reason"])
    assert detail["cooldown_until"] is not None

    # Verify /api/call-records list, filter, and clear
    monkeypatch.setattr(settings, "api_keys", frozenset())
    monkeypatch.setattr(settings, "web_password", None)
    call_history_store.clear(persist=False)
    call_history_store.record(
        endpoint="generateContent",
        model="models/gemini-4-hydrogen",
        status="rate_limited",
        http_status=429,
        account_id=acc.id,
        account_name="test@example.com",
        auth_user="0",
        tier="Pro",
        duration_ms=420.5,
        error_message=msg,
        cooldown_seconds=32160,
        limit_unit="day",
    )
    call_history_store.record(
        endpoint="streamGenerateContent",
        model="models/gemini-3.8-flash",
        status="success",
        http_status=200,
        stream=True,
        account_id=acc.id,
        account_name="test@example.com",
        duration_ms=980.0,
        ttft_ms=210.0,
        usage={"prompt_tokens": 12, "completion_tokens": 30, "total_tokens": 42},
        finish_reason="STOP",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        res_all = await client.get("/api/call-records")
        assert res_all.status_code == 200
        body_all = res_all.json()
        assert body_all["total"] == 2
        assert body_all["summary"]["rate_limited"] == 1
        assert body_all["summary"]["success"] == 1

        res_rl = await client.get("/api/call-records?status=rate_limited")
        assert res_rl.status_code == 200
        assert res_rl.json()["total"] == 1
        assert res_rl.json()["items"][0]["cooldown_seconds"] == 32160

        res_del = await client.delete("/api/call-records")
        assert res_del.status_code == 200
        assert res_del.json()["cleared"] == 2

        res_empty = await client.get("/api/call-records")
        assert res_empty.json()["total"] == 0


def test_parse_gemini_api_error_details_jspb_and_dimension_classification() -> None:
    # 构造标准 GeminiApiErrorDetails JSPB 报文：Field 29 (违规指标与周期) + Field 33 (绝对时间戳)
    future_epoch = 1900000000.0  # 遥远的未来时间戳
    payload_fields: list[object] = [None] * 40
    # Field 29 (index 28): [repeated ICb]
    # ICb: Field 1 (subject), Field 2 (description), Field 3 (None), Field 4 (metric), Field 5 (period)
    icb = [
        "models/gemini-4-hydrogen",
        "Daily token limit",
        None,
        "generativelanguage.googleapis.com/generate_content_tokens_per_model_per_user",
        "PerDay",
    ]
    payload_fields[28] = [[icb]]
    # Field 33 (index 32): Timestamp [seconds, nanos]
    payload_fields[32] = [int(future_epoch), 0]

    raw_grpc_body = json.dumps(
        [
            8,
            "Quota exceeded.",
            [
                [
                    "type.googleapis.com/google.internal.alkali.applications.makersuite.v1.GeminiApiErrorDetails",
                    payload_fields,
                ]
            ],
        ]
    )

    info = parse_quota_error_info("Quota exceeded.", raw_grpc_body)
    assert info.dimension == "token"
    assert info.unit == "day"
    assert info.is_daily is True
    assert (
        info.metric
        == "generativelanguage.googleapis.com/generate_content_tokens_per_model_per_user"
    )
    assert info.description == "Daily token limit"
    assert info.retry_after_seconds is not None and info.retry_after_seconds > 0

    exc = classify_error(429, raw_grpc_body)
    assert isinstance(exc, UsageLimitExceeded)
    assert exc.quota_info is not None
    assert exc.quota_info.dimension == "token"
    assert exc.quota_info.unit == "day"

    # 验证稀疏字典格式 (Closure pivot dict) + 临近重置时间 (< 3600s) 仍正确识别为每日限流
    import time as _time

    near_reset_epoch = int(_time.time()) + 1200  # 距下午 4 点重置仅剩 20 分钟
    sparse_icb = [
        "models/gemini-4-neon",
        "",
        None,
        "generativelanguage.googleapis.com/generate_requests_per_model_per_user",
    ]
    sparse_payload = [{29: [{1: [sparse_icb]}], 33: [near_reset_epoch, 0]}]
    sparse_body = json.dumps(
        [
            8,
            "Quota exceeded.",
            [
                [
                    "type.googleapis.com/google.internal.alkali.applications.makersuite.v1.GeminiApiErrorDetails",
                    sparse_payload,
                ]
            ],
        ]
    )
    sparse_info = parse_quota_error_info("Quota exceeded.", sparse_body)
    assert sparse_info.dimension == "request"
    assert sparse_info.unit == "day"
    assert sparse_info.is_daily is True
    assert sparse_info.retry_after_seconds is not None
    assert 1190.0 <= sparse_info.retry_after_seconds <= 1205.0

    # 验证标准带 XSSI 与稀疏逗号空洞的错误文本 [,[8,"...",[["...GeminiApiErrorDetails",[,...]]]]]
    hole_exc = classify_error(429, ')]}\'\n[,[8,"Quota exceeded",,,]]')
    assert isinstance(hole_exc, UsageLimitExceeded)
