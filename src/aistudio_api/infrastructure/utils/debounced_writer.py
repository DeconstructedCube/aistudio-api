"""Shared debounced JSON persistence scheduler for asyncio runtime stores."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

T = TypeVar("T")


class DebouncedJsonWriter:
    """Coalesce frequent state mutations into bounded background thread writes."""

    def __init__(self, min_interval: float = 5.0) -> None:
        self._min_interval = min_interval
        self.last_saved_time: float = 0.0
        self.task: asyncio.Task[None] | None = None

    def flush_sync(
        self,
        path_fn: Callable[[], Path],
        snapshot_fn: Callable[[], T],
        write_fn: Callable[[Path, T], bool],
    ) -> None:
        if write_fn(path_fn(), snapshot_fn()):
            self.last_saved_time = time.time()

    def schedule(
        self,
        *,
        path_fn: Callable[[], Path],
        snapshot_fn: Callable[[], T],
        write_fn: Callable[[Path, T], bool],
        delay: float = 2.0,
    ) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.flush_sync(path_fn, snapshot_fn, write_fn)
            return

        now = time.time()
        if now - self.last_saved_time >= self._min_interval:
            if self.task is None or self.task.done():
                target = path_fn()
                payload = snapshot_fn()

                async def _write_now() -> None:
                    if await asyncio.to_thread(write_fn, target, payload):
                        self.last_saved_time = time.time()

                self.task = loop.create_task(_write_now())
            return

        if self.task is not None and not self.task.done():
            return

        async def _delayed() -> None:
            await asyncio.sleep(delay)
            target = path_fn()
            payload = snapshot_fn()
            if await asyncio.to_thread(write_fn, target, payload):
                self.last_saved_time = time.time()

        self.task = loop.create_task(_delayed())


__all__ = ["DebouncedJsonWriter"]
