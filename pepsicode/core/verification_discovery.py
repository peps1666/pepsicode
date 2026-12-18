"""Evidence-based check discovery; explicit argv commands always take priority."""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from pepsicode.python_runtime import project_python
from pepsicode.tools.run_command import COMMAND_TIMEOUT


def _words(s: str) -> set[str]:
    return set(s.split())


DEFAULT_EXCLUDES = _words(
    ".git .hg .svn node_modules .venv venv env dist build __pycache__ .tox .pepsi-code .evals .eval-work"
)
NON_CODE_EXTENSIONS = frozenset(
    _words(".md .markdown .txt .rst .adoc .csv .svg .png .jpg .jpeg .gif .webp .ico .pdf .docx")
)
PYTHON_EXTENSIONS = frozenset({".py", ".pyi", ".toml", ".ini", ".cfg"})
PACKAGE_LOCKS = {
    "npm": ("package-lock.json", "npm-shrinkwrap.json"),
    "pnpm": ("pnpm-lock.yaml", "pnpm-workspace.yaml"),
    "yarn": ("yarn.lock",),
    "bun": ("bun.lock", "bun.lockb"),
}


@dataclass(frozen=True)
class Check:
    name: str
    argv: list[str]
    cwd: str
    env: dict[str, str] = field(default_factory=dict)
    timeout: int | None = None
    no_tests_exit_codes: tuple[int, ...] = ()


def command_timeout(value, name="verificationTimeout") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= COMMAND_TIMEOUT:
        raise ValueError(f"{name} must be an integer from 1 to {COMMAND_TIMEOUT}")
    return int(value)


def _configured_checks(root: Path, configured) -> list[Check]:
    if not isinstance(configured, list):
        raise ValueError("verificationCommands must be an array of command objects")
    checks = []
    for item in configured:
        if not isinstance(item, dict):
            raise ValueError("Each verification command must be an object")
        argv = item.get("command")
        if (
            not isinstance(argv, list)
            or not argv
            or not isinstance(argv[0], str)
            or not argv[0]
            or not all(isinstance(a, str) and "\0" not in a for a in argv)
        ):
            raise ValueError("Verification command must be a non-empty argv array, not a shell string")
        if not isinstance(rel := item.get("cwd", "."), str):
            raise ValueError("Verification cwd must be a string")
        path = (root / rel).resolve()
        path.relative_to(root)
        if not path.is_dir():
            raise ValueError(f"Verification directory does not exist: {rel}")
        env = item.get("env", {})
        if not isinstance(env, dict) or not all(
            isinstance(k, str) and isinstance(v, str) and "\0" not in k + v and "=" not in k for k, v in env.items()
        ):
            raise ValueError("Verification env must map environment names to strings")
        timeout = command_timeout(item["timeout"], "command timeout") if "timeout" in item else None
        codes = item.get("noTestsExitCodes", [])
        if not isinstance(codes, list) or not all(isinstance(c, int) and not isinstance(c, bool) for c in codes):
            raise ValueError("noTestsExitCodes must be an array of integers")
        checks.append(Check(str(item.get("name", " ".join(argv))), argv, str(path), dict(env), timeout, tuple(codes)))
    return checks


