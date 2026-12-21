"""Google Protobuf wire array parser for AI Studio gateway GenerateContent responses."""

from __future__ import annotations

import base64
import re

from aistudio_api.domain.models import (
    Candidate,
    CandidatePart,
    GeneratedImage,
    ModelOutput,
)
from aistudio_api.infrastructure.gateway.auxiliary_parser import coerce_int
from aistudio_api.infrastructure.gateway.media_audio import (
    merge_audio_candidate_parts,
    merge_audio_images,
    pcm_to_wav,
)
from aistudio_api.infrastructure.gateway.wire_part_parser import (
    ResponsePart,
    _coerce_code_execution_result_payload,
    _coerce_executable_code_payload,
    parse_response_part,
)
from aistudio_api.infrastructure.gateway.wire_spec import (
    WIRE_FINISH_REASON_CONTINUING,
)
from aistudio_api.infrastructure.gateway.wire_usage_parser import parse_chunk_usage
from aistudio_api.infrastructure.utils.common import (
    decode_base64_images,
    extract_outer_json,
)

WIRE_CHUNK_CANDIDATES_INDEX = 0
WIRE_CHUNK_PROMPT_FEEDBACK_INDEX = 1
WIRE_RESPONSE_ID_INDEX = 7

WIRE_CANDIDATE_CONTENT = 0
WIRE_CANDIDATE_FINISH_REASON = 1
WIRE_CANDIDATE_FINISH_MESSAGE = 3
WIRE_CANDIDATE_SAFETY_RATINGS = 4

_PROMPT_BLOCK_TO_FINISH_REASON: dict[int, int] = {
    0: 0,
    1: 3,
    2: 5,
    3: 7,
    4: 8,
    5: 11,
}

_STRING_FINISH_REASON_TO_CODE: dict[str, int] = {
    "FINISH_REASON_UNSPECIFIED": 0,
    "STOP": 1,
    "MAX_TOKENS": 2,
    "SAFETY": 3,
    "RECITATION": 4,
    "OTHER": 5,
    "LANGUAGE": 6,
    "BLOCKLIST": 7,
    "PROHIBITED_CONTENT": 8,
    "SPII": 9,
    "MALFORMED_FUNCTION_CALL": 10,
    "IMAGE_SAFETY": 11,
    "UNEXPECTED_TOOL_CALL": 12,
    "TOO_MANY_TOOL_CALLS": 13,
    "IMAGE_PROHIBITED_CONTENT": 14,
    "IMAGE_OTHER": 15,
    "NO_IMAGE": 16,
    "IMAGE_RECITATION": 17,
    "MISSING_THOUGHT_SIGNATURE": 18,
}

_KNOWN_TERMINAL_FINISH_REASON_CODES: frozenset[int] = frozenset(
    code for code in _STRING_FINISH_REASON_TO_CODE.values() if code != 0
)

_UPSTREAM_POLICY_BLOCK_RE = re.compile(
    r"(?:"
    r"the\s+prompt\s+could\s+not\s+be\s+submitted[\s\S]{0,300}?"
    r"(?:prohibited\s+use\s+policy|violate\s+google|sensitive\s+words)"
    r"|^\W*the\s+prompt\s+could\s+not\s+be\s+submitted\."
    r")",
    re.IGNORECASE,
)


def _parse_finish_reason_value(raw_val: object) -> int | None:
    coerced = coerce_int(raw_val)
    if coerced is not None:
        return coerced
    if isinstance(raw_val, str):
        key = raw_val.strip().upper()
        if key in _STRING_FINISH_REASON_TO_CODE:
            return _STRING_FINISH_REASON_TO_CODE[key]
    return None


def is_terminal_wire_finish_reason(raw_val: object) -> bool:
    """Return True only for defined positive terminal finish_reason enum codes (1..18)."""
    if isinstance(raw_val, bool):
        return False
    if isinstance(raw_val, int):
        return raw_val in _KNOWN_TERMINAL_FINISH_REASON_CODES
    if isinstance(raw_val, str):
        stripped = raw_val.strip()
        if not stripped:
            return False
        if stripped.isdigit() or (stripped[0] in "+-" and stripped[1:].isdigit()):
            return int(stripped) in _KNOWN_TERMINAL_FINISH_REASON_CODES
        mapped = _STRING_FINISH_REASON_TO_CODE.get(stripped.upper())
        return mapped is not None and mapped in _KNOWN_TERMINAL_FINISH_REASON_CODES
    return False


def is_upstream_policy_block_text(text: str | None) -> bool:
    """Return True when upstream returned a pseudo-200 policy rejection message."""
    if not text:
        return False
    candidate = text.strip()
    if not candidate:
        return False
    return _UPSTREAM_POLICY_BLOCK_RE.match(candidate) is not None


