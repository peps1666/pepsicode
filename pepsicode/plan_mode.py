"""The Plan state machine and its tool and local-command boundaries."""

from __future__ import annotations

import os
import sys
import time
import uuid
from collections.abc import Callable
from enum import Enum
from pathlib import Path
from typing import Any

from pepsicode.approval import ApprovalDecision, ApprovalKind, ApprovalOutcome, ApprovalRequest


class PermissionMode(str, Enum):
    ASK = "ask"
    AUTO = "auto"
    FULL_ACCESS = "full_access"
    # Kept for QQ read-only mode, legacy session restore, and low-level tests.
    READ_ONLY = "read_only"
    TRUST_COMMANDS = "trust_commands"
    DEFAULT = "default"
    PLAN = "plan"


def normalize_access_mode(mode: PermissionMode | str, *, allow_read_only: bool = True) -> PermissionMode:
    """Normalize a user or persisted access mode to the canonical 3-mode model.

    Legacy ``trust_commands`` maps to ``auto`` (never escalates to
    ``full_access``) and legacy ``default`` maps to ``ask``. ``read_only`` is
    retained when ``allow_read_only=True`` so QQ read-only configs and legacy
    read-only sessions keep strict read-only boundaries.
    """
    try:
        candidate = PermissionMode(mode)
    except ValueError as error:
        raise ValueError("Choose ask, auto, or full_access") from error
    if candidate in {PermissionMode.ASK, PermissionMode.DEFAULT}:
        return PermissionMode.ASK
    if candidate in {PermissionMode.AUTO, PermissionMode.TRUST_COMMANDS}:
        return PermissionMode.AUTO
    if candidate == PermissionMode.FULL_ACCESS:
        return PermissionMode.FULL_ACCESS
    if candidate == PermissionMode.READ_ONLY and allow_read_only:
        return PermissionMode.READ_ONLY
    raise ValueError("Choose ask, auto, or full_access")


_PLAN_CONTROL_TOOLS = frozenset({"ask_user", "task", "exit_plan_mode", "load_skill", "todo_write", "task_state"})
_PLAN_FILE_WRITE_TOOLS = frozenset({"write_file", "edit_file"})
_PLAN_READ_ONLY_EXECUTION_STATUS_ACTIONS = frozenset({"inspect", "observe"})

# Prefix applied by ``pepsicode.mcp`` to every MCP-backed tool alias.
MCP_TOOL_PREFIX = "mcp__"


def _normalize_path(target_path: str) -> str:
    return str(Path(target_path).resolve())


def _is_within_directory(root: str, target: str) -> bool:
    """Check if target is within root directory (case-insensitive on Windows)."""
    try:
        resolved_target = Path(target).resolve()
        resolved_root = Path(root).resolve()
        if sys.platform == "win32":
            target_str = str(resolved_target).lower()
            root_str = str(resolved_root).lower()
            return target_str == root_str or target_str.startswith(root_str + os.sep)
        resolved_target.relative_to(resolved_root)
        return True
    except ValueError:
        return False