def _read_manifest(path: Path, root: Path) -> dict:
    path.resolve().relative_to(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("manifest must be an object")
        return data
    except (OSError, ValueError) as error:
        raise ValueError(f"Cannot read verification scripts from {path}: {error}") from error


def _package_manager(package: Path, root: Path, manifests: dict, override) -> str:
    if override is not None:
        if override not in PACKAGE_LOCKS:
            raise ValueError("verificationDiscovery.packageManager must be npm, pnpm, yarn or bun")
        return str(override)
    cur = package
    while True:
        if (decl := manifests.get(cur, {}).get("packageManager")) is not None:
            if not isinstance(decl, str) or decl.split("@", 1)[0] not in PACKAGE_LOCKS:
                raise ValueError(f"Unsupported packageManager in {cur}; configure verificationCommands explicitly")
            return decl.split("@", 1)[0]
        found = [m for m, names in PACKAGE_LOCKS.items() if any((cur / n).is_file() for n in names)]
        if len(found) > 1:
            raise ValueError(
                f"Conflicting package manager lockfiles in {cur}; set verificationDiscovery.packageManager"
            )
        if found:
            return found[0]
        if cur == root:
            return "npm"
        cur = cur.parent


def discover_checks(cwd: str, configured=None, discovery=None) -> list[Check]:
    root = Path(cwd).resolve()
    if configured is not None:
        return _configured_checks(root, configured)
    opts = {} if discovery is None else discovery
    if not isinstance(opts, dict):
        raise ValueError("verificationDiscovery must be an object")
    depth, limit = opts.get("maxDepth", 6), opts.get("maxDirectories", 2000)
    for name, val, lo in (("maxDepth", depth, 0), ("maxDirectories", limit, 1)):
        if isinstance(val, bool) or not isinstance(val, int) or val < lo:
            raise ValueError(f"verificationDiscovery.{name} must be an integer >= {lo}")
    excludes, scripts = opts.get("exclude", []), opts.get("scripts", ["typecheck", "lint", "test", "build"])
    for name, vals in (("exclude", excludes), ("scripts", scripts)):
        if not isinstance(vals, list) or not all(isinstance(v, str) and v for v in vals):
            raise ValueError(f"verificationDiscovery.{name} must be an array of non-empty strings")
    excluded, manifests, py_projects, py_tests, pytest_projects = (
        DEFAULT_EXCLUDES | set(excludes),
        {},
        {root},
        [],
        set(),
    )
    for visited, (parent, dirs, files) in enumerate(os.walk(root), start=1):
        if visited > limit:
            raise ValueError(
                "Verification discovery directory limit reached; narrow discovery or configure verificationCommands"
            )
        path = Path(parent)
        dirs[:] = (
            sorted(
                n
                for n in dirs
                if n not in excluded
                and (path / n).relative_to(root).as_posix() not in excluded
                and not (path / n).is_symlink()
            )
            if len(path.relative_to(root).parts) < depth
            else []
        )
        names = set(files)
        if "package.json" in names:
            manifests[path] = _read_manifest(path / "package.json", root)
        if names & {"pyproject.toml", "setup.py", "setup.cfg", "pytest.ini", "tox.ini"}:
            py_projects.add(path)
        if "pytest.ini" in names:
            pytest_projects.add(path)
        if "pyproject.toml" in names:
            manifest = path / "pyproject.toml"
            manifest.resolve().relative_to(root)
            try:
                data = tomllib.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError) as error:
                raise ValueError(f"Cannot read {manifest}: {error}") from error
            if "pytest" in data.get("tool", {}):
                pytest_projects.add(path)
        py_tests.extend(
            path / n
            for n in files
            if n.endswith(".py") and (n.startswith("test_") or n.endswith("_test.py")) and not (path / n).is_symlink()
        )
    for test in py_tests:
        pytest_projects.add(max((p for p in py_projects if test.is_relative_to(p)), key=lambda p: len(p.parts)))
    checks = [
        Check(
            "Python tests" if pkg == root else f"{pkg.relative_to(root).as_posix()}: Python tests",
            [project_python(str(pkg)), "-m", "pytest", "-q"],
            str(pkg),
            no_tests_exit_codes=(5,),
        )
        for pkg in sorted(pytest_projects)
    ]
    for pkg, data in sorted(manifests.items()):
        cmds = data.get("scripts", {})
        if not isinstance(cmds, dict):
            raise ValueError(f"scripts must be an object in {pkg / 'package.json'}")
        if not (
            selected := list(dict.fromkeys(s for s in scripts if isinstance(cmds.get(s), str) and cmds[s].strip()))
        ):
            continue
        mgr = _package_manager(pkg, root, manifests, opts.get("packageManager"))
        label = pkg.name if pkg == root else pkg.relative_to(root).as_posix()
        checks.extend(Check(f"{label}: {s}", [mgr, "run", s], str(pkg), {"CI": "1"}) for s in selected)
    return checks


def _normalize_changed_path(root: Path, raw: str) -> Path | None:
    try:
        cand = Path(raw)
        resolved = cand.resolve() if cand.is_absolute() else (root / cand).resolve()
        resolved.relative_to(root)
        return resolved
    except (OSError, ValueError):
        return None


def is_docs_only_changes(root: Path, changed_paths) -> bool:
    if not changed_paths:
        return False
    for raw in changed_paths:
        if (
            raw is None
            or (res := _normalize_changed_path(root, raw)) is None
            or res.suffix.lower() not in NON_CODE_EXTENSIONS
        ):
            return False
    return True


def filter_checks_for_paths(checks: list[Check], root: Path, changed_paths) -> list[Check]:
    if not checks or not changed_paths or any(p is None for p in changed_paths):
        return checks
    resolved = [_normalize_changed_path(root, raw) for raw in changed_paths]
    if not resolved or any(p is None for p in resolved):
        return checks
    paths = [p for p in resolved if p is not None]
    if all(p.suffix.lower() in NON_CODE_EXTENSIONS for p in paths):
        return []
    root = root.resolve()
    subs = sorted(
        {Path(c.cwd).resolve() for c in checks if Path(c.cwd).resolve() != root},
        key=lambda p: len(p.parts),
        reverse=True,
    )
    selected: list[Check] = []
    for c in checks:
        c_cwd = Path(c.cwd).resolve()
        if c_cwd != root:
            if any(p.is_relative_to(c_cwd) for p in paths):
                selected.append(c)
        elif c.name == "Python tests" or c.name.endswith(": Python tests"):
            if any(p.suffix.lower() in PYTHON_EXTENSIONS and not any(p.is_relative_to(s) for s in subs) for p in paths):
                selected.append(c)
        elif any(not any(p.is_relative_to(s) for s in subs) for p in paths):
            selected.append(c)
    return selected or checks