def _looks_like_response_chunk(value: object) -> bool:
    return isinstance(value, list) and (
        (len(value) > 0 and isinstance(value[0], list))
        or (len(value) > 1 and isinstance(value[1], list))
    )


def _iter_response_chunks(outer: object) -> list[list[object]]:
    if isinstance(outer, list) and outer:
        if len(outer) == 1 and isinstance(outer[0], list):
            inner = outer[0]
            nested_chunks = [
                item
                for item in inner
                if _looks_like_response_chunk(item) and isinstance(item, list)
            ]
            if nested_chunks:
                return nested_chunks
        top_level_chunks = [
            item
            for item in outer
            if _looks_like_response_chunk(item) and isinstance(item, list)
        ]
        if len(top_level_chunks) > 1:
            return top_level_chunks

    if _looks_like_response_chunk(outer) and isinstance(outer, list):
        return [outer]

    return []


def _decode_inline_media_part(
    part: ResponsePart,
) -> tuple[list[GeneratedImage], list[CandidatePart]]:
    """Decode an inline audio, video, or image part into media objects and CandidateParts."""
    assert part.inline_data is not None
    mime, raw_b64 = part.inline_data
    try:
        raw_bytes = base64.b64decode(raw_b64)
    except Exception:
        raw_bytes = b""
    mime_lower = mime.lower()
    vm_payload: dict[str, object] | None = (
        {"video_metadata": part.video_metadata}
        if part.video_metadata is not None
        else None
    )
    kind = "reasoning_image" if part.thought else "image"

    if mime_lower.startswith("audio/"):
        if mime_lower in ("audio/l16", "audio/pcm") or "rate=24000" in mime_lower:
            wav_bytes = pcm_to_wav(raw_bytes, sample_rate=24000)
            media = GeneratedImage(
                mime="audio/wav",
                data=wav_bytes,
                size=len(wav_bytes),
                thought_signature=part.thought_signature or "",
            )
        else:
            media = GeneratedImage(
                mime=mime,
                data=raw_bytes,
                size=len(raw_bytes),
                thought_signature=part.thought_signature or "",
            )
        return [media], [
            CandidatePart(
                kind=kind,
                thought=part.thought,
                thought_signature=part.thought_signature,
                image=media,
                payload=vm_payload,
            )
        ]

    if mime.startswith("video/"):
        media = GeneratedImage(
            mime=mime,
            data=raw_bytes,
            size=len(raw_bytes),
            thought_signature=part.thought_signature or "",
        )
        return [media], [
            CandidatePart(
                kind=kind,
                thought=part.thought,
                thought_signature=part.thought_signature,
                image=media,
                payload=vm_payload,
            )
        ]

    decoded = decode_base64_images([{"mime": mime, "data": raw_b64}])
    decoded_images: list[GeneratedImage] = []
    for img in decoded:
        raw_b = img.get("bytes")
        b_data = bytes(raw_b) if isinstance(raw_b, (bytes, bytearray)) else b""
        decoded_images.append(
            GeneratedImage(
                mime=str(img.get("mime", "image/jpeg")),
                data=b_data,
                size=int(str(img.get("size", 0))),
                thought_signature=part.thought_signature or "",
            )
        )
    parts = [
        CandidatePart(
            kind=kind,
            thought=part.thought,
            thought_signature=part.thought_signature,
            image=media,
            payload=vm_payload,
        )
        for media in decoded_images
    ]
    return decoded_images, parts


def _apply_prompt_feedback(chunk: list[object], candidate: Candidate) -> None:
    if len(chunk) <= WIRE_CHUNK_PROMPT_FEEDBACK_INDEX:
        return
    fb = chunk[WIRE_CHUNK_PROMPT_FEEDBACK_INDEX]
    if not isinstance(fb, list):
        return
    block_code = coerce_int(fb[0]) if len(fb) > 0 else None
    if block_code is not None and candidate.finish_reason in (None, 0):
        candidate.finish_reason = _PROMPT_BLOCK_TO_FINISH_REASON.get(
            block_code, block_code
        )
    if len(fb) > 1 and isinstance(fb[1], list) and not candidate.safety_ratings:
        candidate.safety_ratings = fb[1]
    if (
        len(fb) > 2
        and isinstance(fb[2], str)
        and fb[2]
        and not candidate.finish_message
    ):
        candidate.finish_message = fb[2]


