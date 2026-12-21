"""Normalization helpers for Gemini message contents and system instructions."""

from __future__ import annotations

from typing import TYPE_CHECKING

from aistudio_api.infrastructure.gateway.schema_encoder import (
    encode_playground_function_name,
)
from aistudio_api.infrastructure.gateway.wire_types import (
    AistudioContent,
    AistudioPart,
    encode_wire_base64_str,
)

if TYPE_CHECKING:
    from aistudio_api.api.schemas import GeminiContent


def _is_youtube_url(uri: str) -> bool:
    low = uri.strip().lower()
    return low.startswith(
        (
            "https://www.youtube.com/",
            "https://youtube.com/",
            "https://youtu.be/",
            "http://www.youtube.com/",
            "http://youtube.com/",
            "http://youtu.be/",
        )
    )


def _parse_video_mode(raw_mode: object) -> int | None:
    if raw_mode is None:
        return None
    if isinstance(raw_mode, int) and not isinstance(raw_mode, bool):
        return raw_mode if raw_mode in (1, 2) else None
    s = str(raw_mode).strip().upper()
    if s in ("1", "STATIC", "VIDEO_MODE_STATIC"):
        return 1
    if s in ("2", "AGENTIC", "VIDEO_MODE_AGENTIC"):
        return 2
    return None


def _normalize_contents(
    raw_contents: list[GeminiContent],
    function_name_map: dict[str, str],
) -> list[AistudioContent]:
    contents: list[AistudioContent] = []
    for content in raw_contents:
        raw_role = (content.role or "user").strip().lower()
        role = (
            "user" if raw_role in ("", "tool", "function") else (content.role or "user")
        )
        parts: list[AistudioPart] = []
        for part in content.parts:
            sm_dict: dict[str, object] | None = None
            if getattr(part, "speechMetadata", None) is not None:
                sm = part.speechMetadata
                sm_dict = {
                    "speaker": getattr(sm, "speaker", None)
                    or (sm.get("speaker") if isinstance(sm, dict) else None),
                    "style": getattr(sm, "style", None)
                    or (sm.get("style") if isinstance(sm, dict) else None),
                }
            if part.text is not None:
                parts.append(
                    AistudioPart(
                        text=part.text,
                        thought=bool(part.thought),
                        thought_signature=part.thoughtSignature,
                        speech_metadata=sm_dict,
                    )
                )
                continue
            vm_dict: dict[str, object] | None = None
            video_mode: int | None = None
            if getattr(part, "videoMetadata", None) is not None:
                vm = part.videoMetadata
                vm_dict = {
                    "start_offset": getattr(vm, "startOffset", None)
                    or (vm.get("startOffset") if isinstance(vm, dict) else None),
                    "end_offset": getattr(vm, "endOffset", None)
                    or (vm.get("endOffset") if isinstance(vm, dict) else None),
                    "fps": getattr(vm, "fps", None)
                    or (vm.get("fps") if isinstance(vm, dict) else None),
                }
                video_mode = _parse_video_mode(
                    getattr(vm, "videoMode", None)
                    or (vm.get("videoMode") if isinstance(vm, dict) else None)
                )
            if part.inlineData is not None:
                img_data = (
                    part.inlineData.mimeType,
                    encode_wire_base64_str(part.inlineData.data),
                )
                parts.append(
                    AistudioPart(
                        inline_data=img_data,
                        thought_signature=part.thoughtSignature,
                        video_metadata=vm_dict,
                        video_mode=video_mode,
                    )
                )
                continue
            if part.functionCall is not None:
                fc = part.functionCall
                args_payload = fc.args if fc.args is not None else {}
                fc_name = encode_playground_function_name(
                    fc.name, reverse_map=function_name_map
                )
                parts.append(
                    AistudioPart(
                        function_call=(fc_name, args_payload, fc.id)
                        if fc.id
                        else (fc_name, args_payload),
                        thought_signature=part.thoughtSignature,
                    )
                )
                continue
            if part.functionResponse is not None:
                fr = part.functionResponse
                resp_payload = fr.response if fr.response is not None else {}
                fr_name = encode_playground_function_name(
                    fr.name, reverse_map=function_name_map
                )
                parts.append(
                    AistudioPart(
                        function_response=(fr_name, resp_payload, fr.id)
                        if fr.id
                        else (fr_name, resp_payload),
                        thought_signature=part.thoughtSignature,
                    )
                )
                if fr.parts:
                    for subpart in fr.parts:
                        if subpart.inlineData is not None:
                            img_data = (
                                subpart.inlineData.mimeType,
                                encode_wire_base64_str(subpart.inlineData.data),
                            )
                            parts.append(
                                AistudioPart(
                                    inline_data=img_data,
                                    thought_signature=subpart.thoughtSignature,
                                )
                            )
                        elif subpart.text is not None:
                            parts.append(AistudioPart(text=subpart.text))
                continue
            if part.executableCode is not None:
                ec = part.executableCode
                parts.append(
                    AistudioPart(
                        executable_code=(ec.language, ec.code),
                        thought_signature=part.thoughtSignature,
                    )
                )
                continue
            if part.codeExecutionResult is not None:
                cer = part.codeExecutionResult
                parts.append(
                    AistudioPart(
                        code_execution_result=(cer.outcome, cer.output),
                        thought_signature=part.thoughtSignature,
                    )
                )
                continue
            if part.fileData is not None:
                uri = str(part.fileData.fileUri or "").strip()
                if _is_youtube_url(uri):
                    parts.append(
                        AistudioPart(
                            external_media_url=uri,
                            thought_signature=part.thoughtSignature,
                            video_metadata=vm_dict,
                            video_mode=video_mode,
                        )
                    )
                    continue
                raise ValueError("fileData is not supported yet")
            if vm_dict is not None:
                parts.append(
                    AistudioPart(
                        video_metadata=vm_dict,
                        video_mode=video_mode,
                        thought_signature=part.thoughtSignature,
                    )
                )
                continue
            if part.thoughtSignature:
                parts.append(
                    AistudioPart(
                        thought_signature=part.thoughtSignature,
                        thought=bool(part.thought),
                    )
                )
        contents.append(AistudioContent(role=role, parts=parts))
    return contents


def _normalize_system_instruction(
    sys_inst: GeminiContent | None,
) -> AistudioContent | None:
    if sys_inst is None:
        return None
    sys_parts = [
        AistudioPart(
            text=part.text,
            thought_signature=part.thoughtSignature,
        )
        if part.text is not None
        else AistudioPart(
            inline_data=(
                part.inlineData.mimeType,
                encode_wire_base64_str(part.inlineData.data),
            )
            if part.inlineData
            else ("", ""),
            thought_signature=part.thoughtSignature,
        )
        for part in sys_inst.parts
        if part.text is not None or part.inlineData is not None
    ]
    if not sys_parts:
        return None
    return AistudioContent(role=sys_inst.role or "user", parts=sys_parts)


__all__ = [
    "_is_youtube_url",
    "_normalize_contents",
    "_normalize_system_instruction",
    "_parse_video_mode",
]
