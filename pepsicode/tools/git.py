from __future__ import annotations

import subprocess

from pepsicode.execution import process as process_service
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import enum_opt, obj_schema, prop, req_str

_ACTIONS = ("status", "diff", "log", "commit", "review")


def _validate(input_data: dict) -> dict:
    req_str(input_data, "action")
    action = enum_opt(input_data, "action", _ACTIONS)
    if action == "commit":
        req_str(input_data, "message", strip=True, msg="message is required for commit action")
    return {
        "action": action,
        "message": input_data.get("message", ""),
        "max_lines": int(input_data.get("max_lines", 50)),
    }


def _run_git(args: list[str], cwd: str) -> tuple[int, str, str]:
    proc = process_service.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=30)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def _run(input_data: dict, context) -> ToolResult:
    action, max_lines, cwd = input_data["action"], input_data["max_lines"], context.cwd
    try:
        if action == "status":
            rc, stdout, stderr = _run_git(["status", "--short"], cwd)
            if rc != 0:
                return ToolResult(ok=False, output=f"Git status failed: {stderr}")
            if not stdout:
                return ToolResult(ok=True, output="Working tree clean. Nothing to commit.")
            raw = [ln for ln in stdout.split("\n") if ln]
            staged = sum(ln[0] != " " for ln in raw)
            unstaged = len(raw) - staged
            lines = [
                "Git Status:",
                f"  Staged changes: {staged}",
                f"  Unstaged changes: {unstaged}",
                "",
                "Files:",
                *(f"  [{ln[:2].strip()}] {ln[3:]}" for ln in raw[:30]),
            ]
            if stdout.count("\n") >= 30:
                lines.append(f"\n... and {stdout.count(chr(10)) - 29} more files")
            return ToolResult(ok=True, output="\n".join(lines))
        if action == "diff":
            rc, stdout, stderr = _run_git(["diff", "--stat"], cwd)
            if rc != 0:
                return ToolResult(ok=False, output=f"Git diff failed: {stderr}")
            if not stdout:
                return ToolResult(ok=True, output="No unstaged changes.")
            lines = ["Unstaged Changes:", "", *stdout.split("\n")[:max_lines]]
            if stdout.count("\n") >= max_lines:
                lines.append(f"\n... and more ({stdout.count(chr(10)) - max_lines + 1} lines total)")
            return ToolResult(ok=True, output="\n".join(lines))
        if action == "log":
            rc, stdout, stderr = _run_git(["log", "--oneline", f"-{max_lines}"], cwd)
            if rc != 0:
                return ToolResult(ok=False, output=f"Git log failed: {stderr}")
            return ToolResult(ok=True, output="No commits found." if not stdout else f"Recent Commits:\n\n{stdout}")
        if action == "commit":
            _, staged, _ = _run_git(["diff", "--cached", "--stat"], cwd)
            if not staged:
                return ToolResult(ok=False, output="No staged changes. Use 'git add' to stage files first.")
            rc, _, stderr = _run_git(["commit", "-m", input_data["message"]], cwd)
            if rc != 0:
                return ToolResult(ok=False, output=f"Commit failed: {stderr}")
            return ToolResult(
                ok=True,
                output="\n".join([f"✓ Committed: {input_data['message']}", "", "Changes:", *staged.split("\n")[:20]]),
            )
        if action == "review":
            rc, log, stderr = _run_git(["log", "--oneline", "-5"], cwd)
            if rc != 0:
                return ToolResult(ok=False, output=f"Git review failed: {log or stderr}")
            _, diff_stat, _ = _run_git(["diff", "--stat", "HEAD~1"], cwd)
            _, status, _ = _run_git(["status", "--short"], cwd)
            lines = ["Git Review (Last 5 Commits):", "=" * 60, "", log or "(no commits found)"]
            if diff_stat:
                lines.extend(["", "Latest Commit Changes:", "", diff_stat])
            lines.extend(["", "⚠️  Uncommitted Changes:", status] if status else ["", "✓ Working tree clean"])
            return ToolResult(ok=True, output="\n".join(lines))
    except FileNotFoundError:
        return ToolResult(ok=False, output="Git is not installed or not in PATH.")
    except subprocess.TimeoutExpired:
        return ToolResult(ok=False, output="Git command timed out.")
    except Exception as e:
        return ToolResult(ok=False, output=f"Git error: {e}")
    return ToolResult(ok=False, output=f"Unknown action: {action}")


git_tool = ToolDefinition(
    name="git",
    affects_workspace=lambda value: value["action"] == "commit",
    description="Git workflow tool. Actions: status (show working tree status), diff (show unstaged changes), log (show recent commits), commit (create a git commit with message), review (review recent changes and working tree).",
    input_schema=obj_schema(
        {
            "action": prop("string", "Git action to perform", enum=list(_ACTIONS)),
            "message": prop("string", "Commit message (required for commit action)"),
            "max_lines": prop("number", "Maximum output lines (default: 50)"),
        },
        ["action"],
    ),
    validator=_validate,
    run=_run,
)
