"""Project public thinking deltas without exposing signed provider metadata."""

import time
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from pepsicode.core.thinking_stats import estimate_tokens
from pepsicode.types import StreamToken


class ThinkingStream:
    def __init__(self, emit: Callable[[str, dict[str, Any]], Any]) -> None:
        self.emit = emit
        self.active_id: str | None = None
        self._started_at: float | None = None
        self._started_wall_ms: int | None = None
        self._buffer: list[str] = []

    def consume(self, token: StreamToken) -> None:
        if token.type == "thinking":
            if token.content:
                if self.active_id is None:
                    self.active_id = uuid4().hex
                    self._started_at = time.monotonic()
                    self._started_wall_ms = int(time.time() * 1000)
                    self._buffer = []
                    self.emit("thinking/start", {"id": self.active_id, "startedAt": self._started_wall_ms})
                self._buffer.append(token.content)
                self.emit("thinking/delta", {"id": self.active_id, "text": token.content})
            if token.thinking_block is not None:
                self.finish()
        elif token.type in {"text", "tool_use", "done"}:
            self.finish()

    def finish(self, status: str = "completed") -> None:
        if self.active_id is not None:
            payload: dict[str, Any] = {"id": self.active_id, "status": status}
            if self._started_at is not None:
                payload["durationMs"] = max(0, int(round((time.monotonic() - self._started_at) * 1000)))
            est = estimate_tokens("".join(self._buffer))
            if est > 0:
                payload["estimatedTokens"] = est
            self.emit("thinking/end", payload)
            self.active_id = None
            self._started_at = None
            self._started_wall_ms = None
            self._buffer = []
