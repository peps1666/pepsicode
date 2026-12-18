from __future__ import annotations

import fnmatch
import logging
import subprocess
from pathlib import Path

from pepsicode.execution import process as process_service
from pepsicode.execution.filesystem import FILES

log = logging.getLogger(__name__)
LOCAL_CONFIG_FILES = ["settings.local.json", ".env"]


def perform_post_creation_setup(repo_root: str, wt_path: str, symlink_directories: list[str] | None = None) -> None:
    root, wt = Path(repo_root), Path(wt_path)
    _copy_local_configs(root, wt)
    _setup_git_hooks(root, wt)
    _create_symlinks(root, wt, symlink_directories or [])
    _copy_ignored_files(root, wt)


def _copy_local_configs(root: Path, wt: Path) -> None:
    for name in LOCAL_CONFIG_FILES:
        src = root / name
        if src.exists():
            try:
                FILES.copy(src, wt / name)
                log.debug("Copied %s to worktree", name)
            except OSError as e:
                log.warning("Failed to copy %s: %s", name, e)


def _setup_git_hooks(root: Path, wt: Path) -> None:
    hooks_dir = root / ".husky" if (root / ".husky").is_dir() else root / ".git" / "hooks"
    if not hooks_dir.is_dir():
        return
    try:
        from pepsicode.subprocess_utils import hide_window_kwargs

        process_service.run(
            ["git", "config", "core.hooksPath", str(hooks_dir)],
            cwd=str(wt),
            capture_output=True,
            timeout=10,
            **hide_window_kwargs(),
        )
        log.debug("Set core.hooksPath to %s in worktree", hooks_dir)
    except (subprocess.SubprocessError, OSError) as e:
        log.warning("Failed to set hooks path: %s", e)


def _create_symlinks(root: Path, wt: Path, directories: list[str]) -> None:
    for dirname in directories:
        src, dst = root / dirname, wt / dirname
        if not src.exists() or dst.exists() or dst.is_symlink():
            continue
        try:
            FILES.symlink(src, dst)
            log.debug("Symlinked %s to worktree", dirname)
        except OSError as e:
            log.warning("Failed to symlink %s (need admin/dev mode on Windows?): %s", dirname, e)


def _copy_ignored_files(root: Path, wt: Path) -> None:
    include_file = root / ".worktreeinclude"
    if not include_file.exists():
        return
    try:
        patterns = [
            s
            for line in include_file.read_text(encoding="utf-8").splitlines()
            if (s := line.strip()) and not s.startswith("#")
        ]
    except OSError:
        return
    if not patterns:
        return
    try:
        from pepsicode.subprocess_utils import hide_window_kwargs

        result = process_service.run(
            ["git", "ls-files", "--others", "--ignored", "--exclude-standard", "--directory"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=30,
            **hide_window_kwargs(),
        )
        if result.returncode != 0:
            return
        ignored_files = [f.rstrip("/") for f in result.stdout.splitlines() if f.strip()]
    except (subprocess.SubprocessError, OSError):
        return
    for rel_path in ignored_files:
        if not any(fnmatch.fnmatch(rel_path, pat) for pat in patterns):
            continue
        src, dst = root / rel_path, wt / rel_path
        if not src.is_file():
            continue
        try:
            FILES.mkdir(dst.parent)
            FILES.copy(src, dst)
            log.debug("Copied ignored file %s to worktree", rel_path)
        except OSError as e:
            log.warning("Failed to copy ignored file %s: %s", rel_path, e)
