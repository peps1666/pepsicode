from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypedDict


class ProviderThinkingBlock(TypedDict):
    type: Literal["thinking", "redacted_thinking"]


class ChatMessage(TypedDict, total=False):
    turnStatus: str
    role: Literal[
        "system",
        "user",
        "assistant",
        "assistant_progress",
        "assistant_thinking",
        "assistant_tool_call",
        "tool_result",
    ]
    content: str
    images: list[dict[str, str]]
    displayContent: str
    commandPath: str
    entryId: str
    internal: bool
    blocks: list[ProviderThinkingBlock]
    thinkingMeta: list[dict[str, Any]]
    toolUseId: str
    toolName: str
    input: Any
    isError: bool
    awaitingUser: bool
    startedAt: int
    durationMs: int
    toolStatus: str
    exitCode: int | None
    activityKind: str
    retry: dict[str, Any]
    verification: dict[str, Any]
    task: dict[str, Any]
    source: dict[str, Any]
    _prompt_format: int
    _prompt_profile: str
    finishReason: str


class ToolCall(TypedDict):
    id: str
    toolName: str
    input: Any


@dataclass(slots=True)
class StepDiagnostics:
    stopReason: str | None = None
    blockTypes: list[str] = field(default_factory=list)
    ignoredBlockTypes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class AgentStep:
    type: Literal["assistant", "tool_calls"]
    content: str = ""
    kind: Literal["final", "progress"] | None = None
    calls: list[ToolCall] = field(default_factory=list)
    contentKind: Literal["progress"] | None = None
    thinkingBlocks: list[ProviderThinkingBlock] = field(default_factory=list)
    thinkingMeta: list[dict[str, Any]] = field(default_factory=list)
    diagnostics: StepDiagnostics | None = None


@dataclass(slots=True)
class StreamToken:
    type: Literal["text", "tool_use", "thinking", "usage", "done", "retry"]
    content: str = ""
    tool_name: str | None = None
    tool_id: str | None = None
    tool_input_partial: str = ""
    usage: dict[str, int] | None = None
    thinking_block: dict[str, Any] | None = None
    retry: dict[str, Any] | None = None
    stop_reason: str | None = None


class ModelAdapter(Protocol):
    def next(self, messages: list[ChatMessage]) -> AgentStep: ...
    def next_stream(self, messages: list[ChatMessage]) -> Generator[StreamToken, None, None]: ...
