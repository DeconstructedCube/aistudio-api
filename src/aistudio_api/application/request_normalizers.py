"""Normalization helpers for Gemini generation, safety, media, and tool configs."""

from __future__ import annotations

from typing import TYPE_CHECKING

from aistudio_api.infrastructure.config import is_gemini4_model
from aistudio_api.infrastructure.gateway.wire_spec import JspbArray
from aistudio_api.infrastructure.gateway.wire_types import (
    AistudioImageOutputMode,
    AistudioThinkingConfig,
    ThinkingLevel,
)

if TYPE_CHECKING:
    from aistudio_api.api.schemas import GeminiTool


_REASONING_EFFORT_TO_LEVEL: dict[str, ThinkingLevel] = {
    "MINIMAL": ThinkingLevel.MINIMAL,
    "LOW": ThinkingLevel.LOW,
    "MEDIUM": ThinkingLevel.MEDIUM,
    "HIGH": ThinkingLevel.HIGH,
    "XHIGH": ThinkingLevel.XHIGH,
}

_IMAGE_BACKGROUND_MAP: dict[str, int] = {
    "auto": 1,
    "transparent": 2,
    "opaque": 3,
}

_IMAGE_TASK_MAP: dict[str, int] = {
    "upscale": 1,
    "svg_layering": 2,
}

_BUILTIN_TOOL_COVERS = {
    "google_search_and_image_search": ("google_search", "image_search"),
}

_GEMINI_SAFETY_CATEGORY_MAP = {
    "HARM_CATEGORY_HARASSMENT": 7,
    "HARM_CATEGORY_HATE_SPEECH": 8,
    "HARM_CATEGORY_SEXUALLY_EXPLICIT": 9,
    "HARM_CATEGORY_DANGEROUS_CONTENT": 10,
}

_GEMINI_SAFETY_THRESHOLD_MAP = {
    "BLOCK_LOW_AND_ABOVE": 1,
    "BLOCK_MEDIUM_AND_ABOVE": 2,
    "BLOCK_ONLY_HIGH": 3,
    "BLOCK_NONE": 4,
    "OFF": 5,
}


def normalize_gemini_modalities(
    value: object, *, drop_unsupported: bool = True
) -> AistudioImageOutputMode | list[int] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        if drop_unsupported:
            return None
        raise ValueError("generationConfig.responseModalities must be a list")

    modalities = {str(item).strip().upper() for item in value if str(item).strip()}
    if not modalities:
        return None
    unknown = modalities - {"TEXT", "IMAGE", "AUDIO", "VIDEO"}
    if unknown:
        if not drop_unsupported:
            raise ValueError(
                f"Unsupported response modalities: {', '.join(sorted(unknown))}"
            )
        modalities = modalities & {"TEXT", "IMAGE", "AUDIO", "VIDEO"}
        if not modalities:
            return None
    if "AUDIO" in modalities:
        return [3]
    if "VIDEO" in modalities:
        if "TEXT" in modalities:
            return [4, 1]
        return [4]
    if "IMAGE" not in modalities:
        return None
    if "TEXT" in modalities:
        return AistudioImageOutputMode.text_and_image()
    return AistudioImageOutputMode.image_only()


