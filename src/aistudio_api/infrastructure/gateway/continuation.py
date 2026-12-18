"""Shared Gemini 4 output_continuation helpers for unary and streaming gateways."""

from __future__ import annotations

import json

from aistudio_api.domain.errors import TransportError
from aistudio_api.domain.models import ModelOutput
from aistudio_api.infrastructure.gateway.wire_spec import (
    WIRE_FINISH_REASON_CONTINUING,
    GenerationConfigIndex,
    TopLevelIndex,
)

CONTINUATION_ROUND_TOKENS = 32768
MAX_CONTINUATION_ROUNDS = 16


def build_continuation_body(
    original_body: str,
    continuation_token: str,
    round_index: int,
    total_limit: int,
) -> str:
    arr = json.loads(original_body)
    if not isinstance(arr, list):
        return original_body
    while len(arr) <= TopLevelIndex.CONTINUATION_TOKEN:
        arr.append(None)
    arr[TopLevelIndex.CONTINUATION_TOKEN] = continuation_token
    if len(arr) > TopLevelIndex.REQUEST_FLAG:
        arr[TopLevelIndex.REQUEST_FLAG] = None
    gc = arr[TopLevelIndex.GENERATION_CONFIG]
    if isinstance(gc, list):
        while len(gc) <= GenerationConfigIndex.LONG_OUTPUT_CAPABILITY_FLAG:
            gc.append(None)
        gc[GenerationConfigIndex.LONG_OUTPUT_CAPABILITY_FLAG] = 1
        gc[GenerationConfigIndex.MAX_TOKENS] = min(
            total_limit, (round_index + 1) * CONTINUATION_ROUND_TOKENS
        )
    return json.dumps(arr, separators=(",", ":"), ensure_ascii=False)


def merge_continuation_usage(
    prev: dict[str, object] | None, current: dict[str, object] | None
) -> dict[str, object] | None:
    if prev is None:
        return current
    if current is None:
        return prev
    merged = dict(current)
    prev_details = prev.get("completion_tokens_details")
    curr_details = current.get("completion_tokens_details")
    prev_vis = (
        int(str(prev_details.get("visible_tokens") or 0))
        if isinstance(prev_details, dict)
        else 0
    )
    prev_reas = (
        int(str(prev_details.get("reasoning_tokens") or 0))
        if isinstance(prev_details, dict)
        else 0
    )
    curr_vis = (
        int(str(curr_details.get("visible_tokens") or 0))
        if isinstance(curr_details, dict)
        else 0
    )
    curr_reas = (
        int(str(curr_details.get("reasoning_tokens") or 0))
        if isinstance(curr_details, dict)
        else 0
    )
    total_vis = prev_vis + curr_vis
    total_reas = prev_reas + curr_reas
    merged["completion_tokens"] = total_vis + total_reas
    merged["completion_tokens_details"] = {
        "visible_tokens": total_vis,
        "reasoning_tokens": total_reas,
    }
    raw_total = current.get("total_tokens")
    if isinstance(raw_total, int) and not isinstance(raw_total, bool):
        merged["total_tokens"] = raw_total + prev_vis + prev_reas
    return merged


def merge_candidate_output(
    merged_output: ModelOutput | None, output: ModelOutput
) -> ModelOutput:
    if merged_output is None:
        return output
    if output.candidates and merged_output.candidates:
        mc = merged_output.candidates[0]
        nc = output.candidates[0]
        mc.text += nc.text
        mc.thinking += nc.thinking
        mc.parts.extend(nc.parts)
        mc.images.extend(nc.images)
        mc.reasoning_images.extend(nc.reasoning_images)
        mc.function_calls.extend(nc.function_calls)
        mc.function_responses.extend(nc.function_responses)
        if nc.finish_reason is not None:
            mc.finish_reason = nc.finish_reason
        if nc.finish_message:
            mc.finish_message = nc.finish_message
        if nc.continuation_token:
            mc.continuation_token = nc.continuation_token
        merged_usage = merge_continuation_usage(
            merged_output.usage or None, output.usage or None
        )
        if merged_usage:
            merged_output.usage = merged_usage
    return merged_output


def should_continue_output(
    *,
    supports_continuation: bool,
    continuation_round: int,
    continuation_token: str,
    raw_finish_reason: int | None,
    final_finish_reason: int | None,
    total_output_limit: int,
    require_token_on_continuing: bool = False,
) -> bool:
    if not supports_continuation or continuation_round >= MAX_CONTINUATION_ROUNDS:
        return False
    if raw_finish_reason == WIRE_FINISH_REASON_CONTINUING:
        if not continuation_token:
            if require_token_on_continuing:
                raise TransportError(
                    "stream ended with CONTINUING (22) without continuation token"
                )
            return False
        return True
    return bool(
        final_finish_reason == 2
        and continuation_token
        and (continuation_round + 1) * CONTINUATION_ROUND_TOKENS < total_output_limit
    )
