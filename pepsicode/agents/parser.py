"""Zero-dependency YAML frontmatter parser for agent definition files."""

from __future__ import annotations

import re
from typing import Any

_DELIM = "---"
_LIST_ITEM_RE = re.compile(r"^\s*-\s+(.*)$")


def parse_frontmatter(raw: str) -> tuple[dict[str, Any], str]:
    lines = raw.splitlines()
    if not lines or lines[0].strip() != _DELIM:
        return {}, raw
    end_idx = next((i for i in range(1, len(lines)) if lines[i].strip() == _DELIM), None)
    if end_idx is None:
        return {}, raw
    return _parse_yaml_block(lines[1:end_idx]), "\n".join(lines[end_idx + 1 :])


def _parse_yaml_block(lines: list[str]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            i += 1
            continue
        key, _, value = stripped.partition(":")
        key, value = key.strip(), value.strip()
        if not key:
            i += 1
            continue
        if key in result:
            raise ValueError(f"Duplicate agent field: {key}")
        if value == "":
            items, j = [], i + 1
            while j < len(lines):
                ns = lines[j].strip()
                if not ns or ns.startswith("#"):
                    j += 1
                elif m := _LIST_ITEM_RE.match(lines[j]):
                    items.append(_unquote(m.group(1).strip()))
                    j += 1
                else:
                    break
            result[key] = items
            i = j if items else i + 1
            continue
        result[key] = [] if value == "[]" else {} if value == "{}" else _parse_scalar(value)
        i += 1
    return result


def _parse_scalar(value: str) -> Any:
    low = value.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "none", "~"):
        return None
    for conv in (int, float):
        try:
            return conv(value)
        except ValueError:
            pass
    return _unquote(value)


def _unquote(value: str) -> str:
    return value[1:-1] if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0] else value


__all__ = ["parse_frontmatter"]