def encode_speech_config_to_wire(speech_config: object) -> list[object] | None:
    if speech_config is None:
        return None
    if isinstance(speech_config, list):
        return speech_config
    model_dump_fn = getattr(speech_config, "model_dump", None)
    if callable(model_dump_fn):
        speech_config = model_dump_fn(mode="json", exclude_none=True)
    if not isinstance(speech_config, dict):
        return None

    voice_name = ""
    voice_cfg = speech_config.get("voiceConfig") or speech_config.get("voice_config")
    if isinstance(voice_cfg, dict):
        pb = voice_cfg.get("prebuiltVoiceConfig") or voice_cfg.get(
            "prebuilt_voice_config"
        )
        if isinstance(pb, dict):
            voice_name = str(pb.get("voiceName") or pb.get("voice_name") or "").strip()
        if not voice_name and voice_cfg.get("voice"):
            voice_name = str(voice_cfg.get("voice")).strip()

    lang_code = str(
        speech_config.get("languageCode") or speech_config.get("language_code") or ""
    ).strip()

    multi = speech_config.get("multiSpeakerVoiceConfig") or speech_config.get(
        "multi_speaker_voice_config"
    )
    multi_speakers: list[list[object]] = []
    mode_val: int | None = None
    if isinstance(multi, dict):
        mode_str = str(multi.get("mode") or "").strip().upper()
        if mode_str == "VERBATIM":
            mode_val = 1
        elif mode_str == "CONVERSATIONAL":
            mode_val = 2
        spk_list = (
            multi.get("speakerVoiceConfigs") or multi.get("speaker_voice_configs") or []
        )
        if isinstance(spk_list, list):
            for spk_item in spk_list:
                if not isinstance(spk_item, dict):
                    continue
                s_name = str(spk_item.get("speaker") or "").strip()
                s_vc = spk_item.get("voiceConfig") or spk_item.get("voice_config") or {}
                s_vname = ""
                if isinstance(s_vc, dict):
                    s_pb = (
                        s_vc.get("prebuiltVoiceConfig")
                        or s_vc.get("prebuilt_voice_config")
                        or {}
                    )
                    if isinstance(s_pb, dict):
                        s_vname = str(
                            s_pb.get("voiceName") or s_pb.get("voice_name") or ""
                        ).strip()
                    if not s_vname and s_vc.get("voice"):
                        s_vname = str(s_vc.get("voice")).strip()
                if s_name and s_vname:
                    multi_speakers.append([s_name, [[s_vname]]])

    wire = JspbArray()
    if voice_name:
        wire[0] = [[voice_name]]
    elif not multi_speakers:
        wire[0] = [["Zephyr"]]

    if lang_code:
        wire[1] = lang_code

    if multi_speakers:
        multi_wire: list[object] = [None, multi_speakers]
        if mode_val is not None:
            multi_wire.append(mode_val)
        wire[2] = multi_wire

    return wire.compact()


def normalize_gemini_video_config(
    value: object, *, drop_unsupported: bool = True
) -> dict[str, object]:
    if value is None:
        return {}
    model_dump_fn = getattr(value, "model_dump", None)
    if callable(model_dump_fn):
        value = model_dump_fn(mode="json", exclude_none=True)
    if not isinstance(value, dict):
        if drop_unsupported:
            return {}
        raise ValueError("generationConfig.videoConfig must be an object")

    aspect_ratio = value.get("aspectRatio") or value.get("aspect_ratio")
    duration = value.get("duration")
    resolution = value.get("resolution")
    normalized: dict[str, object] = {}
    if aspect_ratio or duration or resolution:
        normalized["video_config"] = [aspect_ratio, duration, resolution]
    return normalized


def parse_thinking_level(
    raw_level: object, *, model: str | None = None
) -> ThinkingLevel | None:
    if raw_level is None:
        return None
    if isinstance(raw_level, ThinkingLevel):
        if raw_level is ThinkingLevel.MINIMAL and is_gemini4_model(model):
            raise ValueError(
                "minimal thinkingLevel is not supported by gemini-4 models"
            )
        return raw_level
    if isinstance(raw_level, int) and not isinstance(raw_level, bool):
        if raw_level == 0:
            if is_gemini4_model(model):
                raise ValueError(
                    f"Thinking cannot be disabled ({raw_level!r}) on gemini-4 models"
                )
            return None
        level = ThinkingLevel(raw_level)
        if level is ThinkingLevel.MINIMAL and is_gemini4_model(model):
            raise ValueError(
                "minimal thinkingLevel is not supported by gemini-4 models"
            )
        return level
    if isinstance(raw_level, bool):
        raise ValueError(f"Unsupported thinkingLevel: {raw_level!r}")
    label = str(raw_level).strip().upper()
    if not label:
        return None
    if label in ("NONE", "OFF", "DISABLE", "DISABLED", "0"):
        if is_gemini4_model(model):
            raise ValueError(
                f"Thinking cannot be disabled ({raw_level!r}) on gemini-4 models"
            )
        return None
    if label == "MINIMAL" and is_gemini4_model(model):
        raise ValueError("minimal thinkingLevel is not supported by gemini-4 models")
    if label in _REASONING_EFFORT_TO_LEVEL:
        return _REASONING_EFFORT_TO_LEVEL[label]
    if label in ThinkingLevel.__members__:
        return ThinkingLevel[label]
    raise ValueError(f"Unsupported thinkingLevel: {raw_level!r}")


