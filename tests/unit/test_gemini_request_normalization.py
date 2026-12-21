import pytest

from aistudio_api.api.schemas import (
    GeminiContent,
    GeminiGenerateContentRequest,
    GeminiGenerationConfig,
    GeminiPart,
)
from aistudio_api.application.chat_service import normalize_gemini_request
from aistudio_api.infrastructure.gateway.wire_types import AistudioImageOutputMode


def test_normalize_gemini_request_exposes_generation_config_overrides():
    req = GeminiGenerateContentRequest(
        contents=[GeminiContent(role="user", parts=[GeminiPart(text="hello")])],
        generationConfig=GeminiGenerationConfig(
            stopSequences=["6"],
            temperature=1,
            topP=0.95,
            topK=64,
            maxOutputTokens=65536,
            responseMimeType="text/plain",
            responseSchema={
                "type": "object",
                "properties": {"test_response": {"type": "string"}},
                "propertyOrdering": ["test_response"],
            },
            presencePenalty=0.1,
            frequencyPenalty=0.2,
            responseLogprobs=True,
            logprobs=5,
            mediaResolution=2,
            thinkingConfig=[1, None, None, 3],
        ),
    )

    normalized = normalize_gemini_request(req, "models/gemini-3.1-flash-image-preview")

    assert normalized.generation_config_overrides == {
        "stop_sequences": ["6"],
        "max_tokens": 65536,
        "temperature": 1,
        "top_p": 0.95,
        "top_k": 64,
        "response_mime_type": "text/plain",
        "response_schema": [
            6,
            None,
            None,
            None,
            None,
            None,
            [["test_response", [1]]],
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            ["test_response"],
        ],
        "presence_penalty": 0.1,
        "frequency_penalty": 0.2,
        "response_logprobs": True,
        "logprobs": 5,
        "media_resolution": 2,
        "thinking_config": [1, None, None, 3],
    }


def test_normalize_gemini_request_maps_official_image_generation_fields():
    req = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "inlineData": {
                                "mimeType": "image/jpeg",
                                "data": "/9j/4AAQSkZJRgABAQAA",
                            }
                        },
                        {"text": "INSERT_INPUT_HERE"},
                    ],
                }
            ],
            "generationConfig": {
                "responseModalities": ["IMAGE", "TEXT"],
                "thinkingConfig": {"thinkingLevel": "HIGH"},
                "imageConfig": {
                    "aspectRatio": "9:16",
                    "imageSize": "4K",
                    "personGeneration": "",
                },
            },
            "tools": [
                {
                    "googleSearch": {
                        "searchTypes": {
                            "webSearch": {},
                            "imageSearch": {},
                        }
                    }
                }
            ],
        }
    )

    normalized = normalize_gemini_request(req, "models/gemini-3.1-flash-image-preview")

    assert normalized.tools == [[None, None, None, [None, [[], []]]]]
    assert normalized.generation_config_overrides == {
        "image_output_mode": AistudioImageOutputMode.text_and_image(),
        "thinking_config": [1, None, None, 3],
        "output_resolution": ["9:16", "4K"],
    }
    assert normalized.contents[0].parts[0].inline_data == (
        "image/jpeg",
        "/9j/4AAQSkZJRgABAQAA",
    )


def test_normalize_gemini_request_encodes_function_declarations_to_wire_tools():
    req = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
            "tools": [
                {
                    "functionDeclarations": [
                        {
                            "name": "getWeather",
                            "description": "gets the weather for a requested city",
                            "parameters": {
                                "type": "object",
                                "properties": {"city": {"type": "string"}},
                                "propertyOrdering": ["city"],
                            },
                        }
                    ]
                }
            ],
        }
    )
    normalized = normalize_gemini_request(req, "models/gemma-4-31b-it")

    assert normalized.tools == [
        [
            None,
            [
                [
                    "getWeather",
                    "gets the weather for a requested city",
                    [
                        6,
                        None,
                        None,
                        None,
                        None,
                        None,
                        [["city", [1]]],
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        ["city"],
                    ],
                ]
            ],
        ],
    ]


def test_normalize_gemini_request_does_not_inject_unrequested_default_tools():
    req = GeminiGenerateContentRequest(
        contents=[GeminiContent(role="user", parts=[GeminiPart(text="hello")])],
    )

    normalized_gemma = normalize_gemini_request(req, "models/gemma-4-31b-it")
    assert normalized_gemma.tools is None

    normalized_gemini = normalize_gemini_request(req, "models/gemini-3.8-flash")
    assert normalized_gemini.tools is None

    normalized_image = normalize_gemini_request(
        req, "models/gemini-3.1-flash-image-preview"
    )
    assert normalized_image.tools is None
    assert normalized_image.generation_config_overrides is None


