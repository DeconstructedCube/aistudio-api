"""Normalization helpers for Gemini tools, tool config, and generation config."""

from __future__ import annotations

from typing import TYPE_CHECKING

from aistudio_api.application.request_normalizers import (
    drop_covered_builtin_tools,
    encode_speech_config_to_wire,
    extract_google_search_tool_names,
    filter_default_tools_for_model,
    normalize_gemini_image_config,
    normalize_gemini_modalities,
    normalize_gemini_thinking_config,
    normalize_gemini_tool_config,
    normalize_gemini_video_config,
    parse_thinking_level,
)
from aistudio_api.infrastructure.gateway.schema_encoder import (
    encode_function_declaration_to_wire,
    encode_schema_to_wire,
)
from aistudio_api.infrastructure.gateway.wire_codec import build_tools_from_names
from aistudio_api.infrastructure.gateway.wire_types import (
    AistudioImageOutputMode,
    AistudioThinkingConfig,
)

if TYPE_CHECKING:
    from aistudio_api.api.schemas import GeminiGenerationConfig, GeminiTool
    from aistudio_api.infrastructure.gateway.model_defaults import ModelDefaults


def _normalize_tools_and_config(
    raw_tools: list[GeminiTool] | None,
    raw_tool_config: object,
    *,
    model: str,
    model_defaults: ModelDefaults,
    function_name_map: dict[str, str],
) -> tuple[list[list[object]] | None, list[object] | None]:
    tools: list[list[object]] | None = None
    seen_builtin: set[str] = set()
    has_function_decls = False
    has_builtin_tools = False
    has_url_context = False

    if raw_tools is not None:
        tools = []
        all_function_declarations: list[list[object]] = []
        for tool in raw_tools:
            builtin_tool_names: list[str] = []
            if tool.codeExecution is not None:
                builtin_tool_names.append("code_execution")
            if tool.functionDeclarations:
                for decl in tool.functionDeclarations:
                    if isinstance(decl, dict):
                        all_function_declarations.append(
                            encode_function_declaration_to_wire(
                                decl, reverse_name_map=function_name_map
                            )
                        )
            if tool.googleSearch is not None and isinstance(tool.googleSearch, dict):
                trf = tool.googleSearch.get("timeRangeFilter") or tool.googleSearch.get(
                    "time_range_filter"
                )
                if isinstance(trf, dict) and (
                    trf.get("startTime") or trf.get("endTime")
                ):
                    tools.append(
                        [
                            None,
                            None,
                            None,
                            [[trf.get("startTime"), trf.get("endTime")], [[]]],
                        ]
                    )
                    seen_builtin.add("google_search")
                    has_builtin_tools = True
                else:
                    builtin_tool_names.extend(
                        extract_google_search_tool_names(
                            tool, is_image_model=model_defaults.is_image_model
                        )
                    )
            else:
                builtin_tool_names.extend(
                    extract_google_search_tool_names(
                        tool, is_image_model=model_defaults.is_image_model
                    )
                )
            if tool.googleMaps is not None:
                builtin_tool_names.append("google_maps")
            if tool.urlContext is not None:
                builtin_tool_names.append("url_context")
                has_url_context = True
            if getattr(tool, "computerUse", None) is not None:
                cu = tool.computerUse or {}
                env_val = cu.get("environment", 1) if isinstance(cu, dict) else 1
                env_code = (
                    1
                    if str(env_val).upper() in ("1", "ENVIRONMENT_BROWSER", "BROWSER")
                    else 0
                )
                excluded = (
                    cu.get("excludedPredefinedFunctions")
                    or cu.get("excluded_predefined_functions")
                    if isinstance(cu, dict)
                    else None
                )
                cu_wire: list[object] = [env_code]
                if isinstance(excluded, list) and excluded:
                    cu_wire.append(list(excluded))
                tools.append([None, None, None, None, None, cu_wire])
                has_builtin_tools = True
            if getattr(tool, "mcpServers", None):
                mcp_list = tool.mcpServers or []
                encoded_mcp: list[object] = [
                    [
                        srv.get("name"),
                        srv.get("streamableHttpTransport")
                        or srv.get("streamable_http_transport"),
                    ]
                    for srv in mcp_list
                    if isinstance(srv, dict)
                ]
                if encoded_mcp:
                    tools.append(
                        [None, None, None, None, None, None, None, None, encoded_mcp]
                    )
                    has_builtin_tools = True
            if builtin_tool_names:
                filtered_builtin = drop_covered_builtin_tools(
                    builtin_tool_names, seen_builtin
                )
                if filtered_builtin:
                    tools.extend(
                        build_tools_from_names(
                            filtered_builtin,
                            model=model,
                            is_image_model=model_defaults.is_image_model,
                            drop_unsupported=model_defaults.drop_unsupported_params,
                        )
                    )
                    seen_builtin.update(filtered_builtin)
                    has_builtin_tools = True
        if all_function_declarations:
            has_function_decls = True
            tools.append([None, all_function_declarations])

    if raw_tools is None and model_defaults.default_tools:
        default_tool_names = filter_default_tools_for_model(
            model_defaults.default_tools,
            is_image_model=model_defaults.is_image_model,
        )
        injected = (
            build_tools_from_names(
                default_tool_names,
                model=model,
                is_image_model=model_defaults.is_image_model,
            )
            if default_tool_names
            else []
        )
        tools = injected if injected else None

    tool_config = normalize_gemini_tool_config(raw_tool_config)
    if (has_function_decls and has_builtin_tools) or has_url_context:
        if tool_config is None:
            tool_config = [None, None, True]
        elif isinstance(tool_config, list):
            while len(tool_config) < 3:
                tool_config.append(None)
            if tool_config[2] is None:
                tool_config[2] = True

    is_mode_none = bool(
        isinstance(tool_config, list)
        and len(tool_config) > 1
        and isinstance(tool_config[1], list)
        and tool_config[1]
        and tool_config[1][0] == 3
    )
    if is_mode_none:
        tools = None
        tool_config = None

    return tools, tool_config


