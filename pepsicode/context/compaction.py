"""Compaction checkpoints, message grouping, and recovery rendering."""

from __future__ import annotations

import hashlib
import json
import re
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pepsicode.context.summarization import SUMMARY_INPUT_TOKENS, summarize_transcript
from pepsicode.context.tokens import estimate_messages_tokens, estimate_tokens

# Auto-compaction threshold
AUTOCOMPACT_THRESHOLD = 0.88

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
_PROJECTION_KINDS = frozenset({"agent-instructions-projection", "session-context-projection", "task-policy-projection"})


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
    files: list[str] = []
    tools: list[str] = []
    errors: list[str] = []
    other: list[str] = []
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
        entries: list[str] = []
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


RecoveryProvider = Callable[[], dict[str, Any] | None]


def _render_orchestration_recovery(recovery_provider: RecoveryProvider | None = None) -> str:
    control = recovery_provider() if recovery_provider is not None else None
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


def select_compaction_messages(
    messages: list[dict[str, Any]], target_tokens: int, protected_recent_groups: int
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    int,
    list[dict[str, Any]],
    int,
]:
    """Split a conversation into system messages, prior markers, retained and dropped turns, and tail size."""
    system_messages = [m for m in messages if m.get("role") == "system" and not m.get("_compaction_marker")]
    prior_markers = [m for m in messages if m.get("role") == "system" and m.get("_compaction_marker")]
    seen_projections: set[str] = set()
    retained_messages: list[dict[str, Any]] = []
    expired_projections = 0
    for message in reversed(messages):
        kind = _projection_kind(message)
        if kind and kind in seen_projections:
            expired_projections += 1
            continue
        if kind:
            seen_projections.add(kind)
        retained_messages.append(message)
    retained_messages.reverse()
    groups = _group_atomic_messages([m for m in retained_messages if m.get("role") != "system"])
    protected_group_count = min(max(0, protected_recent_groups), len(groups))
    droppable_count = len(groups) - protected_group_count
    retained_count = sum(map(len, groups))
    retained_tokens = estimate_messages_tokens(system_messages) + sum(map(estimate_messages_tokens, groups))
    kept_projections: list[dict[str, Any]] = []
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
    protected_tail_count = sum(len(group) for group in groups[-protected_group_count:]) if protected_group_count else 0
    return (
        system_messages,
        prior_markers,
        filtered,
        dropped,
        protected_tail_count,
        retained_messages,
        expired_projections,
    )


def summarize_dropped(
    dropped: list[dict[str, Any]],
    previous: str,
    summarizer: Callable[[str], str] | None,
    *,
    context_window: int = 0,
) -> tuple[str, int, int]:
    if summarizer is None:
        return _merge_rolling_summary(previous, _heuristic_summary(dropped)), 0, 0
    input_budget = SUMMARY_INPUT_TOKENS
    if context_window >= 16_000:
        input_budget = max(input_budget, min(48_000, int(context_window * 0.4)))
    result = summarize_transcript(
        _render_messages_for_summary(dropped),
        previous=previous,
        summarize=summarizer,
        estimate=estimate_tokens,
        max_chars=MAX_ROLLING_SUMMARY_CHARS,
        input_budget=input_budget,
    )
    return result.text, result.calls, result.chunks
