"""Snapshot and atomic JSON persistence helpers for AccountRotator."""

from __future__ import annotations

import json
from pathlib import Path

from aistudio_api.application.rotator_stats import AccountStats
from aistudio_api.config import resolve_rotator_state_file, settings
from aistudio_api.infrastructure.utils.common import atomic_write_json
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("rotator")


def load_state_into(stats_map: dict[str, AccountStats]) -> None:
    """从持久化文件恢复账号统计状态。"""
    if not settings.persist_rotator:
        return
    state_file = resolve_rotator_state_file()
    if not state_file.is_file():
        return
    try:
        raw = state_file.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            for acc_id, item in data.items():
                if isinstance(item, dict):
                    stats_map[str(acc_id)] = AccountStats.from_dict(item)
            logger.info(
                "加载账号统计: path=%s, 数量=%d",
                state_file,
                len(stats_map),
            )
    except Exception as e:
        logger.warning("读取账号统计失败 (%s): %s", state_file, e)


def snapshot_state_payload(
    stats_map: dict[str, AccountStats],
) -> dict[str, dict[str, object]]:
    """Capture an immutable dict snapshot on the event loop before threaded writes."""
    return {acc_id: stats.to_dict() for acc_id, stats in list(stats_map.items())}


def write_state_file(state_file: Path, payload: dict[str, dict[str, object]]) -> bool:
    """Atomically write a pre-snapshotted rotator state payload to disk."""
    try:
        atomic_write_json(state_file, payload)
        return True
    except Exception as e:
        logger.warning("保存账号统计失败 (%s): %s", state_file, e)
        return False
