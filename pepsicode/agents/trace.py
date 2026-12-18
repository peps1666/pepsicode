"""Agent trace manager for sub-agent observability."""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field, replace

TRACE_VERSION, SUMMARY_LIMIT, REPORT_LIMIT, RECENT_TRACE_LIMIT = 1, 2000, 64, 128
REPORT_STATES = {"progress", "ready", "blocked", "failed", "dropped"}
EXECUTION_STATES = {
    "starting",
    "running",
    "completed",
    "awaiting_user",
    "failed",
    "blocked",
    "cancelled",
    "timed_out",
    "budget_exhausted",
    "unknown",
    "interrupted",
}


def _new_id() -> str:
    return secrets.token_hex(16)


@dataclass(frozen=True, slots=True)
class Activity:
    id: str
    kind: str
    summary: str
    started_at: float = field(default_factory=time.time)
    tool: str | None = None
    input_preview: str = ""


@dataclass(frozen=True, slots=True)
class AgentReport:
    id: str
    status: str
    summary: str
    revision: int | None
    stale: bool
    question_id: str | None = None
    submitted_at: float = field(default_factory=time.time)


@dataclass(frozen=True, slots=True)
class ToolPreview:
    id: str
    tool: str
    summary: str
    status: str
    output: str
    duration_ms: int
    input_preview: str = ""


@dataclass(slots=True)
class TraceNode:
    trace_id: str
    parent_id: str | None
    agent_type: str
    name: str
    session_id: str = ""
    parent_task_id: str | None = None
    spawn_revision: int | None = None
    execution_scope_id: str | None = None
    parent_call_id: str | None = None
    journal: str | None = None
    branch_entry_id: str | None = None
    task: str = ""
    last_activity_at: float = field(default_factory=time.time)
    end_reason: str | None = None
    result_summary: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    tool_call_count: int = 0
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None
    status: str = "running"
    activities: tuple[Activity, ...] = ()
    reports: tuple[AgentReport, ...] = ()
    recent_tools: tuple[ToolPreview, ...] = ()

    @property
    def elapsed_seconds(self) -> float:
        return max(0.0, (self.ended_at if self.ended_at is not None else time.time()) - self.started_at)

    def mark_complete(self, status: str = "completed") -> None:
        self.ended_at, self.status = time.time(), status


