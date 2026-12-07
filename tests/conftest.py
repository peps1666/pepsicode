"""Keep PepsiCode user state and child processes inside each test's temp directory."""

import os
import shutil
import ssl
import subprocess
from functools import cache
from importlib import import_module
from itertools import count
from pathlib import Path

import pytest

REAL_STATE_DIR = Path.home() / ".pepsi-code"

# Import the modules with bound paths before overriding the home directory.
# Otherwise a lazy import could retain the first test's paths.
BOUND_PATH_MODULES = (
    "config",
    "approval.store",
    "cli.cli_commands",
    "cli.install",
    "context.context_manager",
    "context.history",
    "context.memory",
    "context.memory_store",
    "core.session",
    "core.task_tracker",
    "hooks.loader",
    "hooks.trust",
    "logging_config",
    "workspace_permissions",
)


@pytest.fixture(scope="session")
def isolated_homes(tmp_path_factory):
    root = tmp_path_factory.mktemp("homes", numbered=False)
    return (root / str(index) for index in count())


@pytest.fixture(scope="session")
def bound_user_state_paths():
    paths = []
    for name in BOUND_PATH_MODULES:
        module = import_module(f"pepsicode.{name}")
        for attribute, value in vars(module).items():
            if isinstance(value, Path) and value.is_relative_to(REAL_STATE_DIR):
                paths.append((module, attribute, value.relative_to(REAL_STATE_DIR)))
    return paths


@pytest.fixture(autouse=True)
def isolate_user_state(isolated_homes, bound_user_state_paths, monkeypatch):
    home = next(isolated_homes)
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    if os.name == "nt":
        monkeypatch.setenv("HOMEDRIVE", home.drive)
        monkeypatch.setenv("HOMEPATH", str(home)[len(home.drive) :])

    state = home / ".pepsi-code"
    for module, attribute, suffix in bound_user_state_paths:
        monkeypatch.setattr(module, attribute, state / suffix)
    return REAL_STATE_DIR


@pytest.fixture(scope="session")
def cached_default_https_context():
    return cache(ssl._create_default_https_context)


@pytest.fixture
def loopback_http(monkeypatch, cached_default_https_context):
    """Avoid reloading system trust roots when a plain HTTP fixture builds an opener."""
    monkeypatch.setattr(ssl, "_create_default_https_context", cached_default_https_context)


@pytest.fixture(scope="session")
def git_repository(tmp_path_factory):
    """Copy a standalone one-commit Git repository for each test that needs it."""

    @cache
    def template(files, message, name, email, configure_author):
        repo = tmp_path_factory.mktemp("git-template")
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")

        def git(*args):
            return subprocess.run(
                ["git", *args], cwd=repo, env=env, check=True, capture_output=True, text=True, timeout=15
            ).stdout.strip()

        git("init", "-b", "main", "--template=")
        for path, content in files:
            target = repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        git("add", "--", *(path for path, _ in files))
        if configure_author:
            git("config", "user.name", name)
            git("config", "user.email", email)
        git("-c", f"user.name={name}", "-c", f"user.email={email}", "commit", "-m", message)
        return repo, git("rev-parse", "HEAD")

    def copy(
        destination,
        files,
        *,
        message="Fixture baseline",
        name="Fixture",
        email="fixture@example.invalid",
        configure_author=False,
    ):
        repo, head = template(tuple(sorted(files.items())), message, name, email, configure_author)
        shutil.copytree(repo, destination, dirs_exist_ok=True)
        return head

    return copy
