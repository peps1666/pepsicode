"""Command approval policy and task-scoped grant fingerprints."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path

from pepsicode.approval import ApprovalDecision, ApprovalKind, ApprovalOutcome, ApprovalRequest, LocalApprovalBackend
from pepsicode.execution.scope import current_scope
from pepsicode.execution.session_bridge import command_fingerprint, task_workspace_state
from pepsicode.plan_mode import PermissionMode
from pepsicode.sandbox import classify_auto_command_risk, classify_dangerous_command, format_command_signature


def _command_grant_key(command: str, args: list[str], cwd: str) -> str:
    return json.dumps([str(Path(cwd).resolve()), command, args], ensure_ascii=False)


def task_command_key(permissions, command, args, cwd, environment=None, verification=False):
    if (task_ctx := task_workspace_state(current_scope(), permissions.workspace_root)) is None:
        return None
    task, ws_digest = task_ctx
    env = dict(os.environ if environment is None else environment)
    if (executable := shutil.which(command, path=env.get("PATH"))) is None:
        return None
    exe_path = Path(executable).resolve()
    if verification:
        env.pop("PYTHONPYCACHEPREFIX", None)
    return command_fingerprint(
        [
            task["id"],
            task["revision"],
            permissions.mode.value,
            permissions.workspace_root,
            str(Path(cwd).resolve()),
            command,
            args,
            ws_digest,
            str(exe_path),
            hashlib.sha256(exe_path.read_bytes()).hexdigest(),
            env,
        ]
    )


def check_command(
    permissions,
    command: str,
    args: list[str],
    command_cwd: str,
    force_prompt_reason: str | None = None,
    environment=None,
    verification=False,
) -> ApprovalOutcome:
    if permissions.mode == PermissionMode.READ_ONLY or permissions.is_plan_mode:
        return ApprovalOutcome(decision=ApprovalDecision.DENY_ONCE)
    if permissions.mode == PermissionMode.FULL_ACCESS:
        return ApprovalOutcome(decision=ApprovalDecision.ALLOW_ONCE)
    path_outcome = permissions.check_path_access(command_cwd, "command_cwd")
    if path_outcome.is_denied or path_outcome.is_unavailable:
        return path_outcome
    signature, grant_key = format_command_signature(command, args), _command_grant_key(command, args, command_cwd)
    cached = permissions.store.lookup(ApprovalKind.COMMAND, grant_key)
    if cached is not None and cached.is_denied:
        return cached
    if permissions.mode == PermissionMode.TRUST_COMMANDS:
        return ApprovalOutcome(decision=ApprovalDecision.ALLOW_ONCE)
    if permissions.mode == PermissionMode.AUTO:
        if not (reason := classify_auto_command_risk(command, args)):
            return ApprovalOutcome(decision=ApprovalDecision.ALLOW_ONCE)
        summary = "pepsicode wants to run a high-risk command"
    elif permissions.mode == PermissionMode.ASK:
        reason = (
            force_prompt_reason
            or classify_dangerous_command(command, args)
            or "Ask mode requires confirmation before running local commands"
        )
        summary = "pepsicode wants approval for this command"
    else:
        if not (reason := force_prompt_reason or classify_dangerous_command(command, args)):
            return ApprovalOutcome(decision=ApprovalDecision.ALLOW_ONCE)
        summary = (
            "pepsicode wants approval for this command"
            if force_prompt_reason
            else "pepsicode wants to run a dangerous command"
        )
    try:
        task_key = permissions._task_command_key(command, args, command_cwd, environment, verification)
    except (OSError, ValueError):
        task_key = None
    if task_key and task_key in permissions._task_command_grants:
        return ApprovalOutcome(ApprovalDecision.ALLOW_TASK)
    if cached is not None:
        return cached
    if permissions.prompt is None and isinstance(permissions.approval, LocalApprovalBackend):
        return ApprovalOutcome(decision=ApprovalDecision.UNAVAILABLE)
    req = ApprovalRequest(
        kind=ApprovalKind.COMMAND,
        summary=summary,
        details=[f"cwd: {command_cwd}", f"command: {signature}", f"reason: {reason}"],
        scope=signature,
        choices=[
            {"key": "y", "label": "allow once", "decision": "allow_once"},
            *(
                [
                    {
                        "key": "t",
                        "label": "allow this exact command for this task and current inputs",
                        "decision": "allow_task",
                    }
                ]
                if task_key
                else []
            ),
            {"key": "a", "label": "always allow this command", "decision": "allow_always"},
            {"key": "n", "label": "deny once", "decision": "deny_once"},
            {"key": "d", "label": "always deny this command", "decision": "deny_always"},
        ],
        metadata={"cwd": command_cwd, "reason": reason, "command": signature, "argv": [command, *args]},
    )
    outcome = permissions._request_approval(req)
    if outcome.decision == ApprovalDecision.ALLOW_TASK:
        if (
            task_key is None
            or permissions._task_command_key(command, args, command_cwd, environment, verification) != task_key
        ):
            return ApprovalOutcome(ApprovalDecision.DENY_ONCE)
        permissions._task_command_grants.add(task_key)
    permissions.store.record(ApprovalKind.COMMAND, grant_key, outcome)
    return outcome
