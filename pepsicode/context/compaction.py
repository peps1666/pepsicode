"""Compaction checkpoints, message grouping, and recovery rendering."""

from __future__ import annotations

import hashlib
import json
import re
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

from pepsicode.context.summarization import SUMMARY_INPUT_TOKENS, summarize_transcript
from pepsicode.context.tokens import estimate_messages_tokens, estimate_tokens

AUTOCOMPACT_THRESHOLD = 0.88
MIN_MESSAGES_TO_KEEP = 10
SYSTEM_PROMPT_RESERVED = 1
COMPACT_TARGET_RATIO = 0.70
MINIMUM_COMPACTION_REDUCTION_RATIO = 0.20
PROTECTED_RECENT_GROUPS = 3
MAX_COMPACTION_ATTEMPTS = 3
MAX_ROLLING_SUMMARY_CHARS = 6_000
MAX_ROLLING_ARTIFACT_IDS = 50
_PROJECTION_KINDS = frozenset({"agent-instructions-projection", "session-context-projection", "task-policy-projection"})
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
    parts = []
    for m in messages:
        role = m.get("role", "")
        if role == "assistant_tool_call":
            parts.append(f"[tool_call {m.get('toolName')}] {json.dumps(m.get('input'), ensure_ascii=False)}")
        elif role == "tool_result":
            parts.append(f"[tool_result {m.get('toolName')}] {m.get('content', '')}")
        else:
            parts.append(f"[{role}] {_message_text(m)}")
    return "\n".join(parts)