class PlanModeController:
    def __init__(self, workspace_root: str, mode: PermissionMode | str):
        self.workspace_root = workspace_root
        self.mode = PermissionMode(mode)
        self.previous_mode = self.mode
        self.plan_file_path: str | None = None
        self._plan_followup: str | None = None

    @property
    def access_mode(self) -> PermissionMode:
        return self.previous_mode if self.is_plan_mode else self.mode

    def set_access_mode(self, mode: str) -> None:
        candidate = normalize_access_mode(mode, allow_read_only=True)
        if self.is_plan_mode:
            self.previous_mode = candidate
        else:
            self.mode = candidate

    @property
    def is_plan_mode(self) -> bool:
        return self.mode == PermissionMode.PLAN

    def enter_plan_mode(self) -> str:
        """Enter plan mode and return the sole writable plan path."""
        if not self.is_plan_mode:
            self.previous_mode = self.mode
            stamp = time.strftime("%Y%m%d-%H%M%S")
            suffix = uuid.uuid4().hex[:8]
            plan_path = Path(self.workspace_root) / ".pepsi-code" / "plans" / f"plan-{stamp}-{suffix}.md"
            self.plan_file_path = str(plan_path.resolve())
            if not _is_within_directory(self.workspace_root, self.plan_file_path):
                self.plan_file_path = None
                raise RuntimeError("Plan directory resolves outside the workspace")
            self.mode = PermissionMode.PLAN
        assert self.plan_file_path is not None
        return self.plan_file_path

    def leave_plan_mode(self) -> None:
        """Leave Plan without approving or executing it; retain the file on disk."""
        if self.is_plan_mode:
            self.mode = self.previous_mode
            self.plan_file_path = None
            self._plan_followup = None

    def restore_plan_state(self, mode: str | None, plan_file_path: str | None) -> None:
        """Restore a persisted plan state after validating its workspace path."""
        if mode != PermissionMode.PLAN.value or not plan_file_path:
            return
        candidate = _normalize_path(plan_file_path)
        plans_root = _normalize_path(str(Path(self.workspace_root) / ".pepsi-code" / "plans"))
        if not _is_within_directory(plans_root, candidate):
            return
        self.previous_mode = self.access_mode
        self.mode = PermissionMode.PLAN
        self.plan_file_path = candidate

    def _is_exact_plan_file(self, target_path: str) -> bool:
        if not self.plan_file_path or not target_path:
            return False
        return os.path.normcase(_normalize_path(target_path)) == os.path.normcase(_normalize_path(self.plan_file_path))

    def ensure_tool_allowed(self, tool: Any, parsed: Any, tool_name: str, is_read_only: bool) -> None:
        if self.is_plan_mode and tool_name.startswith(MCP_TOOL_PREFIX) and not is_read_only:
            raise RuntimeError(f"Plan mode denied tool '{tool_name}'. Only read-only MCP tools are allowed.")

        if not self.is_plan_mode:
            return

        if tool_name in _PLAN_CONTROL_TOOLS:
            if tool_name == "task" and isinstance(parsed, dict):
                if tool.modifies_workspace(parsed):
                    raise RuntimeError("Plan mode only allows read-only sub-agents")
            return

        if tool_name == "execution_status":
            action = parsed.get("action", "inspect") if isinstance(parsed, dict) else "inspect"
            if action in _PLAN_READ_ONLY_EXECUTION_STATUS_ACTIONS:
                return
            raise RuntimeError(
                f"Plan mode denied tool '{tool_name}' action '{action}'. "
                "Only read-only inspection and observation are allowed in Plan mode."
            )

        if is_read_only:
            return

        if tool_name in _PLAN_FILE_WRITE_TOOLS and isinstance(parsed, dict):
            target = str(parsed.get("path") or parsed.get("file_path") or "")
            if self._is_exact_plan_file(target):
                return

        raise RuntimeError(
            f"Plan mode denied tool '{tool_name}'. Only read-only tools, planning/session helpers, "
            "explore/plan sub-agents, ask_user, exit_plan_mode, and writes to the active plan file are allowed."
        )

    def ensure_local_command_allowed(self, user_input: str) -> None:
        """Block workspace-mutating local slash commands while Plan or read-only mode is active."""
        parts = user_input.casefold().split()
        if parts[:2] == ["/skills", "install"]:
            if self.is_plan_mode:
                raise RuntimeError(
                    "当前处于 Plan（规划）模式，不能安装 Skill：安装需要执行命令并写入文件。"
                    "请切换到 Build 后重新输入安装命令；切换模式不会自动开始安装。"
                )
            if self.mode == PermissionMode.READ_ONLY:
                raise RuntimeError(
                    "当前为 read_only（只读）权限，不能安装 Skill。"
                    "请通过 /permissions 选择允许命令审批的权限模式后重试。"
                )
        if self.mode == PermissionMode.READ_ONLY:
            if parts[:2] in (
                ["/worktree", "create"],
                ["/worktree", "exit"],
                ["/worktree", "cleanup"],
                ["/hooks", "trust"],
            ):
                raise RuntimeError(f"Read-only mode denied local command: {user_input}")
        if not self.is_plan_mode:
            return
        text = user_input.strip()
        command_parts = text.casefold().split()
        is_blocked_worktree = len(command_parts) >= 2 and command_parts[:2] in (
            ["/worktree", "create"],
            ["/worktree", "enter"],
            ["/worktree", "exit"],
            ["/worktree", "cleanup"],
        )
        is_hook_trust = len(command_parts) >= 2 and command_parts[:2] == ["/hooks", "trust"]
        is_transcript_save = bool(command_parts) and command_parts[0] == "/transcript-save"
        if is_transcript_save or is_blocked_worktree or is_hook_trust:
            raise RuntimeError(f"Plan mode denied local command: {text}")

    def request_plan_approval(self, request_approval: Callable[[ApprovalRequest], ApprovalOutcome]) -> dict[str, str]:
        """Show the active plan for approval and update the mode atomically."""
        if not self.is_plan_mode:
            return {"status": "error", "message": "Not currently in Plan mode."}
        if not self.plan_file_path:
            return {"status": "error", "message": "No active plan file."}
        plan_path = Path(self.plan_file_path)
        if not plan_path.is_file():
            return {"status": "error", "message": "The plan file does not exist yet."}
        content = plan_path.read_text(encoding="utf-8").strip()
        if not content:
            return {"status": "error", "message": "The plan file is empty."}

        req = ApprovalRequest(
            kind=ApprovalKind.PLAN,
            summary="Review the implementation plan",
            details=[f"plan: {self.plan_file_path}", "", content],
            scope=self.plan_file_path,
            choices=[
                {"key": "1", "label": "approve and execute", "decision": "allow_once"},
                {"key": "2", "label": "request changes", "decision": "deny_with_feedback"},
                {"key": "3", "label": "keep planning", "decision": "deny_once"},
            ],
        )
        outcome = request_approval(req)

        if outcome.is_unavailable:
            return {
                "status": "error",
                "message": "Plan approval requires an interactive terminal; Plan mode remains active.",
            }
        if outcome.decision == ApprovalDecision.ALLOW_ONCE:
            self.mode = self.previous_mode
            self._plan_followup = (
                "The plan has been approved. Execute it now "
                "(if the plan includes a TDD test plan, write and run the failing tests first before implementing the changes):\n\n"
                f"{content}"
            )
            return {"status": "approved", "message": "Plan approved. Exiting Plan mode."}
        if outcome.decision == ApprovalDecision.DENY_WITH_FEEDBACK:
            feedback = outcome.feedback
            if feedback:
                self._plan_followup = (
                    "Revise the plan and TDD test cases in the plan file using this feedback, "
                    "then call exit_plan_mode again for review:\n\n"
                    f"{feedback}"
                )
                return {"status": "feedback", "message": "Plan changes requested."}
        return {"status": "pending", "message": "Plan was not approved; Plan mode remains active."}

    def consume_plan_followup(self) -> str | None:
        followup = self._plan_followup
        self._plan_followup = None
        return followup
