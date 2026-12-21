"""Application service for normalizing Gemini requests into AI Studio wire requests."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from aistudio_api.application.chat_config_normalizer import (
    _normalize_generation_config,
    _normalize_tools_and_config,
)
from aistudio_api.application.chat_content_normalizer import (
    _is_youtube_url,
    _normalize_contents,
    _normalize_system_instruction,
    _parse_video_mode,
)
from aistudio_api.application.request_normalizers import (
    normalize_gemini_safety_settings,
)
from aistudio_api.infrastructure.config import is_hydrogen_model, is_neon_model
from aistudio_api.infrastructure.gateway.model_defaults import resolve_model_defaults
from aistudio_api.infrastructure.gateway.wire_types import AistudioContent

if TYPE_CHECKING:
    from aistudio_api.api.schemas import GeminiGenerateContentRequest

logger = logging.getLogger(__name__)


@dataclass
class NormalizedGeminiRequest:
    model: str
    contents: list[AistudioContent]
    system_instruction: AistudioContent | None
    tools: list[list[object]] | None
    safety_settings: list[list[object]] | None
    tool_config: list[object] | None = None
    temperature: float | None = None
    top_p: float | None = None
    top_k: int | None = None
    max_tokens: int | None = None
    generation_config_overrides: dict[str, object] | None = None
    function_name_map: dict[str, str] = field(default_factory=dict)


def normalize_gemini_request(
    req: GeminiGenerateContentRequest, requested_model: str
) -> NormalizedGeminiRequest:
    if not req.contents:
        raise ValueError("contents is required")

    model = (
        requested_model
        if requested_model.startswith("models/")
        else f"models/{requested_model}"
    )
    function_name_map: dict[str, str] = {}
    contents = _normalize_contents(req.contents, function_name_map)
    system_instruction = _normalize_system_instruction(req.systemInstruction)
    model_defaults = resolve_model_defaults(model)

    cached_content = getattr(req, "cachedContent", None)
    has_explicit_cached_content = (
        cached_content is not None
        or "cachedContent" in getattr(req, "model_fields_set", set())
    )
    if has_explicit_cached_content and (
        is_hydrogen_model(model) or is_neon_model(model)
    ):
        model_label = "gemini-4-neon" if is_neon_model(model) else "gemini-4-hydrogen"
        if not model_defaults.drop_unsupported_params:
            raise ValueError(f"{model_label} does not support explicit cached content")
        logger.warning(
            "%s does not support explicit cached content; dropping cachedContent",
            model_label,
        )

    tools, tool_config = _normalize_tools_and_config(
        req.tools,
        getattr(req, "toolConfig", None),
        model=model,
        model_defaults=model_defaults,
        function_name_map=function_name_map,
    )
    generation_config = req.generationConfig
    generation_config_overrides = _normalize_generation_config(
        generation_config,
        req.reasoningEffort,
        model=model,
        model_defaults=model_defaults,
    )

    return NormalizedGeminiRequest(
        model=model,
        contents=contents,
        system_instruction=system_instruction,
        tools=tools,
        tool_config=tool_config,
        safety_settings=normalize_gemini_safety_settings(
            req.safetySettings,
            drop_unsupported=model_defaults.drop_unsupported_params,
        )
        if req.safetySettings is not None
        else None,
        temperature=generation_config.temperature if generation_config else None,
        top_p=generation_config.topP if generation_config else None,
        top_k=generation_config.topK if generation_config else None,
        max_tokens=generation_config.maxOutputTokens if generation_config else None,
        generation_config_overrides=generation_config_overrides,
        function_name_map=function_name_map,
    )


__all__ = [
    "NormalizedGeminiRequest",
    "_is_youtube_url",
    "_normalize_contents",
    "_normalize_generation_config",
    "_normalize_system_instruction",
    "_normalize_tools_and_config",
    "_parse_video_mode",
    "normalize_gemini_request",
]
