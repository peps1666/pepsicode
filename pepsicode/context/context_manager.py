"""Context window management for LLM conversations.

Tracks token usage, estimates context window consumption, and provides
auto-compaction to prevent context overflow in long conversations.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from pepsicode.config import PEPSI_CODE_DIR
from pepsicode.context.context_artifacts import ARTIFACT_REFERENCE_PATTERN
from pepsicode.context.summarization import SUMMARY_INPUT_TOKENS, SummaryError, summarize_transcript

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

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

# Auto-compaction threshold
AUTOCOMPACT_THRESHOLD = 0.88

# Estimated tokens per character (rough average for English/Code)
CHARS_PER_TOKEN = 4.0

# Minimum messages to keep after compaction
MIN_MESSAGES_TO_KEEP = 10

# System prompt is always kept (counts as 1 message)
SYSTEM_PROMPT_RESERVED = 1
COMPACT_TARGET_RATIO = 0.70
MINIMUM_COMPACTION_REDUCTION_RATIO = 0.20
PROTECTED_RECENT_GROUPS = 3
MAX_COMPACTION_ATTEMPTS = 3
MAX_ROLLING_SUMMARY_CHARS = 6_000
MAX_ROLLING_ARTIFACT_IDS = 50
MAX_MODIFIED_FILES = 64
_PROJECTION_KINDS = frozenset({"agent-instructions-projection", "session-context-projection", "task-policy-projection"})
_FILE_MUTATORS = frozenset(
    {
        "write_file",
        "edit_file",
        "patch_file",
        "modify_file",
        "multi_edit",
        "notebook_edit",
        "delete_file",
        "rename_symbol",
        "apply_patch",
    }
)
_CHECK_COMMANDS = frozenset({"pytest", "ruff", "mypy", "pyright", "unittest", "vitest", "jest", "tsc"})
_TEST_COMMANDS = frozenset({"npm", "pnpm", "yarn", "cargo", "go"})


def _verification_command(arguments: dict[str, Any]) -> str:
    from pepsicode.tools.run_command import split_command_line

    command, args = arguments.get("command"), arguments.get("args")
    if not isinstance(command, str):
        return ""
    try:
        argv = [command, *map(str, args)] if isinstance(args, list) and args else split_command_line(command)
    except ValueError:
        return ""
    if not argv:
        return ""

    def executable(value: str) -> str:
        name = re.split(r"[/\\]", value.strip("\"'"))[-1].lower()
        return re.sub(r"\.(exe|cmd|bat)$", "", name)

    name = executable(argv[0])
    rest = list(argv[1:])
    if re.fullmatch(r"python(?:\d+(?:\.\d+)?)?|py", name):
        while rest and rest[0].startswith("-") and rest[0] != "-m":
            flag = rest.pop(0)
            if flag in {"-W", "-X"} and rest:
                rest.pop(0)
            elif flag == "-c":
                rest.clear()
        if rest[:1] == ["-m"]:
            rest = rest[1:]
            name = executable(rest.pop(0)) if rest else ""
    elif name in {"npx", "uv", "poetry", "pipenv"}:
        if rest[:1] in (["run"], ["exec"]):
            rest = rest[1:]
        name = executable(rest.pop(0)) if rest else ""
    if name in _CHECK_COMMANDS or name in _TEST_COMMANDS and rest[:1] == ["test"]:
        return " ".join(argv)[:400]
    if name in {"npm", "pnpm", "yarn"} and rest[:2] == ["run", "test"]:
        return " ".join(argv)[:400]
    return ""


# ---------------------------------------------------------------------------
# Token estimation
# ---------------------------------------------------------------------------

import re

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


# ---------------------------------------------------------------------------
# Summarization helpers (context-compression layers 2/3)
# ---------------------------------------------------------------------------

# Matches file paths like src/auth.py, tests\test_x.py, package/module.ts
_PATH_PATTERN = re.compile(r"[\w./\\-]+\.[A-Za-z0-9]{1,5}\b")
_ERROR_PATTERN = re.compile(r"(error|exception|failed|traceback|denied)", re.IGNORECASE)


def _message_text(message: dict[str, Any]) -> str:
    content = message.get("content", "")
    if isinstance(content, str) and content:
        return content
    if "input" in message:
        return json.dumps(message.get("input"))
    return content if isinstance(content, str) else ""


def _render_messages_for_summary(messages: list[dict[str, Any]]) -> str:
    """Render complete messages; token chunking happens after serialization."""
    parts: list[str] = []
    for m in messages:
        role = m.get("role", "")
        if role == "assistant_tool_call":
            parts.append(f"[tool_call {m.get('toolName')}] {json.dumps(m.get('input'), ensure_ascii=False)}")
        elif role == "tool_result":
            parts.append(f"[tool_result {m.get('toolName')}] {str(m.get('content', ''))}")
        else:
            parts.append(f"[{role}] {_message_text(m)}")
    return "\n".join(parts)


def _heuristic_summary(messages: list[dict[str, Any]]) -> str:
    """Regex fallback: extract file paths, tools used, and error lines."""
    files: list[str] = []
    tools_used: list[str] = []
    errors: deque[str] = deque(maxlen=5)
    seen_files: set[str] = set()
    for m in messages:
        role = m.get("role", "")
        if role == "assistant_tool_call":
            name = m.get("toolName")
            if name and name not in tools_used:
                tools_used.append(name)
        text = _message_text(m)
        for path in _PATH_PATTERN.findall(text):
            if path not in seen_files:
                seen_files.add(path)
                files.append(path)
        for line in text.splitlines():
            if _ERROR_PATTERN.search(line):
                errors.append(line.strip()[:160])
    lines: list[str] = []
    if files:
        lines.append("- Files referenced: " + ", ".join(files[:15]))
    if tools_used:
        lines.append("- Tools used: " + ", ".join(tools_used[:15]))
    if errors:
        lines.append("- Notable errors/warnings:")
        lines.extend(f"  - {e}" for e in errors)
    return "\n".join(lines)


def _merge_rolling_summary(previous: str, current: str) -> str:
    files, tools, errors, other = [], [], [], []
    for part in (previous, current):
        in_errors = False
        for line in part.splitlines():
            if line.startswith("- Files referenced: "):
                files.extend(line.removeprefix("- Files referenced: ").split(", "))
            elif line.startswith("- Tools used: "):
                tools.extend(line.removeprefix("- Tools used: ").split(", "))
            elif line == "- Notable errors/warnings:":
                in_errors = True
                continue
            elif in_errors and line.startswith("  - "):
                errors.append(line[4:])
                continue
            elif line.strip():
                other.append(line)
            in_errors = False

    def section(heading: str, items: list[str], separator: str, budget: int) -> str:
        entries = []
        remaining = budget - len(heading)
        for item in dict.fromkeys(items):
            space = len(separator) if entries else 0
            if len(item) + space <= remaining:
                entries.append(item)
                remaining -= len(item) + space
        return heading + separator.join(entries) if entries else ""

    # Reserve space for recent errors even if earlier checkpoints reference many files.
    # For old model-produced checkpoints, carry forward a bounded excerpt of other facts.
    other_text = "\n".join(other)[: MAX_ROLLING_SUMMARY_CHARS // 6]
    budget = MAX_ROLLING_SUMMARY_CHARS - len(other_text) - 3
    file_text = section("- Files referenced: ", files, ", ", budget // 2)
    tool_text = section("- Tools used: ", tools, ", ", budget // 8)
    error_text = section(
        "- Notable errors/warnings:\n  - ",
        list(reversed(errors)),
        "\n  - ",
        budget - len(file_text) - len(tool_text),
    )
    # Store errors in chronological order so the newest entries keep priority at the next merge.
    if error_text:
        heading, *entries = error_text.splitlines()
        error_text = "\n".join([heading, *reversed(entries)])
    return "\n".join(part for part in (other_text, file_text, tool_text, error_text) if part)


def _render_orchestration_recovery() -> str:
    from pepsicode.core.session_tree import current_session

    session = current_session()
    control = getattr(session, "task_control", None) if session is not None else None
    if not isinstance(control, dict):
        return ""
    orch = control.get("orchestration") or {}
    task = control.get("task") or {}
    work = orch.get("work") or []
    integrations = orch.get("integrations") or {}
    deliveries = orch.get("deliveries") or {}
    if not (work or integrations or deliveries):
        return ""
    lines = ["Orchestration evidence:"]
    if task.get("id"):
        lines.append(f"- Task: {task['id']} (revision={task.get('revision')}, status={task.get('status')})")
    for row in work[-8:]:
        summary = str(row.get("summary") or "").splitlines()[0][:240] if row.get("summary") else ""
        detail = f" — {summary}" if summary else ""
        lines.append(
            f"- Work {row.get('work_key')} (work_id={row.get('work_id')}, "
            f"attempt_id={row.get('attempt_id')}, state={row.get('state')}){detail}"
        )
    for int_id, rec in list(integrations.items())[-4:]:
        valid = (rec.get("acceptance") or {}).get("valid")
        lines.append(
            f"- Integration {int_id}: state={rec.get('state')}, "
            f"head_sha={str(rec.get('head_sha') or '')[:12]}, acceptance_valid={valid}"
        )
    for del_id, rec in list(deliveries.items())[-4:]:
        lines.append(
            f"- Delivery {del_id}: integration_id={rec.get('integration_id')}, "
            f"status={rec.get('status')}, head_sha={str(rec.get('head_sha') or '')[:12]}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Context tracking
# ---------------------------------------------------------------------------


@dataclass
class ContextStats:
    """Current context window statistics."""

    total_tokens: int = 0
    context_window: int = 0
    usage_percentage: float = 0.0
    messages_count: int = 0
    system_tokens: int = 0
    conversation_tokens: int = 0
    tool_calls_count: int = 0
    is_near_limit: bool = False
    should_compact: bool = False


@dataclass(slots=True)
class RecentFile:
    path: str
    operation: str
    content_hash: str | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "operation": self.operation,
            "content_hash": self.content_hash,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RecentFile:
        return cls(
            path=str(data.get("path", "")),
            operation=str(data.get("operation", "read")),
            content_hash=data.get("content_hash"),
            reason=str(data.get("reason", "")),
        )


@dataclass(slots=True)
class RecoveryState:
    recent_files: list[RecentFile] = field(default_factory=list)
    active_skills: list[str] = field(default_factory=list)
    active_plan_path: str | None = None
    permission_mode: str = "default"
    current_tasks: list[str] = field(default_factory=list)
    last_verification: str | None = None
    workspace: str = ""
    modified_files: list[str] = field(default_factory=list)

    def remember_file(self, path: str, operation: str, reason: str = "") -> None:
        candidate = path.strip()[:500]
        if not candidate:
            return
        self.recent_files = [item for item in self.recent_files if item.path != candidate]
        self.recent_files.append(RecentFile(path=candidate, operation=operation, reason=reason))
        self.recent_files = self.recent_files[-12:]

    def remember_modified_file(self, path: str) -> None:
        candidate = path.strip()[:500]
        if candidate and candidate not in self.modified_files:
            self.modified_files.append(candidate)
            self.modified_files = self.modified_files[-MAX_MODIFIED_FILES:]

    def render(self) -> str:
        lines = ["Recovered working state:"]
        if self.workspace:
            lines.append(f"- Workspace: {self.workspace}")
        lines.append(f"- Permission mode: {self.permission_mode}")
        if self.active_plan_path:
            lines.append(f"- Active plan: {self.active_plan_path}")
        if self.active_skills:
            lines.append("- Active skills: " + ", ".join(item[:100] for item in self.active_skills[-8:]))
        if self.recent_files:
            lines.append("- Recent files:")
            lines.extend(f"  - {item.path[:500]} ({item.operation[:40]})" for item in self.recent_files[-8:])
        if self.modified_files:
            lines.append("- Modified files:")
            lines.extend(f"  - {path}" for path in self.modified_files)
        if self.current_tasks:
            lines.append("- Current tasks:")
            lines.extend(f"  - {task[:500]}" for task in self.current_tasks[-8:])
        if self.last_verification:
            lines.append(f"- Last verification: {self.last_verification[:500]}")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "recent_files": [item.to_dict() for item in self.recent_files],
            "active_skills": list(self.active_skills),
            "active_plan_path": self.active_plan_path,
            "permission_mode": self.permission_mode,
            "current_tasks": list(self.current_tasks),
            "last_verification": self.last_verification,
            "workspace": self.workspace,
            "modified_files": list(self.modified_files),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> RecoveryState:
        data = data or {}
        state = cls(
            recent_files=[
                RecentFile.from_dict(item) for item in data.get("recent_files", []) if isinstance(item, dict)
            ],
            active_skills=[str(item) for item in data.get("active_skills", [])],
            active_plan_path=data.get("active_plan_path"),
            permission_mode=str(data.get("permission_mode", "default")),
            current_tasks=[str(item) for item in data.get("current_tasks", [])],
            last_verification=data.get("last_verification"),
            workspace=str(data.get("workspace", "")),
        )
        for path in data.get("modified_files", []):
            if isinstance(path, str):
                state.remember_modified_file(path)
        return state


@dataclass(slots=True)
class CompactBoundary:
    version: int
    summary: str
    compacted_message_count: int
    before_tokens: int
    after_tokens: int
    protected_tail_count: int
    artifact_ids: list[str]
    created_at: float
    summary_method: str = "legacy"
    summary_calls: int = 0
    summary_chunks: int = 0
    warning: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "summary": self.summary,
            "compacted_message_count": self.compacted_message_count,
            "before_tokens": self.before_tokens,
            "after_tokens": self.after_tokens,
            "protected_tail_count": self.protected_tail_count,
            "artifact_ids": list(self.artifact_ids),
            "created_at": self.created_at,
            "summary_method": self.summary_method,
            "summary_calls": self.summary_calls,
            "summary_chunks": self.summary_chunks,
            "warning": self.warning,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CompactBoundary:
        return cls(
            version=int(data.get("version", 1)),
            summary=str(data.get("summary", "")),
            compacted_message_count=int(data.get("compacted_message_count", 0)),
            before_tokens=int(data.get("before_tokens", 0)),
            after_tokens=int(data.get("after_tokens", 0)),
            protected_tail_count=int(data.get("protected_tail_count", 0)),
            artifact_ids=[str(item) for item in data.get("artifact_ids", [])],
            created_at=float(data.get("created_at", 0.0)),
            summary_method=str(data.get("summary_method", "legacy")),
            summary_calls=int(data.get("summary_calls", 0)),
            summary_chunks=int(data.get("summary_chunks", 0)),
            warning=str(data.get("warning", "")),
        )


@dataclass(slots=True)
class CompactCircuitBreaker:
    attempts: int = 0
    last_fingerprint: str = ""
    last_before_tokens: int = 0
    last_after_tokens: int = 0
    max_attempts: int = MAX_COMPACTION_ATTEMPTS
    minimum_reduction_ratio: float = MINIMUM_COMPACTION_REDUCTION_RATIO
    blocked_reason: str = ""

    def can_attempt(self, fingerprint: str) -> bool:
        if self.attempts >= self.max_attempts:
            self.blocked_reason = "maximum consecutive compaction attempts reached"
            return False
        if self.last_fingerprint == fingerprint and self.attempts > 0:
            self.blocked_reason = "the context is unchanged since the previous compaction attempt"
            return False
        self.blocked_reason = ""
        return True

    def record(self, *, fingerprint: str, before_tokens: int, after_tokens: int, accepted: bool) -> None:
        self.last_fingerprint = fingerprint
        self.last_before_tokens = before_tokens
        self.last_after_tokens = after_tokens
        self.attempts = 0 if accepted else self.attempts + 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempts": self.attempts,
            "last_fingerprint": self.last_fingerprint,
            "last_before_tokens": self.last_before_tokens,
            "last_after_tokens": self.last_after_tokens,
            "max_attempts": self.max_attempts,
            "minimum_reduction_ratio": self.minimum_reduction_ratio,
            "blocked_reason": self.blocked_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> CompactCircuitBreaker:
        data = data or {}
        return cls(
            attempts=int(data.get("attempts", 0)),
            last_fingerprint=str(data.get("last_fingerprint", "")),
            last_before_tokens=int(data.get("last_before_tokens", 0)),
            last_after_tokens=int(data.get("last_after_tokens", 0)),
            max_attempts=int(data.get("max_attempts", MAX_COMPACTION_ATTEMPTS)),
            minimum_reduction_ratio=float(data.get("minimum_reduction_ratio", MINIMUM_COMPACTION_REDUCTION_RATIO)),
            blocked_reason=str(data.get("blocked_reason", "")),
        )


def context_fingerprint(messages: list[dict[str, Any]]) -> str:
    payload = json.dumps(messages, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _group_atomic_messages(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group multi-tool batches and their thinking/progress prefix atomically."""
    groups: list[list[dict[str, Any]]] = []
    prefix: list[dict[str, Any]] = []
    index = 0
    while index < len(messages):
        message = messages[index]
        role = message.get("role")
        if role in {"assistant_thinking", "assistant_progress"}:
            prefix.append(message)
            index += 1
            continue
        if role == "assistant_tool_call":
            batch = list(prefix)
            prefix.clear()
            call_ids: set[str] = set()
            while index < len(messages) and messages[index].get("role") == "assistant_tool_call":
                call = messages[index]
                batch.append(call)
                if call.get("toolUseId"):
                    call_ids.add(str(call.get("toolUseId")))
                index += 1
            while index < len(messages) and messages[index].get("role") == "tool_result":
                result = messages[index]
                if call_ids and str(result.get("toolUseId")) not in call_ids:
                    break
                batch.append(result)
                index += 1
            groups.append(batch)
            continue
        group = list(prefix)
        prefix.clear()
        group.append(message)
        groups.append(group)
        index += 1
    if prefix:
        groups.append(prefix)
    return groups


