"""Compact JSON schema and argument validation helpers for built-in tools."""

from __future__ import annotations

from typing import Any


def obj_schema(props: dict[str, dict[str, Any]], required: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": props}
    if required:
        schema["required"] = list(required)
    return schema


def prop(kind: str | None = None, desc: str | None = None, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if kind is not None:
        out["type"] = kind
    if desc is not None:
        out["description"] = desc
    out.update(extra)
    return out


def req_str(data: dict, key: str, *, strip: bool = False, msg: str | None = None) -> str:
    val = data.get(key)
    if not isinstance(val, str) or not (val.strip() if strip else val):
        raise ValueError(msg or f"{key} is required")
    return val.strip() if strip else val


def enum_opt(data: dict, key: str, allowed: tuple[str, ...], default: str | None = None, *, upper: bool = False) -> str:
    val = data.get(key, default)
    if upper and isinstance(val, str):
        val = val.upper()
    if val not in allowed:
        raise ValueError(f"{key} must be one of: {', '.join(allowed)}")
    return str(val)


def int_range(data: dict, key: str, lo: int, hi: int, default: int, *, suffix: str = "") -> int:
    val = int(data.get(key, default))
    if not lo <= val <= hi:
        raise ValueError(f"{key} must be between {lo} and {hi}{suffix}")
    return val


def bool_opt(data: dict, key: str, default: bool = False) -> bool:
    val = data.get(key, default)
    if not isinstance(val, bool):
        raise ValueError(f"{key} must be a boolean")
    return val
