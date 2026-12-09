"""Execution ownership, cancellation and context bindings."""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from pepsicode.cancellation import TurnCancelledError
from pepsicode.execution.budget import RequestBudget
from pepsicode.execution.journal import ExecutionJournal
from pepsicode.execution.session_bridge import session_task_snapshot

_scope: ContextVar[ExecutionScope | None] = ContextVar("execution_scope", default=None)
_tool_context: ContextVar[Any] = ContextVar("tool_context", default=None)


class CombinedCancellation:
    """A local cancellation handle that also observes its parent's stop signal."""

    def __init__(self, parent=None, local=None):
        self.local = local if local is not None else threading.Event()
        self.parent = parent

    def is_set(self):
        return self.local.is_set() or (self.parent is not None and self.parent.is_set())

    def set(self):
        self.local.set()

    def wait(self, timeout=None):
        deadline = time.monotonic() + timeout if timeout is not None else None
        while not self.is_set():
            remaining = deadline - time.monotonic() if deadline is not None else 0.05
            if remaining <= 0:
                return self.is_set()
            self.local.wait(min(0.05, remaining))
        return True


@dataclass(eq=False)
class ExecutionScope:
    cwd: str
    permissions: Any = None
    cancellation_event: Any = None
    budget: RequestBudget | None = None
    journal: ExecutionJournal | None = None
    task_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    parent_task_id: str | None = None
    agent_scope: str = "main"
    request_limit: int | None = None
    requests: int = 0
    deadline: float | None = None
    state: str = "running"
    unresolved: dict = field(default_factory=dict)
    control: dict = field(default_factory=dict)
    parent_task_reader: Any = field(default=None, repr=False)
    parent_task_identity: tuple | None = None
    repetitions: dict = field(default_factory=dict)
    repeat_thresholds: tuple = (3, 5, 8)
    observations: dict = field(default_factory=dict)
    snapshot_metrics: list = field(default_factory=list)
    recovery_version: list = field(default_factory=lambda: [0])
    _recovery_lock: Any = field(default_factory=threading.RLock, repr=False)
    trace_id: str | None = None
    activity_observer: Any = field(default=None, repr=False)
    allow_background_processes: bool = True
    workspace_boundary: str | None = None
    process_environment: dict[str, str] | None = None
    worker_sandbox: Any = None
    policy_checkpoint: Any = field(default=None, repr=False)
    parent_task_snapshot: Callable[[], tuple[dict, Callable[[], dict]]] | None = field(default=None, repr=False)

    @property
    def has_unknown(self):
        with self._recovery_lock:
            return bool(self.unresolved)

    def mark_unknown(self, call_id, **details):
        with self._recovery_lock:
            if self.trace_id:
                details.update(trace_id=self.trace_id, tool_use_id=call_id)
                call_id = f"{self.trace_id}:{call_id}"
            self.unresolved[call_id] = {"call_id": call_id, **details, "state": "unknown"}
            self.recovery_version[0] += 1
            self.state = "unknown"

    def reconcile(self, call_id: str, revision: int, evidence: dict, outcome: str):
        self.check_cancelled()
        with self._recovery_lock:
            if revision != self.recovery_version[0] or call_id not in self.unresolved:
                raise PermissionError("Unknown operation set changed; inspect execution_status again")
            if outcome != "unknown":
                self.record("tool/reconciled", call_id=call_id, evidence=evidence)
                self.unresolved.pop(call_id)
                self.recovery_version[0] += 1
            self.state = "unknown" if self.has_unknown else "running"

    def snapshot(self):
        with self._recovery_lock:
            unknown_trace_ids = sorted({item["trace_id"] for item in self.unresolved.values() if item.get("trace_id")})
        return {
            "task_id": self.task_id,
            "state": "unknown" if self.has_unknown else self.state,
            "journal": str(self.journal.path) if self.journal else None,
            "recovery_revision": self.recovery_version[0],
            "unknown_trace_ids": unknown_trace_ids,
            "usage_uncertain": bool(self.budget and self.budget.unmetered),
            "workspace_scans": {
                "calls": len(self.snapshot_metrics),
                "duration_ms": round(sum(item["duration_ms"] for item in self.snapshot_metrics), 3),
                "bytes": sum(item["bytes"] for item in self.snapshot_metrics),
                "recent": self.snapshot_metrics[-32:],
            },
        }

    def check_cancelled(self):
        if self.parent_task_reader and self.parent_task_identity:
            current = self.parent_task_reader().get("task") or {}
            if (current.get("id"), current.get("revision")) != self.parent_task_identity:
                raise PermissionError("Parent task revision changed; sub-agent result is stale")
        if self.cancellation_event is not None and self.cancellation_event.is_set():
            raise TurnCancelledError("Task stopped by user")
        if self.deadline is not None and time.monotonic() >= self.deadline:
            if self.cancellation_event is not None:
                self.cancellation_event.set()
            raise TurnCancelledError("Task deadline reached")

    def record(self, event: str, **data):
        if self.journal is not None:
            identity = {"trace_id": self.trace_id} if self.trace_id else {}
            if self.trace_id and "call_id" in data:
                data["tool_use_id"] = data["call_id"]
                data["call_id"] = f"{self.trace_id}:{data['call_id']}"
            self.journal.append(event, task_id=self.task_id, parent_task_id=self.parent_task_id, **identity, **data)
        if self.activity_observer and event in {
            "model/prepared",
            "model/settled",
            "model/failed",
            "process/started",
        }:
            self.observe(event, **data)

    def observe(self, event: str, **data):
        if self.activity_observer:
            self.activity_observer(event, data)

    @contextmanager
    def observe_activity(self, kind: str, activity_id: str):
        self.observe(f"{kind}/start", activity_id=activity_id)
        try:
            yield
        finally:
            self.observe(f"{kind}/end", activity_id=activity_id)

    def child(self, cwd=None, permissions=None, cancellation_event=None):
        snapshot = session_task_snapshot if self.parent_task_snapshot is None else self.parent_task_snapshot
        initial, read_parent = snapshot()
        task = initial.get("task") or {}
        projection = (
            {
                "task": {
                    key: task[key]
                    for key in (
                        "id",
                        "revision",
                        "kind",
                        "status",
                        "objective",
                        "instructions",
                        "criteria",
                        "classification",
                    )
                    if key in task
                }
            }
            if task
            else {}
        )
        if task:
            projection["task"]["evidence"] = []

        return ExecutionScope(
            cwd=cwd or self.cwd,
            permissions=permissions if permissions is not None else self.permissions,
            cancellation_event=CombinedCancellation(self.cancellation_event, cancellation_event)
            if cancellation_event is not None and cancellation_event is not self.cancellation_event
            else self.cancellation_event,
            budget=self.budget,
            journal=self.journal,
            parent_task_id=self.task_id,
            control=projection,
            parent_task_reader=read_parent,
            parent_task_identity=(task.get("id"), task.get("revision")) if task else None,
            deadline=self.deadline,
            unresolved=self.unresolved,
            repeat_thresholds=self.repeat_thresholds,
            observations=self.observations,
            recovery_version=self.recovery_version,
            _recovery_lock=self._recovery_lock,
            allow_background_processes=self.allow_background_processes,
            workspace_boundary=self.workspace_boundary,
            process_environment=self.process_environment,
            worker_sandbox=self.worker_sandbox,
            policy_checkpoint=self.policy_checkpoint,
            parent_task_snapshot=self.parent_task_snapshot,
        )


def run_policy_checkpoint(scope, **context):
    """Invoke ``scope.policy_checkpoint`` with structured side-effect context."""
    if scope is None or not scope.policy_checkpoint:
        return
    try:
        scope.policy_checkpoint(**context)
    except TypeError:
        scope.policy_checkpoint()


def current_scope() -> ExecutionScope | None:
    return _scope.get()


def current_tool_context():
    return _tool_context.get()


@contextmanager
def bind_tool_context(context):
    token = _tool_context.set(context)
    try:
        yield
    finally:
        _tool_context.reset(token)


@contextmanager
def bind_scope(scope: ExecutionScope | None):
    token = _scope.set(scope)
    try:
        yield scope
    finally:
        _scope.reset(token)
