"""Working state carried forward when old messages are compacted."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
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
_FILE_OBSERVERS = _FILE_MUTATORS | {"read_file", "code_intelligence", "grep_files", "grep", "glob"}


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

    def exe(value: str) -> str:
        return re.sub(r"\.(exe|cmd|bat)$", "", re.split(r"[/\\]", value.strip("\"'"))[-1].lower())

    name, rest = exe(argv[0]), list(argv[1:])
    if re.fullmatch(r"python(?:\d+(?:\.\d+)?)?|py", name):
        while rest and rest[0].startswith("-") and rest[0] != "-m":
            flag = rest.pop(0)
            if flag in {"-W", "-X"} and rest:
                rest.pop(0)
            elif flag == "-c":
                rest.clear()
        if rest[:1] == ["-m"]:
            rest = rest[1:]
            name = exe(rest.pop(0)) if rest else ""
    elif name in {"npx", "uv", "poetry", "pipenv"}:
        if rest[:1] in (["run"], ["exec"]):
            rest = rest[1:]
        name = exe(rest.pop(0)) if rest else ""
    if (
        name in _CHECK_COMMANDS
        or (name in _TEST_COMMANDS and rest[:1] == ["test"])
        or (name in {"npm", "pnpm", "yarn"} and rest[:2] == ["run", "test"])
    ):
        return " ".join(argv)[:400]
    return ""


@dataclass(slots=True)
class RecentFile:
    path: str
    operation: str
    content_hash: str | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RecentFile:
        return cls(
            str(data.get("path", "")),
            str(data.get("operation", "read")),
            data.get("content_hash"),
            str(data.get("reason", "")),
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
        if candidate := path.strip()[:500]:
            self.recent_files = [
                *(i for i in self.recent_files if i.path != candidate),
                RecentFile(candidate, operation, reason=reason),
            ][-12:]

    def remember_modified_file(self, path: str) -> None:
        if (candidate := path.strip()[:500]) and candidate not in self.modified_files:
            self.modified_files = [*self.modified_files, candidate][-MAX_MODIFIED_FILES:]

    def render(self) -> str:
        lines = ["Recovered working state:"]
        if self.workspace:
            lines.append(f"- Workspace: {self.workspace}")
        lines.append(f"- Permission mode: {self.permission_mode}")
        if self.active_plan_path:
            lines.append(f"- Active plan: {self.active_plan_path}")
        if self.active_skills:
            lines.append("- Active skills: " + ", ".join(i[:100] for i in self.active_skills[-8:]))
        if self.recent_files:
            lines.extend(
                ["- Recent files:", *(f"  - {i.path[:500]} ({i.operation[:40]})" for i in self.recent_files[-8:])]
            )
        if self.modified_files:
            lines.extend(["- Modified files:", *(f"  - {p}" for p in self.modified_files)])
        if self.current_tasks:
            lines.extend(["- Current tasks:", *(f"  - {t[:500]}" for t in self.current_tasks[-8:])])
        if self.last_verification:
            lines.append(f"- Last verification: {self.last_verification[:500]}")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> RecoveryState:
        data = data or {}
        state = cls(
            recent_files=[RecentFile.from_dict(i) for i in data.get("recent_files", []) if isinstance(i, dict)],
            active_skills=[str(i) for i in data.get("active_skills", [])],
            active_plan_path=data.get("active_plan_path"),
            permission_mode=str(data.get("permission_mode", "default")),
            current_tasks=[str(i) for i in data.get("current_tasks", [])],
            last_verification=data.get("last_verification"),
            workspace=str(data.get("workspace", "")),
        )
        for path in data.get("modified_files", []):
            if isinstance(path, str):
                state.remember_modified_file(path)
        return state

    def observe_tool_result(
        self, tool_name: str, arguments: dict[str, Any], output: str, ok: bool, *, status: str | None = None
    ) -> None:
        first_line = next((line.strip() for line in output.splitlines() if line.strip()), "")
        outcome = "passed" if ok else "failed"
        if tool_name in _FILE_OBSERVERS:
            path = arguments.get("path") or arguments.get("file_path")
            paths = [path] if isinstance(path, str) else []
            if tool_name == "multi_edit" and isinstance(changes := arguments.get("changes"), list):
                paths.extend(c["file"] for c in changes if isinstance(c, dict) and isinstance(c.get("file"), str))
            if tool_name == "rename_symbol" and ok:
                try:
                    res = json.loads(output)
                except ValueError:
                    res = None
                if isinstance(res, dict) and isinstance(res.get("changed_files"), list):
                    paths = [i for i in res["changed_files"] if isinstance(i, str)]
            op = "error" if not ok else tool_name.removesuffix("_file")
            for p in paths:
                self.remember_file(p, op)
                if ok and tool_name in _FILE_MUTATORS and not arguments.get("dry_run"):
                    self.remember_modified_file(p)
        elif tool_name == "load_skill" and ok:
            if isinstance(name := arguments.get("name"), str) and name.strip():
                clean = name.strip()
                self.active_skills = [*(i for i in self.active_skills if i != clean), clean[:100]][-8:]
        elif tool_name == "todo_write" and ok and isinstance(todos := arguments.get("todos"), list):
            self.current_tasks = [
                str(i.get("content"))[:500]
                for i in todos
                if isinstance(i, dict) and i.get("status", "pending") != "completed" and i.get("content")
            ][-8:]
        elif tool_name in {"test_runner", "run_with_debug", "task_integrate", "task_deliver"}:
            self.last_verification = f"{tool_name} {outcome}: {first_line}"[:500]
        elif tool_name == "run_command":
            if (cmd := _verification_command(arguments)) and status not in {
                "blocked",
                "cancelled",
                "running",
                "unknown",
            }:
                self.last_verification = f"run_command {outcome} ({cmd}): {first_line}"[:500]
        elif tool_name in {"task_dispatch", "task_retry"} and ok:
            entry = f"{tool_name}({arguments.get('work_key') or arguments.get('attempt_id') or 'work'}): {first_line}"[
                :500
            ]
            self.current_tasks = [*(t for t in self.current_tasks if t != entry), entry][-8:]
