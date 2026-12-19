"""Request/response payload dumping and sensitive field masking utilities."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

dump_logger = logging.getLogger("aistudio.dump")


@dataclass(slots=True)
class _DumpOverrides:
    """Single source of truth for runtime request-dump overrides."""

    dump_requests: bool | None = None
    dump_to_file: bool | None = None
    dump_dir: str | None = None


_overrides = _DumpOverrides()

_SENSITIVE_FIELD_RE = re.compile(
    r"(?i)(authorization|api[_-]?key|^key$|cookie|set-cookie|token|secret|password|auth)"
)


def is_dump_to_file_enabled() -> bool:
    """检查是否启用将请求与响应转储至本地文件。

    优先级：
    1. 运行时动态配置 (_overrides.dump_to_file)
    2. 环境变量 AISTUDIO_DUMP_FILE / AISTUDIO_DUMP_TO_FILE
    3. config.yaml 中 logging.dump_to_file
    4. 当 dump_requests 开启时，若 dump_to_file 未显式禁用则默认开启
    """
    if _overrides.dump_to_file is not None:
        return _overrides.dump_to_file

    from aistudio_api.config import _DUMP_TRUTHY_ENV_VALUES, parse_bool_env

    for name in ("AISTUDIO_DUMP_FILE", "AISTUDIO_DUMP_TO_FILE"):
        val = os.getenv(name)
        if val is not None:
            return parse_bool_env(
                val, default=False, extra_truthy=_DUMP_TRUTHY_ENV_VALUES
            )

    from aistudio_api.config import settings

    if settings.dump_to_file:
        return True

    try:
        from aistudio_api.infrastructure.config import get_configured_logging_settings

        cfg = get_configured_logging_settings()
        if cfg.get("dump_to_file_configured"):
            return bool(cfg["dump_to_file"])
        return bool(cfg.get("dump_requests", False)) or is_debug_env_active()
    except Exception:
        return is_debug_env_active()


def set_dump_to_file(enabled: bool | None) -> None:
    """动态设置是否将转储数据持久化为文件。"""
    _overrides.dump_to_file = enabled


def get_dump_dir() -> Path:
    """获取或创建请求转储文件存放目录。"""
    if _overrides.dump_dir:
        p = Path(_overrides.dump_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p

    val = os.getenv("AISTUDIO_DUMP_DIR")
    if val and val.strip():
        p = Path(val.strip())
        p.mkdir(parents=True, exist_ok=True)
        return p

    try:
        from aistudio_api.infrastructure.config import get_configured_logging_settings

        cfg = get_configured_logging_settings()
        custom_dir = str(cfg.get("dump_dir") or "").strip()
        if custom_dir:
            p = Path(custom_dir)
            p.mkdir(parents=True, exist_ok=True)
            return p
    except Exception:
        pass

    from aistudio_api.config import settings

    cfg_dir = settings.dump_dir.strip()
    if cfg_dir:
        p = Path(cfg_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p

    default_dir = Path(__file__).resolve().parents[3] / "dumps"
    default_dir.mkdir(parents=True, exist_ok=True)
    return default_dir


def set_dump_dir(dump_dir: str | Path | None) -> None:
    """动态设置转储文件存放目录。"""
    _overrides.dump_dir = str(dump_dir) if dump_dir is not None else None


def is_debug_env_active() -> bool:
    """检查是否通过 DEBUG / AISTUDIO_DEBUG 环境变量显式启用了请求转储。

    注意：此环境变量专用于触发请求信息 Dump，绝不作为显示 DEBUG 级别日志的依据。
    """
    from aistudio_api.config import _DUMP_TRUTHY_ENV_VALUES, parse_bool_env

    for name in ("DEBUG", "AISTUDIO_DEBUG", "AISTUDIO_DUMP_REQUESTS"):
        val = os.getenv(name)
        if val is not None and parse_bool_env(
            val, default=False, extra_truthy=_DUMP_TRUTHY_ENV_VALUES
        ):
            return True
    return False


def is_dump_requests_enabled() -> bool:
    """判断当前是否开启了请求信息转储 (Dump) 功能。

    优先级：
    1. 运行时动态配置 (_overrides.dump_requests)
    2. DEBUG / AISTUDIO_DEBUG 环境变量
    3. config.yaml 中 logging.dump_requests 配置
    """
    if _overrides.dump_requests is not None:
        return _overrides.dump_requests

    if is_debug_env_active():
        return True

    from aistudio_api.config import settings

    if settings.dump_requests:
        return True

    try:
        from aistudio_api.infrastructure.config import get_configured_logging_settings

        cfg = get_configured_logging_settings()
        return bool(cfg.get("dump_requests", False))
    except Exception:
        return False


def set_dump_requests(enabled: bool | None) -> None:
    """动态更新请求转储开关。"""
    _overrides.dump_requests = enabled


def _mask_sensitive_value(key: str, val: str) -> str:
    if not val:
        return "***"
    k_lower = key.lower()
    if "authorization" in k_lower:
        return val[:12] + "..." if len(val) > 12 else "***"
    if _SENSITIVE_FIELD_RE.search(k_lower):
        return val[:6] + "..." if len(val) > 6 else "***"
    return val


def _mask_headers(h: dict[str, str] | None) -> dict[str, str]:
    if not h:
        return {}
    return {k: _mask_sensitive_value(k, str(v)) for k, v in h.items()}


def _mask_query_params(qp: dict[str, str] | None) -> dict[str, str]:
    if not qp:
        return {}
    return {k: _mask_sensitive_value(k, str(v)) for k, v in qp.items()}


def _mask_url_query(url: str) -> str:
    if "?" not in url:
        return url
    return re.sub(
        r"(?i)([?&](?:key|api[_-]?key|token|secret|password)=)([^&#]*)",
        lambda m: m.group(1) + _mask_sensitive_value("key", m.group(2)),
        url,
    )


def _format_pretty_payload(raw_text: str) -> str:
    try:
        parsed = json.loads(raw_text)
        pretty = json.dumps(parsed, ensure_ascii=False, indent=2)
    except Exception:
        pretty = raw_text
    if len(pretty) > 4000:
        return f"{pretty[:4000]}\n... [truncated, total {len(raw_text)} chars]"
    return pretty


def _parse_json_or_raw(raw_text: str | None) -> object:
    if not raw_text:
        return None
    try:
        return json.loads(raw_text)
    except Exception:
        return raw_text


def _write_dump_files(
    *,
    req_id: str,
    timestamp: str,
    method: str,
    safe_url: str,
    client: str,
    model: str | None,
    account_id: str | None,
    auth_user: str | None,
    safe_headers: dict[str, str],
    safe_query_params: dict[str, str],
    body_text: str | None,
    status_code: int,
    elapsed_ms: float,
    is_stream: bool,
    response_headers: dict[str, str] | None,
    safe_resp_headers: dict[str, str],
    response_text: str | None,
    token_usage: dict[str, object] | None,
    finish_reason: str | None,
    error_detail: str | None,
) -> Path | None:
    try:
        dump_folder = get_dump_dir()
        clean_id = re.sub(r"[^\w\-.]", "_", req_id)
        dump_file_path = dump_folder / f"{clean_id}.json"

        record_data = {
            "req_id": req_id,
            "timestamp": timestamp,
            "iso_timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "method": method,
            "url": safe_url,
            "client": client,
            "model": model,
            "account_id": account_id,
            "auth_user": auth_user,
            "headers": safe_headers,
            "safe_headers": safe_headers,
            "query_params": safe_query_params,
            "safe_query_params": safe_query_params,
            "body": _parse_json_or_raw(body_text),
            "raw_body": body_text,
            "status_code": status_code,
            "elapsed_ms": elapsed_ms,
            "is_stream": is_stream,
            "response_headers": response_headers if response_headers else {},
            "safe_response_headers": safe_resp_headers if response_headers else {},
            "response_body": _parse_json_or_raw(response_text),
            "raw_response_body": response_text,
            "token_usage": token_usage,
            "finish_reason": finish_reason,
            "error_detail": error_detail,
        }
        serialized = json.dumps(record_data, ensure_ascii=False, indent=2)
        dump_file_path.write_text(serialized, encoding="utf-8")

        latest_file = dump_folder / "latest_request.json"
        latest_file.write_text(serialized, encoding="utf-8")
        return dump_file_path
    except Exception as e:
        dump_logger.warning("请求文件转储失败: %s", e)
        return None


def dump_request_exchange(
    *,
    req_id: str,
    method: str,
    url: str,
    client: str,
    headers: dict[str, str],
    query_params: dict[str, str],
    body_text: str | None,
    status_code: int,
    elapsed_ms: float,
    response_headers: dict[str, str] | None = None,
    response_text: str | None = None,
    is_stream: bool = False,
    model: str | None = None,
    account_id: str | None = None,
    auth_user: str | None = None,
    token_usage: dict[str, object] | None = None,
    finish_reason: str | None = None,
    error_detail: str | None = None,
    emit_console: bool = True,
) -> None:
    """转储单次完整请求与响应详细信息。"""
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")

    safe_url = _mask_url_query(url)
    safe_headers = _mask_headers(headers)
    safe_query_params = _mask_query_params(query_params)
    header_lines = "\n".join(f"    {k}: {v}" for k, v in safe_headers.items())
    pretty_body = _format_pretty_payload(body_text) if body_text else "(空请求体)"

    if response_text:
        pretty_resp = _format_pretty_payload(response_text)
    elif is_stream:
        pretty_resp = f"(流式传输中，已开始分发，截至首包耗时 {elapsed_ms:.1f}ms)"
    else:
        pretty_resp = "(空响应体)"

    safe_resp_headers = _mask_headers(response_headers)
    resp_header_lines = ""
    if response_headers:
        resp_header_lines = (
            "响应头:\n"
            + "\n".join(f"    {k}: {v}" for k, v in safe_resp_headers.items())
            + "\n"
        )

    dump_file_path: Path | None = None
    if is_dump_to_file_enabled():
        dump_file_path = _write_dump_files(
            req_id=req_id,
            timestamp=timestamp,
            method=method,
            safe_url=safe_url,
            client=client,
            model=model,
            account_id=account_id,
            auth_user=auth_user,
            safe_headers=safe_headers,
            safe_query_params=safe_query_params,
            body_text=body_text,
            status_code=status_code,
            elapsed_ms=elapsed_ms,
            is_stream=is_stream,
            response_headers=response_headers,
            safe_resp_headers=safe_resp_headers,
            response_text=response_text,
            token_usage=token_usage,
            finish_reason=finish_reason,
            error_detail=error_detail,
        )

    file_line = f"转储文件:     {dump_file_path}\n" if dump_file_path else ""
    model_line = f"目标模型:     {model}\n" if model else ""
    acc_line = (
        f"调度账号:     {account_id} (u/{auth_user or '0'})\n" if account_id else ""
    )
    usage_line = (
        f"Token统计:    {json.dumps(token_usage, ensure_ascii=False)}\n"
        if token_usage
        else ""
    )
    finish_line = f"结束原因:     {finish_reason}\n" if finish_reason else ""
    error_line = f"错误详情:     {error_detail}\n" if error_detail else ""
    dump_msg = (
        f"\n==================== [请求报文转储: {req_id}] ====================\n"
        f"记录时间:     {timestamp}\n"
        f"客户端:       {client}\n"
        f"请求接口:     {method} {safe_url}\n"
        f"{model_line}"
        f"{acc_line}"
        f"{file_line}"
        f"查询参数:     {safe_query_params if safe_query_params else '(无)'}\n"
        f"请求头:\n{header_lines}\n"
        f"请求体:\n{pretty_body}\n"
        f"-------------------- [响应报文转储: {req_id}] --------------------\n"
        f"响应状态:     HTTP {status_code}\n"
        f"处理耗时:     {elapsed_ms:.2f} ms\n"
        f"{usage_line}"
        f"{finish_line}"
        f"{error_line}"
        f"{resp_header_lines}"
        f"响应内容:\n{pretty_resp}\n"
        f"==================== [转储结束: {req_id}] ===================="
    )

    if emit_console:
        dump_logger.info(dump_msg)


__all__ = [
    "_SENSITIVE_FIELD_RE",
    "_mask_headers",
    "_mask_query_params",
    "_mask_sensitive_value",
    "_mask_url_query",
    "dump_logger",
    "dump_request_exchange",
    "get_dump_dir",
    "is_debug_env_active",
    "is_dump_requests_enabled",
    "is_dump_to_file_enabled",
    "set_dump_dir",
    "set_dump_requests",
    "set_dump_to_file",
]
