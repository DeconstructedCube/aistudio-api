"""API key management routes."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from aistudio_api.infrastructure.config import (
    add_configured_api_key,
    delete_configured_api_key,
    get_configured_api_key_items,
    update_configured_api_key_name,
)
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("routes.system")

router = APIRouter()


class ApiKeyItemModel(BaseModel):
    name: str = "API Key"
    key: str = ""
    created_at: str | None = None


class CreateApiKeyRequest(BaseModel):
    name: str = "API Key"
    key: str | None = None


class UpdateApiKeyRequest(BaseModel):
    name: str


@router.get("/api-keys", response_model=list[ApiKeyItemModel])
async def list_api_keys() -> list[ApiKeyItemModel]:
    """获取 config.yaml 中配置的 API Keys 列表。"""
    items = get_configured_api_key_items()
    return [
        ApiKeyItemModel(
            name=item.get("name") or "API Key",
            key=item.get("key") or "",
            created_at=item.get("created_at") or None,
        )
        for item in items
    ]


@router.post("/api-keys", response_model=ApiKeyItemModel)
async def create_api_key(req: CreateApiKeyRequest) -> ApiKeyItemModel:
    """在 config.yaml 中添加新的 API Key。"""
    try:
        created = add_configured_api_key(name=req.name, key=req.key)
    except ValueError as e:
        raise HTTPException(409, detail=str(e)) from e
    logger.info(
        "创建 API Key: 备注=%s, 前缀=%s", created["name"], created["key"][:8] + "..."
    )
    return ApiKeyItemModel(
        name=created["name"],
        key=created["key"],
        created_at=created["created_at"] or None,
    )


@router.delete("/api-keys/{key_value:path}")
async def delete_api_key(key_value: str) -> dict[str, bool]:
    """在 config.yaml 中删除指定 API Key。"""
    if not delete_configured_api_key(key_value):
        raise HTTPException(404, detail="未找到该 API Key")
    logger.info("删除 API Key: 前缀=%s", key_value[:8] + "...")
    return {"ok": True}


@router.put("/api-keys/{key_value:path}", response_model=ApiKeyItemModel)
async def update_api_key_name(
    key_value: str, req: UpdateApiKeyRequest
) -> ApiKeyItemModel:
    """在 config.yaml 中更新指定 API Key 的备注名。"""
    updated = update_configured_api_key_name(key_value, req.name)
    if updated is None:
        raise HTTPException(404, detail="未找到该 API Key")
    logger.info(
        "更新 API Key 备注: 前缀=%s, 备注=%s",
        key_value[:8] + "...",
        updated["name"],
    )
    return ApiKeyItemModel(
        name=updated["name"],
        key=updated["key"],
        created_at=updated["created_at"] or None,
    )
