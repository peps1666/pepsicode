"""Unified approval and sandbox facade for tool and host operations."""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from pepsicode.approval import (
    ApprovalBackend,
    ApprovalDecision,
    ApprovalKind,
    ApprovalOutcome,
    ApprovalRequest,
    ApprovalStore,
    LocalApprovalBackend,
)
from pepsicode.approval.local_backend import PromptHandler
from pepsicode.execution.command_policy import _command_grant_key as _command_grant_key
from pepsicode.execution.command_policy import check_command as check_process_command
from pepsicode.execution.command_policy import task_command_key
from pepsicode.execution.process import ManagedProcesses
from pepsicode.execution.scope import current_scope, current_tool_context
from pepsicode.plan_mode import (
    MCP_TOOL_PREFIX,
    PermissionMode,
    PlanModeController,
    _normalize_path,
    normalize_access_mode,
)
from pepsicode.sandbox import (
    LocalSandboxBackend,
    SandboxBackend,
)
from pepsicode.sandbox import (
    classify_auto_command_risk as classify_auto_command_risk,
)
from pepsicode.sandbox import (
    classify_dangerous_command as classify_dangerous_command,
)
from pepsicode.sandbox import (
    format_command_signature as format_command_signature,
)
from pepsicode.tooling_types import ToolCapability

# Kept for backward compatibility — many modules import these names from here.
__all__ = [
    "PermissionDecision",
    "PermissionManager",
    "PermissionMode",
    "PromptHandler",
    "normalize_access_mode",
]


# Legacy type alias (mirrors the TS PermissionDecision type).
PermissionDecision = str  # one of ApprovalDecision values


# How much of an MCP tool's input to show in the approval prompt.
_MCP_INPUT_PREVIEW_CHARS = 600


