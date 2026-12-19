"""Structured quota and retry-delay parsing for upstream HTTP 429 / RESOURCE_EXHAUSTED errors."""

from __future__ import annotations

import contextlib
import json
import re
import time
from dataclasses import dataclass

from .jspb_utils import normalize_sparse_jspb


@dataclass(slots=True)
class QuotaErrorInfo:
    """Structured metadata parsed from an upstream HTTP 429 / RESOURCE_EXHAUSTED payload."""

    metric: str = ""
    limit: int | None = None
    model: str = ""
    description: str = ""
    retry_after_seconds: float | None = None
    unit: str = "unknown"  # "minute" | "day" | "zero" | "unknown"
    dimension: str = "unknown"  # "token" | "request" | "unknown"
    is_daily: bool = False
    is_global: bool = False
    raw_message: str = ""


_METRIC_RE = re.compile(r"Quota exceeded for metric:\s*([^\s,;]+)", re.IGNORECASE)
_LIMIT_RE = re.compile(r"\blimit:\s*(\d+)", re.IGNORECASE)
_MODEL_RE = re.compile(r"\bmodel:\s*([^\s,;]+)", re.IGNORECASE)
_DESC_RE = re.compile(
    r"\bdescription:\s*(.+?)(?=\s*(?:See https?://|Please retry in|\n|$))",
    re.IGNORECASE,
)
_RETRY_IN_RE = re.compile(
    r"Please retry in\s+([0-9]+(?:\.[0-9]+)?)\s*(ms|s|m|h)\b",
    re.IGNORECASE,
)
_NATURAL_DURATION_CLAUSE_RE = re.compile(
    r"(?:resets|retry|try again|available)\s+in\s+([^).;\n]+)",
    re.IGNORECASE,
)
_DURATION_COMPONENT_RE = re.compile(
    r"([0-9]+(?:\.[0-9]+)?)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s|ms)\b",
    re.IGNORECASE,
)
_DURATION_STR_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*(ms|s|m|h)$", re.IGNORECASE)

# 1-based Protobuf field numbers inside GeminiApiErrorDetails JSPB payload
_FIELD_VIOLATIONS_CONTAINER = 29
_FIELD_RESET_TIMESTAMP = 33
_FIELD_VIOLATION_SUBJECT = 1
_FIELD_VIOLATION_DESCRIPTION = 2
_FIELD_VIOLATION_QUOTA_METRIC = 4
_FIELD_VIOLATION_QUOTA_PERIOD = 5


def _parse_duration_seconds(value: float, unit: str) -> float:
    u = unit.lower()
    if u == "ms":
        return value / 1000.0
    if u.startswith("d"):
        return value * 86400.0
    if u.startswith("h"):
        return value * 3600.0
    if u.startswith("m"):
        return value * 60.0
    return value


def _parse_natural_duration_seconds(text: str) -> tuple[float | None, bool]:
    """Parse compound phrases like 'resets in 8 hours, 56 minutes' into (seconds, has_hour_or_day)."""
    for clause_match in _NATURAL_DURATION_CLAUSE_RE.finditer(text):
        clause = clause_match.group(1)
        total = 0.0
        matched = False
        has_long_unit = False
        for num_str, unit_str in _DURATION_COMPONENT_RE.findall(clause):
            matched = True
            u_lower = unit_str.lower()
            if u_lower.startswith(("d", "h")):
                has_long_unit = True
            total += _parse_duration_seconds(float(num_str), unit_str)
        if matched and total > 0:
            return total, has_long_unit
    return None, False


def _get_jspb_field(data: object, field_no: int) -> object:
    """Helper to access 1-based Protobuf field from JSPB list or dict representation."""
    if isinstance(data, dict):
        return data.get(field_no) or data.get(str(field_no))
    if isinstance(data, list):
        if not data:
            return None
        has_sparse_tail = isinstance(data[-1], dict)
        positional_len = len(data) - 1 if has_sparse_tail else len(data)
        idx = field_no - 1
        if 0 <= idx < positional_len:
            val = data[idx]
            if val is not None:
                return val
        if has_sparse_tail and isinstance(data[-1], dict):
            return data[-1].get(field_no) or data[-1].get(str(field_no))
    return None


