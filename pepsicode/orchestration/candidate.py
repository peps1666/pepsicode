"""Candidate records for delivered Worker outputs (M4 §20.2)."""

from __future__ import annotations

import time
from pathlib import Path

from pepsicode.core.task_control import edit_control
from pepsicode.orchestration.environment import directory_digest, is_directory_environment, snapshot_directory_files
from pepsicode.orchestration.git_ops import checkout_head, run_git
from pepsicode.orchestration.store import require_active_task
from pepsicode.tooling import ToolContext

_MAX_CHANGED_FILES = 32


def _save_candidate(session, work_id, record):
    with edit_control(session=session) as control:
        control.setdefault("orchestration", {}).setdefault("candidates", {})[work_id] = record
    return record


def _ready_attempt(session, work_id, task):
    state = session.task_control.get("orchestration") or {}
    lineage = [row for row in state.get("work", []) if row.get("work_id") == work_id]
    if not lineage:
        raise ValueError(f"No orchestration attempt for work item {work_id}")
    latest = lineage[-1]
    if (latest["task_id"], latest["revision"]) != (task["id"], task["revision"]):
        raise ValueError("Candidate belongs to another task revision")
    if latest.get("state") != "result_ready":
        raise ValueError(
            f"Work item {work_id} is in state {latest['state']!r}; "
            "only a settled 'result_ready' attempt can become a candidate"
        )
    env = state.get("environments", {}).get(work_id)
    if env is None or env.get("state") != "prepared" or env.get("revision") != latest["revision"]:
        raise ValueError("The attempt has no prepared managed environment")
    return latest, env


def _head_info(context, checkout):
    branch, head = checkout_head(context, checkout)
    return branch, head, run_git(context, checkout, "status", "--porcelain").stdout.strip()


def _diff_summary(context, checkout, base_sha):
    stat = run_git(context, checkout, "diff", "--shortstat", f"{base_sha}..HEAD").stdout.strip()
    numstat = run_git(context, checkout, "diff", "--numstat", f"{base_sha}..HEAD").stdout.splitlines()
    files = [line.split("\t", 2)[-1].strip() for line in numstat if line.strip()]
    return {
        "shortstat": stat[:400],
        "changed_files": files[:_MAX_CHANGED_FILES],
        "changed_files_truncated": len(files) > _MAX_CHANGED_FILES,
    }


def record_candidate(session, scope, work_id):
    task = require_active_task(session, "candidate recording")
    latest, env = _ready_attempt(session, work_id, task)
    if scope is None or scope.permissions is None:
        raise ValueError("Candidate recording requires an execution authority")
    checkout = Path(env["worktree"])
    base = {
        "work_id": work_id,
        "attempt_id": latest["attempt_id"],
        "task_id": task["id"],
        "revision": task["revision"],
        "base_sha": env["base_sha"],
        "worktree": str(checkout),
        "state": "recorded",
        "recorded_at": time.time(),
    }
    if is_directory_environment(env):
        if not checkout.is_dir():
            raise ValueError("The candidate workspace directory is missing")
        baseline = dict(env.get("baseline_files") or {})
        current = snapshot_directory_files(checkout)
        added = {p: s for p, s in current.items() if p not in baseline}
        modified = {p: s for p, s in current.items() if p in baseline and baseline[p] != s}
        deleted = sorted(p for p in baseline if p not in current)
        if not added and not modified and not deleted:
            raise ValueError("The candidate workspace has no changes beyond the baseline")
        changed = sorted({*added, *modified, *deleted})
        return _save_candidate(
            session,
            work_id,
            {
                "workspace_kind": "directory",
                **base,
                "baseline_files": baseline,
                "branch": "",
                "head_sha": directory_digest(current),
                "shortstat": f"{len(changed)} file(s) changed (+{len(added)} ~{len(modified)} -{len(deleted)})",
                "changed_files": changed[:_MAX_CHANGED_FILES],
                "changed_files_truncated": len(changed) > _MAX_CHANGED_FILES,
                "changes": {"added": added, "modified": modified, "deleted": deleted},
            },
        )
    context = ToolContext(str(Path(session.workspace).resolve()), permissions=scope.permissions, execution=scope)
    branch, head, dirty = _head_info(context, checkout)
    if dirty:
        raise ValueError("The candidate worktree has uncommitted changes; the Worker must commit its deliverable")
    if head == env["base_sha"]:
        raise ValueError("The candidate worktree has no commits beyond the base SHA")
    return _save_candidate(
        session,
        work_id,
        {**base, "branch": branch, "head_sha": head, **_diff_summary(context, checkout, env["base_sha"])},
    )


def validate_candidate(session, scope, work_id):
    state = session.task_control.get("orchestration") or {}
    record = (state.get("candidates") or {}).get(work_id)
    if record is None:
        raise ValueError(f"No candidate record for work item {work_id}")
    if record.get("state") == "stale":
        return record
    checkout = Path(record["worktree"])
    stale_reason = None
    if not checkout.is_dir():
        env = (state.get("environments") or {}).get(work_id) or {}
        if env.get("state") == "pruned" and env.get("pruned_head") == record.get("head_sha"):
            return record
        stale_reason = "worktree is missing"
    elif record.get("workspace_kind") == "directory":
        if directory_digest(snapshot_directory_files(checkout)) != record["head_sha"]:
            stale_reason = "workspace directory contents changed"
    else:
        ctx = ToolContext(str(session.workspace), permissions=scope.permissions, execution=scope)
        if _head_info(ctx, checkout)[:2] != (record["branch"], record["head_sha"]):
            stale_reason = "worktree head or branch changed"
    if stale_reason:
        return _save_candidate(session, work_id, {**record, "state": "stale", "stale_reason": stale_reason})
    return record
