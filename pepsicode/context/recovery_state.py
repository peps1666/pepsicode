"""Working state carried forward when old messages are compacted."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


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

    def remember_file(self, path: str, operation: str, reason: str = "") -> None:
        candidate = path.strip()[:500]
        if not candidate:
            return
        self.recent_files = [item for item in self.recent_files if item.path != candidate]
        self.recent_files.append(RecentFile(path=candidate, operation=operation, reason=reason))
        self.recent_files = self.recent_files[-12:]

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
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> RecoveryState:
        data = data or {}
        return cls(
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

    def observe_tool_result(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        output: str,
        ok: bool,
    ) -> None:
        """Update durable recovery hints from a completed tool call."""
        if tool_name in {
            "read_file",
            "write_file",
            "edit_file",
            "patch_file",
            "modify_file",
            "notebook_edit",
            "code_intelligence",
            "rename_symbol",
            "grep_files",
            "apply_patch",
            "grep",
            "glob",
        }:
            path = arguments.get("path") or arguments.get("file_path")
            if isinstance(path, str):
                operation = "error" if not ok else tool_name.removesuffix("_file")
                self.remember_file(path, operation)
        elif tool_name == "multi_edit":
            for change in arguments.get("changes", []):
                if isinstance(change, dict) and isinstance(change.get("file"), str):
                    self.remember_file(change["file"], "multi_edit" if ok else "error")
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
            status = "passed" if ok else "failed"
            first_line = next((line.strip() for line in output.splitlines() if line.strip()), "")
            self.last_verification = f"{tool_name} {status}: {first_line}"[:500]
        elif tool_name in {"task_dispatch", "task_retry"} and ok:
            work_key = arguments.get("work_key") or arguments.get("attempt_id") or "work"
            first_line = next((line.strip() for line in output.splitlines() if line.strip()), "")
            entry = f"{tool_name}({work_key}): {first_line}"[:500]
            tasks = [t for t in self.current_tasks if t != entry]
            tasks.append(entry)
            self.current_tasks = tasks[-8:]
        elif tool_name in {"task_integrate", "task_deliver"}:
            status = "passed" if ok else "failed"
            first_line = next((line.strip() for line in output.splitlines() if line.strip()), "")
            self.last_verification = f"{tool_name} {status}: {first_line}"[:500]
