"""Local waa-signer subprocess manager using multiplexed stdio NDJSON IPC.

Lifecycle guarantees:
1. Parent-child pipe binding: when Python exits or crashes, the OS closes the
   child's stdin write end, causing Go's stdin reader to hit EOF and exit.
2. Explicit graceful shutdown (`shutdown` RPC + stdin EOF + wait/terminate/kill)
   and synchronous atexit fallback.
3. No unsafe post-fork `preexec_fn` / `ctypes` calls (avoids Bionic linker
   deadlocks and spurious SIGTERM on Android Termux / multi-threaded Python).
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import errno
import json
import os
import subprocess
import sys
import tempfile
from collections import deque
from collections.abc import AsyncGenerator
from pathlib import Path

from aistudio_api.domain.errors import TransportError
from aistudio_api.infrastructure.utils.logger import get_logger

from .binary_staging import (
    _NOEXEC_PATH_PREFIXES,
    _diagnose_startup_failure,
    _format_exit_status,
    _is_fatal_stderr_line,
    _is_likely_noexec_path,
    _is_termux_env,
    _missing_binary_message,
    _repo_root,
    _stage_executable_binary,
    build_child_env,
    build_signer_command,
    is_signer_binary_ready,
    resolve_state_dir,
    signer_binary_path,
)

logger = get_logger("waa.daemon")

_MAX_IPC_LINE_BYTES = 64 * 1024 * 1024


class LocalSignerProcess:
    """Manages a single local waa-signer child process over multiplexed stdio NDJSON."""

    def __init__(self, binary_path: Path | None = None) -> None:
        self._binary_path = binary_path
        self._proc: asyncio.subprocess.Process | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._start_lock: asyncio.Lock | None = None
        self._write_lock: asyncio.Lock | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, object]]] = {}
        self._streams: dict[int, asyncio.Queue[dict[str, object]]] = {}
        self._ready_future: asyncio.Future[dict[str, object]] | None = None
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail: deque[str] = deque(maxlen=30)

    def _resolve_binary(self) -> Path:
        return self._binary_path or signer_binary_path()

    def _ensure_loop_primitives(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop = loop
            self._start_lock = asyncio.Lock()
            self._write_lock = asyncio.Lock()
        return loop

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def _resolve_state_dir(self) -> Path:
        return resolve_state_dir(_repo_root())

    def _build_command(self, bin_path: Path) -> list[str]:
        return build_signer_command(bin_path, self._resolve_state_dir())

    @staticmethod
    def _build_child_env() -> dict[str, str]:
        return build_child_env()

    async def ensure_started(self) -> None:
        """Start the local waa-signer IPC child process if not already running."""
        loop = self._ensure_loop_primitives()
        assert self._start_lock is not None
        async with self._start_lock:
            if self.is_running:
                return

            bin_path = self._resolve_binary()
            if not bin_path.is_file():
                raise TransportError(_missing_binary_message(bin_path))
            exec_path = bin_path
            if sys.platform != "win32":
                if not os.access(exec_path, os.X_OK):
                    with contextlib.suppress(OSError):
                        exec_path.chmod(0o755)
                if _is_likely_noexec_path(exec_path) or not os.access(
                    exec_path, os.X_OK
                ):
                    staged = _stage_executable_binary(exec_path)
                    if staged != exec_path:
                        logger.warning(
                            "检测到签名器位于受限路径 %s，已自动暂存至可执行目录: %s",
                            exec_path,
                            staged,
                        )
                        exec_path = staged
                if not os.access(exec_path, os.X_OK):
                    raise TransportError(_missing_binary_message(bin_path))

            cmd = self._build_command(exec_path)
            child_env = self._build_child_env()
            cwd_dir = bin_path.parent.parent
            if not cwd_dir.is_dir():
                cwd_dir = Path(tempfile.gettempdir())
            popen_kwargs: dict[str, object] = {
                "stdin": asyncio.subprocess.PIPE,
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.PIPE,
                "cwd": str(cwd_dir),
                "env": child_env,
                "limit": _MAX_IPC_LINE_BYTES,
            }
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = (
                    subprocess.CREATE_NEW_PROCESS_GROUP
                    | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                )

            logger.info("启动本地 WAA IPC 签名进程: %s", exec_path)
            self._ready_future = loop.create_future()
            self._pending.clear()
            self._streams.clear()
            self._stderr_tail.clear()
            try:
                self._proc = await asyncio.create_subprocess_exec(*cmd, **popen_kwargs)  # type: ignore[arg-type]
            except OSError as exc:
                if (
                    sys.platform != "win32"
                    and exc.errno == errno.EACCES
                    and exec_path == bin_path
                ):
                    staged = _stage_executable_binary(bin_path)
                    if staged != bin_path:
                        logger.warning(
                            "直接执行 %s 返回 EACCES，已自动暂存至 %s 重试",
                            bin_path,
                            staged,
                        )
                        cmd[0] = str(staged)
                        self._proc = await asyncio.create_subprocess_exec(
                            *cmd,
                            **popen_kwargs,  # type: ignore[arg-type]
                        )
                    else:
                        raise TransportError(
                            _diagnose_startup_failure(str(exc), None, [])
                        ) from exc
                else:
                    raise TransportError(
                        _diagnose_startup_failure(str(exc), None, [])
                    ) from exc

            self._stdout_task = asyncio.create_task(self._read_stdout_loop())
            self._stderr_task = asyncio.create_task(self._read_stderr_loop())

            try:
                ready = await asyncio.wait_for(self._ready_future, timeout=10.0)
                logger.info(
                    "本地 WAA IPC 签名进程已就绪 (PID=%d, engine=%s)",
                    self._proc.pid,
                    ready.get("engine", "spidermonkey-159"),
                )
            except Exception as exc:
                proc = self._proc
                returncode: int | None = None
                if proc is not None:
                    with contextlib.suppress(TimeoutError, Exception):
                        returncode = await asyncio.wait_for(proc.wait(), timeout=0.5)
                if self._stderr_task is not None and not self._stderr_task.done():
                    with contextlib.suppress(TimeoutError, BaseException):
                        await asyncio.wait_for(
                            asyncio.shield(self._stderr_task), timeout=0.3
                        )
                stderr_snapshot = list(self._stderr_tail)
                await self.stop()
                diag_msg = _diagnose_startup_failure(
                    str(exc), returncode, stderr_snapshot
                )
                logger.error("%s", diag_msg)
                raise TransportError(diag_msg) from exc

    async def _read_stdout_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        close_reason = "waa-signer IPC stdout closed"
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError as exc:
                    logger.warning(
                        "忽略非法的 waa-signer IPC 响应: %s (%s)", text[:200], exc
                    )
                    continue
                if not isinstance(msg, dict):
                    continue

                if msg.get("event") == "ready":
                    if self._ready_future is not None and not self._ready_future.done():
                        self._ready_future.set_result(msg)
                    continue

                raw_id = msg.get("id")
                if isinstance(raw_id, int):
                    stream_q = self._streams.get(raw_id)
                    if stream_q is not None:
                        stream_q.put_nowait(msg)
                        if msg.get("event") in ("done", "error"):
                            self._streams.pop(raw_id, None)
                        continue
                    fut = self._pending.pop(raw_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
        except asyncio.CancelledError:
            close_reason = "waa-signer IPC reader cancelled"
            raise
        except Exception as exc:
            close_reason = f"waa-signer IPC stdout error: {exc}"
            logger.warning("读取 waa-signer IPC 输出异常: %s", exc)
        finally:
            if self._ready_future is not None and not self._ready_future.done():
                self._ready_future.set_exception(TransportError(close_reason))
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(TransportError(close_reason))
            self._pending.clear()
            for stream_q in list(self._streams.values()):
                with contextlib.suppress(Exception):
                    stream_q.put_nowait(
                        {"event": "error", "ok": False, "error": close_reason}
                    )
            self._streams.clear()

    async def _read_stderr_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if not text:
                    continue
                self._stderr_tail.append(text)
                if _is_fatal_stderr_line(text):
                    logger.error("[waa-signer] %s", text)
                elif "level=WARN" in text:
                    logger.warning("[waa-signer] %s", text)
                else:
                    logger.debug("[waa-signer] %s", text)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def request(
        self,
        method: str,
        params: dict[str, object] | None = None,
        *,
        timeout: float = 95.0,
    ) -> dict[str, object]:
        """Send one IPC request over stdin and await its correlated response."""
        await self.ensure_started()
        loop = self._ensure_loop_primitives()
        proc = self._proc
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise TransportError("本地 WAA 签名进程不可用")

        assert self._write_lock is not None
        self._next_id += 1
        req_id = self._next_id
        fut: asyncio.Future[dict[str, object]] = loop.create_future()
        self._pending[req_id] = fut

        payload: dict[str, object] = {"id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode(
            "utf-8", errors="replace"
        )

        try:
            async with self._write_lock:
                proc.stdin.write(encoded)
                await proc.stdin.drain()
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.CancelledError:
            self._pending.pop(req_id, None)
            raise
        except TimeoutError as exc:
            self._pending.pop(req_id, None)
            raise TransportError(f"waa-signer IPC 请求超时 ({method})") from exc
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            self._pending.pop(req_id, None)
            await self.stop()
            raise TransportError(f"waa-signer IPC 管道中断: {exc}") from exc
        except Exception:
            self._pending.pop(req_id, None)
            raise

    async def _send_cancel(self, target_id: int) -> None:
        proc = self._proc
        if (
            proc is None
            or proc.stdin is None
            or proc.returncode is not None
            or self._write_lock is None
        ):
            return
        self._next_id += 1
        cancel_id = self._next_id
        payload = {
            "id": cancel_id,
            "method": "rpc.cancel",
            "params": {"targetId": target_id},
        }
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode(
            "utf-8", errors="replace"
        )
        with contextlib.suppress(Exception):
            async with self._write_lock:
                proc.stdin.write(encoded)
                await proc.stdin.drain()

    async def stream_request(
        self,
        method: str,
        params: dict[str, object] | None = None,
        *,
        timeout: float = 900.0,
    ) -> AsyncGenerator[dict[str, object], None]:
        """Send a streaming IPC request and yield correlated events until done/error."""
        await self.ensure_started()
        self._ensure_loop_primitives()
        proc = self._proc
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise TransportError("本地 WAA 签名进程不可用")

        assert self._write_lock is not None
        self._next_id += 1
        req_id = self._next_id
        queue: asyncio.Queue[dict[str, object]] = asyncio.Queue()
        self._streams[req_id] = queue

        payload: dict[str, object] = {"id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode(
            "utf-8", errors="replace"
        )

        finished = False
        try:
            async with self._write_lock:
                proc.stdin.write(encoded)
                await proc.stdin.drain()
            while True:
                msg = await asyncio.wait_for(queue.get(), timeout=timeout)
                ev = str(msg.get("event") or "")
                if ev in ("done", "error") or (not ev and "ok" in msg):
                    finished = True
                yield msg
                if finished:
                    break
        except TimeoutError as exc:
            raise TransportError(f"waa-signer IPC 流式请求超时 ({method})") from exc
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            await self.stop()
            raise TransportError(f"waa-signer IPC 管道中断: {exc}") from exc
        finally:
            self._streams.pop(req_id, None)
            if not finished:
                await self._send_cancel(req_id)

    async def health(self, *, timeout: float = 5.0) -> dict[str, object]:
        """Query local IPC signer health and active worker count."""
        return await self.request("health", timeout=timeout)

    async def stop(self) -> None:
        """Gracefully shut down the local waa-signer child process."""
        proc = self._proc
        self._proc = None

        if proc is not None and proc.returncode is None:
            pid = proc.pid
            logger.info("停止本地 WAA IPC 签名进程 (PID %d)", pid)
            if proc.stdin is not None:
                with contextlib.suppress(Exception):
                    self._next_id += 1
                    shutdown_msg = (
                        json.dumps({"id": self._next_id, "method": "shutdown"}) + "\n"
                    ).encode("utf-8")
                    proc.stdin.write(shutdown_msg)
                    await proc.stdin.drain()
                with contextlib.suppress(Exception):
                    proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                with contextlib.suppress(Exception):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except TimeoutError:
                    with contextlib.suppress(Exception):
                        proc.kill()
                        await proc.wait()

        for task in (self._stdout_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        self._stdout_task = None
        self._stderr_task = None
        self._ready_future = None
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.cancel()
        self._pending.clear()
        self._streams.clear()

    def stop_sync(self) -> None:
        """Best-effort synchronous cleanup for interpreter exit (atexit)."""
        proc = self._proc
        self._proc = None
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(Exception):
            if proc.stdin is not None:
                proc.stdin.close()
        with contextlib.suppress(Exception):
            proc.terminate()


_signer_process: LocalSignerProcess | None = None


def get_signer_process() -> LocalSignerProcess:
    """Return the shared singleton local IPC signer process manager."""
    global _signer_process
    if _signer_process is None:
        _signer_process = LocalSignerProcess()
    return _signer_process


async def ensure_signer_ready() -> None:
    """Verify binary and start local waa-signer IPC process on service startup."""
    bin_path = signer_binary_path()
    if not is_signer_binary_ready():
        logger.error("%s", _missing_binary_message(bin_path))
        return
    try:
        await get_signer_process().ensure_started()
    except Exception as exc:
        logger.warning("预启动本地 WAA IPC 签名进程失败（将在首次请求时重试）: %s", exc)


async def stop_signer_daemon() -> None:
    """Stop the shared local waa-signer IPC process cleanly."""
    if _signer_process is not None:
        await _signer_process.stop()


def _atexit_cleanup() -> None:
    if _signer_process is not None:
        _signer_process.stop_sync()


atexit.register(_atexit_cleanup)

__all__ = [
    "_NOEXEC_PATH_PREFIXES",
    "LocalSignerProcess",
    "_diagnose_startup_failure",
    "_format_exit_status",
    "_is_fatal_stderr_line",
    "_is_likely_noexec_path",
    "_is_termux_env",
    "_missing_binary_message",
    "_repo_root",
    "_stage_executable_binary",
    "ensure_signer_ready",
    "get_signer_process",
    "is_signer_binary_ready",
    "signer_binary_path",
    "stop_signer_daemon",
]
