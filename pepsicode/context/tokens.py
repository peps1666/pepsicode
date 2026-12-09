"""Lightweight context window defaults and token estimates."""

from __future__ import annotations

import json
import re
from typing import Any

# Default context window sizes (tokens)
DEFAULT_CONTEXT_WINDOWS = {
    "claude-sonnet-4-20250514": 200_000,
    "claude-opus-4-20250514": 200_000,
    "claude-haiku-3-20240307": 100_000,
    "gpt-4o": 128_000,
    "gpt-4o-mini": 128_000,
    "gpt-4-turbo": 128_000,
    "mimo-v2.5": 1_000_000,
    "default": 128_000,  # Fallback
}

# Estimated tokens per character (rough average for English/Code)
CHARS_PER_TOKEN = 4.0

_CJK_PATTERN = re.compile(r"[\u4E00-\u9FFF\u3040-\u309F\u30A0-\u30FF\uAC00-\uD7AF]")


def estimate_tokens(text: str) -> int:
    """Improved token estimate with mixed Chinese/English support.

    - English/code: roughly 4 chars per token
    - Chinese/Japanese: roughly 1.5 chars per token
    - Mixed text: estimated using a split between the two

    Performance: a compiled regex counts CJK characters instead of
    iterating with ord() per character, which is 10-50x faster.
    """
    if not text:
        return 0

    # CJK char width estimation
    cjk_count = len(_CJK_PATTERN.findall(text))

    # CJK chars: ~1.5 chars/token; English: ~4 chars/token
    ascii_chars = len(text) - cjk_count

    return max(1, int(cjk_count / 1.5 + ascii_chars / 4.0))


def estimate_message_tokens(message: dict[str, Any]) -> int:
    """Estimate tokens for a single message."""
    tokens = 0

    # Role overhead
    role = message.get("role", "")
    if role == "system":
        tokens += 3  # System prompt overhead
    elif role == "user":
        tokens += 4  # User message overhead
    elif role == "assistant":
        tokens += 3  # Assistant overhead
    elif role == "assistant_tool_call":
        tokens += 7  # Tool call overhead
    elif role == "tool_result":
        tokens += 6  # Tool result overhead
    elif role == "assistant_progress":
        tokens += 3
    elif role == "assistant_thinking":
        tokens += 3
        for block in message.get("blocks", []):
            if isinstance(block, dict):
                tokens += estimate_tokens(block.get("thinking", ""))

    # Content tokens
    content = message.get("content", "")
    if isinstance(content, str):
        tokens += estimate_tokens(content)
    # Base64 is transport encoding, not text seen by the model.
    tokens += 1600 * len(message.get("images", []))

    # Tool call input/output
    if "input" in message:
        input_str = json.dumps(message["input"]) if isinstance(message["input"], dict) else str(message["input"])
        tokens += estimate_tokens(input_str)

    return tokens


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    """Estimate total tokens for a list of messages."""
    return sum(estimate_message_tokens(msg) for msg in messages)