def _extract_grpc_details(raw_response: str) -> tuple[float | None, dict[str, str]]:
    """Extract RetryInfo seconds and ErrorInfo/QuotaFailure/GeminiApiErrorDetails metadata from JSPB/JSON details."""
    retry_secs: float | None = None
    metadata: dict[str, str] = {}
    if not raw_response:
        return retry_secs, metadata

    text = normalize_sparse_jspb(raw_response)
    try:
        data = json.loads(text)
    except Exception:
        return retry_secs, metadata

    def _walk(obj: object) -> None:
        nonlocal retry_secs
        if isinstance(obj, list):
            if len(obj) >= 2 and isinstance(obj[0], str):
                type_url = obj[0]
                if "RetryInfo" in type_url:
                    payload = obj[1] if len(obj) == 2 else obj
                    if isinstance(payload, list) and payload:
                        first = payload[0]
                        if isinstance(first, (int, float)) and not isinstance(
                            first, bool
                        ):
                            nanos = (
                                payload[1]
                                if len(payload) > 1
                                and isinstance(payload[1], (int, float))
                                else 0
                            )
                            retry_secs = float(first) + float(nanos) / 1e9
                        elif isinstance(first, str):
                            m = _DURATION_STR_RE.match(first.strip())
                            if m:
                                retry_secs = _parse_duration_seconds(
                                    float(m.group(1)), m.group(2)
                                )
                elif (
                    "ErrorInfo" in type_url
                    and len(obj) >= 4
                    and isinstance(obj[3], list)
                ):
                    for pair in obj[3]:
                        if (
                            isinstance(pair, list)
                            and len(pair) >= 2
                            and isinstance(pair[0], str)
                            and pair[1] is not None
                        ):
                            metadata[pair[0]] = str(pair[1])
                elif (
                    "QuotaFailure" in type_url
                    and len(obj) >= 2
                    and isinstance(obj[1], list)
                ):
                    for viol in obj[1]:
                        if isinstance(viol, list) and len(viol) >= 2:
                            if isinstance(viol[0], str) and viol[0]:
                                metadata.setdefault("subject", viol[0])
                            if isinstance(viol[1], str) and viol[1]:
                                metadata.setdefault("description", viol[1])
                elif "GeminiApiErrorDetails" in type_url:
                    metadata.setdefault("gemini_error_details", "1")
                    payload = (
                        obj[1]
                        if len(obj) == 2 and isinstance(obj[1], (list, dict))
                        else obj
                    )
                    field_violations = _get_jspb_field(
                        payload, _FIELD_VIOLATIONS_CONTAINER
                    )
                    if field_violations is not None:
                        violations = (
                            _get_jspb_field(field_violations, _FIELD_VIOLATION_SUBJECT)
                            or field_violations
                        )
                        if isinstance(violations, list):
                            for viol in violations:
                                subj = _get_jspb_field(viol, _FIELD_VIOLATION_SUBJECT)
                                desc = _get_jspb_field(
                                    viol, _FIELD_VIOLATION_DESCRIPTION
                                )
                                q_metric = _get_jspb_field(
                                    viol, _FIELD_VIOLATION_QUOTA_METRIC
                                )
                                q_period = _get_jspb_field(
                                    viol, _FIELD_VIOLATION_QUOTA_PERIOD
                                )
                                if isinstance(q_metric, str) and q_metric:
                                    metadata.setdefault("quota_metric", q_metric)
                                if isinstance(q_period, str) and q_period:
                                    metadata.setdefault("quota_period", q_period)
                                if isinstance(subj, str) and subj:
                                    metadata.setdefault("subject", subj)
                                if isinstance(desc, str) and desc:
                                    metadata.setdefault("description", desc)
                    field_33 = _get_jspb_field(payload, _FIELD_RESET_TIMESTAMP)
                    if isinstance(field_33, list) and field_33:
                        sec = field_33[0]
                        nanos = field_33[1] if len(field_33) > 1 else 0
                        if isinstance(sec, (int, float)) and not isinstance(sec, bool):
                            ts = float(sec) + (
                                float(nanos) / 1e9
                                if isinstance(nanos, (int, float))
                                else 0.0
                            )
                            if ts > 1e9:
                                retry_secs = max(0.0, ts - time.time())
                                metadata["reset_timestamp"] = str(ts)
                            elif ts > 0:
                                retry_secs = ts
                    elif isinstance(field_33, (int, float)) and not isinstance(
                        field_33, bool
                    ):
                        ts = float(field_33)
                        if ts > 1e9:
                            retry_secs = max(0.0, ts - time.time())
                            metadata["reset_timestamp"] = str(ts)
                        elif ts > 0:
                            retry_secs = ts
            for item in obj:
                _walk(item)
        elif isinstance(obj, dict):
            if "retryDelay" in obj and isinstance(obj["retryDelay"], str):
                m = _DURATION_STR_RE.match(obj["retryDelay"].strip())
                if m:
                    retry_secs = _parse_duration_seconds(float(m.group(1)), m.group(2))
            for k in ("quota_metric", "quota_limit", "quota_unit", "model"):
                if k in obj and obj[k] is not None:
                    metadata[k] = str(obj[k])
            for val in obj.values():
                _walk(val)

    _walk(data)
    return retry_secs, metadata


