from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

from pepsicode.execution import process as process_service
from pepsicode.execution.filesystem import FILES
from pepsicode.python_runtime import project_python
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._output import truncate_output
from pepsicode.tools._schema import bool_opt, enum_opt, int_range, obj_schema, prop

_SKIP_DIRS = (".git", "__pycache__", "venv", "env", ".tox", "node_modules")
_FAILURE_RE = re.compile(r"FAILURES\s*\n(.*?)(?=\n={50,}|\Z)", re.DOTALL)
_TEST_RE = re.compile(r"(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\s+(.+?)(?:::(\w+))?", re.MULTILINE)
_STATUS_ICONS = {"passed": "PASS", "failed": "FAIL", "error": "ERROR", "skipped": "SKIP"}


def _discover_test_files(path: Path) -> list[Path]:
    if path.is_file():
        return [path] if path.name.startswith("test_") or path.name.endswith("_test.py") else []
    if not path.is_dir():
        return []
    found: list[Path] = []
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        found.extend(Path(root) / f for f in files if f.startswith("test_") and f.endswith(".py"))
    return sorted(found)


def _parse_pytest_output(output: str) -> dict[str, Any]:
    counts = {
        key: int(m.group(1)) if (m := re.search(rf"(\d+) {pat}", output)) else 0
        for key, pat in (
            ("passed", "passed"),
            ("failed", "failed"),
            ("errors", "error"),
            ("skipped", "skipped"),
            ("warnings", "warning"),
        )
    }
    tests = [
        {"file": m.group(2).strip(), "name": m.group(3) or "unknown", "status": m.group(1).lower()}
        for m in _TEST_RE.finditer(output)
    ]
    cov_match = re.search(r"TOTAL\s+\d+\s+\d+\s+(\d+)%", output)
    results: dict[str, Any] = {
        **counts,
        "tests": tests,
        "failures": [],
        "coverage": int(cov_match.group(1)) if cov_match else None,
    }
    if fail_match := _FAILURE_RE.search(output):
        results["failure_details"] = fail_match.group(1)[:2000]
    return results


def _parse_unittest_output(output: str) -> dict[str, Any]:
    results: dict[str, Any] = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0, "tests": [], "failures": []}
    if m := re.search(r"Ran (\d+) test", output):
        total = int(m.group(1))
        if "OK" in output:
            results["passed"] = total
        else:
            failed = int(fm.group(1)) if (fm := re.search(r"failures=(\d+)", output)) else 0
            errors = int(em.group(1)) if (em := re.search(r"errors=(\d+)", output)) else 0
            results.update(failed=failed, errors=errors, passed=total - failed - errors)
    return results


def _validate(input_data: dict) -> dict:
    return {
        "path": input_data.get("path", "."),
        "framework": enum_opt(input_data, "framework", ("auto", "pytest", "unittest"), "auto"),
        "verbose": bool_opt(input_data, "verbose"),
        "coverage": bool_opt(input_data, "coverage"),
        "pattern": input_data.get("pattern"),
        "timeout": int_range(input_data, "timeout", 10, 300, 60, suffix=" seconds"),
    }