class PermissionManager:
    """Facade combining approval, sandbox, and Plan-mode boundary control.

    The manager owns:
      * ``self.approval``  — an :class:`ApprovalBackend` (who decides).
      * ``self.sandbox``   — a :class:`SandboxBackend` (how to confine).
      * ``self.store``     — an :class:`ApprovalStore` (what's already decided).
      * Plan-mode state (``self.mode``, ``self.plan_file_path``, ...).
    """

    def __init__(
        self,
        workspace_root: str,
        prompt: PromptHandler | None = None,
        *,
        approval: ApprovalBackend | None = None,
        sandbox: SandboxBackend | None = None,
        mode: PermissionMode | str = PermissionMode.DEFAULT,
        process_sandbox_mode: str = "danger-full-access",
    ) -> None:
        self.workspace_root = _normalize_path(workspace_root)
        self.approval: ApprovalBackend = approval or LocalApprovalBackend(prompt)
        self.sandbox: SandboxBackend = sandbox or LocalSandboxBackend()
        from pepsicode.sandbox.types import SandboxMode

        self.process_sandbox_mode = SandboxMode(process_sandbox_mode)
        self._operation_paths = ContextVar(f"permission_paths_{id(self)}", default=None)
        self._managed_processes = ManagedProcesses()
        self._process_lock = self._managed_processes.lock
        self._processes = self._managed_processes.children
        self.store = ApprovalStore(workspace_root)
        self._task_command_grants = set()
        self.approval_metrics = {"requests": 0, "decisions": 0, "wait_seconds": 0.0}
        self._approval_metrics_lock = threading.Lock()
        self._approval_prompt_lock = threading.Lock()

        self._plan = PlanModeController(self.workspace_root, mode)

    @contextmanager
    def operation(self):
        """Path approvals cover one tool operation and one access intent only."""
        token = self._operation_paths.set(set())
        try:
            yield
        finally:
            self._operation_paths.reset(token)

    def close(self):
        """Drain every process owned by this permission/session instance."""
        self._managed_processes.close()

    @property
    def prompt(self) -> PromptHandler | None:
        """Legacy accessor for the underlying prompt handler.

        Returns the handler if the approval backend is a
        :class:`LocalApprovalBackend`, otherwise ``None``.
        """
        if isinstance(self.approval, LocalApprovalBackend):
            return self.approval.prompt
        return None

    @prompt.setter
    def prompt(self, value: PromptHandler | None) -> None:
        if isinstance(self.approval, LocalApprovalBackend):
            self.approval.prompt = value
        elif value is not None:
            # Replace the backend with a local one carrying the new handler.
            self.approval = LocalApprovalBackend(value)
        # If value is None and backend is not LocalApprovalBackend, no-op.

    @property
    def mode(self) -> PermissionMode:
        return self._plan.mode

    @mode.setter
    def mode(self, mode: PermissionMode) -> None:
        self._plan.mode = mode

    @property
    def previous_mode(self) -> PermissionMode:
        return self._plan.previous_mode

    @previous_mode.setter
    def previous_mode(self, mode: PermissionMode) -> None:
        self._plan.previous_mode = mode

    @property
    def plan_file_path(self) -> str | None:
        return self._plan.plan_file_path

    @plan_file_path.setter
    def plan_file_path(self, path: str | None) -> None:
        self._plan.plan_file_path = path

    @property
    def _plan_followup(self) -> str | None:
        return self._plan._plan_followup

    @_plan_followup.setter
    def _plan_followup(self, followup: str | None) -> None:
        self._plan._plan_followup = followup

    @property
    def access_mode(self) -> PermissionMode:
        return self._plan.access_mode

    def set_access_mode(self, mode: str) -> None:
        self._task_command_grants.clear()
        self._plan.set_access_mode(mode)

    @property
    def is_plan_mode(self) -> bool:
        return self._plan.is_plan_mode

    def enter_plan_mode(self) -> str:
        if not self.is_plan_mode:
            self._task_command_grants.clear()
        self._plan.workspace_root = self.workspace_root
        return self._plan.enter_plan_mode()

    def leave_plan_mode(self) -> None:
        if self.is_plan_mode:
            self._task_command_grants.clear()
        self._plan.leave_plan_mode()

    def restore_plan_state(self, mode: str | None, plan_file_path: str | None) -> None:
        self._plan.workspace_root = self.workspace_root
        self._plan.restore_plan_state(mode, plan_file_path)

    def _is_exact_plan_file(self, target_path: str) -> bool:
        return self._plan._is_exact_plan_file(target_path)

    def ensure_tool_allowed(self, tool: Any, parsed: Any) -> ApprovalOutcome | None:
        """Enforce read-only boundaries before requesting tool approval."""
        tool_name = str(getattr(tool, "name", ""))
        is_read_only = bool(getattr(tool, "is_read_only", False))

        if tool_name == "agent_report" and ToolCapability.SESSION_METADATA in tool.capabilities:
            return None

        if self.mode == PermissionMode.READ_ONLY and not is_read_only:
            if tool_name == "ask_user":
                return None
            if tool_name == "task" and isinstance(parsed, dict) and not tool.modifies_workspace(parsed):
                return None
            raise RuntimeError(f"Read-only mode denied tool '{tool_name}'. Switch to auto to make changes.")

        self._plan.ensure_tool_allowed(tool, parsed, tool_name, is_read_only)
        if tool_name.startswith(MCP_TOOL_PREFIX) and not is_read_only:
            outcome = self.check_mcp_tool(tool_name, parsed)
            if not outcome.is_allowed:
                raise PermissionError(outcome.denial_message(scope=tool_name))
            return outcome
        return None

    def ensure_local_command_allowed(self, user_input: str) -> None:
        self._plan.ensure_local_command_allowed(user_input)

    def request_plan_approval(self) -> dict[str, str]:
        return self._plan.request_plan_approval(self._request_approval)

    def consume_plan_followup(self) -> str | None:
        return self._plan.consume_plan_followup()

    def begin_turn(self) -> None:
        self._task_command_grants.clear()
        self.store.begin_turn()

    def end_turn(self) -> None:
        self._task_command_grants.clear()
        self.store.end_turn()

    def clear_task_grants(self):
        self._task_command_grants.clear()

    def _request_approval(self, request):
        from dataclasses import replace

        scope = current_scope()
        if scope and scope.parent_task_id:
            request = replace(
                request,
                details=[f"Sub-agent: {scope.agent_scope} (execution {scope.task_id})", *request.details],
                metadata={
                    **request.metadata,
                    "agent_scope": scope.agent_scope,
                    "execution_id": scope.task_id,
                    **({"trace_id": scope.trace_id} if scope.trace_id else {}),
                },
            )
        context = current_tool_context()
        activity_id = "approval:" + (context.tool_use_id if context else request.scope)
        started = time.monotonic()
        if scope:
            scope.observe("approval/start", activity_id=activity_id)
        with self._approval_metrics_lock:
            self.approval_metrics["requests"] += 1
        try:
            while not self._approval_prompt_lock.acquire(timeout=0.05):
                if scope:
                    scope.check_cancelled()
            try:
                if scope:
                    scope.check_cancelled()
                outcome = self.approval.request(request)
            finally:
                self._approval_prompt_lock.release()
            if not outcome.is_unavailable:
                with self._approval_metrics_lock:
                    self.approval_metrics["decisions"] += 1
            return outcome
        finally:
            if scope:
                scope.observe("approval/end", activity_id=activity_id)
            with self._approval_metrics_lock:
                self.approval_metrics["wait_seconds"] += time.monotonic() - started

    def _task_command_key(self, command, args, cwd, environment=None, verification=False):
        return task_command_key(self, command, args, cwd, environment, verification)

    def get_summary(self) -> list[str]:
        summary = [f"cwd: {self.workspace_root}", f"mode: {self.mode.value}", f"access mode: {self.access_mode.value}"]
        if self.plan_file_path:
            summary.append(f"plan: {self.plan_file_path}")
        summary.extend(self.store.get_summary_lines())
        summary.append(
            f"approval requests: {self.approval_metrics['requests']}; decisions: {self.approval_metrics['decisions']}; backend wait: {self.approval_metrics['wait_seconds']:.3f}s"
        )
        return summary

    def check_path_access(self, target_path: str, intent: str) -> ApprovalOutcome:
        """Check whether a path can be accessed, returning a typed outcome."""
        normalized = _normalize_path(target_path)

        if self.is_plan_mode and intent not in {"read", "list", "search"} and not self._is_exact_plan_file(normalized):
            return ApprovalOutcome(ApprovalDecision.DENY_ONCE)
        operation_paths = self._operation_paths.get()
        if operation_paths is not None and (self.mode, normalized, intent) in operation_paths:
            if self.mode != PermissionMode.READ_ONLY or intent in {"read", "list", "search"}:
                return ApprovalOutcome(ApprovalDecision.ALLOW_ONCE)

        if self.mode == PermissionMode.READ_ONLY and intent not in {"read", "list", "search"}:
            return ApprovalOutcome(decision=ApprovalDecision.DENY_ONCE)
        if self.mode == PermissionMode.FULL_ACCESS:
            return ApprovalOutcome(decision=ApprovalDecision.ALLOW_ONCE)

        # 1. Check cache
        cached = self.store.lookup(ApprovalKind.PATH, normalized, intent=intent)
        if cached is not None:
            return cached

        # 2. No cached decision — need to prompt
        if self.prompt is None and not isinstance(self.approval, LocalApprovalBackend):
            # Non-local backend: still try it (may be remote/automated)
            pass
        elif self.prompt is None:
            return ApprovalOutcome(decision=ApprovalDecision.UNAVAILABLE)

        scope_directory = normalized if intent in {"list", "command_cwd"} else str(Path(normalized).parent)
        req = ApprovalRequest(
            kind=ApprovalKind.PATH,
            summary=f"pepsicode wants {intent.replace('_', ' ')} access outside the current cwd",
            details=[
                f"cwd: {self.workspace_root}",
                f"target: {normalized}",
                f"scope directory: {scope_directory}",
            ],
            scope=scope_directory,
            choices=[
                {"key": "y", "label": "allow once", "decision": "allow_once"},
                {"key": "a", "label": "allow this directory", "decision": "allow_always"},
                {"key": "n", "label": "deny once", "decision": "deny_once"},
                {"key": "d", "label": "deny this directory", "decision": "deny_always"},
            ],
            metadata={"intent": intent, "target": normalized},
        )
        outcome = self._request_approval(req)
        self.store.record(ApprovalKind.PATH, normalized, outcome)
        if operation_paths is not None and outcome.is_allowed:
            operation_paths.add((self.mode, normalized, intent))
        return outcome

    def check_command(
        self,
        command: str,
        args: list[str],
        command_cwd: str,
        force_prompt_reason: str | None = None,
        environment=None,
        verification=False,
    ) -> ApprovalOutcome:
        """Check whether a command can run, returning a typed outcome."""
        return check_process_command(self, command, args, command_cwd, force_prompt_reason, environment, verification)

    def check_mcp_tool(self, tool_name: str, tool_input: Any) -> ApprovalOutcome:
        """Check whether an MCP-backed tool may run, returning a typed outcome.

        MCP servers are third-party code, so a tool that is not declared
        read-only in the server config needs an explicit decision.  The scope
        is the wrapped tool name, so ``allow_always`` trusts that one tool
        rather than the whole server.
        """
        if self.mode == PermissionMode.READ_ONLY or self.is_plan_mode:
            return ApprovalOutcome(decision=ApprovalDecision.DENY_ONCE)
        if self.mode == PermissionMode.FULL_ACCESS:
            return ApprovalOutcome(decision=ApprovalDecision.ALLOW_ONCE)

        # 1. Check cache
        cached = self.store.lookup(ApprovalKind.MCP, tool_name)
        if cached is not None:
            return cached

        # 2. Prompt
        if self.prompt is None and isinstance(self.approval, LocalApprovalBackend):
            return ApprovalOutcome(decision=ApprovalDecision.UNAVAILABLE)

        try:
            import json

            rendered_input = json.dumps(tool_input, indent=2, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            rendered_input = str(tool_input)
        if len(rendered_input) > _MCP_INPUT_PREVIEW_CHARS:
            rendered_input = rendered_input[:_MCP_INPUT_PREVIEW_CHARS] + "\n... (truncated)"

        req = ApprovalRequest(
            kind=ApprovalKind.MCP,
            summary="pepsicode wants to call an MCP server tool",
            details=[f"tool: {tool_name}", "", rendered_input],
            scope=tool_name,
            choices=[
                {"key": "y", "label": "allow once", "decision": "allow_once"},
                {"key": "a", "label": "always allow this MCP tool", "decision": "allow_always"},
                {"key": "n", "label": "deny once", "decision": "deny_once"},
                {"key": "d", "label": "always deny this MCP tool", "decision": "deny_always"},
            ],
            metadata={"tool": tool_name},
        )
        outcome = self._request_approval(req)
        self.store.record(ApprovalKind.MCP, tool_name, outcome)
        return outcome

    def check_external_action(self, operation: str, target: str) -> ApprovalOutcome:
        """Authorize one exact external mutation; grants never change standing policy."""
        if self.mode in {PermissionMode.READ_ONLY, PermissionMode.PLAN}:
            return ApprovalOutcome(ApprovalDecision.DENY_ONCE)
        if self.mode == PermissionMode.FULL_ACCESS:
            return ApprovalOutcome(ApprovalDecision.ALLOW_ONCE)
        return self._request_approval(
            ApprovalRequest(
                kind=ApprovalKind.MCP,
                summary="pepsicode wants to change an external resource",
                details=[f"operation: {operation}", f"target: {target}"],
                scope=f"{operation} {target}",
                choices=[
                    {"key": "y", "label": "allow this action once", "decision": "allow_once"},
                    {"key": "n", "label": "deny", "decision": "deny_once"},
                ],
                metadata={"operation": operation, "target": target.splitlines()[0] if target else ""},
            )
        )

    def check_edit(
        self,
        target_path: str,
        diff_preview: str,
        *,
        old_text: str | None = None,
        new_text: str | None = None,
    ) -> ApprovalOutcome:
        """Check whether an edit can be applied, returning a typed outcome."""
        normalized = _normalize_path(target_path)

        # Plan-file writes bypass approval
        if self.is_plan_mode and self._is_exact_plan_file(normalized):
            return ApprovalOutcome(decision=ApprovalDecision.ALLOW_ONCE)
        if self.mode == PermissionMode.READ_ONLY or self.is_plan_mode:
            return ApprovalOutcome(decision=ApprovalDecision.DENY_ONCE)
        if self.mode == PermissionMode.FULL_ACCESS:
            return ApprovalOutcome(decision=ApprovalDecision.ALLOW_ONCE)

        # 1. Check cache
        cached = self.store.lookup(ApprovalKind.EDIT, normalized)
        if cached is not None:
            return cached

        if self.mode in {PermissionMode.AUTO, PermissionMode.TRUST_COMMANDS}:
            # Path approval already expresses consent to edit outside the
            # workspace; do not ask again for the same file modification.
            return self.check_path_access(normalized, "write")

        # 2. Prompt
        if self.prompt is None and isinstance(self.approval, LocalApprovalBackend):
            return ApprovalOutcome(decision=ApprovalDecision.UNAVAILABLE)

        metadata: dict[str, Any] = {"target": normalized}
        if (
            getattr(self.approval, "include_edit_diff_texts", False)
            and new_text is not None
            and len(new_text) <= 200_000
            and (old_text is None or len(old_text) <= 200_000)
        ):
            metadata["old_text"] = old_text
            metadata["new_text"] = new_text

        req = ApprovalRequest(
            kind=ApprovalKind.EDIT,
            summary="pepsicode wants to apply a file modification",
            details=[f"target: {normalized}", "", diff_preview],
            scope=normalized,
            choices=[
                {"key": "1", "label": "apply once", "decision": "allow_once"},
                {"key": "2", "label": "allow this file in this turn", "decision": "allow_turn"},
                {"key": "3", "label": "allow all edits in this turn", "decision": "allow_all_turn"},
                {"key": "4", "label": "always allow this file", "decision": "allow_always"},
                {"key": "5", "label": "reject once", "decision": "deny_once"},
                {"key": "6", "label": "reject and send guidance to model", "decision": "deny_with_feedback"},
                {"key": "7", "label": "always reject this file", "decision": "deny_always"},
            ],
            metadata=metadata,
        )
        outcome = self._request_approval(req)
        self.store.record(ApprovalKind.EDIT, normalized, outcome)
        return outcome

    # Legacy ensure_* wrappers (raise RuntimeError on denial)

    def ensure_path_access(self, target_path: str, intent: str) -> None:
        """Legacy wrapper: raises ``RuntimeError`` on denial."""
        outcome = self.check_path_access(target_path, intent)
        if outcome.is_denied or outcome.is_unavailable:
            raise RuntimeError(outcome.denial_message(scope=target_path))

    def ensure_command(
        self,
        command: str,
        args: list[str],
        command_cwd: str,
        force_prompt_reason: str | None = None,
    ) -> None:
        """Legacy wrapper: raises ``RuntimeError`` on denial."""
        outcome = self.check_command(command, args, command_cwd, force_prompt_reason)
        if outcome.is_denied or outcome.is_unavailable:
            signature = format_command_signature(command, args)
            raise RuntimeError(outcome.denial_message(scope=signature))

    def ensure_edit(self, target_path: str, diff_preview: str) -> None:
        """Legacy wrapper: raises ``RuntimeError`` on denial."""
        outcome = self.check_edit(target_path, diff_preview)
        if outcome.is_denied or outcome.is_unavailable:
            raise RuntimeError(outcome.denial_message(scope=target_path))
