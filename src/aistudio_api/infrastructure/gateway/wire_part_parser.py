"""Wire part intermediate representation and slot decoders."""

from __future__ import annotations

from aistudio_api.infrastructure.gateway.wire_value_decoder import (
    _coerce_structural_payload,
)

_ROLE_NAMES = frozenset({"model", "user", "system", "assistant"})

WIRE_PART_THOUGHT_LEAD_INDEX = 0
WIRE_PART_TEXT_INDEX = 1
WIRE_PART_INLINE_DATA_INDEX = 2
WIRE_PART_FUNCTION_CALL_INDEX = 3
WIRE_PART_FUNCTION_RESPONSE_INDEX = 4
WIRE_PART_FILE_DATA_INDEX = 5
WIRE_PART_EXECUTABLE_CODE_INDEX = 8
WIRE_PART_CODE_EXECUTION_RESULT_INDEX = 9
WIRE_PART_THOUGHT_FLAG_INDEX = 10
WIRE_PART_FUNCTION_CALL_ALT_INDEX = 10
WIRE_PART_FUNCTION_RESPONSE_ALT_INDEX = 11
WIRE_PART_THOUGHT_ALT_FLAG_INDEX = 12
WIRE_PART_THOUGHT_SIGNATURE_INDEX = 14
WIRE_PART_VIDEO_METADATA_INDEX = 40


class ResponsePart:
    """Internal intermediate representation of a decoded wire part."""

    def __init__(
        self,
        text: str = "",
        has_text: bool = False,
        inline_data: tuple[str, str] | None = None,
        file_data: dict[str, object] | None = None,
        video_metadata: dict[str, object] | None = None,
        thought: bool = False,
        function_call: dict[str, object] | None = None,
        function_response: dict[str, object] | None = None,
        thought_signature: str = "",
        executable_code: object | None = None,
        code_execution_result: object | None = None,
    ):
        self.text = text
        self.has_text = has_text
        self.inline_data = inline_data
        self.file_data = file_data
        self.video_metadata = video_metadata
        self.thought = thought
        self.function_call = function_call
        self.function_response = function_response
        self.thought_signature = thought_signature
        self.executable_code = executable_code
        self.code_execution_result = code_execution_result


def _parse_file_data_slot(raw_val: object) -> dict[str, object] | None:
    if isinstance(raw_val, dict):
        uri = raw_val.get("fileUri") or raw_val.get("file_uri")
        if isinstance(uri, str) and uri:
            out: dict[str, object] = {"fileUri": uri}
            mime = raw_val.get("mimeType") or raw_val.get("mime_type")
            if isinstance(mime, str) and mime:
                out["mimeType"] = mime
            return out
        return None
    if (
        isinstance(raw_val, list)
        and raw_val
        and isinstance(raw_val[0], str)
        and raw_val[0]
    ):
        out = {"fileUri": raw_val[0]}
        if len(raw_val) > 1 and isinstance(raw_val[1], str) and raw_val[1]:
            out["mimeType"] = raw_val[1]
        return out
    return None


def _parse_video_metadata_slot(raw_val: object) -> dict[str, object] | None:
    if not isinstance(raw_val, dict):
        return None
    out: dict[str, object] = {}
    start = raw_val.get("startOffset") or raw_val.get("start_offset")
    end = raw_val.get("endOffset") or raw_val.get("end_offset")
    fps = raw_val.get("fps")
    if isinstance(start, str) and start:
        out["startOffset"] = start
    if isinstance(end, str) and end:
        out["endOffset"] = end
    if isinstance(fps, (int, float)) and not isinstance(fps, bool):
        out["fps"] = float(fps)
    return out or None


