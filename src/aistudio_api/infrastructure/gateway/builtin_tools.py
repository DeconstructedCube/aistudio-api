"""Model capability checks and built-in tool wire templates."""

from __future__ import annotations


def supports_long_output_capability(model: str | None) -> bool:
    """Return True if model supports long output capability (91 / output_continuation)."""
    if not model:
        return False
    clean = model.strip().removeprefix("models/").lower()
    try:
        from .model_discovery import model_discovery

        info = model_discovery.get_cached_model_info(clean)
        if info:
            codes = info.get("capabilityCodes")
            if isinstance(codes, list) and 91 in codes:
                return True
            caps = info.get("capabilities")
            if isinstance(caps, list) and "output_continuation" in caps:
                return True
    except Exception:
        pass
    return any(
        token in clean
        for token in ("carbon", "hydrogen", "helium", "neon", "gemini-4")
    )


TOOLS_TEMPLATES: dict[str, list[object]] = {
    "code_execution": [[]],
    "google_search": [None, None, None, [None, [[]]]],
    "google_maps": [None, None, None, None, None, None, None, None, None, None, []],
    "url_context": [None, None, None, None, None, None, None, []],
}


def build_image_generation_search_tool(
    *, google_search: bool = False, image_search: bool = False
) -> list[object] | None:
    if not google_search and not image_search:
        return None
    if google_search and image_search:
        return [None, None, None, [None, [[], []]]]
    if google_search:
        return TOOLS_TEMPLATES["google_search"]
    return [None, None, None, [None, [None, []]]]


def _normalize_tool_name(raw_name: str, *, is_image_model: bool = False) -> str:
    name = str(raw_name).strip().lower()
    if is_image_model:
        if name in {
            "google_search_and_image_search",
            "image_google_search_and_image_search",
        }:
            return "google_search_and_image_search"
        if name in {"image_search", "google_image_search"}:
            return "image_search"
        if name in {"google_search", "image_google_search"}:
            return "google_search"
    return name


def _allowed_builtin_tools_for_model(
    model: str | None, *, is_image_model: bool = False
) -> set[str]:
    if is_image_model:
        return {"google_search", "image_search", "google_search_and_image_search"}
    normalized_model = str(model or "").removeprefix("models/").lower()
    if normalized_model.startswith("gemma-"):
        allowed = {"google_search", "code_execution"}
    elif normalized_model.startswith("gemini-"):
        allowed = {"google_search", "code_execution", "google_maps", "url_context"}
    else:
        allowed = {"google_search", "code_execution"}

    if normalized_model:
        try:
            from .model_discovery import model_discovery

            info = model_discovery.get_cached_model_info(normalized_model)
            if info:
                caps = info.get("capabilities")
                if isinstance(caps, list):
                    for cap in caps:
                        if cap in (
                            "google_search",
                            "code_execution",
                            "google_maps",
                            "url_context",
                        ):
                            allowed.add(str(cap))
        except Exception:
            pass
    return allowed


def build_tools_from_names(
    tool_names: list[str] | tuple[str, ...],
    *,
    model: str | None = None,
    is_image_model: bool = False,
    drop_unsupported: bool = False,
) -> list[list]:
    allowed = _allowed_builtin_tools_for_model(model, is_image_model=is_image_model)
    if is_image_model:
        google_search = False
        image_search = False
        for raw_name in tool_names:
            name = _normalize_tool_name(raw_name, is_image_model=True)
            if not name:
                continue
            if name not in allowed:
                if drop_unsupported:
                    continue
                raise ValueError(
                    f"Tool {raw_name!r} is not allowed for model {model or 'unknown'}"
                )
            if name == "google_search_and_image_search":
                google_search = True
                image_search = True
            elif name == "google_search":
                google_search = True
            elif name == "image_search":
                image_search = True
        tool = build_image_generation_search_tool(
            google_search=google_search,
            image_search=image_search,
        )
        return [tool] if tool is not None else []

    tools: list[list[object]] = []
    for raw_name in tool_names:
        name = _normalize_tool_name(raw_name, is_image_model=False)
        if not name:
            continue
        if name not in allowed:
            if drop_unsupported:
                continue
            raise ValueError(
                f"Tool {raw_name!r} is not allowed for model {model or 'unknown'}"
            )
        if name not in TOOLS_TEMPLATES:
            if drop_unsupported:
                continue
            raise ValueError(f"Unsupported tool name: {raw_name!r}")
        tools.append(TOOLS_TEMPLATES[name])
    return tools


__all__ = [
    "TOOLS_TEMPLATES",
    "_allowed_builtin_tools_for_model",
    "_normalize_tool_name",
    "build_image_generation_search_tool",
    "build_tools_from_names",
    "supports_long_output_capability",
]
