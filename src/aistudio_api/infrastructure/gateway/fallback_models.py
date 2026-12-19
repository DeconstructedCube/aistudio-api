"""Static capability name mappings and fallback model metadata."""

from __future__ import annotations

# ListModels field 65 (index 64) 主能力码语义映射
MODEL_CAPABILITY_NAMES: dict[int, str] = {
    1: "chat_model",
    9: "code_execution",
    10: "function_declarations",
    12: "google_search",
    13: "url_context",
    20: "video_route",
    21: "image_route",
    25: "thinking",
    26: "live_route",
    35: "thinking_budget",
    37: "speech_route",
    43: "media_resolution",
    46: "speech_translation",
    47: "aspect_ratio",
    48: "code_assistant",
    49: "output_resolution",
    52: "thinking_level",
    53: "music_route",
    54: "image_search",
    58: "google_maps",
    59: "interaction_route",
    67: "tts_voices",
    85: "speech_metadata",
    91: "output_continuation",
}

# 本地保底默认模型列表（当网络未就绪或未配置账号时使用）
_FALLBACK_MODELS: list[dict[str, object]] = [
    {
        "id": "gemini-helium",
        "displayName": "Gemini Helium",
        "description": "Gemini Helium high-efficiency flagship model",
    },
    {
        "id": "gemini-4-hydrogen",
        "displayName": "Gemini 4 Hydrogen",
        "description": "Gemini 4 Hydrogen flagship model",
    },
    {
        "id": "gemini-4-neon",
        "displayName": "Gemini 4 Neon",
        "description": "Gemini 4 Neon Pro flagship model",
        "paid": True,
        "accessModes": [3],
    },
    {
        "id": "gemini-3.8-flash",
        "displayName": "Gemini 3.8 Flash",
        "description": "Latest Gemini 3.8 Flash model",
    },
    {
        "id": "gemini-3.7-flash",
        "displayName": "Gemini 3.7 Flash",
        "description": "Gemini 3.7 Flash default text model",
    },
    {
        "id": "gemini-3.5-flash-lite",
        "displayName": "Gemini 3.5 Flash Lite",
        "description": "Ultra fast and lightweight model",
    },
    {
        "id": "gemini-3.1-pro-preview",
        "displayName": "Gemini 3.1 Pro Preview",
        "description": "Pro capabilities with complex reasoning",
    },
    {
        "id": "gemini-3.6-flash",
        "displayName": "Gemini 3.6 Flash",
        "description": "High throughput flash model",
    },
    {
        "id": "gemini-3.5-flash",
        "displayName": "Gemini 3.5 Flash",
        "description": "Balanced high-performance flash model",
    },
    {
        "id": "gemini-3.1-flash-image",
        "displayName": "Nano Banana 2",
        "description": "Image generation and multimodal editing",
    },
    {
        "id": "gemini-3-pro-image",
        "displayName": "Nano Banana Pro",
        "description": "High-fidelity multimodal generation",
    },
    {
        "id": "gemma-4-31b-it",
        "displayName": "Gemma 4 31B IT",
        "description": "Open weights flagship text model",
    },
    {
        "id": "gemma-4-26b-a4b-it",
        "displayName": "Gemma 4 26B A4B IT",
        "description": "Open weights instruction tuned model",
    },
    {
        "id": "veo-3.1-generate-preview",
        "displayName": "Veo 3.1",
        "description": "Video generation preview model",
    },
    {
        "id": "gemini-pro-latest",
        "displayName": "Gemini Pro Latest",
        "description": "Latest stable Gemini Pro alias",
    },
    {
        "id": "gemini-flash-latest",
        "displayName": "Gemini Flash Latest",
        "description": "Latest stable Gemini Flash alias",
    },
    {
        "id": "gemini-flash-lite-latest",
        "displayName": "Gemini Flash-Lite Latest",
        "description": "Latest stable Gemini Flash Lite alias",
    },
    {
        "id": "gemini-3.8-flash-tts",
        "displayName": "Gemini 3.8 Flash TTS",
        "description": "Text to speech audio generation model",
    },
    {
        "id": "gemini-2.5-flash-preview-tts",
        "displayName": "Gemini 2.5 Flash Preview TTS",
        "description": "Gemini 2.5 TTS voice synthesis model",
    },
    {
        "id": "gemini-omni-1.1-flash",
        "displayName": "Gemini Omni 1.1 Flash",
        "description": "Omni multimodal text and video generation model",
    },
    {
        "id": "gemini-decision-1",
        "displayName": "Gemini Decision 1",
        "description": "Calibrated multimodal decision model for yes/no, choice, and score questions",
        "category": "decision",
        "inputTokenLimit": 262144,
        "outputTokenLimit": 1,
        "supportedGenerationMethods": ["createDecision"],
    },
    {
        "id": "gemini-decision-2",
        "displayName": "Gemini Decision 2",
        "description": "Frontier calibrated multimodal decision model for yes/no, choice, and rubric questions",
        "category": "decision",
        "inputTokenLimit": 262144,
        "outputTokenLimit": 1,
        "supportedGenerationMethods": ["createDecision"],
    },
]
