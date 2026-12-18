"""Lightweight context window defaults and token estimates."""

from __future__ import annotations

import json
import re
from typing import Any

DEFAULT_CONTEXT_WINDOWS = {
    "claude-sonnet-4-20250514": 200_000,
    "claude-opus-4-20250514": 200_000,
    "claude-haiku-3-20240307": 100_000,
    "gpt-4o": 128_000,
    "gpt-4o-mini": 128_000,
    "gpt-4-turbo": 128_000,
    "mimo-v2.5": 1_000_000,
    "default": 128_000,
}
CHARS_PER_TOKEN = 4.0
_CJK_PATTERN = re.compile(r"[\u4E00-\u9FFF\u3040-\u309F\u30A0-\u30FF\uAC00-\uD7AF]")
_ROLE_OVERHEAD = {
    "system": 3,
    "user": 4,
    "assistant": 3,
    "assistant_tool_call": 7,
    "tool_result": 6,
    "assistant_progress": 3,
    "assistant_thinking": 3,
}


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = len(_CJK_PATTERN.findall(text))
    return max(1, int(cjk / 1.5 + (len(text) - cjk) / 4.0))


def estimate_message_tokens(message: dict[str, Any]) -> int:
    role = message.get("role", "")
    tokens = _ROLE_OVERHEAD.get(role, 0)
    if role == "assistant_thinking":
        tokens += sum(estimate_tokens(b.get("thinking", "")) for b in message.get("blocks", []) if isinstance(b, dict))
    if isinstance(content := message.get("content", ""), str):
        tokens += estimate_tokens(content)
    tokens += 1600 * len(message.get("images", []))
    if "input" in message:
        inp = message["input"]
        tokens += estimate_tokens(json.dumps(inp) if isinstance(inp, dict) else str(inp))
    return tokens


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    return sum(estimate_message_tokens(msg) for msg in messages)