def normalize_gemini_thinking_config(
    value: object, *, model: str | None = None
) -> list[object] | None:
    if value is None or isinstance(value, list):
        return value
    if not isinstance(value, dict):
        raise ValueError(
            "generationConfig.thinkingConfig must be an object or wire array"
        )

    raw_level = value.get(
        "thinkingLevel", value.get("thinking_level", value.get("level"))
    )
    raw_budget = value.get(
        "thinkingBudget", value.get("thinking_budget", value.get("budget"))
    )
    raw_mode = value.get("mode")
    raw_include = value.get("includeThoughts", value.get("include_thoughts"))
    gemini4 = is_gemini4_model(model)

    if isinstance(raw_level, str) and raw_level.strip().upper() in (
        "NONE",
        "OFF",
        "DISABLE",
        "DISABLED",
        "0",
    ):
        if gemini4:
            raise ValueError(
                f"Thinking cannot be disabled ({raw_level!r}) on gemini-4 models"
            )
        return None
    if raw_include is False:
        if gemini4:
            raise ValueError(
                "Thinking cannot be disabled (includeThoughts=false) on gemini-4 models"
            )
        if raw_level is None and raw_budget is None and raw_mode is None:
            return None

    level = parse_thinking_level(raw_level, model=model)
    budget: int | None = None
    if raw_budget is not None and not isinstance(raw_budget, bool):
        budget = int(str(raw_budget))
        if budget < -1:
            raise ValueError(
                f"thinkingBudget must be -1 (dynamic) or >= 0, got {budget}"
            )
        if gemini4 and budget == 0:
            raise ValueError(
                f"Thinking cannot be disabled (thinkingBudget={budget}) on gemini-4 models"
            )
        if budget == 0 and level is None and raw_mode is None:
            return None

    mode: int | None = None
    if raw_mode is not None and not isinstance(raw_mode, bool):
        mode = int(str(raw_mode))
        if gemini4 and mode <= 0:
            raise ValueError(
                f"Thinking cannot be disabled (mode={mode}) on gemini-4 models"
            )

    if level is None and budget is None and raw_mode is None:
        return None

    return AistudioThinkingConfig(
        level=level, mode=mode if mode is not None else 1, budget=budget
    ).to_wire()


def normalize_gemini_image_config(
    value: object, *, drop_unsupported: bool = True
) -> dict[str, object]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        if drop_unsupported:
            return {}
        raise ValueError("generationConfig.imageConfig must be an object")

    aspect_ratio = value.get("aspectRatio") or value.get("aspect_ratio")
    image_size = value.get("imageSize") or value.get("image_size")
    if isinstance(aspect_ratio, str) and not aspect_ratio.strip():
        aspect_ratio = None
    if isinstance(image_size, str):
        clean_size = image_size.strip()
        image_size = (
            None if (not clean_size or clean_size.lower() == "auto") else clean_size
        )
    raw_bg = value.get("background")
    bg_code = (
        _IMAGE_BACKGROUND_MAP.get(str(raw_bg).strip().lower())
        if raw_bg is not None
        else None
    )
    raw_task = value.get("task")
    task_code = (
        _IMAGE_TASK_MAP.get(str(raw_task).strip().lower())
        if raw_task is not None
        else None
    )
    person_generation = value.get("personGeneration")
    if person_generation not in (None, "") and not drop_unsupported:
        raise ValueError(
            "generationConfig.imageConfig.personGeneration is not supported yet"
        )

    normalized: dict[str, object] = {}
    if (
        aspect_ratio is not None
        or image_size is not None
        or bg_code is not None
        or task_code is not None
    ):
        img_wire: list[object] = [aspect_ratio, image_size, bg_code, task_code]
        while len(img_wire) > 2 and img_wire[-1] is None:
            img_wire.pop()
        normalized["output_resolution"] = img_wire
    return normalized


