"""System and metadata routes aggregator."""

from __future__ import annotations

from fastapi import APIRouter

from .routes_api_keys import router as api_keys_router
from .routes_config import router as config_router
from .routes_metrics import (
    protected_router as metrics_protected_router,
    public_router as metrics_public_router,
)
from .routes_rotation import router as rotation_router

public_router = APIRouter()
public_router.include_router(metrics_public_router)

protected_router = APIRouter()
protected_router.include_router(metrics_protected_router)
protected_router.include_router(rotation_router)
protected_router.include_router(config_router)
protected_router.include_router(api_keys_router)

__all__ = [
    "protected_router",
    "public_router",
]
