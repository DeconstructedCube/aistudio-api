"""Shared API runtime state."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from aistudio_api.config import resolve_stats_file, settings
from aistudio_api.infrastructure.utils.common import atomic_write_json

if TYPE_CHECKING:
    from aistudio_api.application.account_rotator import AccountRotator
    from aistudio_api.application.account_service import AccountService
    from aistudio_api.infrastructure.gateway.client import AIStudioClient

from aistudio_api.infrastructure.utils.debounced_writer import DebouncedJsonWriter
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("state")


@dataclass
class ModelStatsItem:
    requests: int = 0
    success: int = 0
    rate_limited: int = 0
    errors: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int = 0
    finish_reasons: dict[str, int] = field(default_factory=dict)
    last_used: str | None = None


@dataclass
class RuntimeState:
    client: AIStudioClient | None = None
    account_service: AccountService | None = None
    rotator: AccountRotator | None = None
    model_stats: dict[str, ModelStatsItem] = field(
        default_factory=lambda: defaultdict(ModelStatsItem)
    )
    _writer: DebouncedJsonWriter = field(
        default_factory=lambda: DebouncedJsonWriter(min_interval=5.0), repr=False
    )

    @property
    def _save_task(self) -> object | None:
        return self._writer.task

    @_save_task.setter
    def _save_task(self, value: object | None) -> None:
        self._writer.task = value  # type: ignore[assignment]

    @property
    def _last_saved_time(self) -> float:
        return self._writer.last_saved_time

    @_last_saved_time.setter
    def _last_saved_time(self, value: float) -> None:
        self._writer.last_saved_time = value

    def __post_init__(self) -> None:
        self.load_stats()

    def load_stats(self) -> None:
        """从持久化文件加载历史调用统计。"""
        if not settings.persist_stats:
            return
        stats_path = resolve_stats_file()
        if not stats_path.is_file():
            return
        try:
            raw = stats_path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if isinstance(data, dict):
                for model, item in data.items():
                    if isinstance(item, dict):
                        raw_finish = item.get("finish_reasons")
                        finish_reasons = (
                            {str(k): int(str(v)) for k, v in raw_finish.items()}
                            if isinstance(raw_finish, dict)
                            else {}
                        )
                        self.model_stats[model] = ModelStatsItem(
                            requests=int(item.get("requests", 0)),
                            success=int(item.get("success", 0)),
                            rate_limited=int(item.get("rate_limited", 0)),
                            errors=int(item.get("errors", 0)),
                            prompt_tokens=int(item.get("prompt_tokens", 0)),
                            completion_tokens=int(item.get("completion_tokens", 0)),
                            reasoning_tokens=int(item.get("reasoning_tokens", 0)),
                            cached_tokens=int(item.get("cached_tokens", 0)),
                            total_tokens=int(item.get("total_tokens", 0)),
                            finish_reasons=finish_reasons,
                            last_used=str(item["last_used"])
                            if item.get("last_used")
                            else None,
                        )
        except Exception as e:
            logger.warning("从 %s 读取模型统计失败: %s", stats_path, e)

    def _snapshot_stats_payload(self) -> dict[str, dict[str, object]]:
        return {model: asdict(item) for model, item in list(self.model_stats.items())}

    @staticmethod
    def _write_stats_file(
        stats_path: Path, payload: dict[str, dict[str, object]]
    ) -> bool:
        try:
            atomic_write_json(stats_path, payload)
            return True
        except Exception as e:
            logger.warning("持久化模型统计到 %s 失败: %s", stats_path, e)
            return False

    def save_stats(self) -> None:
        """将模型调用与 Token 统计持久化到文件。"""
        if not settings.persist_stats:
            return
        self._writer.flush_sync(
            resolve_stats_file,
            self._snapshot_stats_payload,
            self._write_stats_file,
        )

    def _schedule_debounced_save(self, delay: float = 2.0) -> None:
        if not settings.persist_stats:
            return
        self._writer.schedule(
            path_fn=resolve_stats_file,
            snapshot_fn=self._snapshot_stats_payload,
            write_fn=self._write_stats_file,
            delay=delay,
        )

    def record(
        self,
        model: str,
        result: str,
        usage: dict[str, object] | None = None,
        finish_reason: str | None = None,
    ) -> None:
        stats = self.model_stats[model]
        stats.requests += 1
        stats.last_used = datetime.now(UTC).isoformat()

        if result == "success":
            stats.success += 1
        elif result == "rate_limited":
            stats.rate_limited += 1
        elif result == "errors":
            stats.errors += 1

        if finish_reason:
            clean_fr = str(finish_reason).strip().upper()
            stats.finish_reasons[clean_fr] = stats.finish_reasons.get(clean_fr, 0) + 1

        if usage:
            pt = int(str(usage.get("prompt_tokens") or 0))
            ct = int(str(usage.get("completion_tokens") or 0))
            tt = int(str(usage.get("total_tokens") or 0))
            details = usage.get("completion_tokens_details")
            rt = 0
            if isinstance(details, dict):
                rt = int(str(details.get("reasoning_tokens") or 0))
            cached = int(str(usage.get("cached_tokens") or 0))

            stats.prompt_tokens += pt
            stats.completion_tokens += ct
            stats.reasoning_tokens += rt
            stats.cached_tokens += cached
            stats.total_tokens += tt if tt else (pt + ct)

        if result in ("rate_limited", "errors"):
            self._schedule_debounced_save(0.5)
        else:
            self._schedule_debounced_save()


runtime_state = RuntimeState()