def _coerce_executable_code_payload(raw_val: object) -> dict[str, object] | None:
    if raw_val is None:
        return None
    if isinstance(raw_val, dict):
        code = str(raw_val.get("code") or "")
        if not code:
            return None
        lang = str(raw_val.get("language") or "PYTHON")
        payload: dict[str, object] = {"language": lang, "code": code}
        if raw_val.get("id"):
            payload["id"] = str(raw_val["id"])
        return payload
    if isinstance(raw_val, list) and len(raw_val) > 1 and isinstance(raw_val[1], str):
        raw_lang = raw_val[0]
        if raw_lang in (1, "1", "PYTHON", "python"):
            lang = "PYTHON"
        elif isinstance(raw_lang, str) and raw_lang.strip():
            lang = raw_lang.strip()
        else:
            lang = "PYTHON"
        payload = {"language": lang, "code": raw_val[1]}
        if len(raw_val) > 2 and isinstance(raw_val[2], str) and raw_val[2]:
            payload["id"] = raw_val[2]
        return payload
    if isinstance(raw_val, str) and raw_val:
        return {"language": "PYTHON", "code": raw_val}
    return None


def _coerce_code_execution_result_payload(raw_val: object) -> dict[str, object] | None:
    if raw_val is None:
        return None
    outcomes = {
        1: "OUTCOME_OK",
        2: "OUTCOME_FAILED",
        3: "OUTCOME_DEADLINE_EXCEEDED",
    }
    if isinstance(raw_val, dict):
        output = str(raw_val.get("output") or "")
        raw_outcome = raw_val.get("outcome", "OUTCOME_OK")
        outcome = (
            outcomes.get(raw_outcome, str(raw_outcome))
            if isinstance(raw_outcome, int)
            else str(raw_outcome or "OUTCOME_OK")
        )
        payload: dict[str, object] = {"outcome": outcome, "output": output}
        if raw_val.get("id"):
            payload["id"] = str(raw_val["id"])
        return payload
    if isinstance(raw_val, list) and len(raw_val) > 1 and isinstance(raw_val[1], str):
        raw_outcome = raw_val[0]
        outcome = (
            outcomes.get(raw_outcome, str(raw_outcome))
            if isinstance(raw_outcome, int)
            else str(raw_outcome or "OUTCOME_OK")
        )
        payload = {"outcome": outcome, "output": raw_val[1]}
        if len(raw_val) > 2 and isinstance(raw_val[2], str) and raw_val[2]:
            payload["id"] = raw_val[2]
        return payload
    if isinstance(raw_val, str) and raw_val:
        return {"outcome": "OUTCOME_OK", "output": raw_val}
    return None


