"""Shared preparation, persistence and identity checks for managed environments."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from pepsicode.core.session_tree import checkpoint_execution
from pepsicode.core.task_control import edit_control
from pepsicode.execution import process
from pepsicode.execution.filesystem import FILES
from pepsicode.orchestration.git_ops import checkout_head, run_git
from pepsicode.orchestration.locks import own_workspace
from pepsicode.tooling import ToolContext

_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_WORK_ID = re.compile(r"[0-9a-f]{32}\Z")
_ENV_DIRS = ("dependencies", "build", "tmp", "test-data")
_DIR_EXCLUDED_NAMES = frozenset(
    {
        ".git",
        ".pepsi-code",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)
_DIR_MAX_FILES = 5000
_DIR_MAX_BYTES = 128 * 1024 * 1024
_DEFAULT_WORKER_TIMEOUT = 300
_LOCKFILES = (
    "pyproject.toml",
    "uv.lock",
    "poetry.lock",
    "requirements.txt",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "Cargo.lock",
)
_PORT_BASE = 40000
_PORT_SPAN = 10
_PORT_SLOTS = 2000


def own_dependency_cache(repo):
    """Serialize shared dependency-cache access across managed Worker environments."""
    lock_dir = Path(repo).resolve() / ".pepsi-code" / "m2"
    FILES.mkdir(lock_dir)
    return own_workspace(lock_dir / "cache.lock")


def _lockfile_digests(context, repo, base_sha):
    result = run_git(context, repo, "ls-tree", base_sha, "--", *_LOCKFILES, allowed=(0, 128))
    if result.returncode != 0:
        return {}
    digests = {}
    for line in result.stdout.splitlines():
        meta, _, path = line.partition("\t")
        parts = meta.split()
        if path and len(parts) >= 3:
            digests[path.strip()] = parts[2].strip()
    return digests


def _allocate_port_range(session, work_id):
    environments = (session.task_control.get("orchestration") or {}).get("environments") or {}
    existing = environments.get(work_id)
    if isinstance(existing, dict) and isinstance(existing.get("port_range"), dict):
        return dict(existing["port_range"])
    used = {
        env["port_range"].get("start")
        for wid, env in environments.items()
        if wid != work_id
        and isinstance(env, dict)
        and env.get("state") != "pruned"
        and isinstance(env.get("port_range"), dict)
    }
    slot = int(work_id[:8], 16) % _PORT_SLOTS
    for offset in range(_PORT_SLOTS):
        start = _PORT_BASE + ((slot + offset) % _PORT_SLOTS) * _PORT_SPAN
        if start not in used:
            return {"start": start, "end": start + _PORT_SPAN - 1}
    raise ValueError("No free managed Worker port range available")


def snapshot_directory_files(root: Path, *, max_files=_DIR_MAX_FILES, max_bytes=_DIR_MAX_BYTES) -> dict[str, str]:
    """Snapshot regular files under ``root`` as ``{posix_rel_path: sha256}``."""
    base = Path(root).resolve()
    files: dict[str, str] = {}
    total_bytes = 0
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in _DIR_EXCLUDED_NAMES and (Path(dirpath) / name).resolve() == Path(dirpath) / name
        )
        for name in sorted(filenames):
            if name in _DIR_EXCLUDED_NAMES:
                continue
            path = Path(dirpath) / name
            if path.resolve() != path or not path.is_file():
                continue
            if len(files) >= max_files:
                raise ValueError(f"Directory workspace snapshot exceeds {max_files} files")
            data = path.read_bytes()
            total_bytes += len(data)
            if total_bytes > max_bytes:
                raise ValueError(f"Directory workspace snapshot exceeds {max_bytes // (1024 * 1024)} MiB")
            rel = path.relative_to(base).as_posix()
            files[rel] = hashlib.sha256(data).hexdigest()
    return files


def directory_digest(files: dict[str, str]) -> str:
    """Deterministic SHA-256 digest of a directory file-hash map."""
    payload = json.dumps(files, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def is_directory_environment(environment: dict | None) -> bool:
    return isinstance(environment, dict) and environment.get("workspace_kind") == "directory"


def _resource_limits(isolation, worker_timeout=_DEFAULT_WORKER_TIMEOUT):
    return {
        "wall_time_seconds": {"limit": worker_timeout, "enforcement": "enforced"},
        "ipc_frame_bytes": {"limit": 65536, "enforcement": "enforced"},
        "ipc_messages": {"limit": 256, "enforcement": "enforced"},
        "process_tree": {"limit": "owned_group_or_job", "enforcement": "enforced"},
        "tmpfs_bytes": {
            "limit": 67108864 if isolation == "hardened" else None,
            "enforcement": "enforced" if isolation == "hardened" else "unsupported",
        },
        "cpu": {"limit": None, "enforcement": "unsupported"},
        "memory_bytes": {"limit": None, "enforcement": "unsupported"},
        "max_processes": {"limit": None, "enforcement": "unsupported"},
        "disk_bytes": {"limit": None, "enforcement": "unsupported"},
    }


def _literal(path):
    if path.resolve() != path or path.is_symlink():
        raise ValueError(f"Managed environment path redirects elsewhere: {path}")
    return path


def _save_environment(session, work_id, environment):
    with edit_control(session=session) as control:
        control["orchestration"].setdefault("environments", {})[work_id] = dict(environment)


def _verify_checkout(context, environment):
    checkout = _literal(Path(environment["worktree"]))
    top = run_git(context, checkout, "rev-parse", "--show-toplevel").stdout.strip()
    if Path(top).resolve() != checkout:
        raise ValueError("Managed checkout no longer has its own Git worktree")
    common = run_git(context, checkout, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    branch, head = checkout_head(context, checkout)
    if Path(common).resolve() != Path(environment["repository"]) or branch != environment["branch"]:
        raise ValueError("Managed worktree repository or branch changed")
    updates = environment.get("head_updates") or []
    expected_current = (
        (updates[-1].get("to") if isinstance(updates[-1], dict) else None) if updates else environment["expected_head"]
    )
    if not isinstance(expected_current, str) or not _SHA.fullmatch(expected_current) or head != expected_current:
        raise ValueError("Managed worktree repository, branch or HEAD changed")
    if expected_current != environment["expected_head"] and not _continues_from(
        context, checkout, head, environment["expected_head"]
    ):
        raise ValueError("Managed worktree repository, branch or HEAD changed")
    for name in (".venv", "node_modules"):
        _literal(checkout / name)


def _continues_from(context, checkout, head, expected_head):
    """True when ``head`` sits on top of the recorded baseline (attribution check).

    Commits that continue linearly from ``expected_head`` on the managed branch
    belong to this work item's attempts. A rewritten, rewound or unrelated head
    is not attributable and must be reviewed before any Worker reuses the
    checkout.
    """
    if not _SHA.fullmatch(head) or not _SHA.fullmatch(expected_head):
        return False
    return (
        run_git(context, checkout, "merge-base", "--is-ancestor", expected_head, head, allowed=(0, 1)).returncode == 0
    )


def attribute_managed_output(session, item, scope):
    """Record one settled attempt's committed output as managed-work provenance.

    Called after an attempt settles, while the host still owns the session.
    Only linear continuations of the recorded baseline are attributable; the
    manifest keeps the bounded attempt→head history and ``expected_head`` stays
    the prepared baseline so later candidates and integrations compare against
    the same recorded identity.
    """
    environment = session.task_control.get("orchestration", {}).get("environments", {}).get(item["work_id"])
    if not environment or environment.get("state") != "prepared" or is_directory_environment(environment):
        return None
    checkout = Path(environment["worktree"])
    context = ToolContext(str(Path(session.workspace).resolve()), permissions=scope.permissions, execution=scope)
    branch, head = checkout_head(context, checkout)
    expected = environment["expected_head"]
    if branch != environment["branch"] or head == expected or not _SHA.fullmatch(head):
        return None
    if not _continues_from(context, checkout, head, expected):
        return None
    updated = dict(environment)
    updates = [dict(row) for row in updated.get("head_updates", [])][-7:]
    updates.append({"attempt_id": item["attempt_id"], "from": expected, "to": head, "at": time.time()})
    updated["head_updates"] = updates
    _save_environment(session, item["work_id"], updated)
    return updated


def environment_paths(repo, work_id):
    root = _literal(repo / ".pepsi-code" / "m2" / work_id)
    checkout = _literal(root / "checkout")
    support = _literal(root / "runtime")
    return root, checkout, {name: str(_literal(support / name)) for name in _ENV_DIRS}


def build_manifest(session, item, repo, checkout, paths, isolation, worker_timeout, *, directory=False):
    return {
        "worktree": str(checkout),
        "directories": paths,
        "port_range": _allocate_port_range(session, item["work_id"]),
        "cache_policy": {
            "mode": "isolated_per_worker",
            "shared_cache_lock": str(_literal(repo / ".pepsi-code" / "m2") / "cache.lock"),
            "writable_symlinks_allowed": False,
        },
        "environment_contract": {
            "runtime_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "env_keys": [
                "PATH",
                "TMP",
                "TEMP",
                "TMPDIR",
                "PIP_CACHE_DIR",
                "npm_config_cache",
                "PYTHONPYCACHEPREFIX",
                "PEPSI_WORKER_PORT_START",
                "PEPSI_WORKER_PORT_END",
                "PEPSI_TEST_DATA_DIR",
            ],
            "test_data_source": paths["test-data"],
            "network_policy": "loopback_only" if isolation == "hardened" and not directory else "workspace_policy",
        },
        "resource_limits": _resource_limits(isolation, worker_timeout=worker_timeout),
        "revision": item["revision"],
        "isolation_requested": isolation,
        "isolation_effective": isolation,
    }


def resume_environment(session, item, saved, paths):
    if not all(Path(path).is_dir() for path in paths.values()):
        raise ValueError("A managed runtime directory is missing")
    if saved["revision"] != item["revision"]:
        saved = {**saved, "revision": item["revision"]}
        _save_environment(session, item["work_id"], saved)
    return saved


def install_dependencies(item, context, repo, checkout, manifest):
    install_cmd = (item.get("specification") or {}).get("install_command")
    if install_cmd is None:
        return False
    if (
        not isinstance(install_cmd, list)
        or not install_cmd
        or not all(isinstance(part, str) and part for part in install_cmd)
    ):
        raise ValueError("Worker install_command must be a non-empty list of strings")
    paths, port_range = manifest["directories"], manifest["port_range"]
    install_env = {
        name: os.environ[name]
        for name in ("PATH", "SystemRoot", "WINDIR", "SystemDrive", "PATHEXT", "COMSPEC")
        if name in os.environ
    }
    # Give either checkout strategy a usable home without inheriting the
    # operator's package-manager configuration.
    install_env.update(
        HOME=paths["tmp"],
        TMP=paths["tmp"],
        TEMP=paths["tmp"],
        TMPDIR=paths["tmp"],
        PIP_CACHE_DIR=str(Path(paths["dependencies"]) / "pip-cache"),
        npm_config_cache=str(Path(paths["dependencies"]) / "npm-cache"),
        PYTHONPYCACHEPREFIX=str(Path(paths["build"]) / "python-cache"),
        PEPSI_WORKER_PORT_START=str(port_range["start"]),
        PEPSI_WORKER_PORT_END=str(port_range["end"]),
        PEPSI_TEST_DATA_DIR=str(paths["test-data"]),
    )
    if os.name == "nt":
        install_env["USERPROFILE"] = paths["tmp"]
    with own_dependency_cache(repo):
        process.run(
            install_cmd,
            context=context,
            cwd=checkout,
            env=install_env,
            check=True,
            capture_output=True,
            timeout=60,
            reason="Install dependencies inside the managed Worker environment",
        )
    return True


@contextmanager
def journal_preparation(session, item, context, manifest, root, checkout, *, checkout_started=lambda: False):
    work_id = item["work_id"]
    directory = is_directory_environment(manifest)
    isolation = manifest["isolation_requested"]
    manifest.update(state="prepare_pending", steps=[], isolation_effective=None)
    _save_environment(session, work_id, manifest)
    manifest["state"] = "preparing"
    _save_environment(session, work_id, manifest)
    scope = context.execution
    call_id = f"m2-prepare:{work_id}"
    details = {"workspace_kind": "directory"} if directory else {}
    scope.record("orchestration/environment_preparing", work_id=work_id, **details)
    checkpoint_execution(scope.snapshot())
    scope.record("tool/started", call_id=call_id, tool="m2_prepare_environment", mutating=True)
    context.effect_state = "none"
    steps = ["checkout", "directories"]
    try:
        yield steps
        manifest.update(state="prepared", steps=steps, isolation_effective=isolation)
        _save_environment(session, work_id, manifest)
    except Exception as error:
        # Directory preparation is a single filesystem operation. Git creates
        # shared metadata before it creates the support directories.
        if directory:
            unknown = context.effect_state != "none"
        else:
            unknown = checkout_started() or context.effect_state in {"started", "completed", "unknown"}
        if unknown:
            scope.mark_unknown(call_id, tool="m2_prepare_environment", work_id=work_id)
        scope.record(
            "tool/settled",
            call_id=call_id,
            state="unknown" if unknown else "blocked" if directory and isinstance(error, PermissionError) else "failed",
            effect_state="unknown" if unknown else "none",
        )
        if not directory and not unknown and not checkout.exists() and root.exists():
            shutil.rmtree(root, ignore_errors=True)
        manifest.update(
            state="prepare_failed", isolation_effective=None, effect_unknown=bool(unknown), error=str(error)[:1000]
        )
        _save_environment(session, work_id, manifest)
        raise
    scope.record("tool/settled", call_id=call_id, state="succeeded", effect_state="committed")