def normalize_gemini_tool_config(value: object) -> list[object] | None:
    if value is None:
        return None
    if isinstance(value, list):
        return value
    model_dump_fn = getattr(value, "model_dump", None)
    if callable(model_dump_fn):
        value = model_dump_fn(mode="json", exclude_none=True)
    if not isinstance(value, dict):
        return None

    fcc = value.get("functionCallingConfig") or value.get("function_calling_config")
    if not isinstance(fcc, dict):
        return None

    mode_map = {
        "MODE_UNSPECIFIED": 0,
        "AUTO": 1,
        "ANY": 2,
        "NONE": 3,
        "VALIDATED": 4,
    }
    raw_mode = fcc.get("mode", "AUTO")
    if isinstance(raw_mode, int):
        mode_code = raw_mode
    else:
        mode_code = mode_map.get(str(raw_mode).strip().upper(), 1)

    allowed_names = fcc.get("allowedFunctionNames") or fcc.get("allowed_function_names")
    fcc_wire: list[object] = [mode_code]
    if isinstance(allowed_names, list) and allowed_names:
        fcc_wire.append(list(allowed_names))

    include_invocations = value.get("includeServerSideToolInvocations") or value.get(
        "include_server_side_tool_invocations"
    )
    tool_config_wire: list[object] = [None, fcc_wire]
    if include_invocations is not None:
        tool_config_wire.append(bool(include_invocations))
    return tool_config_wire


def extract_google_search_tool_names(
    tool: GeminiTool, *, is_image_model: bool
) -> list[str]:
    if tool.googleSearchRetrieval is not None:
        return ["google_search"]

    config = tool.googleSearch
    if config is None:
        return []
    if not is_image_model or not isinstance(config, dict):
        return ["google_search"]

    search_types = config.get("searchTypes")
    if not isinstance(search_types, dict):
        return ["google_search"]

    web_enabled = search_types.get("webSearch") is not None
    image_enabled = search_types.get("imageSearch") is not None
    if web_enabled and image_enabled:
        return ["google_search_and_image_search"]
    if image_enabled:
        return ["image_search"]
    return ["google_search"]


def filter_default_tools_for_model(
    tool_names: tuple[str, ...], *, is_image_model: bool
) -> list[str]:
    names = [str(name).strip() for name in tool_names if str(name).strip()]
    if not is_image_model:
        return names
    allowed = {"google_search", "image_search", "google_search_and_image_search"}
    return [name for name in names if name in allowed]


def drop_covered_builtin_tools(names: list[str], seen: set[str]) -> list[str]:
    have: set[str] = set(seen)
    result: list[str] = []
    for name in names:
        if name in have:
            continue
        if any(
            name in subs and sup in have for sup, subs in _BUILTIN_TOOL_COVERS.items()
        ):
            continue
        result.append(name)
        have.add(name)
    return result


def normalize_gemini_safety_settings(
    value: object, *, drop_unsupported: bool = True
) -> list[list[object]]:
    if value is None:
        return []
    if not isinstance(value, list):
        if drop_unsupported:
            return []
        raise ValueError("safetySettings must be a list")

    normalized: list[list[object]] = []
    for item in value:
        raw_cat = (
            getattr(item, "category", None)
            if hasattr(item, "category")
            else (item.get("category") if isinstance(item, dict) else None)
        )
        raw_thresh = (
            getattr(item, "threshold", None)
            if hasattr(item, "threshold")
            else (item.get("threshold") if isinstance(item, dict) else None)
        )

        if raw_cat is None or raw_thresh is None:
            if drop_unsupported:
                continue
            raise ValueError(f"Unsupported safety setting entry: {item!r}")

        category = _GEMINI_SAFETY_CATEGORY_MAP.get(str(raw_cat).strip().upper())
        if category is None:
            if drop_unsupported:
                continue
            raise ValueError(f"Unsupported safety category: {raw_cat}")
        threshold = _GEMINI_SAFETY_THRESHOLD_MAP.get(str(raw_thresh).strip().upper())
        if threshold is None:
            if drop_unsupported:
                continue
            raise ValueError(f"Unsupported safety threshold: {raw_thresh}")
        normalized.append([None, None, category, threshold])
    return normalized
