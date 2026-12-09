"""Parse Anthropic server-sent events and assemble streaming tokens."""

from __future__ import annotations

import json
from collections.abc import Generator
from typing import Any, cast

from pepsicode.llm.anthropic_wire import _normalize_usage
from pepsicode.types import StreamToken


def _parse_sse_event(event_str: str) -> dict[str, Any] | None:
    """Parse a single SSE event block.

    Each event is separated by a blank line (``\\n\\n``).  Inside a block the
    relevant lines are::

        event: <type>
        data: <json>

    Returns ``{"event": <type>, "data": <dict>}`` or ``None`` when the block
    contains nothing useful.
    """
    event_type: str | None = None
    data: Any = None

    for line in event_str.splitlines():
        if not line or line.startswith(":"):
            # Heartbeat / comment lines - ignore.
            continue
        if line.startswith("event:"):
            event_type = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data_str = line[len("data:") :].strip()
            if not data_str:
                continue
            try:
                data = json.loads(data_str)
            except json.JSONDecodeError:
                # Non-JSON payloads (e.g. literal "[DONE]") are not actionable
                # here - the upstream caller can yield a "done" token from
                # the message_stop event instead.
                data = data_str

    if event_type and data is not None:
        return {"event": event_type, "data": data}
    return None


def _process_sse_event(
    event: dict[str, Any],
    *,
    usage_state: dict[str, int] | None = None,
    thinking_state: dict[int, dict[str, Any]] | None = None,
) -> Generator[StreamToken, None, None]:
    """Translate a parsed SSE event into one or more ``StreamToken`` objects.

    Only the events we care about produce tokens; the rest are ignored so
    callers can safely iterate the whole stream without bookkeeping.
    ``thinking_state`` (keyed by content-block index) reassembles thinking
    blocks so the signed block can be replayed with the following tool calls.
    """
    event_type = event.get("event")
    data = event.get("data")
    if not isinstance(data, dict):
        return

    if event_type in {"message_start", "message_delta"}:
        source = data.get("message", {}) if event_type == "message_start" else data
        usage = source.get("usage") if isinstance(source, dict) else None
        if isinstance(usage, dict):
            state = usage_state if usage_state is not None else getattr(_process_sse_event, "_pending_usage", {})
            if event_type == "message_start":
                state.clear()
            state.update(_normalize_usage(usage))
            if usage_state is None:
                cast(Any, _process_sse_event)._pending_usage = state
            else:
                yield StreamToken(type="usage", usage=dict(state))

    if event_type == "content_block_start":
        block = data.get("content_block")
        if not isinstance(block, dict):
            return
        block_kind = block.get("type")
        if block_kind == "tool_use":
            yield StreamToken(
                type="tool_use",
                tool_name=block.get("name") if isinstance(block.get("name"), str) else None,
                tool_id=block.get("id") if isinstance(block.get("id"), str) else None,
            )
        elif block_kind == "thinking":
            if thinking_state is not None:
                thinking_state[data.get("index", 0)] = {
                    "type": "thinking",
                    "thinking": block.get("thinking") or "",
                    "signature": block.get("signature") or "",
                }
            yield StreamToken(type="thinking", content=block.get("thinking") or "")
        elif block_kind == "redacted_thinking" and thinking_state is not None:
            thinking_state[data.get("index", 0)] = dict(block)

    elif event_type == "content_block_delta":
        delta = data.get("delta")
        if not isinstance(delta, dict):
            return
        delta_type = delta.get("type")
        if delta_type == "text_delta" and isinstance(delta.get("text"), str):
            yield StreamToken(type="text", content=delta["text"])
        elif delta_type == "input_json_delta" and isinstance(delta.get("partial_json"), str):
            yield StreamToken(
                type="tool_use",
                tool_input_partial=delta["partial_json"],
            )
        elif delta_type == "thinking_delta" and isinstance(delta.get("thinking"), str):
            pending = (thinking_state or {}).get(data.get("index", 0))
            if pending is not None:
                pending["thinking"] += delta["thinking"]
            yield StreamToken(type="thinking", content=delta["thinking"])
        elif delta_type == "signature_delta" and isinstance(delta.get("signature"), str):
            pending = (thinking_state or {}).get(data.get("index", 0))
            if pending is not None:
                pending["signature"] += delta["signature"]

    elif event_type == "content_block_stop" and thinking_state is not None:
        finished = thinking_state.pop(data.get("index", 0), None)
        if finished is not None:
            yield StreamToken(type="thinking", thinking_block=finished)

    elif event_type == "message_stop":
        yield StreamToken(type="done")


def _consume_pending_usage() -> dict[str, int] | None:
    """Read and clear the pending usage stashed by ``_process_sse_event``."""
    usage = getattr(_process_sse_event, "_pending_usage", None)
    if usage is not None:
        try:
            delattr(_process_sse_event, "_pending_usage")
        except AttributeError:
            pass
    return cast(dict[str, int] | None, usage)
