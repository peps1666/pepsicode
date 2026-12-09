"""Prepare and validate M2 worktrees under a session's execution authority."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

from pepsicode.core.session import load_session
from pepsicode.core.session_tree import recording_session
from pepsicode.execution import process
from pepsicode.execution.filesystem import FILES
from pepsicode.execution.runtime import bind_scope, bind_tool_context, execution_journal_dir, recover_execution_calls
from pepsicode.orchestration.env_common import (
    _DEFAULT_WORKER_TIMEOUT,
    _ENV_DIRS,
    _LOCKFILES,
    _SHA,
    _WORK_ID,
    _literal,
    _lockfile_digests,
    _save_environment,
    _verify_checkout,
    build_manifest,
    environment_paths,
    install_dependencies,
    journal_preparation,
    resume_environment,
)
from pepsicode.orchestration.env_common import (
    attribute_managed_output as attribute_managed_output,
)
from pepsicode.orchestration.env_common import (
    directory_digest as directory_digest,
)
from pepsicode.orchestration.env_common import (
    is_directory_environment as is_directory_environment,
)
from pepsicode.orchestration.env_common import (
    own_dependency_cache as own_dependency_cache,
)
from pepsicode.orchestration.env_common import (
    snapshot_directory_files as snapshot_directory_files,
)
from pepsicode.orchestration.env_prune import prune_environment as prune_environment
from pepsicode.orchestration.env_prune import prune_environments as prune_environments
from pepsicode.orchestration.git_ops import has_worktree_baseline
from pepsicode.orchestration.git_ops import run_git as _git
from pepsicode.orchestration.locks import own_session, own_workspace
from pepsicode.sandbox.bubblewrap import BubblewrapBackend
from pepsicode.sandbox.types import SandboxMode, SandboxPolicy
from pepsicode.tooling import ToolContext


def _current_item(session, work_id):
    task = session.task_control.get("task") or {}
    state = session.task_control.get("orchestration") or {}
    attempt = next((row for row in reversed(state.get("work", [])) if row["work_id"] == work_id), None)
    if (
        attempt is None
        or (attempt["task_id"], attempt["revision"]) != (task.get("id"), task.get("revision"))
        or task.get("status") != "active"
        or attempt["state"] != "queued"
        or attempt["specification"].get("agent_type") != "general"
    ):
        raise ValueError("Work ID must identify a current queued implementation assignment")
    return attempt


def validate_prepared_environment(session, item, scope):
    """Revalidate the saved checkout before a Worker uses it."""
    environment = session.task_control["orchestration"]["environments"][item["work_id"]]
    repo = Path(session.workspace).resolve()
    checkout = _literal(repo / ".pepsi-code" / "m2" / item["work_id"] / "checkout")
    if is_directory_environment(environment):
        if (
            environment["state"] != "prepared"
            or environment["revision"] != item["revision"]
            or Path(environment["worktree"]) != checkout
            or not checkout.is_dir()
        ):
            raise ValueError("The Worker environment does not match the current assignment")
        for name in (".venv", "node_modules"):
            _literal(checkout / name)
    else:
        if (
            environment["state"] != "prepared"
            or environment["revision"] != item["revision"]
            or environment["branch"] != f"codex/m2-{item['work_id']}"
            or Path(environment["worktree"]) != checkout
            or not Path(environment["repository"]).is_relative_to(repo)
        ):
            raise ValueError("The Worker environment does not match the current assignment")
        context = ToolContext(str(repo), permissions=scope.permissions, execution=scope)
        _verify_checkout(context, environment)
    runtime = _literal(checkout.parent / "runtime")
    if any(
        Path(environment["directories"].get(name, "")) != (target := _literal(runtime / name)) or not target.is_dir()
        for name in _ENV_DIRS
    ):
        raise ValueError("A Worker runtime directory is missing or changed")
    return str(checkout), dict(environment["directories"])


def prepare_environment(session_id, work_id, *, scope, base_sha, isolation="workspace"):
    """Prepare one queued work item's environment and return its durable manifest."""
    if isolation not in {"workspace", "hardened"}:
        raise ValueError("Unknown Worker isolation level")
    if isolation == "hardened" and sys.platform != "linux":
        raise ValueError("Only workspace isolation is available for managed preparation")
    if isolation == "hardened":
        BubblewrapBackend()
    if not isinstance(work_id, str) or not _WORK_ID.fullmatch(work_id):
        raise ValueError("Invalid managed work ID")
    if not isinstance(base_sha, str) or not _SHA.fullmatch(base_sha):
        raise ValueError("Provide an explicit committed base SHA")
    if scope.permissions is None or scope.journal is None:
        raise ValueError("Managed preparation requires execution permissions and a journal")
    with own_session(session_id):
        session = load_session(session_id)
        if session is None:
            raise ValueError("Could not load the orchestration session")
        with own_workspace(session.workspace):
            if recover_execution_calls(scope.cwd, session.execution_state):
                raise PermissionError("Reconcile the earlier execution before preparing a worktree")
            return prepare_owned(session, work_id, scope=scope, base_sha=base_sha, isolation=isolation)


