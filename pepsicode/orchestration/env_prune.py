"""Retention and delivery checks for pruning managed Worker environments."""

from __future__ import annotations

import shutil
import time
from contextlib import nullcontext
from pathlib import Path

from pepsicode.core.session_tree import checkpoint_execution, recording_session
from pepsicode.execution.runtime import bind_scope, bind_tool_context, recover_execution_calls
from pepsicode.orchestration.env_common import (
    _literal,
    _save_environment,
    _verify_checkout,
    directory_digest,
    is_directory_environment,
    snapshot_directory_files,
)
from pepsicode.orchestration.git_ops import run_git
from pepsicode.orchestration.locks import own_workspace
from pepsicode.tooling import ToolContext


def prune_environment(session, scope, work_id, *, retention_seconds=0, now=None, owns_workspace=False):
    if scope is None or scope.permissions is None or scope.journal is None:
        raise ValueError("Pruning a managed environment requires execution permissions and a journal")
    state = session.task_control.get("orchestration") or {}
    if (
        scope.has_unknown
        or recover_execution_calls(scope.cwd, session.execution_state)
        or any(e.get("state") == "recovery_pending" for e in state.get("effects", []))
    ):
        raise PermissionError("Reconcile the earlier execution before pruning a worktree")
    env = (state.get("environments") or {}).get(work_id)
    if env is None:
        raise ValueError(f"No managed environment for {work_id}")
    if env.get("state") == "pruned":
        return dict(env)
    if env.get("state") != "prepared":
        raise ValueError("Only prepared Worker environments can be pruned")
    repo = Path(session.workspace).resolve()
    root = _literal(repo / ".pepsi-code" / "m2" / work_id)
    checkout = _literal(root / "checkout")
    dir_env = is_directory_environment(env)
    if Path(env["worktree"]) != checkout or (
        not dir_env
        and (env.get("branch") != f"codex/m2-{work_id}" or not Path(env["repository"]).resolve().is_relative_to(repo))
    ):
        raise ValueError("Managed environment does not belong to this workspace")
    lineage = [row for row in state.get("work", []) if row.get("work_id") == work_id]
    if not lineage or any(
        row.get("state") in {"queued", "starting", "stop_requested", "waiting_user", "recovery_pending"}
        for row in lineage
    ):
        raise ValueError("Cannot prune an active or pending Worker environment")
    latest = lineage[-1]
    if latest.get("state") in {"failed", "blocked", "recovery_pending"}:
        raise ValueError("Failed or blocked Worker environments are retained for inspection")
    current_time = time.time() if now is None else now
    if retention_seconds > 0:
        settled_at = latest.get("settled_at")
        if settled_at is None or (current_time - settled_at) < retention_seconds:
            raise ValueError("Worker environment is still within its retention period")
    context = ToolContext(str(repo), permissions=scope.permissions, execution=scope)
    if dir_env:
        if not checkout.is_dir():
            raise ValueError("Worker checkout directory is missing")
        head = directory_digest(snapshot_directory_files(checkout))
    else:
        _verify_checkout(context, env)
        if run_git(context, checkout, "status", "--porcelain", "--untracked-files=all").stdout.strip():
            raise ValueError("Worker worktree has uncommitted or untracked changes")
        head = run_git(context, checkout, "rev-parse", "--verify", "HEAD").stdout.strip()
    if head != env["base_sha"]:
        delivered_ids = {
            r.get("integration_id")
            for r in (state.get("deliveries") or {}).values()
            if r.get("status") in {"local", "delivered"}
        }
        if not any(
            r.get("integration_id") in delivered_ids
            and r.get("state") in {"accepted", "pruned"}
            and (r.get("acceptance") or {}).get("valid") is True
            and (r.get("candidate_heads") or {}).get(work_id) == head
            for r in (state.get("integrations") or {}).values()
        ):
            raise ValueError("Worker environment contains undelivered committed output")
    common_lock = nullcontext() if dir_env else own_workspace(Path(env["repository"]).resolve())
    with (
        nullcontext() if owns_workspace else own_workspace(repo),
        common_lock,
        recording_session(session),
        bind_scope(scope),
        bind_tool_context(context),
    ):
        call_id = f"m2-prune:{work_id}"
        scope.record("tool/started", call_id=call_id, tool="m2_prune_environment", mutating=True)
        checkpoint_execution(scope.snapshot())
        context.effect_state = "none"
        try:
            if not dir_env:
                run_git(context, repo, "worktree", "remove", str(checkout))
            shutil.rmtree(root, ignore_errors=True)
        except Exception:
            unknown = context.effect_state in {"started", "completed", "unknown"}
            if unknown:
                scope.mark_unknown(call_id, tool="m2_prune_environment", work_id=work_id)
            scope.record(
                "tool/settled",
                call_id=call_id,
                state="unknown" if unknown else "failed",
                effect_state="unknown" if unknown else "none",
            )
            raise
        scope.record("tool/settled", call_id=call_id, state="succeeded", effect_state="committed")
        updated = {
            **env,
            "state": "pruned",
            "isolation_effective": None,
            "pruned_at": current_time,
            "pruned_head": head,
        }
        _save_environment(session, work_id, updated)
        return updated


def prune_environments(session, scope, *, retention_seconds=0, now=None, owns_workspace=False):
    pruned, retained = [], {}
    for work_id in list((session.task_control.get("orchestration") or {}).get("environments") or {}):
        try:
            pruned.append(
                prune_environment(
                    session, scope, work_id, retention_seconds=retention_seconds, now=now, owns_workspace=owns_workspace
                )
            )
        except ValueError as error:
            retained[work_id] = str(error)
    return {"pruned": pruned, "retained": retained}
