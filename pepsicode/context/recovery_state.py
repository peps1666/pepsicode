"""Working state carried forward when old messages are compacted."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

MAX_MODIFIED_FILES = 64
_FILE_MUTATORS = frozenset(
    {
        "write_file",
        "edit_file",
        "patch_file",
        "modify_file",
        "multi_edit",
        "notebook_edit",
        "delete_file",
        "rename_symbol",
        "apply_patch",
    }
)
_CHECK_COMMANDS = frozenset({"pytest", "ruff", "mypy", "pyright", "unittest", "vitest", "jest", "tsc"})
_TEST_COMMANDS = frozenset({"npm", "pnpm", "yarn", "cargo", "go"})


def _verification_command(arguments: dict[str, Any]) -> str:
    from pepsicode.tools.run_command import split_command_line

    command, args = arguments.get("command"), arguments.get("args")
    if not isinstance(command, str):
        return ""
    try:
        argv = [command, *map(str, args)] if isinstance(args, list) and args else split_command_line(command)
    except ValueError:
        return ""
    if not argv:
        return ""

    def executable(value: str) -> str:
        name = re.split(r"[/\\]", value.strip("\"'"))[-1].lower()
        return re.sub(r"\.(exe|cmd|bat)$", "", name)

    name = executable(argv[0])
    rest = list(argv[1:])
    if re.fullmatch(r"python(?:\d+(?:\.\d+)?)?|py", name):
        while rest and rest[0].startswith("-") and rest[0] != "-m":
            flag = rest.pop(0)
            if flag in {"-W", "-X"} and rest:
                rest.pop(0)
            elif flag == "-c":
                rest.clear()
        if rest[:1] == ["-m"]:
            rest = rest[1:]
            name = executable(rest.pop(0)) if rest else ""
    elif name in {"npx", "uv", "poetry", "pipenv"}:
        if rest[:1] in (["run"], ["exec"]):
            rest = rest[1:]
        name = executable(rest.pop(0)) if rest else ""
    if name in _CHECK_COMMANDS or name in _TEST_COMMANDS and rest[:1] == ["test"]:
        return " ".join(argv)[:400]
    if name in {"npm", "pnpm", "yarn"} and rest[:2] == ["run", "test"]:
        return " ".join(argv)[:400]
    return ""


@dataclass(slots=True)
class RecentFile:
    path: str
    operation: str
    content_hash: str | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "operation": self.operation,
            "content_hash": self.content_hash,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RecentFile:
        return cls(
            path=str(data.get("path", "")),
            operation=str(data.get("operation", "read")),
            content_hash=data.get("content_hash"),
            reason=str(data.get("reason", "")),
        )


@dataclass(slots=True)
class RecoveryState:
    recent_files: list[RecentFile] = field(default_factory=list)
    active_skills: list[str] = field(default_factory=list)
    active_plan_path: str | None = None
    permission_mode: str = "default"
    current_tasks: list[str] = field(default_factory=list)
    last_verification: str | None = None
    workspace: str = ""
    modified_files: list[str] = field(default_factory=list)

    def remember_file(self, path: str, operation: str, reason: str = "") -> None:
        candidate = path.strip()[:500]
        if not candidate:
            return
        self.recent_files = [item for item in self.recent_files if item.path != candidate]
        self.recent_files.append(RecentFile(path=candidate, operation=operation, reason=reason))
        self.recent_files = self.recent_files[-12:]

    def remember_modified_file(self, path: str) -> None:
        candidate = path.strip()[:500]
        if candidate and candidate not in self.modified_files:
            self.modified_files.append(candidate)
            self.modified_files = self.modified_files[-MAX_MODIFIED_FILES:]

    def render(self) -> str:
        lines = ["Recovered working state:"]
        if self.workspace:
            lines.append(f"- Workspace: {self.workspace}")
        lines.append(f"- Permission mode: {self.permission_mode}")
        if self.active_plan_path:
            lines.append(f"- Active plan: {self.active_plan_path}")
        if self.active_skills:
            lines.append("- Active skills: " + ", ".join(item[:100] for item in self.active_skills[-8:]))
        if self.recent_files:
            lines.append("- Recent files:")
            lines.extend(f"  - {item.path[:500]} ({item.operation[:40]})" for item in self.recent_files[-8:])
        if self.modified_files:
            lines.append("- Modified files:")
            lines.extend(f"  - {path}" for path in self.modified_files)
        if self.current_tasks:
            lines.append("- Current tasks:")
            lines.extend(f"  - {task[:500]}" for task in self.current_tasks[-8:])
        if self.last_verification:
            lines.append(f"- Last verification: {self.last_verification[:500]}")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "recent_files": [item.to_dict() for item in self.recent_files],
            "active_skills": list(self.active_skills),
            "active_plan_path": self.active_plan_path,
            "permission_mode": self.permission_mode,
            "current_tasks": list(self.current_tasks),
            "last_verification": self.last_verification,
            "workspace": self.workspace,
            "modified_files": list(self.modified_files),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> RecoveryState:
        data = data or {}
        state = cls(
            recent_files=[
                RecentFile.from_dict(item) for item in data.get("recent_files", []) if isinstance(item, dict)
            ],
            active_skills=[str(item) for item in data.get("active_skills", [])],
            active_plan_path=data.get("active_plan_path"),
            permission_mode=str(data.get("permission_mode", "default")),
            current_tasks=[str(item) for item in data.get("current_tasks", [])],
            last_verification=data.get("last_verification"),
            workspace=str(data.get("workspace", "")),
        )
        for path in data.get("modified_files", []):
            if isinstance(path, str):
                state.remember_modified_file(path)
        return state

    def observe_tool_result(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        output: str,
        ok: bool,
        *,
        status: str | None = None,
    ) -> None:
        """Update durable recovery hints from a completed tool call."""
        if tool_name in _FILE_MUTATORS | {
            "read_file",
            "code_intelligence",
            "grep_files",
            "grep",
            "glob",
        }:
            path = arguments.get("path") or arguments.get("file_path")
            paths = [path] if isinstance(path, str) else []
            if tool_name == "multi_edit":
                changes = arguments.get("changes")
                if isinstance(changes, list):
                    paths.extend(
                        change["file"]
                        for change in changes
                        if isinstance(change, dict) and isinstance(change.get("file"), str)
                    )
            if tool_name == "rename_symbol" and ok:
                try:
                    result = json.loads(output)
                except ValueError:
                    result = None
                if isinstance(result, dict) and isinstance(result.get("changed_files"), list):
                    paths = [item for item in result["changed_files"] if isinstance(item, str)]
            for path in paths:
                operation = "error" if not ok else tool_name.removesuffix("_file")
                self.remember_file(path, operation)
                if ok and tool_name in _FILE_MUTATORS and not arguments.get("dry_run"):
                    self.remember_modified_file(path)
        elif tool_name == "load_skill" and ok:
            name = arguments.get("name")
            if isinstance(name, str) and name.strip():
                skills = [item for item in self.active_skills if item != name.strip()]
                skills.append(name.strip()[:100])
                self.active_skills = skills[-8:]
        elif tool_name == "todo_write" and ok:
            todos = arguments.get("todos")
            if isinstance(todos, list):
                self.current_tasks = [
                    str(item.get("content"))[:500]
                    for item in todos
                    if isinstance(item, dict) and item.get("status", "pending") != "completed" and item.get("content")
                ][-8:]
        elif tool_name in {"test_runner", "run_with_debug"}:
            outcome = "passed" if ok else "failed"
            first_line = next((line.strip() for line in output.splitlines() if line.strip()), "")
            self.last_verification = f"{tool_name} {outcome}: {first_line}"[:500]
        elif tool_name == "run_command":
            command = _verification_command(arguments)
            if command and status not in {"blocked", "cancelled", "running", "unknown"}:
                outcome = "passed" if ok else "failed"
                first_line = next((line.strip() for line in output.splitlines() if line.strip()), "")
                self.last_verification = f"run_command {outcome} ({command}): {first_line}"[:500]
        elif tool_name in {"task_dispatch", "task_retry"} and ok:
            work_key = arguments.get("work_key") or arguments.get("attempt_id") or "work"
            first_line = next((line.strip() for line in output.splitlines() if line.strip()), "")
            entry = f"{tool_name}({work_key}): {first_line}"[:500]
            tasks = [t for t in self.current_tasks if t != entry]
            tasks.append(entry)
            self.current_tasks = tasks[-8:]
        elif tool_name in {"task_integrate", "task_deliver"}:
            outcome = "passed" if ok else "failed"
            first_line = next((line.strip() for line in output.splitlines() if line.strip()), "")
            self.last_verification = f"{tool_name} {outcome}: {first_line}"[:500]