def parse_response_chunk(chunk: object) -> Candidate:
    candidate = Candidate()
    if not isinstance(chunk, list) or not chunk:
        return candidate

    candidates_container = (
        chunk[WIRE_CHUNK_CANDIDATES_INDEX]
        if len(chunk) > WIRE_CHUNK_CANDIDATES_INDEX
        else None
    )
    raw_candidate: list[object] | None = None
    if isinstance(candidates_container, list) and candidates_container:
        first_cand = candidates_container[0]
        if isinstance(first_cand, list):
            raw_candidate = first_cand

    if raw_candidate is not None:
        raw_content = (
            raw_candidate[WIRE_CANDIDATE_CONTENT]
            if len(raw_candidate) > WIRE_CANDIDATE_CONTENT
            else None
        )
        raw_parts = (
            raw_content[0]
            if isinstance(raw_content, list) and len(raw_content) > 0
            else []
        )

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        images: list[GeneratedImage] = []
        reasoning_images: list[GeneratedImage] = []
        function_calls: list[dict[str, object]] = []
        function_responses: list[dict[str, object]] = []
        thought_signature = ""
        thinking_signature = ""
        text_signature = ""
        standalone_signature = ""
        standalone_signatures: list[str] = []
        ordered_parts: list[CandidatePart] = []
        code_outputs: list[str] = []

        for raw_part in raw_parts if isinstance(raw_parts, list) else []:
            part = parse_response_part(raw_part)
            part_emitted_standalone_target = False
            if part.file_data is not None:
                ordered_parts.append(
                    CandidatePart(
                        kind="file_data",
                        thought=part.thought,
                        thought_signature=part.thought_signature,
                        payload=part.file_data,
                    )
                )
                part_emitted_standalone_target = True
            if part.inline_data:
                media_items, media_parts = _decode_inline_media_part(part)
                target_list = reasoning_images if part.thought else images
                target_list.extend(media_items)
                ordered_parts.extend(media_parts)
                part_emitted_standalone_target = True
            elif part.video_metadata is not None:
                ordered_parts.append(
                    CandidatePart(
                        kind="video_metadata",
                        thought=part.thought,
                        thought_signature=part.thought_signature,
                        payload=part.video_metadata,
                    )
                )
                part_emitted_standalone_target = True
            exec_payload = _coerce_executable_code_payload(part.executable_code)
            if exec_payload is not None:
                code_outputs.append(str(exec_payload["code"]))
                ordered_parts.append(
                    CandidatePart(
                        kind="executable_code",
                        thought=part.thought,
                        thought_signature=part.thought_signature,
                        payload=exec_payload,
                    )
                )
                part_emitted_standalone_target = True
            res_payload = _coerce_code_execution_result_payload(
                part.code_execution_result
            )
            if res_payload is not None:
                code_outputs.append(str(res_payload["output"]))
                ordered_parts.append(
                    CandidatePart(
                        kind="code_execution_result",
                        thought=part.thought,
                        thought_signature=part.thought_signature,
                        payload=res_payload,
                    )
                )
                part_emitted_standalone_target = True
            if part.function_call:
                function_calls.append(part.function_call)
                ordered_parts.append(
                    CandidatePart(
                        kind="function_call",
                        thought=part.thought,
                        thought_signature=part.thought_signature,
                        payload=part.function_call,
                    )
                )
                part_emitted_standalone_target = True
            if part.function_response:
                function_responses.append(part.function_response)
                ordered_parts.append(
                    CandidatePart(
                        kind="function_response",
                        thought=part.thought,
                        thought_signature=part.thought_signature,
                        payload=part.function_response,
                    )
                )
                part_emitted_standalone_target = True
            if part.text:
                if part.thought:
                    thinking_parts.append(part.text)
                    if part.thought_signature:
                        thinking_signature = part.thought_signature
                    ordered_parts.append(
                        CandidatePart(
                            kind="thinking",
                            text=part.text,
                            has_text=True,
                            thought=True,
                            thought_signature=part.thought_signature,
                        )
                    )
                else:
                    text_parts.append(part.text)
                    if part.thought_signature:
                        text_signature = part.thought_signature
                    ordered_parts.append(
                        CandidatePart(
                            kind="text",
                            text=part.text,
                            has_text=True,
                            thought_signature=part.thought_signature,
                        )
                    )
                part_emitted_standalone_target = True
            if part.thought_signature:
                thought_signature = part.thought_signature
                if not part_emitted_standalone_target:
                    standalone_signature = part.thought_signature
                    standalone_signatures.append(part.thought_signature)
                    ordered_parts.append(
                        CandidatePart(
                            kind="standalone_signature",
                            has_text=part.has_text,
                            thought=part.thought,
                            thought_signature=part.thought_signature,
                        )
                    )

        if ordered_parts:
            ordered_parts[0].chunk_start = True
            for idx, item in enumerate(ordered_parts):
                item.end_of_chunk = idx == len(ordered_parts) - 1

        candidate.text = "".join(text_parts)
        candidate.thinking = "".join(thinking_parts)
        candidate.images = images
        candidate.reasoning_images = reasoning_images
        candidate.function_calls = function_calls
        candidate.function_responses = function_responses
        candidate.thought_signature = thought_signature
        candidate.thinking_signature = thinking_signature
        candidate.text_signature = text_signature
        candidate.standalone_signature = standalone_signature
        candidate.standalone_signatures = standalone_signatures
        candidate.parts = ordered_parts
        candidate.code_output = "\n".join(code_outputs)
        candidate.finish_reason = (
            _parse_finish_reason_value(raw_candidate[WIRE_CANDIDATE_FINISH_REASON])
            if len(raw_candidate) > WIRE_CANDIDATE_FINISH_REASON
            else None
        )
        candidate.finish_message = (
            str(raw_candidate[WIRE_CANDIDATE_FINISH_MESSAGE])
            if len(raw_candidate) > WIRE_CANDIDATE_FINISH_MESSAGE
            and isinstance(raw_candidate[WIRE_CANDIDATE_FINISH_MESSAGE], str)
            else ""
        )
        raw_ratings = (
            raw_candidate[WIRE_CANDIDATE_SAFETY_RATINGS]
            if len(raw_candidate) > WIRE_CANDIDATE_SAFETY_RATINGS
            else None
        )
        candidate.safety_ratings = raw_ratings if isinstance(raw_ratings, list) else []
        if (
            len(raw_candidate) > 8
            and isinstance(raw_candidate[8], str)
            and raw_candidate[8]
        ):
            candidate.continuation_token = raw_candidate[8]

    _apply_prompt_feedback(chunk, candidate)
    return candidate


