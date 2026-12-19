"""System, YAML, and logging configuration routes."""

from __future__ import annotations

import yaml
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from aistudio_api.infrastructure.config import (
    get_configured_logging_settings,
    get_default_config_sections,
    read_raw_yaml_text,
    save_raw_yaml_text,
    update_configured_logging_settings,
)
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("routes.system")

router = APIRouter()


class ConfigYamlUpdateRequest(BaseModel):
    yaml_content: str


class LoggingConfigRequest(BaseModel):
    level: str | None = None
    dump_requests: bool | None = None
    dump_to_file: bool | None = None
    dump_dir: str | None = None


@router.get("/config")
async def get_system_config() -> dict[str, object]:
    """获取系统运行配置与 config.yaml 内容。"""
    from aistudio_api.config import settings
    from aistudio_api.infrastructure.utils.logger import (
        get_dump_dir,
        get_log_level,
        is_debug_env_active,
        is_dump_requests_enabled,
        is_dump_to_file_enabled,
    )

    yaml_content = read_raw_yaml_text()
    from aistudio_api.infrastructure.waa.daemon import (
        get_signer_process,
        is_signer_binary_ready,
    )

    signer_proc = get_signer_process()
    return {
        "port": settings.port,
        "signer_mode": "local_ipc",
        "signer_ready": is_signer_binary_ready(),
        "signer_running": signer_proc.is_running,
        "proxy_configured": bool(settings.proxy_url),
        "auth_enabled": settings.auth_enabled,
        "yaml_content": yaml_content,
        "log_level": get_log_level(),
        "dump_requests": is_dump_requests_enabled(),
        "debug_env_active": is_debug_env_active(),
        "dump_to_file": is_dump_to_file_enabled(),
        "dump_dir": str(get_dump_dir()),
    }


@router.get("/config/defaults")
async def get_system_config_defaults() -> dict[str, object]:
    """获取系统内置推荐默认配置（订阅额度、付费准入规则、调度策略、模型规则）。"""
    return get_default_config_sections()


@router.put("/config/yaml")
async def update_config_yaml(req: ConfigYamlUpdateRequest) -> dict[str, object]:
    """更新 config.yaml 文件内容并热重载默认配置。"""
    try:
        parsed = save_raw_yaml_text(req.yaml_content)
    except yaml.YAMLError as e:
        raise HTTPException(400, detail=f"YAML 语法格式错误: {e}") from e
    except ValueError as e:
        raise HTTPException(400, detail=f"配置校验失败: {e}") from e
    except Exception as e:
        raise HTTPException(500, detail=f"写入配置文件失败: {e}") from e

    if isinstance(parsed, dict):
        from aistudio_api.infrastructure.utils.logger import (
            set_dump_dir,
            set_dump_requests,
            set_dump_to_file,
            set_log_level,
        )

        log_cfg = get_configured_logging_settings()
        raw_logging_val = parsed.get("logging")
        raw_logging: dict[object, object] = (
            raw_logging_val if isinstance(raw_logging_val, dict) else {}
        )
        set_log_level(str(log_cfg.get("level", "INFO")))
        set_dump_requests(
            bool(raw_logging["dump_requests"])
            if "dump_requests" in raw_logging
            else None
        )
        set_dump_to_file(
            bool(raw_logging["dump_to_file"]) if "dump_to_file" in raw_logging else None
        )
        set_dump_dir(
            str(raw_logging["dump_dir"]) if "dump_dir" in raw_logging else None
        )
    logger.info("已更新并重载 config.yaml")
    return {"ok": True, "message": "配置已保存并重载"}


@router.put("/config/logging")
async def update_logging_config(req: LoggingConfigRequest) -> dict[str, object]:
    """更新系统日志级别与请求转储配置，并持久化到 config.yaml。"""
    from aistudio_api.infrastructure.utils.logger import (
        get_dump_dir,
        get_log_level,
        is_debug_env_active,
        is_dump_requests_enabled,
        is_dump_to_file_enabled,
        set_dump_dir,
        set_dump_requests,
        set_dump_to_file,
        set_log_level,
    )

    if req.level is not None:
        set_log_level(req.level)
    if req.dump_requests is not None:
        set_dump_requests(req.dump_requests)
    if req.dump_to_file is not None:
        set_dump_to_file(req.dump_to_file)
    if req.dump_dir is not None:
        set_dump_dir(req.dump_dir)

    update_configured_logging_settings(
        level=req.level,
        dump_requests=req.dump_requests,
        dump_to_file=req.dump_to_file,
        dump_dir=req.dump_dir,
    )
    logger.info(
        "日志配置已更新: 级别=%s, 请求转储=%s, 文件转储=%s, 目录=%s",
        get_log_level(),
        is_dump_requests_enabled(),
        is_dump_to_file_enabled(),
        get_dump_dir(),
    )
    return {
        "ok": True,
        "log_level": get_log_level(),
        "dump_requests": is_dump_requests_enabled(),
        "debug_env_active": is_debug_env_active(),
        "dump_to_file": is_dump_to_file_enabled(),
        "dump_dir": str(get_dump_dir()),
    }
