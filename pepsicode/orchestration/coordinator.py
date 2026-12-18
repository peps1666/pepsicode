"""Tools bound to a single orchestration host callback."""

from __future__ import annotations

from contextlib import contextmanager
from threading import get_ident

from pepsicode.core.session_tree import current_session, recording_session
from pepsicode.execution.runtime import current_scope
from pepsicode.orchestration.coordinator_tools import (
    _build_cancel,
    _build_deliver,
    _build_dispatch,
    _build_integrate,
    _build_note,
    _build_request_report,
    _build_retry,
)
from pepsicode.permissions import PermissionMode
from pepsicode.tooling import ToolRegistry, ToolResult
from pepsicode.tools.agent_status import create_agent_status


class _CoordinatorContext:
    def __init__(self, session, *, cancel, admitted_only, runtime, workspace_owned):
        self.session, self.cancel, self.admitted_only, self.workspace_owned = (
            session,
            cancel,
            admitted_only,
            workspace_owned,
        )
        self.owner_thread, self.active = get_ident(), True
        self.task_id = (session.task_control.get("task") or {}).get("id")
        self.settings = runtime if runtime is not None else getattr(session, "runtime", None) or {}
        s = self.settings.get("orchestration") or {}
        self.queue_limit, self.active_limit = s.get("maxQueuedWorkItems", 32), s.get("maxActiveWorkItemsPerRun", 32)
        self.max_repair_attempts, self.max_auto_retries = s.get("maxRepairAttempts", 2), s.get("maxAutoRetries", 1)
        self.require_git_baseline = s.get("workerIsolation", "shared") == "hardened"

    def current_revision(self):
        task = self.session.task_control.get("task") or {}
        return task.get("admitted_revision", task.get("revision")) if self.admitted_only else task.get("revision")

    def authorize(self, context):
        if not self.active or get_ident() != self.owner_thread or current_session() is not self.session:
            return ToolResult(False, "No active orchestration turn.", status="blocked")
        perms = context.permissions
        if context.agent_scope != "main" or (perms and (perms.is_plan_mode or perms.mode == PermissionMode.READ_ONLY)):
            return ToolResult(False, "Dispatch is disabled in this execution mode.", status="blocked")
        if current_scope().has_unknown:
            return ToolResult(False, "Reconcile the unknown operation before dispatch.", status="blocked")


@contextmanager
def coordinator_turn(
    session, *, cancel=None, admitted_only=False, require_deliverable=False, runtime=None, workspace_owned=False
):
    turn = _CoordinatorContext(
        session, cancel=cancel, admitted_only=admitted_only, runtime=runtime, workspace_owned=workspace_owned
    )
    dispatch = _build_dispatch(turn, require_deliverable)
    tools = [dispatch, create_agent_status(session.agent_traces)]
    if cancel is not None:
        tools.extend(
            [_build_cancel(turn), _build_retry(turn), _build_note(turn), _build_request_report(turn, dispatch.run)]
        )
    tools.extend([_build_integrate(turn), _build_deliver(turn)])
    with recording_session(session):
        try:
            yield ToolRegistry(tools)
        finally:
            turn.active = False