class TraceManager:
    def __init__(self, session_id: str | None = None, *, read_archive: Callable[[], list[dict]] | None = None) -> None:
        self.session_id = session_id or _new_id()
        self._nodes: dict[str, TraceNode] = {}
        self._lock = threading.Lock()
        self._sequence, self._read_archive, self._has_archive = 0, read_archive, False
        self.persistence_error: str | None = None

    def create(
        self,
        *,
        agent_type: str,
        name: str,
        parent_id: str | None = None,
        parent_task_id: str | None = None,
        spawn_revision: int | None = None,
        task: str = "",
        branch_entry_id: str | None = None,
        parent_call_id: str | None = None,
        status: str = "running",
        trace_id: str | None = None,
    ) -> TraceNode:
        node = TraceNode(
            trace_id=trace_id or _new_id(),
            parent_id=parent_id or self.session_id,
            agent_type=agent_type,
            name=name[:160],
            session_id=self.session_id,
            parent_task_id=parent_task_id,
            spawn_revision=spawn_revision,
            task=task[:SUMMARY_LIMIT],
            branch_entry_id=branch_entry_id,
            parent_call_id=parent_call_id,
            status=status,
        )
        with self._lock:
            if node.trace_id in self._nodes:
                raise ValueError("Agent trace already exists")
            self._nodes[node.trace_id] = node
            self._sequence += 1
        return replace(node)

    def _update(self, trace_id, change, *, after_exit=False) -> None:
        with self._lock:
            node = self._nodes.get(trace_id)
            if node is not None and (after_exit or node.ended_at is None) and change(node) is not False:
                node.last_activity_at = time.time()
                self._sequence += 1

    def touch(self) -> None:
        with self._lock:
            self._sequence += 1

    @property
    def sequence(self) -> int:
        with self._lock:
            return self._sequence

    def set_persistence_error(self, error: str | None) -> None:
        error = error[:SUMMARY_LIMIT] if error else None
        with self._lock:
            if self.persistence_error != error:
                self.persistence_error = error
                self._sequence += 1

    def set_scope(self, trace_id: str, scope_id: str, journal: str | None = None) -> None:
        def update(n):
            n.execution_scope_id, n.journal, n.status = scope_id, journal, "running"

        self._update(trace_id, update)

    def record_tokens(self, trace_id: str, input_tokens: int, output_tokens: int) -> None:
        def update(n):
            n.input_tokens += input_tokens or 0
            n.output_tokens += output_tokens or 0

        self._update(trace_id, update)

    def record_tool_call(self, trace_id: str) -> None:
        self._update(trace_id, lambda n: setattr(n, "tool_call_count", n.tool_call_count + 1))

    def activity(self, trace_id: str, activity_id: str, value: Activity | None) -> None:
        def update(n):
            activities = tuple(i for i in n.activities if i.id != activity_id)
            if value is None and len(activities) == len(n.activities):
                return False
            n.activities = (*activities, value) if value else activities

        self._update(trace_id, update, after_exit=value is None and activity_id.startswith("background:"))

    def finish_tool(self, trace_id: str, call_id: str, tool: str, status: str, output: str, duration_ms: int) -> None:
        def update(n):
            act = next((i for i in n.activities if i.id == call_id), None)
            preview = ToolPreview(
                call_id,
                tool,
                act.summary if act else tool,
                status,
                output[:500],
                duration_ms,
                act.input_preview if act else "",
            )
            n.activities = tuple(i for i in n.activities if i.id != call_id)
            n.recent_tools = (*n.recent_tools[-7:], preview)

        self._update(trace_id, update)

    def record_report(self, trace_id: str, report: AgentReport) -> None:
        self._update(trace_id, lambda n: setattr(n, "reports", (*n.reports, report)))

    def rollback_report(self, trace_id: str, report: AgentReport) -> None:
        self._update(trace_id, lambda n: setattr(n, "reports", tuple(r for r in n.reports if r != report)))

    def complete(
        self, trace_id: str, status: str = "completed", reason: str | None = None, *, result_summary: str = ""
    ) -> None:
        def update(n):
            n.mark_complete(status)
            n.activities = tuple(i for i in n.activities if i.kind == "background")
            n.end_reason = reason[:SUMMARY_LIMIT] if reason else None
            n.result_summary = result_summary[:SUMMARY_LIMIT]

        self._update(trace_id, update)

    def _snapshot(self) -> tuple[int, dict[str, TraceNode], bool]:
        with self._lock:
            return self._sequence, {k: replace(v) for k, v in self._nodes.items()}, self._has_archive

    def snapshot(self, *, include_history=True) -> tuple[int, list[TraceNode]]:
        sequence, nodes, archived = self._snapshot()
        history = (
            [
                _decode_node({"session_id": self.session_id, **r})
                for r in self._read_archive()
                if r["trace_id"] not in nodes
            ]
            if include_history and archived and self._read_archive is not None
            else []
        )
        return sequence, [*history, *nodes.values()]

    def has_records(self) -> bool:
        with self._lock:
            return bool(self._nodes)

    @property
    def has_history(self) -> bool:
        with self._lock:
            return self._has_archive

    def serialize(self) -> dict:
        sequence, nodes, archived = self._snapshot()
        history = (
            [r for r in self._read_archive() if r["trace_id"] not in nodes] if archived and self._read_archive else []
        )
        return {
            "version": TRACE_VERSION,
            "sequence": sequence,
            "records": [*history, *(asdict(n) for n in nodes.values())],
        }

    def retain_recent(self, committed: list[dict]) -> None:
        if self._read_archive is None:
            return
        with self._lock:
            settled = [r["trace_id"] for r in committed if r.get("ended_at") is not None and not r.get("activities")]
            for tid in settled[:-RECENT_TRACE_LIMIT]:
                self._nodes.pop(tid, None)
                self._has_archive = True

    def restore(self, data: dict) -> None:
        if not data:
            return
        sequence, records = data["sequence"], data["records"]
        if (
            type(data.get("version")) is not int
            or data["version"] != TRACE_VERSION
            or type(sequence) is not int
            or sequence < 0
            or not isinstance(records, list)
        ):
            raise ValueError("Invalid Agent trace data")
        nodes = {}
        for record in records:
            n = _decode_node({"session_id": self.session_id, **record})
            if (
                n.session_id != self.session_id
                or not isinstance(n.trace_id, str)
                or not 0 < len(n.trace_id) <= 64
                or n.trace_id in nodes
                or n.status not in EXECUTION_STATES
                or not isinstance(n.task, str)
                or len(n.task) > SUMMARY_LIMIT
                or not isinstance(n.name, str)
                or len(n.name) > 160
                or not isinstance(n.result_summary, str)
                or len(n.result_summary) > SUMMARY_LIMIT
                or len(n.recent_tools) > 8
                or any(
                    len(i.output) > 500 or len(i.input_preview) > 500 or len(i.summary) > 240 for i in n.recent_tools
                )
                or any(len(i.summary) > 240 or len(i.input_preview) > 500 for i in n.activities)
                or any(type(v) not in {int, float} for v in (n.started_at, n.last_activity_at))
                or (n.ended_at is not None and type(n.ended_at) not in {int, float})
                or len(n.reports) > REPORT_LIMIT
                or any(
                    i.status not in REPORT_STATES or not isinstance(i.summary, str) or len(i.summary) > SUMMARY_LIMIT
                    for i in n.reports
                )
            ):
                raise ValueError("Invalid Agent trace record")
            if n.ended_at is None or n.activities:
                n.status, n.end_reason = "interrupted", "Host restarted before execution or background work settled."
                n.ended_at, n.activities = n.ended_at or n.last_activity_at, ()
                sequence += 1
            nodes[n.trace_id] = n
        with self._lock:
            self._nodes, self._sequence = nodes, sequence
        self.retain_recent(records)

    def get(self, trace_id: str) -> TraceNode | None:
        with self._lock:
            if (node := self._nodes.get(trace_id)) is not None:
                return replace(node)
            archived = self._has_archive
        if archived and self._read_archive is not None:
            return next(
                (
                    _decode_node({"session_id": self.session_id, **i})
                    for i in self._read_archive()
                    if i["trace_id"] == trace_id
                ),
                None,
            )
        return None

    def all_nodes(self) -> list[TraceNode]:
        return self.snapshot()[1]

    def get_total(self, trace_id: str | None = None) -> dict[str, int]:
        nodes, target = self.all_nodes(), self.session_id if trace_id is None else trace_id
        collected = [n for n in nodes if n.trace_id == target][:1]

        def _children(parent: str | None) -> Iterator[TraceNode]:
            for n in nodes:
                if n.parent_id == parent:
                    yield n
                    yield from _children(n.trace_id)

        collected.extend(_children(target))
        return {
            "input_tokens": sum(n.input_tokens for n in collected),
            "output_tokens": sum(n.output_tokens for n in collected),
            "tool_call_count": sum(n.tool_call_count for n in collected),
        }

    def format_summary(self, trace_id: str | None = None) -> str:
        t = self.get_total(trace_id)
        return f"[trace: in={t['input_tokens']} out={t['output_tokens']} tool_calls={t['tool_call_count']}]"


def _decode_node(record: dict) -> TraceNode:
    return TraceNode(
        **{
            **record,
            "activities": tuple(Activity(**i) for i in record.get("activities", ())),
            "reports": tuple(AgentReport(**i) for i in record.get("reports", ())),
            "recent_tools": tuple(ToolPreview(**i) for i in record.get("recent_tools", ())),
        }
    )


__all__ = ["TraceManager", "TraceNode"]
