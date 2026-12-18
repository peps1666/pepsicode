from __future__ import annotations

import logging
import os
import subprocess
from datetime import datetime
from pathlib import Path

from pepsicode.core.git_meta import read_git_head
from pepsicode.execution import process as process_service
from pepsicode.execution.filesystem import FILES
from pepsicode.worktree.changes import count_worktree_changes
from pepsicode.worktree.models import Worktree, WorktreeSession
from pepsicode.worktree.session import load_worktree_session, save_worktree_session
from pepsicode.worktree.setup import perform_post_creation_setup
from pepsicode.worktree.slug import flatten_slug, validate_slug

log = logging.getLogger(__name__)
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": ""}


class WorktreeError(Exception):
    """Raised on worktree operation failures."""


class WorktreeManager:
    """Manage isolated git worktrees under ``<repo>/.pepsi-code/worktrees/``."""

    def __init__(
        self, repo_root: str, symlink_directories: list[str] | None = None, worktree_dir: str | None = None
    ) -> None:
        self.repo_root = repo_root
        self.symlink_directories = symlink_directories or []
        self._pepsi_dir = Path(repo_root) / ".pepsi-code"
        self.worktree_dir = worktree_dir or str(self._pepsi_dir / "worktrees")
        self.active: dict[str, Worktree] = {}
        self.current_session: WorktreeSession | None = None

    def _run_git(self, args: list[str], cwd: str | None = None, timeout: int = 60) -> subprocess.CompletedProcess[str]:
        from pepsicode.subprocess_utils import hide_window_kwargs

        return process_service.run(
            ["git", *args],
            cwd=cwd or self.repo_root,
            capture_output=True,
            text=True,
            timeout=timeout,
            **hide_window_kwargs(),
            stdin=subprocess.DEVNULL,
            env={**os.environ, **GIT_ENV},
        )

    @staticmethod
    def read_worktree_head_sha(wt_path: str) -> str | None:
        return read_git_head(wt_path, worktree_only=True)

    def create(self, name: str, base_branch: str = "HEAD") -> Worktree:
        if err := validate_slug(name):
            raise WorktreeError(err)
        if name in self.active:
            raise WorktreeError(f"worktree already exists: {name}")
        flat_slug = flatten_slug(name)
        wt_path, branch_name = os.path.join(self.worktree_dir, flat_slug), f"worktree-{flat_slug}"
        if (head_sha := self.read_worktree_head_sha(wt_path)) is not None:
            log.info("Fast recovery: reusing existing worktree at %s", wt_path)
            wt = Worktree(name=name, path=wt_path, branch=branch_name, based_on=base_branch, head_commit=head_sha)
            self.active[name] = wt
            return wt
        FILES.mkdir(self.worktree_dir)
        result = self._run_git(["worktree", "add", "-B", branch_name, wt_path, base_branch])
        if result.returncode != 0:
            raise WorktreeError(f"git worktree add failed: {result.stderr.strip() or result.stdout.strip()}")
        perform_post_creation_setup(self.repo_root, wt_path, symlink_directories=self.symlink_directories)
        wt = Worktree(
            name=name,
            path=wt_path,
            branch=branch_name,
            based_on=base_branch,
            head_commit=self.read_worktree_head_sha(wt_path) or "",
            created=datetime.now(),
        )
        self.active[name] = wt
        return wt

    def enter(self, name: str) -> WorktreeSession:
        wt = self.active.get(name)
        if wt is None:
            raise WorktreeError(f"worktree not found: {name}")
        session = WorktreeSession(
            original_cwd=os.getcwd(),
            worktree_path=wt.path,
            worktree_name=name,
            original_branch=self._get_current_branch(),
            original_head_commit=self._get_head_commit(),
        )
        self.current_session = session
        save_worktree_session(self._pepsi_dir, session)
        return session

    def exit(self, name: str, action: str = "keep", discard_changes: bool = False) -> None:
        wt = self.active.get(name)
        if wt is None:
            raise WorktreeError(f"worktree not found: {name}")
        if action == "remove" and not discard_changes:
            changes = count_worktree_changes(wt.path, wt.head_commit)
            if changes.uncommitted > 0 or changes.new_commits > 0:
                raise WorktreeError(
                    f"worktree has changes ({changes.uncommitted} uncommitted, {changes.new_commits} new commits). "
                    "Set discard_changes=True to force removal."
                )
        self.current_session = None
        save_worktree_session(self._pepsi_dir, None)
        if action == "remove":
            self._remove_worktree(name, wt)

    def _remove_worktree(self, name: str, wt: Worktree) -> None:
        result = self._run_git(["worktree", "remove", "--force", wt.path])
        if result.returncode != 0:
            log.warning("git worktree remove failed: %s", result.stderr.strip())
        self._run_git(["branch", "-D", f"worktree-{flatten_slug(name)}"])
        self.active.pop(name, None)

    def list_worktrees(self) -> list[Worktree]:
        if os.path.isdir(self.worktree_dir):
            active_slugs = {flatten_slug(wt.name) for wt in self.active.values()}
            for entry in os.scandir(self.worktree_dir):
                if not entry.is_dir() or entry.name in active_slugs:
                    continue
                if (head_sha := self.read_worktree_head_sha(entry.path)) is None:
                    continue
                slug = entry.name
                self.active[slug] = Worktree(
                    name=slug, path=entry.path, branch=f"worktree-{slug}", based_on="unknown", head_commit=head_sha
                )
                active_slugs.add(slug)
        return list(self.active.values())

    def restore_session(self) -> WorktreeSession | None:
        session = load_worktree_session(self._pepsi_dir)
        if session is None:
            return None
        if (head_sha := self.read_worktree_head_sha(session.worktree_path)) is None:
            save_worktree_session(self._pepsi_dir, None)
            return None
        self.active[session.worktree_name] = Worktree(
            name=session.worktree_name,
            path=session.worktree_path,
            branch=f"worktree-{flatten_slug(session.worktree_name)}",
            based_on="unknown",
            head_commit=head_sha,
        )
        self.current_session = session
        return session

    def status(self) -> dict:
        cur = self.current_session
        return {
            "repo_root": self.repo_root,
            "worktree_dir": self.worktree_dir,
            "active_worktrees": [
                {
                    "name": wt.name,
                    "path": wt.path,
                    "branch": wt.branch,
                    "based_on": wt.based_on,
                    "head_commit": wt.head_commit[:12] if wt.head_commit else "",
                    "created": wt.created.isoformat(timespec="seconds"),
                }
                for wt in self.active.values()
            ],
            "current_session": {
                "worktree_name": cur.worktree_name,
                "worktree_path": cur.worktree_path,
                "original_cwd": cur.original_cwd,
                "original_branch": cur.original_branch,
            }
            if cur
            else None,
        }

    def _git_stdout(self, args: list[str], default: str) -> str:
        try:
            res = self._run_git(args)
            return res.stdout.strip() if res.returncode == 0 else default
        except (subprocess.SubprocessError, OSError):
            return default

    def _get_current_branch(self) -> str:
        return self._git_stdout(["rev-parse", "--abbrev-ref", "HEAD"], "HEAD")

    def _get_head_commit(self) -> str:
        return self._git_stdout(["rev-parse", "HEAD"], "")
