"""Persistent bounded call history store for API invocation inspection."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from aistudio_api.config import resolve_call_history_file, settings
from aistudio_api.infrastructure.utils.common import atomic_write_text
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("call_history")

MAX_CALL_HISTORY_RECORDS = 1000


@dataclass(slots=True)
class CallRecord:
    """Single upstream API invocation record."""

    id: str
    timestamp: str
    endpoint: str
    model: str
    account_id: str = ""
    account_name: str = ""
    auth_user: str = ""
    tier: str = ""
    status: str = "success"  # "success" | "rate_limited" | "error"
    http_status: int = 200
    stream: bool = False
    duration_ms: float = 0.0
    ttft_ms: float | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int = 0
    finish_reason: str | None = None
    error_message: str = ""
    cooldown_seconds: int | None = None
    limit_unit: str = ""
    limit_value: int | None = None
    dimension: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, object]) -> CallRecord:
        def _as_int(val: object, default: int = 0) -> int:
            if val is None or isinstance(val, bool):
                return default
            try:
                return int(str(val))
            except (TypeError, ValueError):
                return default

        def _as_opt_int(val: object) -> int | None:
            if val is None or isinstance(val, bool):
                return None
            try:
                return int(str(val))
            except (TypeError, ValueError):
                return None

        def _as_float(val: object, default: float = 0.0) -> float:
            if val is None or isinstance(val, bool):
                return default
            try:
                return float(str(val))
            except (TypeError, ValueError):
                return default

        def _as_opt_float(val: object) -> float | None:
            if val is None or isinstance(val, bool):
                return None
            try:
                return float(str(val))
            except (TypeError, ValueError):
                return None

        return cls(
            id=str(raw.get("id") or uuid.uuid4().hex[:12]),
            timestamp=str(raw.get("timestamp") or datetime.now(UTC).isoformat()),
            endpoint=str(raw.get("endpoint") or "generateContent"),
            model=str(raw.get("model") or ""),
            account_id=str(raw.get("account_id") or ""),
            account_name=str(raw.get("account_name") or ""),
            auth_user=str(raw.get("auth_user") or ""),
            tier=str(raw.get("tier") or ""),
            status=str(raw.get("status") or "success"),
            http_status=_as_int(raw.get("http_status"), 200),
            stream=bool(raw.get("stream", False)),
            duration_ms=_as_float(raw.get("duration_ms"), 0.0),
            ttft_ms=_as_opt_float(raw.get("ttft_ms")),
            prompt_tokens=_as_int(raw.get("prompt_tokens"), 0),
            completion_tokens=_as_int(raw.get("completion_tokens"), 0),
            reasoning_tokens=_as_int(raw.get("reasoning_tokens"), 0),
            cached_tokens=_as_int(raw.get("cached_tokens"), 0),
            total_tokens=_as_int(raw.get("total_tokens"), 0),
            finish_reason=(
                str(raw["finish_reason"]) if raw.get("finish_reason") else None
            ),
            error_message=str(raw.get("error_message") or ""),
            cooldown_seconds=_as_opt_int(raw.get("cooldown_seconds")),
            limit_unit=str(raw.get("limit_unit") or ""),
            limit_value=_as_opt_int(raw.get("limit_value")),
            dimension=str(raw.get("dimension") or ""),
        )


class CallHistoryStore:
    """In-memory ring buffer backed by bounded JSONL persistence."""

    def __init__(self, maxlen: int = MAX_CALL_HISTORY_RECORDS) -> None:
        self._maxlen = maxlen
        self._records: deque[CallRecord] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._loaded_path: Path | None = None
        self._dirty_count = 0
        self._last_saved = 0.0
        self._save_task: asyncio.Task[None] | None = None
        self._pending_append: list[CallRecord] = []
        self._persisted_lines = 0
        self.load()

    def _ensure_loaded(self) -> None:
        if not settings.persist_stats:
            return
        current_path = resolve_call_history_file()
        if self._loaded_path != current_path:
            self.load()

    def load(self) -> None:
        if not settings.persist_stats:
            return
        path = resolve_call_history_file()
        with self._lock:
            self._records.clear()
            self._pending_append.clear()
            self._persisted_lines = 0
            self._loaded_path = path
            if not path.is_file():
                return
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
                non_empty = [line.strip() for line in lines if line.strip()]
                self._persisted_lines = len(non_empty)
                for text in non_empty[-self._maxlen :]:
                    with contextlib.suppress(Exception):
                        raw = json.loads(text)
                        if isinstance(raw, dict):
                            self._records.append(CallRecord.from_dict(raw))
            except Exception as exc:
                logger.warning("读取调用记录文件 %s 失败: %s", path, exc)

    def _flush_sync(self) -> None:
        if not settings.persist_stats:
            return
        path = resolve_call_history_file()
        with self._lock:
            can_append = (
                self._loaded_path == path
                and self._pending_append
                and self._persisted_lines > 0
                and self._persisted_lines + len(self._pending_append)
                <= self._maxlen * 2
                and path.is_file()
            )
            if can_append:
                append_lines = [
                    json.dumps(rec.to_dict(), ensure_ascii=False)
                    for rec in self._pending_append
                ]
                self._pending_append.clear()
                self._dirty_count = 0
                self._last_saved = time.time()
                self._persisted_lines += len(append_lines)
                snapshot: list[str] | None = None
            else:
                snapshot = [
                    json.dumps(rec.to_dict(), ensure_ascii=False)
                    for rec in self._records
                ]
                append_lines = None
                self._pending_append.clear()
                self._dirty_count = 0
                self._last_saved = time.time()
                self._loaded_path = path
                self._persisted_lines = len(snapshot)
        try:
            if append_lines is not None:
                with path.open("a", encoding="utf-8") as fh:
                    fh.write("\n".join(append_lines) + "\n")
            elif snapshot is not None:
                body = "\n".join(snapshot) + ("\n" if snapshot else "")
                atomic_write_text(path, body)
        except Exception as exc:
            logger.warning("持久化调用记录到 %s 失败: %s", path, exc)

    def _schedule_save(self, *, immediate: bool = False) -> None:
        if not settings.persist_stats:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._flush_sync()
            return

        if immediate:
            if self._save_task is not None and not self._save_task.done():
                self._save_task.cancel()
            self._save_task = loop.create_task(asyncio.to_thread(self._flush_sync))
            return

        if time.time() - self._last_saved >= 5.0 and self._dirty_count >= 5:
            if self._save_task is None or self._save_task.done():
                self._save_task = loop.create_task(asyncio.to_thread(self._flush_sync))
            return

        if self._save_task is not None and not self._save_task.done():
            return

        async def _delayed() -> None:
            await asyncio.sleep(1.5)
            await asyncio.to_thread(self._flush_sync)

        self._save_task = loop.create_task(_delayed())

    def record(
        self,
        *,
        endpoint: str,
        model: str,
        status: str = "success",
        http_status: int = 200,
        stream: bool = False,
        duration_ms: float = 0.0,
        ttft_ms: float | None = None,
        account_id: str = "",
        account_name: str = "",
        auth_user: str = "",
        tier: str = "",
        usage: dict[str, object] | None = None,
        finish_reason: str | None = None,
        error_message: str = "",
        cooldown_seconds: int | None = None,
        limit_unit: str = "",
        limit_value: int | None = None,
        dimension: str = "",
    ) -> CallRecord:
        self._ensure_loaded()
        pt = 0
        ct = 0
        rt = 0
        cached = 0
        tt = 0
        if usage:
            pt = int(str(usage.get("prompt_tokens") or 0))
            ct = int(str(usage.get("completion_tokens") or 0))
            tt = int(str(usage.get("total_tokens") or 0))
            details = usage.get("completion_tokens_details")
            if isinstance(details, dict):
                rt = int(str(details.get("reasoning_tokens") or 0))
            cached = int(str(usage.get("cached_tokens") or 0))
            if tt == 0:
                tt = pt + ct

        clean_model = model.removeprefix("models/")
        rec = CallRecord(
            id=uuid.uuid4().hex[:12],
            timestamp=datetime.now(UTC).isoformat(),
            endpoint=endpoint,
            model=clean_model,
            account_id=account_id,
            account_name=account_name,
            auth_user=auth_user,
            tier=tier,
            status=status,
            http_status=http_status,
            stream=stream,
            duration_ms=round(max(0.0, duration_ms), 1),
            ttft_ms=round(max(0.0, ttft_ms), 1) if ttft_ms is not None else None,
            prompt_tokens=pt,
            completion_tokens=ct,
            reasoning_tokens=rt,
            cached_tokens=cached,
            total_tokens=tt,
            finish_reason=finish_reason,
            error_message=error_message[:500] if error_message else "",
            cooldown_seconds=cooldown_seconds,
            limit_unit=limit_unit,
            limit_value=limit_value,
            dimension=dimension,
        )
        with self._lock:
            self._records.append(rec)
            self._pending_append.append(rec)
            self._dirty_count += 1
        self._schedule_save(immediate=status in ("rate_limited", "error"))
        return rec

    def query(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
        model: str | None = None,
        account_id: str | None = None,
        search: str | None = None,
    ) -> dict[str, object]:
        self._ensure_loaded()
        with self._lock:
            all_items = list(reversed(self._records))

        distinct_models = sorted({r.model for r in all_items if r.model})
        account_map: dict[str, dict[str, str]] = {}
        for r in all_items:
            if r.account_id and r.account_id not in account_map:
                account_map[r.account_id] = {
                    "id": r.account_id,
                    "name": r.account_name or r.account_id,
                    "auth_user": r.auth_user,
                }

        norm_status = (status or "").strip().lower()
        norm_model = (model or "").strip().removeprefix("models/").lower()
        norm_acc = (account_id or "").strip()
        norm_search = (search or "").strip().casefold()

        filtered: list[CallRecord] = []
        for rec in all_items:
            if norm_status and norm_status != "all" and rec.status != norm_status:
                continue
            if norm_model and rec.model.lower() != norm_model:
                continue
            if norm_acc and rec.account_id != norm_acc:
                continue
            if norm_search:
                hay = " ".join(
                    (
                        rec.model,
                        rec.account_id,
                        rec.account_name,
                        rec.endpoint,
                        rec.error_message,
                        str(rec.http_status),
                    )
                ).casefold()
                if norm_search not in hay:
                    continue
            filtered.append(rec)

        total = len(filtered)
        success_count = sum(1 for r in filtered if r.status == "success")
        rl_count = sum(1 for r in filtered if r.status == "rate_limited")
        err_count = sum(1 for r in filtered if r.status == "error")
        total_tokens = sum(r.total_tokens for r in filtered)
        durations = [r.duration_ms for r in filtered if r.duration_ms > 0]
        ttfts = [r.ttft_ms for r in filtered if r.ttft_ms is not None and r.ttft_ms > 0]

        safe_limit = max(1, min(200, limit))
        safe_offset = max(0, offset)
        page_items = [
            rec.to_dict() for rec in filtered[safe_offset : safe_offset + safe_limit]
        ]

        return {
            "total": total,
            "limit": safe_limit,
            "offset": safe_offset,
            "items": page_items,
            "summary": {
                "total": total,
                "success": success_count,
                "rate_limited": rl_count,
                "error": err_count,
                "total_tokens": total_tokens,
                "avg_duration_ms": round(sum(durations) / len(durations), 1)
                if durations
                else 0.0,
                "avg_ttft_ms": round(sum(ttfts) / len(ttfts), 1) if ttfts else None,
            },
            "models": distinct_models,
            "accounts": list(account_map.values()),
        }

    def clear(self, *, persist: bool = True) -> int:
        with self._lock:
            count = len(self._records)
            self._records.clear()
            self._pending_append.clear()
            self._persisted_lines = 0
            self._dirty_count = 0
        if persist and settings.persist_stats:
            path = resolve_call_history_file()
            with contextlib.suppress(Exception):
                if path.exists():
                    path.unlink()
        return count


call_history_store = CallHistoryStore()
