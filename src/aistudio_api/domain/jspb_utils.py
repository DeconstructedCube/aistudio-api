"""Shared JSPB text normalization helpers."""

from __future__ import annotations


def normalize_sparse_jspb(raw_text: str) -> str:
    """Strip XSSI prefix and fill omitted JSPB array holes ([, / ,, / ,]) with null outside strings."""
    text = raw_text.strip().removeprefix(")]}'").strip()
    if "," not in text:
        return text
    out: list[str] = []
    in_string = False
    escaped = False
    prev_token = ""
    for ch in text:
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            prev_token = ch
            out.append(ch)
            continue
        if ch == "," and prev_token in ("[", ","):
            out.append("null,")
            prev_token = ","
            continue
        if ch == "]" and prev_token == ",":
            out.append("null]")
            prev_token = "]"
            continue
        if not ch.isspace():
            prev_token = ch
        out.append(ch)
    return "".join(out)
