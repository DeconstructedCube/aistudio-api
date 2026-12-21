"""Wire-format parsers for ListModels and ListQuotaModels RPC responses."""

from __future__ import annotations

from .fallback_models import MODEL_CAPABILITY_NAMES

# ListModels JSPB array slot indices
_LM_ID = 0
_LM_VERSION = 2
_LM_DISPLAY_NAME = 3
_LM_DESCRIPTION = 4
_LM_INPUT_TOKEN_LIMIT = 5
_LM_OUTPUT_TOKEN_LIMIT = 6
_LM_METHODS = 7
_LM_TEMPERATURE = 8
_LM_TOP_P = 9
_LM_TOP_K = 10
_LM_ALIASES = 56
_LM_CAPABILITY_CODES = 64
_LM_VOICES = 66
_LM_THINKING_CONFIG = 71
_LM_THINKING_DEFAULT_LEVEL = 5
_LM_THINKING_LEVELS = 6
_LM_PAID_FLAG = 77
_LM_INTERACTION_CONFIG = 78
_LM_INTERACTION_BACKGROUND = 2
_LM_INTERACTION_TARGET = 3
_LM_INTERACTION_FALLBACK_MODEL = 5
_LM_ACCESS_MODES = 82

# ListModels capability IDs
_CAP_VIDEO_GEN = 20
_CAP_IMAGE_GEN = 21
_CAP_AUDIO_MUSIC = 37
_CAP_AUDIO_TTS = 53

# ListQuotaModels entry slot index for member model instances
_LQM_INSTANCES = 4


def _extract_int_list(raw: object) -> list[int]:
    if not isinstance(raw, list):
        return []
    res: list[int] = []
    for item in raw:
        if isinstance(item, bool):
            continue
        if isinstance(item, int):
            res.append(item)
        elif isinstance(item, float) and item.is_integer():
            res.append(int(item))
    return res


def _extract_model_aliases(raw: object) -> list[str]:
    if not isinstance(raw, list) or not raw:
        return []
    if isinstance(raw[0], str):
        return [
            s.removeprefix("models/") for s in raw if isinstance(s, str) and s.strip()
        ]
    aliases: list[str] = []
    for item in raw:
        if (
            isinstance(item, list)
            and item
            and isinstance(item[0], str)
            and item[0].strip()
        ):
            aliases.append(item[0].removeprefix("models/"))
    return aliases


def _parse_quota_models(
    raw_data: object,
) -> tuple[dict[str, str], dict[str, tuple[str, ...]]]:
    """解析 ListQuotaModels 响应，返回 (family_map, family_members)。"""
    if (
        not isinstance(raw_data, list)
        or not raw_data
        or not isinstance(raw_data[0], list)
    ):
        return {}, {}

    family_map: dict[str, str] = {}
    for entry in raw_data[0]:
        if not isinstance(entry, list) or not entry or not isinstance(entry[0], str):
            continue
        family_id = entry[0].strip().lower()
        if not family_id:
            continue
        raw_instances = (
            entry[_LQM_INSTANCES]
            if len(entry) > _LQM_INSTANCES and isinstance(entry[_LQM_INSTANCES], list)
            else []
        )
        for inst in raw_instances:
            if not isinstance(inst, list) or not inst or not isinstance(inst[0], str):
                continue
            clean_id = inst[0].strip().removeprefix("models/").lower()
            if clean_id:
                family_map[clean_id] = family_id

    if not family_map:
        return {}, {}

    # 由最终归属重建成员，合并重复家族并移除跨家族的过期关联。
    family_members_lists: dict[str, list[str]] = {}
    for model_id, family_id in family_map.items():
        family_members_lists.setdefault(family_id, []).append(model_id)
    family_members = {
        fam: tuple(members) for fam, members in family_members_lists.items()
    }
    return family_map, family_members