def test_normalize_gemini_request_thinking_and_reasoning_effort():
    # 1. No thinkingConfig or reasoningEffort -> no thinking_config injected
    req_plain = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
            "generationConfig": {"temperature": 0.7},
        }
    )
    norm_plain = normalize_gemini_request(req_plain, "models/gemini-3.8-flash")
    assert norm_plain.generation_config_overrides == {"temperature": 0.7}

    # 2. Empty thinkingConfig or includeThoughts=False or thinkingBudget=0 -> never forces HIGH
    for empty_tc in (
        {},
        {"includeThoughts": True},
        {"includeThoughts": False},
        {"thinkingBudget": 0},
        {"thinkingLevel": "NONE"},
    ):
        req_tc = GeminiGenerateContentRequest.model_validate(
            {
                "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
                "generationConfig": {"thinkingConfig": empty_tc},
            }
        )
        norm_tc = normalize_gemini_request(req_tc, "models/gemini-3.8-flash")
        assert norm_tc.generation_config_overrides is None

    # 3. Positive or dynamic (-1) thinkingBudget -> [1, budget]
    for budget_val in (2048, -1):
        req_budget = GeminiGenerateContentRequest.model_validate(
            {
                "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
                "generationConfig": {"thinkingConfig": {"thinkingBudget": budget_val}},
            }
        )
        norm_budget = normalize_gemini_request(req_budget, "models/gemini-3.8-flash")
        assert norm_budget.generation_config_overrides == {
            "thinking_config": [1, budget_val]
        }

    # 4. Top-level reasoning_effort (e.g. "low" -> 1, "xhigh" -> 6)
    req_effort = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
            "generationConfig": {"temperature": 1.0},
            "reasoning_effort": "low",
        }
    )
    norm_effort = normalize_gemini_request(req_effort, "models/gemini-4-neon")
    assert norm_effort.generation_config_overrides == {
        "temperature": 1.0,
        "thinking_config": [1, None, None, 1],
    }

    req_xhigh_effort = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
            "reasoning_effort": "xhigh",
        }
    )
    norm_xhigh = normalize_gemini_request(req_xhigh_effort, "models/gemini-4-hydrogen")
    assert norm_xhigh.generation_config_overrides == {
        "thinking_config": [1, None, None, 6]
    }


@pytest.mark.parametrize(
    ("model", "level", "expected"),
    [
        ("gemini-helium", "MINIMAL", 4),
        ("gemini-helium", "XHIGH", 6),
        ("gemini-4-hydrogen", "XHIGH", 6),
        ("gemini-4-neon", "XHIGH", 6),
    ],
)
@pytest.mark.parametrize("via_effort", [False, True], ids=["thinkingLevel", "effort"])
def test_model_thinking_levels_preserve_wire_values(model, level, expected, via_effort):
    fields = (
        {"reasoningEffort": level.lower()}
        if via_effort
        else {"generationConfig": {"thinkingConfig": {"thinkingLevel": level}}}
    )
    req = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
            **fields,
        }
    )

    result = normalize_gemini_request(req, model)
    assert result.generation_config_overrides is not None
    assert result.generation_config_overrides["thinking_config"] == [
        1,
        None,
        None,
        expected,
    ]


@pytest.mark.parametrize("model", ["gemini-4-hydrogen", "gemini-4-neon"])
def test_minimal_effort_still_rejected_on_hydrogen_and_neon(model):
    req = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
            "reasoningEffort": "minimal",
        }
    )
    with pytest.raises(ValueError, match="minimal thinkingLevel"):
        normalize_gemini_request(req, model)


def test_normalize_gemini_request_encodes_builtin_tools_to_wire():
    req = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
            "tools": [
                {
                    "googleSearch": {},
                    "googleMaps": {},
                    "urlContext": {},
                    "codeExecution": {},
                }
            ],
        }
    )
    normalized = normalize_gemini_request(req, "models/gemini-3.5-flash")

    assert normalized.tools == [
        [[]],
        [None, None, None, [None, [[]]]],
        [None, None, None, None, None, None, None, None, None, None, []],
        [None, None, None, None, None, None, None, []],
    ]


def test_normalize_gemini_request_rejects_gemma_unsupported_builtin_tool():
    req = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
            "tools": [
                {
                    "googleMaps": {},
                }
            ],
        }
    )
    with pytest.raises(ValueError, match="not allowed"):
        normalize_gemini_request(req, "models/gemma-4-31b-it")


def test_normalize_gemini_request_empty_tools_disables_model_defaults():
    req = GeminiGenerateContentRequest(
        contents=[GeminiContent(role="user", parts=[GeminiPart(text="hello")])],
        tools=[],
    )

    normalized = normalize_gemini_request(req, "models/gemma-4-31b-it")

    assert normalized.tools == []


