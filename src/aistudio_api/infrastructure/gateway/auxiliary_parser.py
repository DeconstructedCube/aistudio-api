"""Parsers for auxiliary MakerSuiteService RPCs (CreateDecision, CountTokens)."""

from __future__ import annotations

import json

from aistudio_api.domain.errors import TransportError
from aistudio_api.infrastructure.gateway.wire_spec import (
    DECISION_USAGE_MODALITY_NAMES,
    DecisionAnswerIndex,
)


def coerce_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and (
            stripped.isdigit() or (stripped[0] in "+-" and stripped[1:].isdigit())
        ):
            return int(stripped)
    return None


def parse_auxiliary_rpc_array(raw_text: str, rpc_name: str) -> list[object]:
    """读取辅助 RPC 的完整 JSON 数组，并保留标准 XSSI 前缀支持。"""
    payload = raw_text.strip()
    if payload.startswith(")]}'"):
        payload = payload[4:].lstrip()
    try:
        outer: object = json.loads(payload)
    except json.JSONDecodeError:
        raise TransportError(f"{rpc_name} 返回不可解析的 JSON。") from None
    if not isinstance(outer, list):
        raise TransportError(f"{rpc_name} 响应顶层不是数组。")
    return outer


def parse_decision_response(raw_text: str) -> dict[str, object]:
    """Parse MakerSuiteService/CreateDecision JSPB response into Decisions API JSON."""
    outer = parse_auxiliary_rpc_array(raw_text, "CreateDecision")
    if any(value is not None and not isinstance(value, list) for value in outer[:2]):
        raise TransportError("CreateDecision 响应顶层字段不是数组。")
    answers: dict[str, dict[str, object]] = {}
    raw_answers = outer[0] if len(outer) > 0 and isinstance(outer[0], list) else []
    for entry in raw_answers:
        if (
            not isinstance(entry, list)
            or len(entry) < 2
            or not isinstance(entry[0], str)
        ):
            continue
        q_key = entry[0]
        ans = entry[1]
        if not isinstance(ans, list):
            continue
        raw_conf = (
            ans[DecisionAnswerIndex.CONFIDENCE]
            if len(ans) > DecisionAnswerIndex.CONFIDENCE
            else None
        )
        confidence = (
            float(raw_conf)
            if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool)
            else 0.0
        )

        noul_detail = (
            ans[DecisionAnswerIndex.NOUL_DETAIL]
            if len(ans) > DecisionAnswerIndex.NOUL_DETAIL
            else None
        )
        choice_detail = (
            ans[DecisionAnswerIndex.CHOICE_DETAIL]
            if len(ans) > DecisionAnswerIndex.CHOICE_DETAIL
            else None
        )
        score_detail = (
            ans[DecisionAnswerIndex.SCORE_DETAIL]
            if len(ans) > DecisionAnswerIndex.SCORE_DETAIL
            else None
        )

        if isinstance(noul_detail, list) and len(noul_detail) >= 2:
            raw_noul = noul_detail[1]
            noul_prob = (
                float(raw_noul)
                if isinstance(raw_noul, (int, float)) and not isinstance(raw_noul, bool)
                else confidence
            )
            answers[q_key] = {
                "type": "noul",
                "noul": noul_prob,
                "confidence": confidence,
            }
        elif isinstance(choice_detail, list) and len(choice_detail) >= 2:
            top_choice = str(choice_detail[0]) if choice_detail[0] is not None else ""
            probs: dict[str, float] = {}
            if isinstance(choice_detail[1], list):
                for pair in choice_detail[1]:
                    if (
                        isinstance(pair, list)
                        and len(pair) >= 2
                        and isinstance(pair[1], (int, float))
                    ):
                        probs[str(pair[0])] = float(pair[1])
            answers[q_key] = {
                "type": "choice",
                "choice": top_choice,
                "probabilities": probs,
                "confidence": confidence,
            }
        elif isinstance(score_detail, list) and len(score_detail) >= 1:
            raw_score = score_detail[0]
            score_val = (
                float(raw_score)
                if isinstance(raw_score, (int, float))
                and not isinstance(raw_score, bool)
                else 0.0
            )
            probs = {}
            if len(score_detail) > 3 and isinstance(score_detail[3], list):
                for pair in score_detail[3]:
                    if (
                        isinstance(pair, list)
                        and len(pair) >= 2
                        and isinstance(pair[1], (int, float))
                    ):
                        probs[str(pair[0])] = float(pair[1])
            legend: dict[str, str] = {}
            if len(score_detail) > 4 and isinstance(score_detail[4], list):
                for pair in score_detail[4]:
                    if isinstance(pair, list) and len(pair) >= 2:
                        legend[str(pair[0])] = str(pair[1])
            answers[q_key] = {
                "type": "score",
                "score": score_val,
                "legend": legend,
                "probabilities": probs,
                "confidence": confidence,
            }

    usage_raw = outer[1] if len(outer) > 1 and isinstance(outer[1], list) else []
    total_in = coerce_int(usage_raw[0] if len(usage_raw) > 0 else None) or 0
    total_tok = coerce_int(usage_raw[9] if len(usage_raw) > 9 else None)
    if total_tok is None:
        total_tok = total_in
    by_modality: list[dict[str, object]] = []
    if len(usage_raw) > 1 and isinstance(usage_raw[1], list):
        for mod_entry in usage_raw[1]:
            if isinstance(mod_entry, list) and len(mod_entry) >= 2:
                mod_code = coerce_int(mod_entry[0])
                mod_tokens = coerce_int(mod_entry[1]) or 0
                mod_name = DECISION_USAGE_MODALITY_NAMES.get(
                    mod_code or 0, f"unknown_{mod_code}"
                )
                by_modality.append({"modality": mod_name, "tokens": mod_tokens})

    return {
        "answers": answers,
        "usage": {
            "total_input_tokens": total_in,
            "input_tokens_by_modality": by_modality,
            "total_output_tokens": 0,
            "total_tokens": total_tok,
        },
    }


def parse_count_tokens_response(
    raw_text: str, *, has_system_instruction: bool = False
) -> dict[str, object]:
    """Parse MakerSuiteService/CountTokens JSPB response."""
    outer = parse_auxiliary_rpc_array(raw_text, "CountTokens")
    raw_total = outer[0] if outer else None
    total = coerce_int(raw_total)
    if raw_total is not None and total is None:
        raise TransportError("CountTokens 响应 token 总数不是整数。")
    raw_total_tokens = total or 0
    if has_system_instruction:
        raw_total_tokens = max(0, raw_total_tokens - 1)
    result: dict[str, object] = {"totalTokens": raw_total_tokens}
    cached = coerce_int(outer[3] if len(outer) > 3 else None)
    if cached is not None:
        result["cachedContentTokenCount"] = cached
    modality_map = {1: "TEXT", 2: "IMAGE", 3: "AUDIO", 4: "VIDEO", 5: "DOCUMENT"}
    if len(outer) > 5 and isinstance(outer[5], list):
        details: list[dict[str, object]] = []
        for entry in outer[5]:
            if isinstance(entry, list) and len(entry) >= 2:
                m_code = coerce_int(entry[0])
                t_cnt = coerce_int(entry[1])
                if m_code is not None and t_cnt is not None:
                    if has_system_instruction and m_code == 1:
                        t_cnt = max(0, t_cnt - 1)
                    details.append(
                        {
                            "modality": modality_map.get(
                                m_code, "MODALITY_UNSPECIFIED"
                            ),
                            "tokenCount": t_cnt,
                        }
                    )
        if details:
            result["promptTokensDetails"] = details
    return result