def parse_quota_error_info(
    raw_msg: str,
    raw_body: str = "",
    retry_after_header: str | None = None,
) -> QuotaErrorInfo:
    """Parse structured quota metric, limit, model, unit, and retry delay from 429 payloads."""
    retry_from_details, meta = _extract_grpc_details(raw_body or raw_msg)
    text = f"{raw_msg}\n{raw_body}".strip()

    metric = meta.get("quota_metric", "")
    if not metric:
        m_metric = _METRIC_RE.search(text)
        if m_metric:
            metric = m_metric.group(1).strip().rstrip(".,;")

    limit: int | None = None
    if meta.get("quota_limit", "").isdigit():
        limit = int(meta["quota_limit"])
    else:
        m_limit = _LIMIT_RE.search(text)
        if m_limit:
            limit = int(m_limit.group(1))

    model = meta.get("model", "")
    if not model:
        m_model = _MODEL_RE.search(text)
        if m_model:
            model = m_model.group(1).strip().rstrip(".,;")

    description = meta.get("description", "")
    if not description:
        m_desc = _DESC_RE.search(text)
        if m_desc:
            description = m_desc.group(1).strip()

    retry_after_seconds: float | None = retry_from_details
    has_long_duration_unit = False
    if retry_after_seconds is None:
        m_retry = _RETRY_IN_RE.search(text)
        if m_retry:
            retry_after_seconds = _parse_duration_seconds(
                float(m_retry.group(1)), m_retry.group(2)
            )
    if retry_after_seconds is None:
        nat_secs, has_long_duration_unit = _parse_natural_duration_seconds(text)
        if nat_secs is not None:
            retry_after_seconds = nat_secs
    if retry_after_seconds is None and retry_after_header:
        raw_hdr = retry_after_header.strip()
        with contextlib.suppress(ValueError):
            retry_after_seconds = float(raw_hdr)

    quota_unit_meta = meta.get("quota_unit", "")
    quota_period_meta = meta.get("quota_period", "")
    haystack = " ".join(
        (metric, description, quota_unit_meta, quota_period_meta, raw_msg)
    ).casefold()

    # Dimension classification: "token" | "request" | "unknown"
    dimension = "unknown"
    if (
        "token" in metric.casefold()
        or "tokens" in haystack
        or "token" in description.casefold()
    ):
        dimension = "token"
    elif (
        "request" in metric.casefold()
        or "requests" in haystack
        or "request" in description.casefold()
    ):
        dimension = "request"

    is_minute_marker = "perminute" in quota_period_meta.casefold() or any(
        marker in haystack
        for marker in (
            "per minute",
            "per_minute",
            "perminute",
            "per_min",
            "/min",
            "requests per minute",
            "tokens per minute",
        )
    )
    is_daily = (
        "perday" in quota_period_meta.casefold()
        or "reset_timestamp" in meta
        or (
            meta.get("gemini_error_details") == "1"
            and bool(metric)
            and not is_minute_marker
        )
        or any(
            marker in haystack
            for marker in (
                "daily",
                "per day",
                "per_day",
                "perday",
                "/day",
                "try again tomorrow",
            )
        )
        or has_long_duration_unit
        or (
            "usage limit" in haystack
            and retry_after_seconds is not None
            and retry_after_seconds >= 300.0
        )
        or (retry_after_seconds is not None and retry_after_seconds >= 3600.0)
    )
    is_minute = is_minute_marker and not is_daily

    is_global = (
        "_global" in metric.casefold() or "perprojectperuser" in metric.casefold()
    ) and ("per_model" not in metric.casefold() and "permodel" not in metric.casefold())

    if limit == 0:
        unit = "zero"
    elif is_daily:
        unit = "day"
    elif is_minute or (
        retry_after_seconds is not None and 0 < retry_after_seconds <= 120.0
    ):
        unit = "minute"
    else:
        unit = "unknown"

    return QuotaErrorInfo(
        metric=metric,
        limit=limit,
        model=model.removeprefix("models/"),
        description=description,
        retry_after_seconds=retry_after_seconds,
        unit=unit,
        dimension=dimension,
        is_daily=is_daily,
        is_global=is_global,
        raw_message=raw_msg,
    )


__all__ = [
    "_DESC_RE",
    "_DURATION_COMPONENT_RE",
    "_DURATION_STR_RE",
    "_LIMIT_RE",
    "_METRIC_RE",
    "_MODEL_RE",
    "_NATURAL_DURATION_CLAUSE_RE",
    "_RETRY_IN_RE",
    "QuotaErrorInfo",
    "_extract_grpc_details",
    "_get_jspb_field",
    "_parse_duration_seconds",
    "_parse_natural_duration_seconds",
    "parse_quota_error_info",
]
