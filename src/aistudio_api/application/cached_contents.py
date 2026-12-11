"""In-memory Gemini CachedContents store (POST/GET/PATCH/DELETE /v1beta/cachedContents)."""

from __future__ import annotations

import re
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import HTTPException

from aistudio_api.api.schemas import (
    GeminiContent,
    GeminiGenerateContentRequest,
    GeminiTool,
)

DEFAULT_CACHE_TTL_SECONDS = 3600.0
MAX_CACHE_TTL_SECONDS = 86400.0 * 7
MAX_CACHED_ITEMS = 256
_DURATION_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)s$", re.IGNORECASE)


def _parse_ttl_seconds(ttl: str | None) -> float:
    if not ttl:
        return DEFAULT_CACHE_TTL_SECONDS
    m = _DURATION_RE.match(ttl.strip())
    if not m:
        raise HTTPException(
            400, detail={"message": f"Invalid ttl duration: {ttl!r}", "type": "bad_request"}
        )
    secs = float(m.group(1))
    if secs <= 0:
        raise HTTPException(
            400, detail={"message": "ttl must be positive", "type": "bad_request"}
        )
    return min(secs, MAX_CACHE_TTL_SECONDS)


def _parse_expire_time(expire_time: str | None, ttl: str | None) -> float:
    now = time.time()
    if expire_time:
        try:
            dt = datetime.fromisoformat(expire_time.replace("Z", "+00:00"))
            ts = dt.timestamp()
        except ValueError as exc:
            raise HTTPException(
                400,
                detail={
                    "message": f"Invalid expireTime: {expire_time!r}",
                    "type": "bad_request",
                },
            ) from exc
        if ts <= now:
            raise HTTPException(
                400,
                detail={
                    "message": "expireTime must be in the future",
                    "type": "bad_request",
                },
            )
        return min(ts, now + MAX_CACHE_TTL_SECONDS)
    return now + _parse_ttl_seconds(ttl)


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat().replace("+00:00", "Z")


@dataclass
class CachedContentEntry:
    name: str
    model: str
    display_name: str
    contents: list[dict[str, object]]
    system_instruction: dict[str, object] | None
    tools: list[dict[str, object]] | None
    tool_config: dict[str, object] | None
    token_count: int
    create_time: float
    update_time: float
    expire_time: float

    def to_metadata(self) -> dict[str, object]:
        out: dict[str, object] = {
            "name": self.name,
            "model": self.model,
            "createTime": _iso_utc(self.create_time),
            "updateTime": _iso_utc(self.update_time),
            "expireTime": _iso_utc(self.expire_time),
            "usageMetadata": {"totalTokenCount": self.token_count},
        }
        if self.display_name:
            out["displayName"] = self.display_name
        return out


class CachedContentStore:
    """Thread-safe in-memory store for explicit Gemini cachedContents."""

    def __init__(self) -> None:
        self._items: dict[str, CachedContentEntry] = {}

    def _prune_expired(self) -> None:
        now = time.time()
        expired = [k for k, v in self._items.items() if v.expire_time <= now]
        for k in expired:
            self._items.pop(k, None)

    @staticmethod
    def _normalize_name(name: str) -> str:
        clean = name.strip().lstrip("/")
        if not clean.startswith("cachedContents/"):
            clean = f"cachedContents/{clean}"
        return clean

    def create(
        self,
        *,
        model: str,
        contents: list[dict[str, object]],
        system_instruction: dict[str, object] | None = None,
        tools: list[dict[str, object]] | None = None,
        tool_config: dict[str, object] | None = None,
        display_name: str = "",
        ttl: str | None = None,
        expire_time: str | None = None,
        token_count: int = 0,
    ) -> CachedContentEntry:
        self._prune_expired()
        if len(self._items) >= MAX_CACHED_ITEMS:
            oldest = min(self._items.values(), key=lambda x: x.expire_time)
            self._items.pop(oldest.name, None)
        now = time.time()
        norm_model = model if model.startswith("models/") else f"models/{model}"
        name = f"cachedContents/{secrets.token_hex(12)}"
        entry = CachedContentEntry(
            name=name,
            model=norm_model,
            display_name=display_name,
            contents=contents,
            system_instruction=system_instruction,
            tools=tools,
            tool_config=tool_config,
            token_count=token_count,
            create_time=now,
            update_time=now,
            expire_time=_parse_expire_time(expire_time, ttl),
        )
        self._items[name] = entry
        return entry

    def get(self, name: str) -> CachedContentEntry | None:
        self._prune_expired()
        return self._items.get(self._normalize_name(name))

    def list_all(self) -> list[CachedContentEntry]:
        self._prune_expired()
        return sorted(self._items.values(), key=lambda x: x.create_time, reverse=True)

    def update(
        self,
        name: str,
        *,
        ttl: str | None = None,
        expire_time: str | None = None,
    ) -> CachedContentEntry | None:
        entry = self.get(name)
        if entry is None:
            return None
        entry.expire_time = _parse_expire_time(expire_time, ttl)
        entry.update_time = time.time()
        return entry

    def delete(self, name: str) -> bool:
        self._prune_expired()
        return self._items.pop(self._normalize_name(name), None) is not None

    def expand_into_request(
        self, req: GeminiGenerateContentRequest
    ) -> tuple[GeminiGenerateContentRequest, int | None]:
        """If req.cachedContent is set and found in store, prepend cached context & tools."""
        if not req.cachedContent:
            return req, None
        entry = self.get(req.cachedContent)
        if entry is None:
            raise HTTPException(
                404,
                detail={
                    "message": f"CachedContent '{req.cachedContent}' not found or expired.",
                    "type": "not_found",
                },
            )
        cached_contents = [GeminiContent.model_validate(c) for c in entry.contents]
        merged_contents = cached_contents + list(req.contents)
        sys_inst = req.systemInstruction
        if sys_inst is None and entry.system_instruction is not None:
            sys_inst = GeminiContent.model_validate(entry.system_instruction)
        tools = req.tools
        if tools is None and entry.tools is not None:
            tools = [GeminiTool.model_validate(t) for t in entry.tools]
        tool_cfg = req.toolConfig if req.toolConfig is not None else entry.tool_config
        expanded = req.model_copy(
            update={
                "contents": merged_contents,
                "systemInstruction": sys_inst,
                "tools": tools,
                "toolConfig": tool_cfg,
                "cachedContent": None,
            }
        )
        return expanded, entry.token_count


cached_content_store = CachedContentStore()
