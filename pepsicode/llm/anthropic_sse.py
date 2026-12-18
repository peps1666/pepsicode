"""Parse Anthropic server-sent events and assemble streaming tokens."""

from __future__ import annotations

import json
from collections.abc import Generator
from threading import local
from typing import Any, cast

from pepsicode.llm.anthropic_wire import _normalize_usage
from pepsicode.types import StreamToken

_legacy_usage = local()


def _parse_sse_event(event_str: str) -> dict[str, Any] | None:
    event_type, data = None, None
    for line in event_str.splitlines():
        if not line or line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_type = line[6:].strip()
        elif line.startswith("data:") and (data_str := line[5:].strip()):
            try:
                data = json.loads(data_str)
            except json.JSONDecodeError:
                data = data_str
    return {"event": event_type, "data": data} if event_type and data is not None else None


def _process_sse_event(
    event: dict[str, Any],
    *,
    usage_state: dict[str, int] | None = None,
    thinking_state: dict[int, dict[str, Any]] | None = None,
) -> Generator[StreamToken, None, None]:
    event_type, data = event.get("event"), event.get("data")
    if not isinstance(data, dict):
        return
    if event_type in {"message_start", "message_delta"}:
        src = data.get("message", {}) if event_type == "message_start" else data
        if isinstance(src, dict) and isinstance(usage := src.get("usage"), dict):
            state = usage_state if usage_state is not None else getattr(_legacy_usage, "pending", {})
            if event_type == "message_start":
                state.clear()
            state.update(_normalize_usage(usage))
            if usage_state is None:
                _legacy_usage.pending = state
            else:
                yield StreamToken(type="usage", usage=dict(state))
    if event_type == "content_block_start" and isinstance(block := data.get("content_block"), dict):
        kind = block.get("type")
        if kind == "tool_use":
            yield StreamToken(
                type="tool_use",
                tool_name=block.get("name") if isinstance(block.get("name"), str) else None,
                tool_id=block.get("id") if isinstance(block.get("id"), str) else None,
            )
        elif kind == "thinking":
            if thinking_state is not None:
                thinking_state[data.get("index", 0)] = {
                    "type": "thinking",
                    "thinking": block.get("thinking") or "",
                    "signature": block.get("signature") or "",
                }
            yield StreamToken(type="thinking", content=block.get("thinking") or "")
        elif kind == "redacted_thinking" and thinking_state is not None:
            thinking_state[data.get("index", 0)] = dict(block)
    elif event_type == "content_block_delta" and isinstance(delta := data.get("delta"), dict):
        dtype = delta.get("type")
        if dtype == "text_delta" and isinstance(delta.get("text"), str):
            yield StreamToken(type="text", content=delta["text"])
        elif dtype == "input_json_delta" and isinstance(delta.get("partial_json"), str):
            yield StreamToken(type="tool_use", tool_input_partial=delta["partial_json"])
        elif dtype == "thinking_delta" and isinstance(delta.get("thinking"), str):
            if (pending := (thinking_state or {}).get(data.get("index", 0))) is not None:
                pending["thinking"] += delta["thinking"]
            yield StreamToken(type="thinking", content=delta["thinking"])
        elif dtype == "signature_delta" and isinstance(delta.get("signature"), str):
            if (pending := (thinking_state or {}).get(data.get("index", 0))) is not None:
                pending["signature"] += delta["signature"]
    elif event_type == "content_block_stop" and thinking_state is not None:
        if (finished := thinking_state.pop(data.get("index", 0), None)) is not None:
            yield StreamToken(type="thinking", thinking_block=finished)
    elif event_type == "message_stop":
        yield StreamToken(type="done")


def _consume_pending_usage() -> dict[str, int] | None:
    if (usage := getattr(_legacy_usage, "pending", None)) is not None:
        del _legacy_usage.pending
    return cast(dict[str, int] | None, usage)
