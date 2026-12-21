"""Runtime configuration helpers."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# 加载 .env 文件（如果存在）
load_dotenv()

DEFAULT_TEXT_MODEL = os.getenv("AISTUDIO_DEFAULT_TEXT_MODEL", "gemini-3.7-flash")


def _load_env(*names: str) -> str | None:
    for name in names:
        value = os.getenv(name)
        if value not in (None, ""):
            return value
    return None


_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on", "y", "t"})
_FALSY_ENV_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off", "n", "f"})
_DUMP_TRUTHY_ENV_VALUES: frozenset[str] = _TRUTHY_ENV_VALUES | frozenset({"dump"})


def parse_bool_env(
    value: str | None,
    *,
    default: bool = False,
    extra_truthy: frozenset[str] = frozenset(),
) -> bool:
    """Parse a boolean environment variable value consistently across modules."""
    if value is None:
        return default
    normalized = value.strip().lower()
    if not normalized:
        return default
    if normalized in _TRUTHY_ENV_VALUES or (
        extra_truthy and normalized in extra_truthy
    ):
        return True
    if normalized in _FALSY_ENV_VALUES:
        return False
    return default


def _load_bool_env(*names: str, default: bool) -> bool:
    return parse_bool_env(_load_env(*names), default=default)


def _load_web_password() -> str | None:
    return os.getenv("AISTUDIO_WEB_PASSWORD") or os.getenv("AISTUDIO_ADMIN_PASSWORD")


def _load_dump_requests_env() -> bool:
    """检查 DEBUG / AISTUDIO_DEBUG 环境变量是否启用请求转储。

    注意：此环境变量专用于触发请求详细信息转储 (Dump)，不影响日志输出级别。
    """
    return parse_bool_env(
        _load_env("DEBUG", "AISTUDIO_DEBUG", "AISTUDIO_DUMP_REQUESTS"),
        default=False,
        extra_truthy=_DUMP_TRUTHY_ENV_VALUES,
    )


def _load_dump_to_file_env() -> bool:
    """检查 AISTUDIO_DUMP_FILE / AISTUDIO_DUMP_TO_FILE 环境变量是否启用将请求转储持久化保存到文件。"""
    return parse_bool_env(
        _load_env("AISTUDIO_DUMP_FILE", "AISTUDIO_DUMP_TO_FILE"),
        default=False,
        extra_truthy=_DUMP_TRUTHY_ENV_VALUES,
    )


_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_DATA_DIR = _PROJECT_ROOT / "data"
_DEFAULT_CONFIG_PATH = _PROJECT_ROOT / "config.yaml"
_TEMPLATE_CONFIG_PATHS = (
    _PROJECT_ROOT / "defaults" / "config.yaml",
    _DEFAULT_CONFIG_PATH,
)


def resolve_config_file(config_path: str | os.PathLike[str] | None = None) -> Path:
    """解析配置文件路径（优先使用 AISTUDIO_CONFIG_FILE 环境变量）。

    若目标路径配置文件不存在，则自动从内置配置模板初始化复制，绝不覆盖已有配置文件。
    """
    if config_path is not None:
        target = Path(config_path)
    else:
        override = os.getenv("AISTUDIO_CONFIG_FILE")
        target = Path(override) if override else _DEFAULT_CONFIG_PATH

    if not target.exists():
        for template in _TEMPLATE_CONFIG_PATHS:
            if template.is_file():
                try:
                    if template.resolve() == target.resolve():
                        break
                except OSError:
                    pass
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(template, target)
                    break
                except OSError:
                    pass
    return target


def resolve_data_dir() -> Path:
    """解析数据存储根目录（优先使用 AISTUDIO_DATA_DIR 环境变量）。"""
    override = os.getenv("AISTUDIO_DATA_DIR")
    if override:
        path = Path(override).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path
    _DEFAULT_DATA_DIR.mkdir(parents=True, exist_ok=True)
    return _DEFAULT_DATA_DIR.resolve()


def resolve_stats_file() -> Path:
    """解析调用量与 Token 统计持久化文件路径（优先使用 AISTUDIO_STATS_FILE）。"""
    override = os.getenv("AISTUDIO_STATS_FILE")
    if override:
        path = Path(override).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        return path
    return resolve_data_dir() / "stats.json"


def resolve_rotator_state_file() -> Path:
    """解析账号调度与 429 冷却状态持久化文件路径（优先使用 AISTUDIO_ROTATOR_STATE_FILE）。"""
    override = os.getenv("AISTUDIO_ROTATOR_STATE_FILE")
    if override:
        path = Path(override).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        return path
    return resolve_data_dir() / "rotator_state.json"


def resolve_call_history_file() -> Path:
    """解析调用记录持久化文件路径（优先使用 AISTUDIO_CALL_HISTORY_FILE）。"""
    override = os.getenv("AISTUDIO_CALL_HISTORY_FILE")
    if override:
        path = Path(override).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        return path
    return resolve_data_dir() / "call_history.jsonl"


_AUTH_SEARCH_ROOTS = [
    _DEFAULT_DATA_DIR,  # 项目内 data/ 目录
]


def discover_auth_file() -> str | None:
    override = os.getenv("AISTUDIO_AUTH_FILE")
    if override:
        return override

    for root in _AUTH_SEARCH_ROOTS:
        if not root.is_dir():
            continue
        # 优先从 registry.json 读取活跃账号
        registry_path = root / "accounts" / "registry.json"
        if registry_path.exists():
            try:
                registry = json.loads(registry_path.read_text(encoding="utf-8"))
                active_id = registry.get("active_account_id")
                if active_id:
                    auth_path = root / "accounts" / active_id / "auth.json"
                    if auth_path.exists():
                        return str(auth_path)
            except (json.JSONDecodeError, KeyError):
                pass
    return None


def _read_windows_system_proxy() -> str | None:
    """Read enabled system HTTP proxy from Windows Internet Settings registry."""
    import sys

    if sys.platform != "win32":
        return None
    try:
        import re
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if int(enabled) != 1:
                return None
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
            raw = str(server or "").strip()
            if not raw:
                return None
            if raw.startswith(("http://", "https://", "socks5://", "socks5h://")):
                return raw
            match = re.search(r"https?=([^;]+)", raw, re.IGNORECASE)
            if match:
                return f"http://{match.group(1).strip()}"
            return f"http://{raw}"
    except Exception:
        return None


def discover_proxy_url() -> str | None:
    env_proxy = (
        os.getenv("AISTUDIO_PROXY")
        or os.getenv("HTTPS_PROXY")
        or os.getenv("https_proxy")
        or os.getenv("HTTP_PROXY")
        or os.getenv("http_proxy")
        or os.getenv("ALL_PROXY")
    )
    if env_proxy and env_proxy.strip():
        return env_proxy.strip()
    win_proxy = _read_windows_system_proxy()
    if win_proxy:
        return win_proxy

    # 尝试并发探测本地代理（Clash / Clash Verge / v2rayN / sing-box 等常用端口）
    import socket
    from concurrent.futures import ThreadPoolExecutor

    ports = (7890, 7897, 10808, 10809, 2080)

    def _probe_port(port: int) -> bool:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.05)
                return s.connect_ex(("127.0.0.1", port)) == 0
        except Exception:
            return False

    with ThreadPoolExecutor(max_workers=len(ports)) as pool:
        results = list(pool.map(_probe_port, ports))
    for port, is_open in zip(ports, results, strict=True):
        if is_open:
            return f"http://127.0.0.1:{port}"
    return None


def resolve_timezone() -> str:
    """解析系统或配置时区（优先使用 AISTUDIO_TIMEZONE 环境变量）。"""
    override = os.getenv("AISTUDIO_TIMEZONE")
    if override and override.strip():
        return override.strip()
    try:
        from datetime import datetime

        tz = datetime.now().astimezone().tzinfo
        if tz:
            tz_str = str(tz)
            if "/" in tz_str:
                return tz_str
    except Exception:
        pass
    return "America/Los_Angeles"


_UNSET: object = object()


@dataclass(slots=True)
class Settings:
    port: int = int(os.getenv("AISTUDIO_PORT", "8080"))
    tmp_dir: str = os.getenv("AISTUDIO_TMP_DIR", tempfile.gettempdir())
    web_password: str | None = _load_web_password()
    api_keys: frozenset[str] = frozenset()
    accounts_dir: str = os.getenv("AISTUDIO_ACCOUNTS_DIR", "")
    persist_stats: bool = _load_bool_env("AISTUDIO_PERSIST_STATS", default=True)
    persist_rotator: bool = _load_bool_env("AISTUDIO_PERSIST_ROTATOR", default=True)
    dump_requests: bool = _load_dump_requests_env()
    dump_to_file: bool = _load_dump_to_file_env()
    dump_dir: str = os.getenv("AISTUDIO_DUMP_DIR", str(_PROJECT_ROOT / "dumps"))
    log_level: str = "INFO"
    _auth_file: object = _UNSET
    _proxy_url: object = _UNSET
    _timezone: object = _UNSET
    _data_dir: object = _UNSET
    _stats_file: object = _UNSET
    _rotator_state_file: object = _UNSET
    _config_file: object = _UNSET

    @property
    def auth_file(self) -> str | None:
        if self._auth_file is _UNSET:
            self._auth_file = discover_auth_file()
        return self._auth_file  # type: ignore[return-value]

    @auth_file.setter
    def auth_file(self, value: str | None) -> None:
        self._auth_file = value

    @property
    def proxy_url(self) -> str | None:
        if self._proxy_url is _UNSET:
            self._proxy_url = discover_proxy_url()
        return self._proxy_url  # type: ignore[return-value]

    @proxy_url.setter
    def proxy_url(self, value: str | None) -> None:
        self._proxy_url = value

    @property
    def timezone(self) -> str:
        if self._timezone is _UNSET:
            self._timezone = resolve_timezone()
        return self._timezone  # type: ignore[return-value]

    @timezone.setter
    def timezone(self, value: str) -> None:
        self._timezone = value

    @property
    def data_dir(self) -> str:
        if self._data_dir is _UNSET:
            self._data_dir = str(resolve_data_dir())
        return self._data_dir  # type: ignore[return-value]

    @data_dir.setter
    def data_dir(self, value: str) -> None:
        self._data_dir = value

    @property
    def stats_file(self) -> str:
        if self._stats_file is _UNSET:
            self._stats_file = str(resolve_stats_file())
        return self._stats_file  # type: ignore[return-value]

    @stats_file.setter
    def stats_file(self, value: str) -> None:
        self._stats_file = value

    @property
    def rotator_state_file(self) -> str:
        if self._rotator_state_file is _UNSET:
            self._rotator_state_file = str(resolve_rotator_state_file())
        return self._rotator_state_file  # type: ignore[return-value]

    @rotator_state_file.setter
    def rotator_state_file(self, value: str) -> None:
        self._rotator_state_file = value

    @property
    def config_file(self) -> str:
        if self._config_file is _UNSET:
            self._config_file = str(resolve_config_file())
        return self._config_file  # type: ignore[return-value]

    @config_file.setter
    def config_file(self, value: str) -> None:
        self._config_file = value

    @property
    def auth_enabled(self) -> bool:
        """网页管理端鉴权是否开启。"""
        return bool(self.web_password)


settings = Settings()