def _normalize_generation_config(
    generation_config: GeminiGenerationConfig | None,
    req_reasoning_effort: object,
    *,
    model: str,
    model_defaults: ModelDefaults,
) -> dict[str, object] | None:
    overrides: dict[str, object] | None = {
        key: value
        for key, value in model_defaults.generation_config_overrides().items()
        if value is not None
    } or None

    if generation_config is not None:
        if overrides is None:
            overrides = {}
        scalar_fields = (
            ("stopSequences", "stop_sequences"),
            ("maxOutputTokens", "max_tokens"),
            ("temperature", "temperature"),
            ("topP", "top_p"),
            ("topK", "top_k"),
            ("responseMimeType", "response_mime_type"),
            ("presencePenalty", "presence_penalty"),
            ("frequencyPenalty", "frequency_penalty"),
            ("responseLogprobs", "response_logprobs"),
            ("logprobs", "logprobs"),
            ("seed", "seed"),
            ("mediaResolution", "media_resolution"),
        )
        for src_attr, dst_key in scalar_fields:
            val = getattr(generation_config, src_attr, None)
            if val is not None:
                overrides[dst_key] = val

        if generation_config.responseSchema is not None:
            overrides["response_schema"] = (
                encode_schema_to_wire(generation_config.responseSchema)
                if isinstance(generation_config.responseSchema, dict)
                else generation_config.responseSchema
            )
        if generation_config.thinkingConfig is not None:
            normalized_thinking = normalize_gemini_thinking_config(
                generation_config.thinkingConfig, model=model
            )
            if normalized_thinking is not None:
                overrides["thinking_config"] = normalized_thinking
            elif "thinking_config" in overrides:
                overrides["thinking_config"] = None
        if generation_config.responseModalities is not None:
            norm_modalities = normalize_gemini_modalities(
                generation_config.responseModalities,
                drop_unsupported=model_defaults.drop_unsupported_params,
            )
            if norm_modalities is not None:
                if isinstance(norm_modalities, AistudioImageOutputMode):
                    overrides["image_output_mode"] = norm_modalities
                else:
                    overrides["response_modalities"] = norm_modalities
        if getattr(generation_config, "speechConfig", None) is not None:
            encoded_speech = encode_speech_config_to_wire(
                generation_config.speechConfig
            )
            if encoded_speech is not None:
                overrides["speech_config"] = encoded_speech
                if "response_modalities" not in overrides:
                    overrides["response_modalities"] = [3]
        if getattr(generation_config, "videoConfig", None) is not None:
            overrides.update(
                normalize_gemini_video_config(
                    generation_config.videoConfig,
                    drop_unsupported=model_defaults.drop_unsupported_params,
                )
            )
        if generation_config.imageConfig is not None:
            overrides.update(
                normalize_gemini_image_config(
                    generation_config.imageConfig,
                    drop_unsupported=model_defaults.drop_unsupported_params,
                )
            )

    if "tts" in model.lower():
        if overrides is None:
            overrides = {}
        if "response_modalities" not in overrides:
            overrides["response_modalities"] = [3]
        if "speech_config" not in overrides:
            overrides["speech_config"] = [[["Zephyr"]]]

    effective_effort = (
        generation_config.reasoningEffort if generation_config else None
    ) or req_reasoning_effort
    if effective_effort is not None and (
        generation_config is None or generation_config.thinkingConfig is None
    ):
        level = parse_thinking_level(effective_effort, model=model)
        if level is not None:
            if overrides is None:
                overrides = {}
            overrides["thinking_config"] = AistudioThinkingConfig(
                level=level, mode=1
            ).to_wire()
        elif overrides is not None and "thinking_config" in overrides:
            overrides["thinking_config"] = None

    if overrides is not None and overrides.get("response_modalities") == [3]:
        # 纯语音生成时，上游 AI Studio 严格禁止携带 thinking_config 与通用 max_output_tokens
        overrides["thinking_config"] = None
        overrides["max_tokens"] = None

    return overrides or None


__all__ = [
    "_normalize_generation_config",
    "_normalize_tools_and_config",
]
