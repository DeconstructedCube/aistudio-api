"""Structured HTTP response models."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel


class GeminiUsageMetadata(BaseModel):
    promptTokenCount: int = 0
    candidatesTokenCount: int = 0
    thoughtsTokenCount: int = 0
    totalTokenCount: int = 0
    cachedContentTokenCount: int | None = None


class GeminiFunctionCallPayload(BaseModel):
    name: str
    args: object | None = None
    id: str | None = None


class GeminiFunctionResponsePayload(BaseModel):
    name: str
    response: object | None = None
    id: str | None = None


class GeminiInlineDataResponse(BaseModel):
    mimeType: str
    data: str


class GeminiExecutableCodeResponse(BaseModel):
    language: str = "PYTHON"
    code: str
    id: str | None = None


class GeminiCodeExecutionResultResponse(BaseModel):
    outcome: str = "OUTCOME_OK"
    output: str
    id: str | None = None


class GeminiFileDataResponse(BaseModel):
    mimeType: str | None = None
    fileUri: str


class GeminiVideoMetadataResponse(BaseModel):
    startOffset: str | None = None
    endOffset: str | None = None
    fps: float | None = None


class GeminiPartResponse(BaseModel):
    text: str | None = None
    thought: bool | None = None
    inlineData: GeminiInlineDataResponse | None = None
    fileData: GeminiFileDataResponse | None = None
    videoMetadata: GeminiVideoMetadataResponse | None = None
    thoughtSignature: str | None = None
    functionCall: GeminiFunctionCallPayload | None = None
    functionResponse: GeminiFunctionResponsePayload | None = None
    executableCode: GeminiExecutableCodeResponse | None = None
    codeExecutionResult: GeminiCodeExecutionResultResponse | None = None


class GeminiContentResponse(BaseModel):
    role: Literal["model"] = "model"
    parts: list[GeminiPartResponse]


class GeminiCandidateResponse(BaseModel):
    content: GeminiContentResponse
    finishReason: str | None = None
    index: int = 0


class GeminiGenerateContentResponse(BaseModel):
    candidates: list[GeminiCandidateResponse]
    usageMetadata: GeminiUsageMetadata | None = None
    modelVersion: str | None = None
    responseId: str | None = None


class HealthResponse(BaseModel):
    status: str


class AccountBreakdownItem(BaseModel):
    account_id: str
    name: str
    auth_user: str = "0"
    email: str | None = None
    tier: str = "Free"
    group: str = "default"
    enabled: bool = True
    today_requests: int = 0
    today_success: int = 0
    today_rate_limited: int = 0
    today_tokens: int = 0
    today_reasoning_tokens: int = 0
    configured_quota: int = 100
    configured_token_quota: int | None = None
    quota_used_percent: float = 0.0
    token_quota_used_percent: float = 0.0
    is_available: bool = True
    cooldown_remaining: int = 0
    cooldown_until: str | None = None
    last_limit_unit: str = ""
    last_limit_dimension: str = ""
    last_limit_value: int | None = None
    last_limit_reason: str = ""


class ModelStatsResponse(BaseModel):
    requests: int
    success: int
    rate_limited: int
    errors: int
    prompt_tokens: int
    completion_tokens: int
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int
    finish_reasons: dict[str, int] = {}
    last_used: str | None = None
    account_breakdown: list[AccountBreakdownItem] = []


class StatsTotalsResponse(BaseModel):
    requests: int
    success: int
    rate_limited: int
    errors: int
    prompt_tokens: int
    completion_tokens: int
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int


class StatsResponse(BaseModel):
    models: dict[str, ModelStatsResponse]
    totals: StatsTotalsResponse


class GeminiModelResponse(BaseModel):
    name: str
    version: str | None = "001"
    displayName: str | None = None
    description: str | None = None
    inputTokenLimit: int | None = None
    outputTokenLimit: int | None = None
    supportedGenerationMethods: list[str] = [
        "generateContent",
        "countTokens",
        "createCachedContent",
    ]
    temperature: float | None = None
    topP: float | None = None
    topK: int | None = None


class GeminiModelListResponse(BaseModel):
    models: list[GeminiModelResponse]


class GeminiCountTokensResponse(BaseModel):
    totalTokens: int
    cachedContentTokenCount: int | None = None
    promptTokensDetails: list[dict[str, object]] | None = None


class GeminiDecisionModalityUsage(BaseModel):
    modality: str
    tokens: int


class GeminiDecisionUsageResponse(BaseModel):
    total_input_tokens: int = 0
    input_tokens_by_modality: list[GeminiDecisionModalityUsage] = []
    total_output_tokens: int = 0
    total_tokens: int = 0


class GeminiCreateDecisionResponse(BaseModel):
    answers: dict[str, dict[str, object]]
    usage: GeminiDecisionUsageResponse
