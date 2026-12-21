"""Binary path resolution, noexec staging, environment setup, and diagnostics for waa-signer."""

from __future__ import annotations

import os
import shutil
import signal
import sys
import tempfile
from pathlib import Path

from aistudio_api.config import settings

_NOEXEC_PATH_PREFIXES = ("/sdcard/", "/storage/", "/mnt/sdcard/", "/mnt/user/")


def _repo_root() -> Path:
    """Repository root directory (4 levels above this module)."""
    return Path(__file__).resolve().parents[4]


def signer_binary_path(root_dir: Path | None = None) -> Path:
    """Return expected path to the compiled local waa-signer binary."""
    bin_name = "waa-signer.exe" if sys.platform == "win32" else "waa-signer"
    return (root_dir or _repo_root()) / "waa-signer" / "bin" / bin_name


def is_signer_binary_ready(root_dir: Path | None = None) -> bool:
    """Check whether the local waa-signer binary exists and is executable."""
    bin_path = signer_binary_path(root_dir)
    return bin_path.is_file() and (
        sys.platform == "win32" or os.access(bin_path, os.X_OK)
    )


def _missing_binary_message(bin_path: Path) -> str:
    install_cmd = ".\\install.bat" if sys.platform == "win32" else "bash install.sh"
    return (
        f"未检测到本地 WAA 签名器二进制文件: {bin_path}。"
        f"请先运行一键安装编译脚本: {install_cmd}"
    )


def _format_exit_status(returncode: int | None) -> str:
    if returncode is None:
        return "running"
    if returncode < 0:
        sig_num = -returncode
        try:
            sig_name = signal.Signals(sig_num).name
        except ValueError:
            sig_name = f"SIG{sig_num}"
        return f"exit={returncode} ({sig_name})"
    return f"exit={returncode}"


def _is_termux_env(env: dict[str, str]) -> bool:
    prefix = env.get("PREFIX", "")
    return "/com.termux" in prefix or Path("/data/data/com.termux/files/usr").is_dir()


def _is_likely_noexec_path(path: Path) -> bool:
    if sys.platform == "win32":
        return False
    path_str = str(path)
    try:
        resolved_str = str(path.resolve())
    except OSError:
        resolved_str = path_str
    return any(s.startswith(_NOEXEC_PATH_PREFIXES) for s in (path_str, resolved_str))


def _stage_executable_binary(bin_path: Path) -> Path:
    """Copy binary onto an executable local directory when repo lives on Android noexec storage."""
    prefix = os.getenv("PREFIX", "").strip()
    candidates: list[Path] = []
    if prefix:
        candidates.append(Path(prefix) / "tmp" / "aistudio-api-bin")
    candidates.append(Path(tempfile.gettempdir()) / "aistudio-api-bin")
    candidates.append(Path.home() / ".cache" / "aistudio-api-bin")

    src_stat = bin_path.stat()
    for stage_dir in candidates:
        if _is_likely_noexec_path(stage_dir):
            continue
        try:
            stage_dir.mkdir(parents=True, exist_ok=True)
            staged = stage_dir / bin_path.name
            needs_copy = True
            if staged.is_file():
                dst_stat = staged.stat()
                if (
                    dst_stat.st_size == src_stat.st_size
                    and int(dst_stat.st_mtime) == int(src_stat.st_mtime)
                    and os.access(staged, os.X_OK)
                ):
                    needs_copy = False
            if needs_copy:
                tmp_staged = stage_dir / f".{bin_path.name}.tmp.{os.getpid()}"
                shutil.copy2(bin_path, tmp_staged)
                tmp_staged.chmod(0o755)
                tmp_staged.replace(staged)
            return staged
        except OSError:
            continue
    return bin_path


def _is_fatal_stderr_line(text: str) -> bool:
    lower = text.lower()
    return any(
        marker in lower
        for marker in (
            "level=error",
            "sigsys",
            "sigsegv",
            "sigill",
            "sigabrt",
            "sigbus",
            "bad system call",
            "panic:",
            "fatal error:",
            "flag provided but not defined",
            "cannot execute",
            "permission denied",
            "exec format error",
            "address already in use",
        )
    )


