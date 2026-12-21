"""Thread-safe API key CRUD helpers backed by config.yaml."""

from __future__ import annotations

import os
import secrets
from datetime import UTC, datetime

from aistudio_api.config import resolve_config_file


def _normalize_api_key_entries(raw_keys: object) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    if isinstance(raw_keys, list):
        for k in raw_keys:
            if isinstance(k, dict):
                key_val = str(k.get("key") or "").strip()
                name_val = str(k.get("name") or "API Key").strip()
                created_val = str(k.get("created_at") or "").strip()
                if key_val:
                    items.append(
                        {"key": key_val, "name": name_val, "created_at": created_val}
                    )
            elif isinstance(k, str) and k.strip():
                items.append({"key": k.strip(), "name": "API Key", "created_at": ""})
    elif isinstance(raw_keys, str):
        for line in raw_keys.splitlines():
            for part in line.split(","):
                s = part.strip()
                if s:
                    items.append({"key": s, "name": "API Key", "created_at": ""})
    return items


def get_configured_api_key_items(
    config_path: str | os.PathLike[str] | None = None,
) -> list[dict[str, str]]:
    """获取 config.yaml 中配置的结构化 API Key 列表（含备注名与创建时间）。"""
    from . import yaml_store

    resolved_path = resolve_config_file(config_path)
    path_key = str(resolved_path.resolve())
    with yaml_store._CONFIG_LOCK:
        mtime = yaml_store.config_mtime_ns(resolved_path)
        cached = yaml_store._API_KEYS_CACHE.get(path_key)
        if cached is not None and cached[0] == mtime:
            return list(cached[2])

        config = yaml_store.load_yaml_config(resolved_path)
        items = _normalize_api_key_entries(config.get("api_keys"))
        keys_set = frozenset(item["key"] for item in items if item.get("key"))
        yaml_store._API_KEYS_CACHE[path_key] = (mtime, keys_set, items)
        return list(items)


def get_configured_api_keys(
    config_path: str | os.PathLike[str] | None = None,
) -> frozenset[str]:
    """获取 config.yaml 中配置的所有有效 API Key 集合。"""
    from . import yaml_store

    resolved_path = resolve_config_file(config_path)
    path_key = str(resolved_path.resolve())
    with yaml_store._CONFIG_LOCK:
        mtime = yaml_store.config_mtime_ns(resolved_path)
        cached = yaml_store._API_KEYS_CACHE.get(path_key)
        if cached is not None and cached[0] == mtime:
            return cached[1]
        items = get_configured_api_key_items(config_path)
        return frozenset(item["key"] for item in items if item.get("key"))


def add_configured_api_key(
    *,
    name: str,
    key: str | None = None,
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """Thread-safely append a new API key entry to config.yaml. Raises ValueError on duplicate."""
    from . import yaml_store

    resolved = resolve_config_file(config_path)
    new_key = (
        key.strip() if key and key.strip() else f"sk-aistudio-{secrets.token_hex(16)}"
    )
    created_at = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    clean_name = name.strip() if name.strip() else "API Key"

    with yaml_store._CONFIG_LOCK:
        parsed = yaml_store._read_raw_parsed(resolved)
        existing_items = _normalize_api_key_entries(parsed.get("api_keys"))
        if any(item["key"] == new_key for item in existing_items):
            raise ValueError("该 API Key 已存在")
        new_entry = {"name": clean_name, "key": new_key, "created_at": created_at}
        existing_items.append(new_entry)
        parsed["api_keys"] = existing_items
        yaml_store._write_parsed_yaml(resolved, parsed)
        return new_entry


def delete_configured_api_key(
    key_value: str,
    config_path: str | os.PathLike[str] | None = None,
) -> bool:
    """Thread-safely remove an API key from config.yaml."""
    from . import yaml_store

    resolved = resolve_config_file(config_path)
    with yaml_store._CONFIG_LOCK:
        if not resolved.exists():
            return False
        parsed = yaml_store._read_raw_parsed(resolved)
        existing_items = _normalize_api_key_entries(parsed.get("api_keys"))
        new_list = [item for item in existing_items if item["key"] != key_value]
        if len(new_list) == len(existing_items):
            return False
        parsed["api_keys"] = new_list
        yaml_store._write_parsed_yaml(resolved, parsed)
        return True


def update_configured_api_key_name(
    key_value: str,
    new_name: str,
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, str] | None:
    """Thread-safely update the note/name of an API key in config.yaml."""
    from . import yaml_store

    resolved = resolve_config_file(config_path)
    clean_name = new_name.strip() if new_name.strip() else "API Key"
    with yaml_store._CONFIG_LOCK:
        if not resolved.exists():
            return None
        parsed = yaml_store._read_raw_parsed(resolved)
        existing_items = _normalize_api_key_entries(parsed.get("api_keys"))
        updated_item: dict[str, str] | None = None
        for item in existing_items:
            if item["key"] == key_value:
                item["name"] = clean_name
                updated_item = dict(item)
                break
        if updated_item is None:
            return None
        parsed["api_keys"] = existing_items
        yaml_store._write_parsed_yaml(resolved, parsed)
        return updated_item