def test_normalize_gemini_request_rejects_unsupported_person_generation():
    req = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
            "generationConfig": {
                "imageConfig": {
                    "personGeneration": "ALLOW_ADULT",
                }
            },
        }
    )

    with pytest.raises(ValueError, match="personGeneration"):
        normalize_gemini_request(req, "models/gemini-3.1-flash-image-preview")


def test_normalize_gemini_request_maps_official_text_model_fields():
    req = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": "INSERT_INPUT_HERE"},
                    ],
                }
            ],
            "generationConfig": {
                "thinkingConfig": {"thinkingLevel": "HIGH"},
            },
            "safetySettings": [
                {
                    "category": "HARM_CATEGORY_HARASSMENT",
                    "threshold": "BLOCK_LOW_AND_ABOVE",
                },
                {
                    "category": "HARM_CATEGORY_HATE_SPEECH",
                    "threshold": "BLOCK_NONE",
                },
                {
                    "category": "HARM_CATEGORY_SEXUALLY_EXPLICIT",
                    "threshold": "BLOCK_ONLY_HIGH",
                },
                {
                    "category": "HARM_CATEGORY_DANGEROUS_CONTENT",
                    "threshold": "BLOCK_MEDIUM_AND_ABOVE",
                },
            ],
            "tools": [
                {"urlContext": {}},
                {"codeExecution": {}},
                {"googleSearch": {}},
            ],
        }
    )

    normalized = normalize_gemini_request(req, "models/gemini-3.5-flash")

    assert normalized.tools == [
        [None, None, None, None, None, None, None, []],
        [[]],
        [None, None, None, [None, [[]]]],
    ]
    assert normalized.generation_config_overrides == {
        "thinking_config": [1, None, None, 3],
    }
    assert normalized.safety_settings == [
        [None, None, 7, 1],
        [None, None, 8, 4],
        [None, None, 9, 3],
        [None, None, 10, 2],
    ]


def test_normalize_gemini_request_drops_unknown_safety_category_when_enabled(
    monkeypatch, tmp_path
):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
model_defaults:
  drop_unsupported_params: true
  profiles:
    - name: gemini_models
      match:
        prefixes: [gemini-]
      drop_unsupported_params: true
"""
    )
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(config_path))
    from aistudio_api.infrastructure.config import invalidate_config_cache

    invalidate_config_cache()

    req = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
            "safetySettings": [
                {
                    "category": "HARM_CATEGORY_CIVIC_INTEGRITY",
                    "threshold": "BLOCK_NONE",
                },
                {
                    "category": "HARM_CATEGORY_HARASSMENT",
                    "threshold": "BLOCK_NONE",
                },
            ],
        }
    )

    normalized = normalize_gemini_request(req, "models/gemini-2.5-flash")
    assert normalized.safety_settings == [[None, None, 7, 4]]
    invalidate_config_cache()


def test_normalize_gemini_request_rejects_unknown_safety_category_when_disabled(
    monkeypatch, tmp_path
):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
model_defaults:
  drop_unsupported_params: false
  profiles:
    - name: gemini_models
      match:
        prefixes: [gemini-]
      drop_unsupported_params: false
"""
    )
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(config_path))
    from aistudio_api.infrastructure.config import invalidate_config_cache

    invalidate_config_cache()

    req = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
            "safetySettings": [
                {
                    "category": "HARM_CATEGORY_CIVIC_INTEGRITY",
                    "threshold": "BLOCK_NONE",
                }
            ],
        }
    )

    with pytest.raises(ValueError, match="Unsupported safety category"):
        normalize_gemini_request(req, "models/gemini-2.5-flash")
    invalidate_config_cache()


def test_normalize_gemini_request_mode_none_suppresses_tools():
    """Verify toolConfig mode=NONE suppresses tools for pure text output."""
    req = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [
                {"role": "user", "parts": [{"text": "Hello, please summarize."}]}
            ],
            "tools": [
                {
                    "functionDeclarations": [
                        {
                            "name": "read",
                            "description": "read file",
                            "parameters": {
                                "type": "object",
                                "properties": {"path": {"type": "string"}},
                                "required": ["path"],
                            },
                        }
                    ]
                }
            ],
            "toolConfig": {
                "functionCallingConfig": {
                    "mode": "NONE",
                }
            },
        }
    )
    normalized = normalize_gemini_request(req, "models/gemini-3.8-flash")
    # Tools and tool_config must both be None so MakerSuite generates text without calling functions
    assert normalized.tools is None
    assert normalized.tool_config is None