def parse_response_part(raw_part: object) -> ResponsePart:
    if not isinstance(raw_part, list):
        return ResponsePart()

    if len(raw_part) > 0 and isinstance(raw_part[0], list):
        return ResponsePart()

    if (
        len(raw_part) == 2
        and isinstance(raw_part[1], str)
        and raw_part[1] in _ROLE_NAMES
    ):
        first = raw_part[0]
        if isinstance(first, list) or (isinstance(first, str) and first in _ROLE_NAMES):
            return ResponsePart()

    thought = False
    if len(raw_part) > WIRE_PART_THOUGHT_FLAG_INDEX and isinstance(
        raw_part[WIRE_PART_THOUGHT_FLAG_INDEX], bool
    ):
        thought = raw_part[WIRE_PART_THOUGHT_FLAG_INDEX]
    elif len(raw_part) > WIRE_PART_THOUGHT_LEAD_INDEX and isinstance(
        raw_part[WIRE_PART_THOUGHT_LEAD_INDEX], bool
    ):
        thought = raw_part[WIRE_PART_THOUGHT_LEAD_INDEX]
    elif (
        len(raw_part) > WIRE_PART_THOUGHT_ALT_FLAG_INDEX
        and raw_part[WIRE_PART_THOUGHT_ALT_FLAG_INDEX] == 1
    ):
        thought = True

    inline_data = None
    if (
        len(raw_part) > WIRE_PART_INLINE_DATA_INDEX
        and isinstance(raw_part[WIRE_PART_INLINE_DATA_INDEX], list)
        and len(raw_part[WIRE_PART_INLINE_DATA_INDEX]) >= 2
    ):
        raw_inline = raw_part[WIRE_PART_INLINE_DATA_INDEX]
        inline_data = (str(raw_inline[0]), str(raw_inline[1]))

    file_data = (
        _parse_file_data_slot(raw_part[WIRE_PART_FILE_DATA_INDEX])
        if len(raw_part) > WIRE_PART_FILE_DATA_INDEX
        else None
    )
    video_metadata = (
        _parse_video_metadata_slot(raw_part[WIRE_PART_VIDEO_METADATA_INDEX])
        if len(raw_part) > WIRE_PART_VIDEO_METADATA_INDEX
        else None
    )

    function_call = _coerce_structural_payload(
        raw_part[WIRE_PART_FUNCTION_CALL_INDEX]
        if len(raw_part) > WIRE_PART_FUNCTION_CALL_INDEX
        else None,
        "functionCall",
    )
    if function_call is None and len(raw_part) > WIRE_PART_FUNCTION_CALL_ALT_INDEX:
        function_call = _coerce_structural_payload(
            raw_part[WIRE_PART_FUNCTION_CALL_ALT_INDEX], "functionCall"
        )
    thought_signature = (
        raw_part[WIRE_PART_THOUGHT_SIGNATURE_INDEX]
        if len(raw_part) > WIRE_PART_THOUGHT_SIGNATURE_INDEX
        and isinstance(raw_part[WIRE_PART_THOUGHT_SIGNATURE_INDEX], str)
        else ""
    )
    if function_call is not None:
        if thought_signature:
            function_call["thought_signature"] = thought_signature
        raw = function_call.get("raw")
        if isinstance(raw, list) and len(raw) > 2 and isinstance(raw[2], str):
            function_call["call_id"] = raw[2]

    function_response = _coerce_structural_payload(
        raw_part[WIRE_PART_FUNCTION_RESPONSE_INDEX]
        if len(raw_part) > WIRE_PART_FUNCTION_RESPONSE_INDEX
        else None,
        "functionResponse",
    )
    if (
        function_response is None
        and len(raw_part) > WIRE_PART_FUNCTION_RESPONSE_ALT_INDEX
    ):
        function_response = _coerce_structural_payload(
            raw_part[WIRE_PART_FUNCTION_RESPONSE_ALT_INDEX], "functionResponse"
        )

    executable_code = (
        raw_part[WIRE_PART_EXECUTABLE_CODE_INDEX]
        if len(raw_part) > WIRE_PART_EXECUTABLE_CODE_INDEX
        else None
    )
    code_execution_result = (
        raw_part[WIRE_PART_CODE_EXECUTION_RESULT_INDEX]
        if len(raw_part) > WIRE_PART_CODE_EXECUTION_RESULT_INDEX
        else None
    )
    has_text = len(raw_part) > WIRE_PART_TEXT_INDEX and isinstance(
        raw_part[WIRE_PART_TEXT_INDEX], str
    )

    return ResponsePart(
        text=raw_part[WIRE_PART_TEXT_INDEX] if has_text else "",
        has_text=has_text,
        inline_data=inline_data,
        file_data=file_data,
        video_metadata=video_metadata,
        thought=thought,
        function_call=function_call,
        function_response=function_response,
        thought_signature=thought_signature,
        executable_code=executable_code,
        code_execution_result=code_execution_result,
    )


__all__ = [
    "WIRE_PART_CODE_EXECUTION_RESULT_INDEX",
    "WIRE_PART_EXECUTABLE_CODE_INDEX",
    "WIRE_PART_FILE_DATA_INDEX",
    "WIRE_PART_FUNCTION_CALL_ALT_INDEX",
    "WIRE_PART_FUNCTION_CALL_INDEX",
    "WIRE_PART_FUNCTION_RESPONSE_ALT_INDEX",
    "WIRE_PART_FUNCTION_RESPONSE_INDEX",
    "WIRE_PART_INLINE_DATA_INDEX",
    "WIRE_PART_TEXT_INDEX",
    "WIRE_PART_THOUGHT_ALT_FLAG_INDEX",
    "WIRE_PART_THOUGHT_FLAG_INDEX",
    "WIRE_PART_THOUGHT_LEAD_INDEX",
    "WIRE_PART_THOUGHT_SIGNATURE_INDEX",
    "WIRE_PART_VIDEO_METADATA_INDEX",
    "ResponsePart",
    "_coerce_code_execution_result_payload",
    "_coerce_executable_code_payload",
    "_parse_file_data_slot",
    "_parse_video_metadata_slot",
    "parse_response_part",
]