def _repair_baseline(session):
    """Latest integration record for the current task revision, when usable.

    After a combined integration fails acceptance, its recorded head is the
    newest traceable baseline: it contains every candidate's committed output,
    so repair attempts dispatched for the same revision continue from it
    instead of restarting from the main workspace. Conflicted or unknown
    integrations have no head and never qualify (B15).
    """
    task = session.task_control.get("task") or {}
    state = session.task_control.get("orchestration") or {}
    records = [
        record
        for record in (state.get("integrations") or {}).values()
        if (record.get("task_id"), record.get("revision")) == (task.get("id"), task.get("revision"))
    ]
    if not records:
        return None
    latest = None
    for record in records:  # insertion-ordered; a later record wins a timestamp tie
        if latest is None or (record.get("created_at") or 0.0) >= (latest.get("created_at") or 0.0):
            latest = record
    if latest.get("state") != "acceptance_failed" or not latest.get("head_sha"):
        return None
    return latest


def prepare_owned(session, work_id, *, scope, isolation, base_sha=None, worker_timeout=_DEFAULT_WORKER_TIMEOUT):
    """Prepare a queued WorkItem while the caller owns the workspace and session."""
    if isolation == "hardened":
        BubblewrapBackend()
    repo = Path(session.workspace).resolve()
    if Path(scope.cwd).resolve() != repo or Path(scope.permissions.workspace_root).resolve() != repo:
        raise ValueError("Execution authority does not match the session workspace")
    if scope.permissions.is_plan_mode or scope.permissions.mode == "read_only":
        raise PermissionError("This execution mode cannot prepare a worktree")
    item = _current_item(session, work_id)
    context = ToolContext(str(repo), permissions=scope.permissions, execution=scope)
    with recording_session(session), bind_scope(scope), bind_tool_context(context):
        scope.check_cancelled()
        if scope.has_unknown:
            raise PermissionError("Reconcile the earlier execution before preparing a worktree")
        journal_path = scope.journal.path.resolve()
        if journal_path.parent != execution_journal_dir(scope.cwd) or journal_path.suffix != ".jsonl":
            raise ValueError("The preparation journal must belong to this workspace")
        saved = session.task_control["orchestration"].get("environments", {}).get(work_id)
        if is_directory_environment(saved) or (
            isolation == "workspace"
            and base_sha is None
            and (not (repo / ".git").exists() or not has_worktree_baseline(context, str(repo)))
        ):
            return _prepare_directory(session, item, context, repo, isolation=isolation, worker_timeout=worker_timeout)
        top = _git(context, repo, "rev-parse", "--show-toplevel").stdout.strip()
        if Path(top).resolve() != repo:
            raise ValueError("Prepare a managed worktree from the repository root")
        common = Path(
            _git(context, repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
        ).resolve()
        if common == repo or not common.is_relative_to(repo):
            raise ValueError("Managed preparation requires Git metadata inside the repository workspace")
        with own_workspace(common):
            if base_sha is None:
                if saved:
                    base_sha = saved["base_sha"]
                    base_integration = saved.get("base_integration")
                else:
                    baseline = _repair_baseline(session)
                    if baseline is not None:
                        base_sha = baseline["head_sha"]
                        base_integration = baseline["integration_id"]
                    else:
                        base_sha = _git(context, repo, "rev-parse", "HEAD").stdout.strip()
                        base_integration = None
            else:
                base_integration = None
            return _prepare(
                session,
                item,
                context,
                repo,
                common,
                base_sha,
                isolation,
                base_integration,
                worker_timeout=worker_timeout,
            )


def _prepare_directory(session, item, context, repo, *, isolation="workspace", worker_timeout=_DEFAULT_WORKER_TIMEOUT):
    """Prepare a directory-isolated Worker workspace when no Git baseline exists."""
    work_id = item["work_id"]
    saved = session.task_control["orchestration"].get("environments", {}).get(work_id)
    root, checkout, paths = environment_paths(repo, work_id)
    if saved:
        if saved["state"] == "prepare_failed" and not saved.get("effect_unknown") and not root.exists():
            saved = None
    if saved:
        if saved["state"] != "prepared":
            raise ValueError("Previous environment preparation requires review")
        if (
            not is_directory_environment(saved)
            or Path(saved["worktree"]) != checkout
            or not checkout.is_dir()
            or saved.get("isolation_requested") != isolation
        ):
            raise ValueError("Saved managed environment does not match the requested identity")
        for name in (".venv", "node_modules"):
            _literal(checkout / name)
        return resume_environment(session, item, saved, paths)

    if root.exists():
        raise ValueError("An unowned managed environment path already exists")
    baseline_files = snapshot_directory_files(repo)
    base_digest = directory_digest(baseline_files)
    manifest = {
        "workspace_kind": "directory",
        "repository": "",
        "base_sha": base_digest,
        "expected_head": base_digest,
        "baseline_files": baseline_files,
        "branch": "",
        **build_manifest(session, item, repo, checkout, paths, isolation, worker_timeout, directory=True),
        "lockfile_digests": {name: baseline_files[name] for name in _LOCKFILES if name in baseline_files},
        "base_integration": None,
    }
    with journal_preparation(session, item, context, manifest, root, checkout) as steps:
        FILES.prepare_worker_directory(context, work_id, baseline_files, _ENV_DIRS)
        if install_dependencies(item, context, repo, checkout, manifest):
            steps.append("dependencies")
    return manifest


def _prepare(
    session,
    item,
    context,
    repo,
    common,
    base_sha,
    isolation="workspace",
    base_integration=None,
    worker_timeout=_DEFAULT_WORKER_TIMEOUT,
):
    work_id = item["work_id"]
    saved = session.task_control["orchestration"].get("environments", {}).get(work_id)
    root, checkout, paths = environment_paths(repo, work_id)
    manifest = {
        "workspace_kind": "git_worktree",
        "repository": str(common),
        "base_sha": base_sha,
        "expected_head": base_sha,
        "branch": f"codex/m2-{work_id}",
        **build_manifest(session, item, repo, checkout, paths, isolation, worker_timeout),
        "lockfile_digests": _lockfile_digests(context, repo, base_sha),
        "base_integration": base_integration,
    }
    if saved:
        if saved["state"] == "prepare_failed" and not saved.get("effect_unknown") and not checkout.exists():
            if root.exists():
                shutil.rmtree(root, ignore_errors=True)
            saved = None
    if saved:
        if saved["state"] != "prepared":
            raise ValueError("Previous environment preparation requires review")
        if any(
            saved.get(key) != value
            for key, value in manifest.items()
            if key not in {"revision", "workspace_kind", "resource_limits"}
        ):
            raise ValueError("Saved managed environment does not match the requested identity")
        _verify_checkout(context, saved)
        return resume_environment(session, item, saved, paths)

    if root.exists():
        raise ValueError("An unowned managed environment path already exists")
    commit = _git(context, repo, "rev-parse", "--verify", f"{base_sha}^{{commit}}").stdout.strip()
    if commit != base_sha:
        raise ValueError("Base SHA must refer to a commit")
    if _git(context, repo, "ls-tree", "--name-only", base_sha, "--", ".env", "settings.local.json").stdout.strip():
        raise ValueError("The requested baseline contains local configuration files")
    branch = manifest["branch"]
    if not _git(context, repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", allowed=(0, 1)).returncode:
        raise ValueError("Managed branch name already exists")
    checkout_started = False
    with journal_preparation(
        session, item, context, manifest, root, checkout, checkout_started=lambda: checkout_started
    ) as steps:
        FILES.mkdir(root)
        context.effect_state = "none"
        _git(context, repo, "worktree", "add", "--no-track", "-b", branch, str(checkout), base_sha)
        checkout_started = True
        _verify_checkout(context, manifest)
        manifest["steps"] = ["checkout"]
        _save_environment(session, work_id, manifest)
        for path in paths.values():
            FILES.mkdir(path)
        if install_dependencies(item, context, repo, checkout, manifest):
            steps.append("dependencies")
        if isolation == "hardened":
            sandbox = BubblewrapBackend()
            probe = sandbox.confine(
                ["/usr/bin/python3", "-I", "-c", "pass"], SandboxPolicy(SandboxMode.WORKSPACE_WRITE, str(checkout))
            )
            process.run(probe.argv, context=context, cwd=checkout, check=True, capture_output=True, timeout=10)
    return manifest