def validate_tool_pairs(messages: list[dict[str, Any]]) -> list[str]:
    call_ids = {str(m.get("toolUseId")) for m in messages if m.get("role") == "assistant_tool_call"}
    result_ids = {str(m.get("toolUseId")) for m in messages if m.get("role") == "tool_result"}
    issues = [f"tool call without result: {item}" for item in sorted(call_ids - result_ids)]
    issues.extend(f"tool result without call: {item}" for item in sorted(result_ids - call_ids))
    return issues


def _projection_kind(message: dict[str, Any]) -> str:
    source = message.get("source")
    if message.get("role") == "user" and message.get("internal") and isinstance(source, dict):
        kind = source.get("kind")
        if isinstance(kind, str) and kind in _PROJECTION_KINDS:
            return kind
    return ""


@dataclass
class ContextManager:
    """Manages context window tracking and auto-compaction."""

    model: str = "default"
    context_window: int = 0
    messages: list[dict[str, Any]] = field(default_factory=list)
    context_window_is_estimate: bool = False
    output_reserve: int = 0
    compaction_history: list[dict[str, Any]] = field(default_factory=list)
    compact_boundaries: list[CompactBoundary] = field(default_factory=list)
    recovery_state: RecoveryState = field(default_factory=RecoveryState)
    circuit_breaker: CompactCircuitBreaker = field(default_factory=CompactCircuitBreaker)
    protected_recent_groups: int = PROTECTED_RECENT_GROUPS
    last_compaction_changed: bool = False
    last_compaction_error: str = ""
    # Real token counts reported by the provider's API (preferred over the
    # char-heuristic estimate when available).
    actual_input_tokens: int = 0
    actual_output_tokens: int = 0
    # Optional callback used by compact_messages to LLM-summarize old turns.
    # Signature: (transcript_chunk) -> summary_text. None -> marked extractive checkpoint.
    summarizer: Any = None

    def __post_init__(self):
        if self.context_window == 0:
            self.context_window = DEFAULT_CONTEXT_WINDOWS.get(self.model, DEFAULT_CONTEXT_WINDOWS["default"])
            self.context_window_is_estimate = self.model not in DEFAULT_CONTEXT_WINDOWS

    def update_usage(self, input_tokens: int, output_tokens: int) -> None:
        """Record real token usage reported by the API for the latest call."""
        if input_tokens > 0:
            self.actual_input_tokens = input_tokens
        if output_tokens > 0:
            self.actual_output_tokens = output_tokens

    def select_branch(self, messages: list[dict[str, Any]], workspace: str, permissions: Any = None) -> None:
        """Start tracking a different route without carrying over its old summary."""
        self.messages = list(messages)
        self.compaction_history.clear()
        self.compact_boundaries.clear()
        self.recovery_state = RecoveryState()
        self.circuit_breaker = CompactCircuitBreaker(
            max_attempts=self.circuit_breaker.max_attempts,
            minimum_reduction_ratio=self.circuit_breaker.minimum_reduction_ratio,
        )
        self.last_compaction_changed = False
        self.last_compaction_error = ""
        self.actual_input_tokens = 0
        self.actual_output_tokens = 0
        self.update_runtime_state(workspace, permissions)

    def _summarize_dropped(self, dropped: list[dict[str, Any]], previous: str = "") -> tuple[str, int, int]:
        if self.summarizer is None:
            return _merge_rolling_summary(previous, _heuristic_summary(dropped)), 0, 0
        input_budget = SUMMARY_INPUT_TOKENS
        if self.context_window >= 16_000:
            input_budget = max(input_budget, min(48_000, int(self.context_window * 0.4)))
        result = summarize_transcript(
            _render_messages_for_summary(dropped),
            previous=previous,
            summarize=self.summarizer,
            estimate=estimate_tokens,
            max_chars=MAX_ROLLING_SUMMARY_CHARS,
            input_budget=input_budget,
        )
        return result.text, result.calls, result.chunks

    def update_model(self, model: str) -> None:
        """Update model and adjust context window."""
        self.model = model
        self.context_window = DEFAULT_CONTEXT_WINDOWS.get(model, DEFAULT_CONTEXT_WINDOWS["default"])
        self.context_window_is_estimate = model not in DEFAULT_CONTEXT_WINDOWS
        self.actual_input_tokens = 0
        self.actual_output_tokens = 0

    def add_message(self, message: dict[str, Any]) -> None:
        """Add a message and update tracking."""
        self.messages.append(message)

    def update_runtime_state(self, workspace: str, permissions: Any | None = None) -> None:
        """Capture the small amount of runtime state needed after compaction."""
        self.recovery_state.workspace = workspace
        if permissions is None:
            return
        mode = getattr(permissions, "mode", None)
        self.recovery_state.permission_mode = str(getattr(mode, "value", mode or "default"))
        self.recovery_state.active_plan_path = (
            getattr(permissions, "plan_file_path", None) if bool(getattr(permissions, "is_plan_mode", False)) else None
        )

    def observe_tool_result(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        output: str,
        ok: bool,
        *,
        status: str | None = None,
    ) -> None:
        """Update durable recovery hints from a completed tool call."""
        if tool_name in _FILE_MUTATORS | {
            "read_file",
            "code_intelligence",
            "grep_files",
            "grep",
            "glob",
        }:
            path = arguments.get("path") or arguments.get("file_path")
            paths = [path] if isinstance(path, str) else []
            if tool_name == "multi_edit":
                changes = arguments.get("changes")
                if isinstance(changes, list):
                    paths.extend(
                        change["file"]
                        for change in changes
                        if isinstance(change, dict) and isinstance(change.get("file"), str)
                    )
            if tool_name == "rename_symbol" and ok:
                try:
                    result = json.loads(output)
                except ValueError:
                    result = None
                if isinstance(result, dict) and isinstance(result.get("changed_files"), list):
                    paths = [item for item in result["changed_files"] if isinstance(item, str)]
            for path in paths:
                operation = "error" if not ok else tool_name.removesuffix("_file")
                self.recovery_state.remember_file(path, operation)
                if ok and tool_name in _FILE_MUTATORS and not arguments.get("dry_run"):
                    self.recovery_state.remember_modified_file(path)
        elif tool_name == "load_skill" and ok:
            name = arguments.get("name")
            if isinstance(name, str) and name.strip():
                skills = [item for item in self.recovery_state.active_skills if item != name.strip()]
                skills.append(name.strip()[:100])
                self.recovery_state.active_skills = skills[-8:]
        elif tool_name == "todo_write" and ok:
            todos = arguments.get("todos")
            if isinstance(todos, list):
                self.recovery_state.current_tasks = [
                    str(item.get("content"))[:500]
                    for item in todos
                    if isinstance(item, dict) and item.get("status", "pending") != "completed" and item.get("content")
                ][-8:]
        elif tool_name in {"test_runner", "run_with_debug"}:
            status = "passed" if ok else "failed"
            first_line = next((line.strip() for line in output.splitlines() if line.strip()), "")
            self.recovery_state.last_verification = f"{tool_name} {status}: {first_line}"[:500]
        elif tool_name == "run_command":
            command = _verification_command(arguments)
            if command and status not in {"blocked", "cancelled", "running", "unknown"}:
                outcome = "passed" if ok else "failed"
                first_line = next((line.strip() for line in output.splitlines() if line.strip()), "")
                self.recovery_state.last_verification = f"run_command {outcome} ({command}): {first_line}"[:500]
        elif tool_name in {"task_dispatch", "task_retry"} and ok:
            work_key = arguments.get("work_key") or arguments.get("attempt_id") or "work"
            first_line = next((line.strip() for line in output.splitlines() if line.strip()), "")
            entry = f"{tool_name}({work_key}): {first_line}"[:500]
            tasks = [t for t in self.recovery_state.current_tasks if t != entry]
            tasks.append(entry)
            self.recovery_state.current_tasks = tasks[-8:]
        elif tool_name in {"task_integrate", "task_deliver"}:
            status = "passed" if ok else "failed"
            first_line = next((line.strip() for line in output.splitlines() if line.strip()), "")
            self.recovery_state.last_verification = f"{tool_name} {status}: {first_line}"[:500]

    def get_stats(self) -> ContextStats:
        """Calculate current context statistics."""
        if not self.messages:
            return ContextStats(
                context_window=self.context_window,
            )

        # Count tokens
        system_tokens = 0
        conversation_tokens = 0
        tool_calls = 0

        for msg in self.messages:
            msg_tokens = estimate_message_tokens(msg)
            if msg.get("role") == "system":
                system_tokens += msg_tokens
            else:
                conversation_tokens += msg_tokens

            if msg.get("role") == "assistant_tool_call":
                tool_calls += 1

        total_tokens = system_tokens + conversation_tokens
        # Prefer the provider's real input-token count when we have one - it
        # reflects exactly what the model saw last call, including tool schemas
        # the heuristic ignores.
        if self.actual_input_tokens > 0:
            total_tokens = max(total_tokens, self.actual_input_tokens + self.actual_output_tokens)
        usage_pct = (total_tokens / self.context_window * 100) if self.context_window > 0 else 0

        is_near_limit = usage_pct >= 80  # Warning at 80%
        should_compact = total_tokens >= self.compaction_ceiling()

        return ContextStats(
            total_tokens=total_tokens,
            context_window=self.context_window,
            usage_percentage=usage_pct,
            messages_count=len(self.messages),
            system_tokens=system_tokens,
            conversation_tokens=conversation_tokens,
            tool_calls_count=tool_calls,
            is_near_limit=is_near_limit,
            should_compact=should_compact,
        )

    def compaction_ceiling(self) -> int:
        """Leave bounded room for output and estimation error, even mid-turn."""
        reserve = min(self.output_reserve, self.context_window // 4)
        if self.context_window >= 32_000:
            reserve = max(reserve, min(16_384, int(self.context_window * 0.12)))
        if reserve <= 0:
            return int(self.context_window * AUTOCOMPACT_THRESHOLD)
        return min(int(self.context_window * AUTOCOMPACT_THRESHOLD), int(self.context_window * 0.99) - reserve)

    def should_auto_compact(self) -> bool:
        """Check if auto-compaction should trigger."""
        stats = self.get_stats()
        return stats.should_compact

    def compact_messages(self, force: bool = False) -> list[dict[str, Any]]:
        """Compact old atomic turns while protecting recent working state."""
        self.last_compaction_changed = False
        self.last_compaction_error = ""
        stats = self.get_stats()
        if not force and not stats.should_compact:
            return self.messages

        fingerprint = context_fingerprint(self.messages)
        before_estimated = estimate_messages_tokens(self.messages)
        if not self.circuit_breaker.can_attempt(fingerprint):
            self.last_compaction_error = self.circuit_breaker.blocked_reason
            return self.messages

        target_tokens = min(int(self.context_window * COMPACT_TARGET_RATIO), int(self.compaction_ceiling() * 0.8))
        system_messages = [m for m in self.messages if m.get("role") == "system" and not m.get("_compaction_marker")]
        prior_markers = [m for m in self.messages if m.get("role") == "system" and m.get("_compaction_marker")]
        seen_projections = set()
        retained_messages = []
        expired_projections = 0
        for message in reversed(self.messages):
            kind = _projection_kind(message)
            if kind and kind in seen_projections:
                expired_projections += 1
                continue
            if kind:
                seen_projections.add(kind)
            retained_messages.append(message)
        retained_messages.reverse()
        groups = _group_atomic_messages([m for m in retained_messages if m.get("role") != "system"])
        protected_group_count = min(max(0, self.protected_recent_groups), len(groups))
        droppable_count = len(groups) - protected_group_count
        retained_count = sum(map(len, groups))
        retained_tokens = estimate_messages_tokens(system_messages) + sum(map(estimate_messages_tokens, groups))
        kept_projections = []
        dropped: list[dict[str, Any]] = []
        cutoff = 0
        while cutoff < droppable_count and retained_tokens > target_tokens:
            first_group = groups[cutoff]
            to_drop = [message for message in first_group if not _projection_kind(message)]
            if retained_count - len(to_drop) < MIN_MESSAGES_TO_KEEP:
                break
            kept_projections.extend(message for message in first_group if _projection_kind(message))
            dropped.extend(to_drop)
            retained_count -= len(to_drop)
            retained_tokens -= estimate_messages_tokens(to_drop)
            cutoff += 1
        groups = groups[cutoff:]

        filtered = kept_projections + [message for group in groups for message in group]
        call_ids = {str(m.get("toolUseId")) for m in filtered if m.get("role") == "assistant_tool_call"}
        result_ids = {str(m.get("toolUseId")) for m in filtered if m.get("role") == "tool_result"}
        repaired: list[dict[str, Any]] = []
        for message in filtered:
            role = message.get("role")
            tool_use_id = str(message.get("toolUseId"))
            if (
                role == "tool_result"
                and tool_use_id not in call_ids
                or role == "assistant_tool_call"
                and tool_use_id not in result_ids
            ):
                dropped.append(message)
            else:
                repaired.append(message)
        filtered = repaired

        if not dropped:
            if expired_projections and not validate_tool_pairs(retained_messages):
                self._accept_compaction(
                    retained_messages, stats, fingerprint, before_estimated, "projection-pruning", 0
                )
                return self.messages
            self.last_compaction_error = "no eligible atomic message groups could be removed"
            self.circuit_breaker.record(
                fingerprint=fingerprint,
                before_tokens=before_estimated,
                after_tokens=before_estimated,
                accepted=False,
            )
            return self.messages

        previous_summary = self.compact_boundaries[-1].summary if self.compact_boundaries else ""
        if not previous_summary and prior_markers:
            previous_summary = _message_text(prior_markers[-1])
        try:
            summary_text, summary_calls, summary_chunks = self._summarize_dropped(dropped, previous_summary)
        except SummaryError as error:
            self.last_compaction_error = str(error)
            self.circuit_breaker.record(
                fingerprint=fingerprint, before_tokens=before_estimated, after_tokens=before_estimated, accepted=False
            )
            return self.messages
        warning = "" if self.summarizer is not None else "Extractive checkpoint only: semantic summarizer unavailable"
        current_artifact_ids = {
            artifact_id
            for message in dropped
            for artifact_id in ARTIFACT_REFERENCE_PATTERN.findall(_message_text(message))
        }
        previous_artifact_ids = set(self.compact_boundaries[-1].artifact_ids) if self.compact_boundaries else set()
        artifact_ids = sorted(previous_artifact_ids | current_artifact_ids)[-MAX_ROLLING_ARTIFACT_IDS:]
        protected_tail_count = (
            sum(len(group) for group in groups[-protected_group_count:]) if protected_group_count else 0
        )
        marker_body = (
            f"[Context compacted at {time.strftime('%H:%M:%S')}. "
            f"Previous {len(dropped)} messages summarized. "
            f"Token usage reduced from {stats.usage_percentage:.0f}% to "
            f"{estimate_messages_tokens(filtered) / self.context_window * 100:.0f}%]"
        )
        if summary_text:
            marker_body += "\n\nSummary of earlier work:\n" + summary_text
        if warning:
            marker_body += "\n\nWARNING: " + warning
        marker_body += "\n\n" + self.recovery_state.render()
        orch_recovery = _render_orchestration_recovery()
        if orch_recovery:
            marker_body += "\n\n" + orch_recovery
        if artifact_ids:
            marker_body += "\n- Recoverable context artifacts: " + ", ".join(artifact_ids)
        compaction_marker = {"role": "system", "content": marker_body, "_compaction_marker": True}
        compacted = system_messages + [compaction_marker] + filtered
        pairing_issues = validate_tool_pairs(compacted)
        after_estimated = estimate_messages_tokens(compacted)
        reduction_ratio = (before_estimated - after_estimated) / max(1, before_estimated)
        if pairing_issues or reduction_ratio < self.circuit_breaker.minimum_reduction_ratio:
            reason = (
                "; ".join(pairing_issues)
                if pairing_issues
                else f"estimated reduction {reduction_ratio:.1%} is below the safety threshold"
            )
            self.last_compaction_error = reason
            self.circuit_breaker.record(
                fingerprint=fingerprint,
                before_tokens=before_estimated,
                after_tokens=after_estimated,
                accepted=False,
            )
            return self.messages

        now = time.time()
        method = "model" if self.summarizer is not None else "extractive"
        boundary = CompactBoundary(
            version=1,
            summary=summary_text,
            compacted_message_count=len(dropped) + expired_projections,
            before_tokens=stats.total_tokens,
            after_tokens=after_estimated,
            protected_tail_count=protected_tail_count,
            artifact_ids=artifact_ids,
            created_at=now,
            summary_method=method,
            summary_calls=summary_calls,
            summary_chunks=summary_chunks,
            warning=warning,
        )
        self._accept_compaction(compacted, stats, fingerprint, before_estimated, method, summary_calls)
        self.compact_boundaries.append(boundary)
        self.compact_boundaries = self.compact_boundaries[-10:]
        return compacted

    def _accept_compaction(
        self,
        compacted: list[dict[str, Any]],
        stats: ContextStats,
        fingerprint: str,
        before_estimated: int,
        method: str,
        summary_calls: int,
    ) -> None:
        from pepsicode.execution.runtime import current_scope

        scope = current_scope()
        if scope:
            scope.record(
                "context/compacted",
                before=self.messages,
                after=compacted,
                summary_method=method,
                summary_calls=summary_calls,
            )
        after_estimated = estimate_messages_tokens(compacted)
        self.compaction_history.append(
            {
                "timestamp": time.time(),
                "before_tokens": stats.total_tokens,
                "after_tokens": after_estimated,
                "messages_removed": max(0, stats.messages_count - len(compacted)),
            }
        )
        self.messages = compacted
        self.actual_input_tokens = 0
        self.actual_output_tokens = 0
        self.last_compaction_changed = True
        self.circuit_breaker.record(
            fingerprint=fingerprint,
            before_tokens=before_estimated,
            after_tokens=after_estimated,
            accepted=True,
        )

    def get_context_summary(self) -> str:
        """Get a human-readable context usage summary."""
        stats = self.get_stats()

        if stats.messages_count == 0:
            return "Context: empty"

        status = "OK"
        if stats.is_near_limit:
            status = "WARN"
        if stats.should_compact:
            status = "FULL"

        summary = (
            f"Context: {status} {stats.usage_percentage:.0f}% "
            f"({stats.total_tokens:,}/{stats.context_window:,} tokens, "
            f"{stats.messages_count} msgs, {stats.tool_calls_count} tools)"
        )
        if self.last_compaction_error:
            summary += f"; compaction skipped: {self.last_compaction_error}"
        elif self.compact_boundaries and self.compact_boundaries[-1].warning:
            summary += "; " + self.compact_boundaries[-1].warning
        return summary

    def format_context_details(self) -> str:
        """Get detailed context information for /context command."""
        stats = self.get_stats()

        lines = [
            "Context Window Usage",
            "=" * 50,
            f"Model: {self.model}",
            f"Context window: {stats.context_window:,} tokens",
            "",
            f"Total tokens: {stats.total_tokens:,}",
            f"Usage: {stats.usage_percentage:.1f}%",
            f"Messages: {stats.messages_count}",
            f"Tool calls: {stats.tool_calls_count}",
            "",
        ]

        if stats.should_compact:
            lines.append("WARNING: Context is near capacity!")
            lines.append("Auto-compaction will trigger soon.")
            lines.append("")

        if self.compaction_history:
            lines.append("Compaction History:")
            for comp in self.compaction_history[-3:]:  # Last 3
                ts = time.strftime("%H:%M:%S", time.localtime(comp["timestamp"]))
                lines.append(
                    f"  {ts}: {comp['messages_removed']} messages removed, "
                    f"{comp['before_tokens']:,} -> {comp['after_tokens']:,} tokens"
                )

        if self.compact_boundaries:
            latest = self.compact_boundaries[-1]
            lines.append("")
            lines.append(
                f"Latest boundary: {latest.compacted_message_count} messages summarized, "
                f"{latest.protected_tail_count} recent messages protected, "
                f"{len(latest.artifact_ids)} artifact reference(s)"
            )
        if self.last_compaction_error:
            lines.append(f"Last compaction skipped: {self.last_compaction_error}")
        if self.compact_boundaries and self.compact_boundaries[-1].warning:
            lines.append(self.compact_boundaries[-1].warning)

        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def save_context_state(manager: ContextManager) -> None:
    """Save context manager state to disk."""
    state_path = PEPSI_CODE_DIR / "context_state.json"
    PEPSI_CODE_DIR.mkdir(parents=True, exist_ok=True)

    state = {
        "model": manager.model,
        "context_window": manager.context_window,
        "context_window_is_estimate": manager.context_window_is_estimate,
        "messages": manager.messages,
        "compaction_history": manager.compaction_history[-10:],  # Keep last 10
        "compact_boundaries": [item.to_dict() for item in manager.compact_boundaries[-10:]],
        "recovery_state": manager.recovery_state.to_dict(),
        "circuit_breaker": manager.circuit_breaker.to_dict(),
    }

    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=state_path.parent, suffix=".tmp", delete=False
        ) as stream:
            temporary = stream.name
            stream.write(json.dumps(state, indent=2, ensure_ascii=False))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, state_path)
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def load_context_state() -> ContextManager | None:
    """Load context manager state from disk."""
    state_path = PEPSI_CODE_DIR / "context_state.json"
    if not state_path.exists():
        return None

    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        return ContextManager(
            model=state.get("model", "default"),
            context_window=state.get("context_window", 0),
            context_window_is_estimate=state.get("context_window_is_estimate", True),
            messages=state.get("messages", []),
            compaction_history=state.get("compaction_history", []),
            compact_boundaries=[
                CompactBoundary.from_dict(item)
                for item in state.get("compact_boundaries", [])
                if isinstance(item, dict)
            ],
            recovery_state=RecoveryState.from_dict(state.get("recovery_state")),
            circuit_breaker=CompactCircuitBreaker.from_dict(state.get("circuit_breaker")),
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def clear_context_state() -> None:
    """Clear saved context state."""
    state_path = PEPSI_CODE_DIR / "context_state.json"
    if state_path.exists():
        state_path.unlink()