def _diagnose_startup_failure(
    base_reason: str,
    returncode: int | None,
    stderr_lines: list[str],
) -> str:
    details: list[str] = [base_reason]
    if returncode is not None:
        details.append(_format_exit_status(returncode))
    stderr_text = " | ".join(stderr_lines[-8:]).strip()
    if stderr_text:
        details.append(f"stderr: {stderr_text}")

    combined = f"{base_reason} {stderr_text}".lower()
    hint = ""
    if returncode == -31 or "sigsys" in combined or "bad system call" in combined:
        hint = "提示: 触发 Android SECCOMP SIGSYS，请更新仓库后重新执行 bash waa-signer/build.sh 编译最新签名器"
    elif (
        "flag provided but not defined" in combined
        or "http 服务" in combined
        or "address already in use" in combined
    ):
        hint = "提示: 检测到旧版 HTTP 模式 waa-signer 二进制，请执行 bash waa-signer/build.sh 重新编译 IPC 版本"
    elif returncode == -4 or "sigill" in combined:
        hint = "提示: CPU 指令集不兼容 (SIGILL)，请确认 Termux 为 64 位 arm64-v8a 版本并重新执行 bash waa-signer/build.sh"
    elif (
        returncode in (126, 127)
        or "permission denied" in combined
        or "exec format error" in combined
    ):
        hint = "提示: 二进制无法执行（可能位于 /sdcard noexec 分区或架构不匹配），请将项目移至 Termux 主目录 (~) 后重新执行 bash install.sh"
    elif not stderr_text and returncode is not None:
        hint = "提示: 签名进程启动后无输出直接退出，请手动运行 ./waa-signer/bin/waa-signer -check 查看具体报错，或执行 bash waa-signer/build.sh 重新编译"

    msg = f"本地 WAA 签名进程启动失败: {'; '.join(details)}"
    if hint:
        msg = f"{msg} ({hint})"
    return msg


def resolve_state_dir(root_dir: Path | None = None) -> Path:
    """Resolve a writable directory for persistent waa-signer worker state."""
    base = root_dir or _repo_root()
    candidates = [
        base / "data" / "waa_workers",
        Path(tempfile.gettempdir()) / "aistudio_waa_workers",
    ]
    for state_dir in candidates:
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            probe = state_dir / f".write_probe_{os.getpid()}"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return state_dir
        except OSError:
            continue
    return candidates[-1]


def build_signer_command(bin_path: Path, state_dir: Path) -> list[str]:
    """Construct CLI arguments for launching the local waa-signer IPC binary."""
    cmd = [str(bin_path), f"-state-dir={state_dir}"]
    proxy = (
        os.getenv("AISTUDIO_PROXY")
        or os.getenv("HTTPS_PROXY")
        or os.getenv("https_proxy")
        or os.getenv("HTTP_PROXY")
        or os.getenv("http_proxy")
        or settings.proxy_url
        or ""
    ).strip()
    if proxy:
        cmd.append(f"-proxy={proxy}")
    timezone = (os.getenv("AISTUDIO_TIMEZONE") or settings.timezone or "").strip()
    if timezone:
        cmd.append(f"-timezone={timezone}")
    locale = (os.getenv("AISTUDIO_LOCALE") or os.getenv("WAA_LOCALE") or "").strip()
    if locale:
        cmd.append(f"-locale={locale}")
    return cmd


def build_child_env() -> dict[str, str]:
    """Build sanitized subprocess environment for Linux/Termux/Windows waa-signer."""
    child_env = os.environ.copy()
    if sys.platform == "win32":
        return child_env
    if _is_termux_env(child_env):
        # Statically linked Linux musl binary must not inherit Termux Bionic preload/library overrides.
        if "com.termux" in child_env.get("LD_PRELOAD", ""):
            child_env.pop("LD_PRELOAD", None)
        if "com.termux" in child_env.get("LD_LIBRARY_PATH", ""):
            child_env.pop("LD_LIBRARY_PATH", None)
        if not child_env.get("TMPDIR"):
            prefix = child_env.get("PREFIX", "").strip()
            termux_tmp = (
                Path(prefix) / "tmp"
                if prefix
                else Path("/data/data/com.termux/files/usr/tmp")
            )
            if termux_tmp.is_dir():
                child_env["TMPDIR"] = str(termux_tmp)
    if not child_env.get("SSL_CERT_FILE"):
        prefix = child_env.get("PREFIX", "").strip()
        for cert_cand in (
            Path(prefix) / "etc" / "tls" / "cert.pem" if prefix else None,
            Path("/data/data/com.termux/files/usr/etc/tls/cert.pem"),
        ):
            if cert_cand is not None and cert_cand.is_file():
                child_env["SSL_CERT_FILE"] = str(cert_cand)
                break
    if not child_env.get("SSL_CERT_DIR"):
        prefix = child_env.get("PREFIX", "").strip()
        for dir_cand in (
            Path(prefix) / "etc" / "tls" / "certs" if prefix else None,
            Path("/data/data/com.termux/files/usr/etc/tls/certs"),
            Path("/system/etc/security/cacerts"),
        ):
            if dir_cand is not None and dir_cand.is_dir():
                child_env["SSL_CERT_DIR"] = str(dir_cand)
                break
    return child_env


__all__ = [
    "_NOEXEC_PATH_PREFIXES",
    "_diagnose_startup_failure",
    "_format_exit_status",
    "_is_fatal_stderr_line",
    "_is_likely_noexec_path",
    "_is_termux_env",
    "_missing_binary_message",
    "_repo_root",
    "_stage_executable_binary",
    "build_child_env",
    "build_signer_command",
    "is_signer_binary_ready",
    "resolve_state_dir",
    "signer_binary_path",
]