def _parse_raw_models(raw_data: object) -> list[dict[str, object]]:
    """解析 Google ListModels 的原始 protobuf 数组结构。"""
    if (
        not isinstance(raw_data, list)
        or not raw_data
        or not isinstance(raw_data[0], list)
    ):
        return []

    models: list[dict[str, object]] = []
    for item in raw_data[0]:
        if not isinstance(item, list) or not item or not isinstance(item[0], str):
            continue
        raw_id = item[_LM_ID]  # e.g. "models/gemini-3.7-flash"
        model_id = raw_id.replace("models/", "")
        version = (
            str(item[_LM_VERSION]).strip()
            if len(item) > _LM_VERSION
            and isinstance(item[_LM_VERSION], str)
            and item[_LM_VERSION].strip()
            else "001"
        )
        display_name = (
            item[_LM_DISPLAY_NAME]
            if len(item) > _LM_DISPLAY_NAME
            and isinstance(item[_LM_DISPLAY_NAME], str)
            and item[_LM_DISPLAY_NAME].strip()
            else model_id
        )
        description = (
            item[_LM_DESCRIPTION]
            if len(item) > _LM_DESCRIPTION and isinstance(item[_LM_DESCRIPTION], str)
            else ""
        )
        input_token_limit = (
            item[_LM_INPUT_TOKEN_LIMIT]
            if len(item) > _LM_INPUT_TOKEN_LIMIT
            and isinstance(item[_LM_INPUT_TOKEN_LIMIT], (int, float))
            else 0
        )
        output_token_limit = (
            item[_LM_OUTPUT_TOKEN_LIMIT]
            if len(item) > _LM_OUTPUT_TOKEN_LIMIT
            and isinstance(item[_LM_OUTPUT_TOKEN_LIMIT], (int, float))
            else 0
        )
        methods = (
            item[_LM_METHODS]
            if len(item) > _LM_METHODS and isinstance(item[_LM_METHODS], list)
            else []
        )
        supported_methods = [str(m) for m in methods if isinstance(m, str)]
        temperature = (
            float(item[_LM_TEMPERATURE])
            if len(item) > _LM_TEMPERATURE
            and isinstance(item[_LM_TEMPERATURE], (int, float))
            and not isinstance(item[_LM_TEMPERATURE], bool)
            else 1.0
        )
        top_p = (
            float(item[_LM_TOP_P])
            if len(item) > _LM_TOP_P
            and isinstance(item[_LM_TOP_P], (int, float))
            and not isinstance(item[_LM_TOP_P], bool)
            else 0.95
        )
        top_k = (
            int(item[_LM_TOP_K])
            if len(item) > _LM_TOP_K
            and isinstance(item[_LM_TOP_K], (int, float))
            and not isinstance(item[_LM_TOP_K], bool)
            else 64
        )
        aliases = (
            _extract_model_aliases(item[_LM_ALIASES]) if len(item) > _LM_ALIASES else []
        )
        capability_codes = (
            _extract_int_list(item[_LM_CAPABILITY_CODES])
            if len(item) > _LM_CAPABILITY_CODES
            else []
        )
        capabilities = [
            MODEL_CAPABILITY_NAMES[c]
            for c in capability_codes
            if c in MODEL_CAPABILITY_NAMES
        ]
        default_thinking_level: int | None = None
        thinking_levels: list[int] = []
        if len(item) > _LM_THINKING_CONFIG and isinstance(
            item[_LM_THINKING_CONFIG], list
        ):
            t_cfg = item[_LM_THINKING_CONFIG]
            if (
                len(t_cfg) > _LM_THINKING_DEFAULT_LEVEL
                and isinstance(t_cfg[_LM_THINKING_DEFAULT_LEVEL], int)
                and not isinstance(t_cfg[_LM_THINKING_DEFAULT_LEVEL], bool)
            ):
                default_thinking_level = t_cfg[_LM_THINKING_DEFAULT_LEVEL]
            if len(t_cfg) > _LM_THINKING_LEVELS:
                thinking_levels = _extract_int_list(t_cfg[_LM_THINKING_LEVELS])
        paid = bool(len(item) > _LM_PAID_FLAG and item[_LM_PAID_FLAG] == 2)
        interaction_cfg = None
        if len(item) > _LM_INTERACTION_CONFIG and isinstance(
            item[_LM_INTERACTION_CONFIG], list
        ):
            raw_ic = item[_LM_INTERACTION_CONFIG]
            interaction_cfg = {
                "background": bool(
                    len(raw_ic) > _LM_INTERACTION_BACKGROUND
                    and raw_ic[_LM_INTERACTION_BACKGROUND] == 1
                ),
                "target": int(raw_ic[_LM_INTERACTION_TARGET])
                if len(raw_ic) > _LM_INTERACTION_TARGET
                and isinstance(raw_ic[_LM_INTERACTION_TARGET], (int, float))
                and not isinstance(raw_ic[_LM_INTERACTION_TARGET], bool)
                else 0,
                "fallbackModel": str(raw_ic[_LM_INTERACTION_FALLBACK_MODEL])
                if len(raw_ic) > _LM_INTERACTION_FALLBACK_MODEL
                and isinstance(raw_ic[_LM_INTERACTION_FALLBACK_MODEL], str)
                else "",
            }
        access_modes = (
            _extract_int_list(item[_LM_ACCESS_MODES])
            if len(item) > _LM_ACCESS_MODES
            else []
        )

        # 过滤支持内容生成、决策评估、实时语音或预测的模型
        if not any(
            m_str
            in (
                "generateContent",
                "createDecision",
                "bidiGenerateContent",
                "predict",
            )
            or "generateContent" in m_str
            or "createDecision" in m_str
            for m_str in (str(m) for m in methods)
        ) and not any(
            kw in model_id
            for kw in ("image", "veo", "lyria", "omni", "tts", "decision", "live")
        ):
            continue
        voices: list[str] = []
        if len(item) > _LM_VOICES and isinstance(item[_LM_VOICES], list):
            for v_row in item[_LM_VOICES]:
                if (
                    isinstance(v_row, list)
                    and v_row
                    and isinstance(v_row[0], str)
                    and v_row[0].strip()
                ):
                    voices.append(v_row[0].strip())

        is_image = (
            _CAP_IMAGE_GEN in capability_codes
            or "image" in model_id
            or "imagen" in model_id
        )
        is_video = (
            _CAP_VIDEO_GEN in capability_codes
            or "veo" in model_id
            or "omni" in model_id
            or "video" in model_id
        )
        is_audio = (
            _CAP_AUDIO_MUSIC in capability_codes
            or _CAP_AUDIO_TTS in capability_codes
            or "lyria" in model_id
            or "tts" in model_id
        )
        category = "flagship"
        if "createDecision" in supported_methods or "decision" in model_id:
            category = "decision"
        elif is_image:
            category = "image"
        elif is_video:
            category = "video"
        elif is_audio:
            category = "audio"
        elif "lite" in model_id or "8b" in model_id or "flash" in model_id:
            category = "flash"
        elif "gemma" in model_id:
            category = "gemma"

        models.append(
            {
                "id": model_id,
                "name": raw_id,
                "version": version,
                "displayName": display_name,
                "description": description,
                "category": category,
                "inputTokenLimit": int(input_token_limit),
                "outputTokenLimit": int(output_token_limit),
                "supportedGenerationMethods": supported_methods
                or [
                    "generateContent",
                    "countTokens",
                    "createCachedContent",
                ],
                "temperature": temperature,
                "topP": top_p,
                "topK": top_k,
                "aliases": aliases,
                "voices": voices,
                "capabilities": capabilities,
                "capabilityCodes": capability_codes,
                "defaultThinkingLevel": default_thinking_level,
                "thinkingLevels": thinking_levels,
                "paid": paid,
                "accessModes": access_modes,
                "interactionConfig": interaction_cfg,
                "is_image_model": is_image,
                "is_video_model": is_video,
                "is_audio_model": is_audio,
            }
        )

    return models
