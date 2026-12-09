"""Shared tool data types with no execution or registry dependencies."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ToolCapability(str, Enum):
    """Tool capability flags."""

    READ_ONLY = "read_only"
    SESSION_METADATA = "session_metadata"
    DESTRUCTIVE = "destructive"
    CONCURRENCY_SAFE = "concurrency_safe"
    REQUIRES_PERMISSION = "requires_permission"


@dataclass(slots=True)
class BackgroundTaskResult:
    taskId: str
    type: str
    command: str
    pid: int
    status: str
    startedAt: int


class ToolStatus(str, Enum):
    SUCCEEDED = "succeeded"
    COMPLETED = "completed"
    FAILED = "failed"
    ERROR = "error"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    UNKNOWN = "unknown"
    RUNNING = "running"
    AWAITING_USER = "awaiting_user"


@dataclass(slots=True)
class ToolResult:
    ok: bool
    output: str
    backgroundTask: BackgroundTaskResult | None = None
    awaitUser: bool = False
    status: ToolStatus | None = None
    exit_code: int | None = None
    execution_id: str | None = field(default=None, compare=False)
    details: dict[str, Any] | None = field(default=None, compare=False)

    def __post_init__(self):
        if self.status is not None:
            self.status = ToolStatus(self.status)


@dataclass(slots=True)
class ToolContext:
    cwd: str
    permissions: Any | None = None
    hooks: Any | None = None
    tool_use_id: str = ""
    call_index: int = 0
    agent_scope: str = "main"
    suppress_hooks: bool = False
    cancellation_event: Any | None = None
    environment: dict[str, str] | None = None
    command_is_argv: bool = False
    # Session memory manager, when the caller has one.  save_memory writes
    # through this instance so the next system prompt sees the new entry.
    memory: Any | None = None
    execution: Any | None = None
    external_grant: tuple[str, str] | None = None
    effect_state: str = "none"
    control: dict = field(default_factory=dict)
    for_verification: bool = False
    registry: Any | None = None