def parse_text_output(raw: str) -> ModelOutput:
    output = ModelOutput(raw_response=raw)

    parts = extract_outer_json(raw)
    if not parts:
        return output

    outer = parts[0]
    chunks = _iter_response_chunks(outer)
    if not chunks:
        return output

    merged = Candidate()
    for chunk in chunks:
        usage = parse_chunk_usage(chunk)
        if usage:
            output.usage = usage
        if len(chunk) > WIRE_RESPONSE_ID_INDEX:
            raw_rid = chunk[WIRE_RESPONSE_ID_INDEX]
            if isinstance(raw_rid, str) and raw_rid:
                output.response_id = raw_rid
        parsed = parse_response_chunk(chunk)
        if parsed.parts:
            for part in parsed.parts:
                if (
                    merged.parts
                    and part.kind in ("text", "thinking")
                    and merged.parts[-1].kind == part.kind
                    and not merged.parts[-1].thought_signature
                ):
                    merged.parts[-1].text += part.text
                    if part.thought_signature:
                        merged.parts[-1].thought_signature = part.thought_signature
                    merged.parts[-1].end_of_chunk = part.end_of_chunk
                else:
                    merged.parts.append(part)
        if parsed.text:
            merged.text += parsed.text
        if parsed.thinking:
            merged.thinking += parsed.thinking
        if parsed.images:
            merged.images.extend(parsed.images)
        if parsed.reasoning_images:
            merged.reasoning_images.extend(parsed.reasoning_images)
        if parsed.function_calls:
            merged.function_calls.extend(parsed.function_calls)
        if parsed.function_responses:
            merged.function_responses.extend(parsed.function_responses)
        if parsed.thinking_signature:
            merged.thinking_signature = parsed.thinking_signature
        if parsed.text_signature:
            merged.text_signature = parsed.text_signature
        if parsed.standalone_signature:
            merged.standalone_signature = parsed.standalone_signature
        if parsed.standalone_signatures:
            merged.standalone_signatures.extend(parsed.standalone_signatures)
        if parsed.thought_signature:
            merged.thought_signature = parsed.thought_signature
        if parsed.code_output:
            merged.code_output = "\n".join(
                filter(None, [merged.code_output, parsed.code_output])
            )
        if parsed.finish_reason is not None and parsed.finish_reason not in (
            0,
            WIRE_FINISH_REASON_CONTINUING,
        ):
            merged.finish_reason = parsed.finish_reason
        if parsed.finish_message:
            merged.finish_message = parsed.finish_message
        if parsed.safety_ratings:
            merged.safety_ratings = parsed.safety_ratings
        if parsed.continuation_token:
            merged.continuation_token = parsed.continuation_token
    merged.parts = merge_audio_candidate_parts(merged.parts)
    merged.images = merge_audio_images(merged.images)
    merged.reasoning_images = merge_audio_images(merged.reasoning_images)
    output.candidates = [merged]
    if merged.continuation_token:
        output.continuation_token = merged.continuation_token
    return output


__all__ = [
    "WIRE_RESPONSE_ID_INDEX",
    "is_terminal_wire_finish_reason",
    "is_upstream_policy_block_text",
    "parse_response_chunk",
    "parse_text_output",
]
