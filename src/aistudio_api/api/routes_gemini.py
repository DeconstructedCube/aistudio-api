"""Gemini-compatible API routes (/v1beta and /v1 prefixes)."""

from __future__ import annotations

from collections.abc import AsyncGenerator

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from aistudio_api.api.response_models import (
    GeminiCountTokensResponse,
    GeminiCreateDecisionResponse,
    GeminiGenerateContentResponse,
)
from aistudio_api.application.api_service_gemini import (
    handle_gemini_count_tokens,
    handle_gemini_decisions,
    handle_gemini_generate_content,
)
from aistudio_api.application.cached_contents import cached_content_store
from aistudio_api.application.interactions_service import (
    create_interaction as run_create_interaction,
    interaction_store,
)
from aistudio_api.application.media_operations import (
    handle_gemini_predict,
    handle_gemini_predict_long_running,
    operation_store,
)
from aistudio_api.domain.errors import RequestError
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.utils.logger import get_logger

from .dependencies import get_client
from .schemas import (
    GeminiCountTokensRequest,
    GeminiCreateDecisionRequest,
    GeminiGenerateContentRequest,
)

logger = get_logger("routes.gemini")
router = APIRouter()


def _expand_cached_request(
    req: GeminiGenerateContentRequest,
) -> tuple[GeminiGenerateContentRequest, int | None]:
    try:
        return cached_content_store.expand_into_request(req)
    except LookupError as exc:
        raise HTTPException(
            404, detail={"message": str(exc), "type": "not_found"}
        ) from exc


@router.post(
    "/v1beta/{model_path:path}:generateContent",
    response_model=GeminiGenerateContentResponse,
)
@router.post(
    "/v1/{model_path:path}:generateContent",
    response_model=GeminiGenerateContentResponse,
)
async def generate_content(
    model_path: str,
    req: GeminiGenerateContentRequest,
    client: AIStudioClient = Depends(get_client),
):
    logger.debug("收到 generateContent 请求: model=%s", model_path)
    expanded_req, cached_tokens = _expand_cached_request(req)
    res = await handle_gemini_generate_content(
        model_path, expanded_req, client, stream=False
    )
    if (
        cached_tokens is not None
        and isinstance(res, GeminiGenerateContentResponse)
        and res.usageMetadata is not None
        and res.usageMetadata.cachedContentTokenCount is None
    ):
        res.usageMetadata.cachedContentTokenCount = cached_tokens
    return res


@router.post("/v1beta/{model_path:path}:streamGenerateContent")
@router.post("/v1/{model_path:path}:streamGenerateContent")
async def stream_generate_content(
    model_path: str,
    req: GeminiGenerateContentRequest,
    client: AIStudioClient = Depends(get_client),
):
    logger.debug("收到 streamGenerateContent 请求: model=%s", model_path)
    expanded_req, _ = _expand_cached_request(req)
    return await handle_gemini_generate_content(
        model_path, expanded_req, client, stream=True
    )


@router.post(
    "/v1beta/{model_path:path}:countTokens",
    response_model=GeminiCountTokensResponse,
)
@router.post(
    "/v1/{model_path:path}:countTokens",
    response_model=GeminiCountTokensResponse,
)
async def count_tokens(
    model_path: str,
    req: GeminiCountTokensRequest,
    client: AIStudioClient = Depends(get_client),
):
    logger.debug("收到 countTokens 请求: model=%s", model_path)
    cached_tokens: int | None = None
    if req.cachedContent:
        base_req = GeminiGenerateContentRequest(
            contents=req.contents or [],
            systemInstruction=req.systemInstruction,
            tools=req.tools,
            cachedContent=req.cachedContent,
        )
        expanded, cached_tokens = _expand_cached_request(base_req)
        req = GeminiCountTokensRequest(generateContentRequest=expanded)
    elif (
        req.generateContentRequest is not None
        and req.generateContentRequest.cachedContent
    ):
        expanded, cached_tokens = _expand_cached_request(req.generateContentRequest)
        req = GeminiCountTokensRequest(generateContentRequest=expanded)
    res = await handle_gemini_count_tokens(model_path, req, client)
    if cached_tokens is not None and res.cachedContentTokenCount is None:
        res.cachedContentTokenCount = cached_tokens
    return res