def _heuristic_summary(messages: list[dict[str, Any]]) -> str:
    files, tools_used, errors, seen_files = [], [], deque(maxlen=5), set()
    for m in messages:
        if m.get("role") == "assistant_tool_call" and (name := m.get("toolName")) and name not in tools_used:
            tools_used.append(name)
        text = _message_text(m)
        for path in _PATH_PATTERN.findall(text):
            if path not in seen_files:
                seen_files.add(path)
                files.append(path)
        for line in text.splitlines():
            if _ERROR_PATTERN.search(line):
                errors.append(line.strip()[:160])
    lines = []
    if files:
        lines.append("- Files referenced: " + ", ".join(files[:15]))
    if tools_used:
        lines.append("- Tools used: " + ", ".join(tools_used[:15]))
    if errors:
        lines.extend(["- Notable errors/warnings:", *(f"  - {e}" for e in errors)])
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

    def section(heading: str, items: list[str], sep: str, budget: int) -> str:
        entries, rem = [], budget - len(heading)
        for item in dict.fromkeys(items):
            need = len(item) + (len(sep) if entries else 0)
            if need <= rem:
                entries.append(item)
                rem -= need
        return heading + sep.join(entries) if entries else ""

    other_text = "\n".join(other)[: MAX_ROLLING_SUMMARY_CHARS // 6]
    budget = MAX_ROLLING_SUMMARY_CHARS - len(other_text) - 3
    file_text = section("- Files referenced: ", files, ", ", budget // 2)
    tool_text = section("- Tools used: ", tools, ", ", budget // 8)
    error_text = section(
        "- Notable errors/warnings:\n  - ", list(reversed(errors)), "\n  - ", budget - len(file_text) - len(tool_text)
    )
    if error_text:
        heading, *entries = error_text.splitlines()
        error_text = "\n".join([heading, *reversed(entries)])
    return "\n".join(p for p in (other_text, file_text, tool_text, error_text) if p)


RecoveryProvider = Callable[[], dict[str, Any] | None]


def _render_orchestration_recovery(recovery_provider: RecoveryProvider | None = None) -> str:
    control = recovery_provider() if recovery_provider is not None else None
    if not isinstance(control, dict):
        return ""
    orch, task = control.get("orchestration") or {}, control.get("task") or {}
    work, integrations, deliveries = (
        orch.get("work") or [],
        orch.get("integrations") or {},
        orch.get("deliveries") or {},
    )
    if not (work or integrations or deliveries):
        return ""
    lines = ["Orchestration evidence:"]
    if task.get("id"):
        lines.append(f"- Task: {task['id']} (revision={task.get('revision')}, status={task.get('status')})")
    for row in work[-8:]:
        summary = str(row.get("summary") or "").splitlines()[0][:240] if row.get("summary") else ""
        lines.append(
            f"- Work {row.get('work_key')} (work_id={row.get('work_id')}, "
            f"attempt_id={row.get('attempt_id')}, state={row.get('state')}){f' — {summary}' if summary else ''}"
        )
    for int_id, rec in list(integrations.items())[-4:]:
        lines.append(
            f"- Integration {int_id}: state={rec.get('state')}, "
            f"head_sha={str(rec.get('head_sha') or '')[:12]}, acceptance_valid={(rec.get('acceptance') or {}).get('valid')}"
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
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CompactBoundary:
        return cls(
            version=int(data.get("version", 1)),
            summary=str(data.get("summary", "")),
            compacted_message_count=int(data.get("compacted_message_count", 0)),
            before_tokens=int(data.get("before_tokens", 0)),
            after_tokens=int(data.get("after_tokens", 0)),
            protected_tail_count=int(data.get("protected_tail_count", 0)),
            artifact_ids=[str(i) for i in data.get("artifact_ids", [])],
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
        self.last_fingerprint, self.last_before_tokens, self.last_after_tokens = (
            fingerprint,
            before_tokens,
            after_tokens,
        )
        self.attempts = 0 if accepted else self.attempts + 1

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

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
    return hashlib.sha256(
        json.dumps(messages, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _group_atomic_messages(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    groups, prefix, idx = [], [], 0
    while idx < len(messages):
        msg = messages[idx]
        role = msg.get("role")
        if role in {"assistant_thinking", "assistant_progress"}:
            prefix.append(msg)
            idx += 1
            continue
        if role == "assistant_tool_call":
            batch, call_ids = list(prefix), set()
            prefix.clear()
            while idx < len(messages) and messages[idx].get("role") == "assistant_tool_call":
                call = messages[idx]
                batch.append(call)
                if call.get("toolUseId"):
                    call_ids.add(str(call["toolUseId"]))
                idx += 1
            while idx < len(messages) and messages[idx].get("role") == "tool_result":
                if call_ids and str(messages[idx].get("toolUseId")) not in call_ids:
                    break
                batch.append(messages[idx])
                idx += 1
            groups.append(batch)
            continue
        groups.append([*prefix, msg])
        prefix.clear()
        idx += 1
    if prefix:
        groups.append(prefix)
    return groups


def validate_tool_pairs(messages: list[dict[str, Any]]) -> list[str]:
    call_ids = {str(m.get("toolUseId")) for m in messages if m.get("role") == "assistant_tool_call"}
    res_ids = {str(m.get("toolUseId")) for m in messages if m.get("role") == "tool_result"}
    return [
        *(f"tool call without result: {i}" for i in sorted(call_ids - res_ids)),
        *(f"tool result without call: {i}" for i in sorted(res_ids - call_ids)),
    ]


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
    sys_msgs = [m for m in messages if m.get("role") == "system" and not m.get("_compaction_marker")]
    prior_markers = [m for m in messages if m.get("role") == "system" and m.get("_compaction_marker")]
    seen_proj, retained, expired = set(), [], 0
    for msg in reversed(messages):
        if kind := _projection_kind(msg):
            if kind in seen_proj:
                expired += 1
                continue
            seen_proj.add(kind)
        retained.append(msg)
    retained.reverse()
    groups = _group_atomic_messages([m for m in retained if m.get("role") != "system"])
    protected_cnt = min(max(0, protected_recent_groups), len(groups))
    droppable = len(groups) - protected_cnt
    rem_cnt = sum(map(len, groups))
    rem_tokens = estimate_messages_tokens(sys_msgs) + sum(map(estimate_messages_tokens, groups))
    kept_proj, dropped, cutoff = [], [], 0
    while cutoff < droppable and rem_tokens > target_tokens:
        first = groups[cutoff]
        to_drop = [m for m in first if not _projection_kind(m)]
        if rem_cnt - len(to_drop) < MIN_MESSAGES_TO_KEEP:
            break
        kept_proj.extend(m for m in first if _projection_kind(m))
        dropped.extend(to_drop)
        rem_cnt -= len(to_drop)
        rem_tokens -= estimate_messages_tokens(to_drop)
        cutoff += 1
    groups = groups[cutoff:]
    filtered = kept_proj + [m for g in groups for m in g]
    call_ids = {str(m.get("toolUseId")) for m in filtered if m.get("role") == "assistant_tool_call"}
    res_ids = {str(m.get("toolUseId")) for m in filtered if m.get("role") == "tool_result"}
    repaired = []
    for msg in filtered:
        role, tid = msg.get("role"), str(msg.get("toolUseId"))
        if (role == "tool_result" and tid not in call_ids) or (role == "assistant_tool_call" and tid not in res_ids):
            dropped.append(msg)
        else:
            repaired.append(msg)
    protected_tail = sum(len(g) for g in groups[-protected_cnt:]) if protected_cnt else 0
    return sys_msgs, prior_markers, repaired, dropped, protected_tail, retained, expired


def summarize_dropped(
    dropped: list[dict[str, Any]], previous: str, summarizer: Callable[[str], str] | None, *, context_window: int = 0
) -> tuple[str, int, int]:
    if summarizer is None:
        return _merge_rolling_summary(previous, _heuristic_summary(dropped)), 0, 0
    budget = (
        max(SUMMARY_INPUT_TOKENS, min(48_000, int(context_window * 0.4)))
        if context_window >= 16_000
        else SUMMARY_INPUT_TOKENS
    )
    res = summarize_transcript(
        _render_messages_for_summary(dropped),
        previous=previous,
        summarize=summarizer,
        estimate=estimate_tokens,
        max_chars=MAX_ROLLING_SUMMARY_CHARS,
        input_budget=budget,
    )
    return res.text, res.calls, res.chunks
