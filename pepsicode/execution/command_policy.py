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
    """Fingerprint the exact task, command, inputs and environment for a grant."""
    task_context = task_workspace_state(current_scope(), permissions.workspace_root)
    if task_context is None:
        return None
    task, workspace_digest = task_context
    environment = dict(os.environ if environment is None else environment)
    executable = shutil.which(command, path=environment.get("PATH"))
    if executable is None:
        return None
    executable = str(Path(executable).resolve())
    executable_version = hashlib.sha256(Path(executable).read_bytes()).hexdigest()
    if verification:
        environment.pop("PYTHONPYCACHEPREFIX", None)
    return command_fingerprint(
        [
            task["id"],
            task["revision"],
            permissions.mode.value,
            permissions.workspace_root,
            str(Path(cwd).resolve()),
            command,
            args,
            workspace_digest,
            executable,
            executable_version,
            environment,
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
    """Check whether a command can run, returning a typed outcome."""
    if permissions.mode == PermissionMode.READ_ONLY or permissions.is_plan_mode:
        return ApprovalOutcome(decision=ApprovalDecision.DENY_ONCE)
    if permissions.mode == PermissionMode.FULL_ACCESS:
        return ApprovalOutcome(decision=ApprovalDecision.ALLOW_ONCE)
    # 1. Path check on cwd
    path_outcome = permissions.check_path_access(command_cwd, "command_cwd")
    if path_outcome.is_denied or path_outcome.is_unavailable:
        return path_outcome

    # 2. Explicit denial for this exact command and cwd always wins.
    signature = format_command_signature(command, args)
    grant_key = _command_grant_key(command, args, command_cwd)
    cached = permissions.store.lookup(ApprovalKind.COMMAND, grant_key)
    if cached is not None and cached.is_denied:
        return cached

    if permissions.mode == PermissionMode.TRUST_COMMANDS:
        return ApprovalOutcome(decision=ApprovalDecision.ALLOW_ONCE)

    # 3. Mode-specific command risk / prompt policy
    if permissions.mode == PermissionMode.AUTO:
        # Codex-style auto-approval: normal workspace commands run without
        # prompting; high-risk, destructive, remote or system commands ask.
        reason = classify_auto_command_risk(command, args)
        if not reason:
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
        # Legacy DEFAULT mode keeps existing prompt behavior for direct callers.
        reason = force_prompt_reason or classify_dangerous_command(command, args)
        if not reason:
            return ApprovalOutcome(decision=ApprovalDecision.ALLOW_ONCE)
        summary = (
            "pepsicode wants to run a dangerous command"
            if not force_prompt_reason
            else "pepsicode wants approval for this command"
        )

    # 4. Check allow cache
    try:
        task_key = permissions._task_command_key(command, args, command_cwd, environment, verification)
    except (OSError, ValueError):
        task_key = None
    if task_key and task_key in permissions._task_command_grants:
        return ApprovalOutcome(ApprovalDecision.ALLOW_TASK)
    if cached is not None:
        return cached

    # 5. Prompt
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