@router.post(
    "/v1beta/decisions",
    response_model=GeminiCreateDecisionResponse,
)
@router.post(
    "/v1/decisions",
    response_model=GeminiCreateDecisionResponse,
)
async def create_decision(
    req: GeminiCreateDecisionRequest,
    client: AIStudioClient = Depends(get_client),
):
    logger.debug("收到 decisions 请求: model=%s", req.model)
    return await handle_gemini_decisions(req, client)


# ─── Interactions API (/v1beta/interactions & /v1/interactions) ───


@router.post("/v1beta/interactions")
@router.post("/v1/interactions")
async def create_interaction(
    body: dict[str, object],
    client: AIStudioClient = Depends(get_client),
):
    try:
        result = await run_create_interaction(body, client)
    except ValueError as exc:
        raise HTTPException(
            400, detail={"message": str(exc), "type": "bad_request"}
        ) from exc
    except LookupError as exc:
        raise HTTPException(
            404, detail={"message": str(exc), "type": "not_found"}
        ) from exc
    if isinstance(result, AsyncGenerator):
        return StreamingResponse(
            result,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    return result


@router.get("/v1beta/interactions/{interaction_id}")
@router.get("/v1/interactions/{interaction_id}")
async def get_interaction(interaction_id: str):
    rec = interaction_store.get(interaction_id)
    if rec is None:
        raise HTTPException(
            404, detail={"message": f"Interaction '{interaction_id}' not found"}
        )
    return rec.to_dict()


@router.post("/v1beta/interactions/{interaction_id}/cancel")
@router.post("/v1/interactions/{interaction_id}/cancel")
async def cancel_interaction(interaction_id: str):
    rec = interaction_store.get(interaction_id)
    if rec is None:
        raise HTTPException(
            404, detail={"message": f"Interaction '{interaction_id}' not found"}
        )
    if rec.status == "in_progress":
        rec.status = "cancelled"
    return rec.to_dict()


@router.delete("/v1beta/interactions/{interaction_id}")
@router.delete("/v1/interactions/{interaction_id}")
async def delete_interaction(interaction_id: str):
    if not interaction_store.delete(interaction_id):
        raise HTTPException(
            404, detail={"message": f"Interaction '{interaction_id}' not found"}
        )
    return {}


# ─── CachedContents API (/v1beta/cachedContents & /v1/cachedContents) ───


@router.post("/v1beta/cachedContents")
@router.post("/v1/cachedContents")
async def create_cached_content(
    body: dict[str, object],
    client: AIStudioClient = Depends(get_client),
):
    model = str(body.get("model") or "").strip()
    if not model:
        raise HTTPException(
            400, detail={"message": "model is required", "type": "bad_request"}
        )
    raw_contents = body.get("contents")
    contents_list: list[dict[str, object]] = (
        [c for c in raw_contents if isinstance(c, dict)]
        if isinstance(raw_contents, list)
        else []
    )
    sys_inst = body.get("systemInstruction") or body.get("system_instruction")
    sys_dict = sys_inst if isinstance(sys_inst, dict) else None
    raw_tools = body.get("tools")
    tools_list = (
        [t for t in raw_tools if isinstance(t, dict)]
        if isinstance(raw_tools, list)
        else None
    )
    tool_cfg = body.get("toolConfig") or body.get("tool_config")
    tool_cfg_dict = tool_cfg if isinstance(tool_cfg, dict) else None
    display_name = str(body.get("displayName") or body.get("display_name") or "")
    ttl = str(body.get("ttl")) if body.get("ttl") is not None else None
    expire_time = (
        str(body.get("expireTime") or body.get("expire_time"))
        if (body.get("expireTime") or body.get("expire_time")) is not None
        else None
    )
    token_count = 0
    try:
        if contents_list:
            count_req = GeminiCountTokensRequest.model_validate(
                {
                    "contents": contents_list,
                    "systemInstruction": sys_dict,
                    "tools": tools_list,
                }
            )
            counted = await handle_gemini_count_tokens(model, count_req, client)
            token_count = counted.totalTokens
    except Exception:
        pass
    try:
        entry = cached_content_store.create(
            model=model,
            contents=contents_list,
            system_instruction=sys_dict,
            tools=tools_list,
            tool_config=tool_cfg_dict,
            display_name=display_name,
            ttl=ttl,
            expire_time=expire_time,
            token_count=token_count,
        )
    except ValueError as exc:
        raise HTTPException(
            400, detail={"message": str(exc), "type": "bad_request"}
        ) from exc
    return entry.to_metadata()


@router.get("/v1beta/cachedContents")
@router.get("/v1/cachedContents")
async def list_cached_contents():
    return {
        "cachedContents": [e.to_metadata() for e in cached_content_store.list_all()]
    }


@router.get("/v1beta/cachedContents/{cache_id:path}")
@router.get("/v1/cachedContents/{cache_id:path}")
async def get_cached_content(cache_id: str):
    entry = cached_content_store.get(cache_id)
    if entry is None:
        raise HTTPException(
            404, detail={"message": f"CachedContent '{cache_id}' not found"}
        )
    return entry.to_metadata()


@router.patch("/v1beta/cachedContents/{cache_id:path}")
@router.patch("/v1/cachedContents/{cache_id:path}")
async def update_cached_content(cache_id: str, body: dict[str, object]):
    ttl = str(body.get("ttl")) if body.get("ttl") is not None else None
    expire_time = (
        str(body.get("expireTime") or body.get("expire_time"))
        if (body.get("expireTime") or body.get("expire_time")) is not None
        else None
    )
    try:
        entry = cached_content_store.update(cache_id, ttl=ttl, expire_time=expire_time)
    except ValueError as exc:
        raise HTTPException(
            400, detail={"message": str(exc), "type": "bad_request"}
        ) from exc
    if entry is None:
        raise HTTPException(
            404, detail={"message": f"CachedContent '{cache_id}' not found"}
        )
    return entry.to_metadata()


@router.delete("/v1beta/cachedContents/{cache_id:path}")
@router.delete("/v1/cachedContents/{cache_id:path}")
async def delete_cached_content(cache_id: str):
    if not cached_content_store.delete(cache_id):
        raise HTTPException(
            404, detail={"message": f"CachedContent '{cache_id}' not found"}
        )
    return {}


# ─── Imagen :predict & Omni :predictLongRunning + /operations ───


@router.post("/v1beta/{model_path:path}:predict")
@router.post("/v1/{model_path:path}:predict")
async def predict_imagen(
    model_path: str,
    body: dict[str, object],
    client: AIStudioClient = Depends(get_client),
):
    try:
        return await handle_gemini_predict(model_path, body, client)
    except ValueError as exc:
        raise HTTPException(
            400, detail={"message": str(exc), "type": "bad_request"}
        ) from exc
    except RequestError as exc:
        raise HTTPException(exc.status or 502, detail={"message": str(exc)}) from exc


@router.post("/v1beta/{model_path:path}:predictLongRunning")
@router.post("/v1/{model_path:path}:predictLongRunning")
async def predict_long_running(
    model_path: str,
    body: dict[str, object],
    request: Request,
    client: AIStudioClient = Depends(get_client),
):
    try:
        return await handle_gemini_predict_long_running(
            model_path, body, client, base_url=str(request.base_url)
        )
    except ValueError as exc:
        raise HTTPException(
            400, detail={"message": str(exc), "type": "bad_request"}
        ) from exc


@router.get("/v1beta/operations/{operation_id}/content")
@router.get("/v1/operations/{operation_id}/content")
async def download_operation_content(operation_id: str):
    op = operation_store.get(operation_id)
    if op is None or not op.done or not op.media_bytes:
        raise HTTPException(
            404, detail={"message": f"Operation '{operation_id}' media not ready"}
        )
    return Response(content=op.media_bytes, media_type=op.mime_type)


@router.get("/v1beta/operations/{operation_id:path}")
@router.get("/v1/operations/{operation_id:path}")
async def get_operation(operation_id: str, request: Request):
    op = operation_store.get(operation_id)
    if op is None:
        raise HTTPException(
            404, detail={"message": f"Operation '{operation_id}' not found"}
        )
    return op.to_dict(base_url=str(request.base_url))