def _run(input_data: dict, context) -> ToolResult:
    target = FILES.checked_path(Path(context.cwd) / input_data["path"])
    framework, verbose, coverage = input_data["framework"], input_data["verbose"], input_data["coverage"]
    pattern, timeout = input_data.get("pattern"), input_data["timeout"]
    if not target.exists():
        return ToolResult(ok=False, output=f"Path not found: {target}")
    test_files = _discover_test_files(target)
    if not test_files:
        return ToolResult(
            ok=False,
            output=f"No test files found in {input_data['path']}\n\nExpected files matching: test_*.py or *_test.py",
        )
    if pattern:
        test_files = [f for f in test_files if pattern in f.name]
        if not test_files:
            return ToolResult(ok=False, output=f"No test files match pattern: {pattern}")
    python_exe = project_python(context.cwd)
    if framework == "auto":
        try:
            process_service.run([python_exe, "-m", "pytest", "--version"], capture_output=True, timeout=5)
            framework = "pytest"
        except Exception:
            framework = "unittest"
    if framework == "pytest":
        cmd = [python_exe, "-m", "pytest", *(str(f) for f in test_files[:10])]
        if verbose:
            cmd.append("-v")
        if coverage:
            cmd.extend(["--cov", str(target)])
        if pattern:
            cmd.extend(["-k", pattern])
    else:
        cmd = [
            python_exe,
            "-m",
            "unittest",
            "discover",
            "-s",
            str(target),
            "-p",
            f"*{pattern}*" if pattern else "test_*.py",
        ]
        if verbose:
            cmd.append("-v")
    lines = [
        "🧪 Test Runner",
        "=" * 60,
        "",
        f"Framework: {framework}",
        f"Test files: {len(test_files)}",
        f"Pattern: {pattern or 'all'}",
        f"Coverage: {'enabled' if coverage else 'disabled'}",
        "",
        "-" * 60,
        "",
    ]
    try:
        result = process_service.run(cmd, cwd=str(context.cwd), capture_output=True, text=True, timeout=timeout)
        output, success = result.stdout + "\n" + result.stderr, result.returncode == 0
        parsed = _parse_pytest_output(output) if framework == "pytest" else _parse_unittest_output(output)
        lines.extend(
            [
                "📊 Results:",
                f"  ✓ Passed:  {parsed.get('passed', 0)}",
                f"  ✗ Failed:  {parsed.get('failed', 0)}",
                f"  ❌ Errors:  {parsed.get('errors', 0)}",
                f"  ⊘ Skipped: {parsed.get('skipped', 0)}",
            ]
        )
        if parsed.get("coverage"):
            lines.append(f"  📈 Coverage: {parsed['coverage']}%")
        lines.append("")
        if parsed.get("failed", 0) > 0 or parsed.get("errors", 0) > 0:
            lines.append("❌ Failures:")
            details = parsed.get("failure_details") or ((m := _FAILURE_RE.search(output)) and m.group(1))
            if details:
                lines.append(details[:2000])
            lines.append("")
        if parsed.get("warnings", 0) > 0:
            lines.extend([f"⚠️  {parsed['warnings']} warning(s)", ""])
        if verbose and parsed.get("tests"):
            lines.append("📋 All Tests:")
            lines.extend(
                f"  {_STATUS_ICONS.get(t['status'], '?')} {t['file']}::{t['name']}" for t in parsed["tests"][:50]
            )
            if len(parsed["tests"]) > 50:
                lines.append(f"  ... and {len(parsed['tests']) - 50} more")
            lines.append("")
        if verbose:
            lines.extend(["-" * 60, "", "Full Output:", truncate_output(output, 5000, "\n\n... (output truncated)")])
    except subprocess.TimeoutExpired:
        lines.append(f"❌ Tests timed out after {timeout} seconds")
        success = False
    except Exception as e:
        lines.append(f"❌ Test execution error: {e}")
        success = False
    return ToolResult(ok=success, output="\n".join(lines))


test_runner_tool = ToolDefinition(
    name="test_runner",
    description="Discover and run Python tests automatically. Supports pytest and unittest frameworks. Provides structured results with pass/fail counts, failure details, and optional coverage reporting.",
    input_schema=obj_schema(
        {
            "path": prop("string", "Directory or file path to test (default: current directory)"),
            "framework": prop("string", "Test framework to use (default: auto)", enum=["auto", "pytest", "unittest"]),
            "verbose": prop("boolean", "Show detailed output (default: false)"),
            "coverage": prop("boolean", "Enable coverage reporting (default: false, requires pytest-cov)"),
            "pattern": prop("string", "Filter tests by name pattern"),
            "timeout": prop("number", "Timeout in seconds (default: 60, max: 300)"),
        }
    ),
    validator=_validate,
    run=_run,
)
