from __future__ import annotations

import copy
import time
import uuid

from pepsicode.core.task_control import edit_control
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import obj_schema, prop

_STATUS_ICONS = {"pending": "[ ]", "in_progress": "[>]", "completed": "[x]"}


def _validate(input_data: dict) -> dict:
    todos = input_data.get("todos")
    if not isinstance(todos, list):
        raise ValueError("todos must be a list")
    for i, todo in enumerate(todos):
        if not isinstance(todo, dict):
            raise ValueError(f"todo[{i}] must be an object")
        if "content" not in todo:
            raise ValueError(f"todo[{i}] must have a 'content' field")
        if not isinstance(todo["content"], str) or not todo["content"].strip():
            raise ValueError("todo content must contain text")
        if not isinstance(todo.get("required", True), bool):
            raise ValueError("todo required must be boolean")
        if todo.get("required") is False and not isinstance(todo.get("reason", ""), str):
            raise ValueError("optional todo reason must be text")
        if todo.get("status", "pending") not in _STATUS_ICONS:
            raise ValueError(f"todo[{i}] status must be 'pending', 'in_progress', or 'completed'")
    if len({todo["content"].strip() for todo in todos}) != len(todos):
        raise ValueError("todo content must be unique")
    return {"todos": todos}


def _run(input_data: dict, context) -> ToolResult:
    with edit_control(context) as control:
        task_id = (control.get("task") or {}).get("id")
        previous = {t["content"]: t for t in control.get("todos", [])}
        tasks = []
        for todo in input_data["todos"]:
            content = todo["content"].strip()
            task = copy.deepcopy(previous.get(content)) or {
                "id": uuid.uuid4().hex[:12],
                "content": content,
                "created_at": time.time(),
            }
            status = todo.get("status", "pending")
            task.update(
                status=status,
                required=todo.get("required", True),
                reason=todo.get("reason", ""),
                task_id=task_id,
                completed_at=(task.get("completed_at") or time.time()) if status == "completed" else None,
            )
            tasks.append(task)
        control["todos"] = tasks
    counts = {s: sum(t["status"] == s for t in tasks) for s in _STATUS_ICONS}
    lines = [
        "Task list updated:",
        "",
        *(f"{_STATUS_ICONS.get(t['status'], '?')} [{t['id']}] {t['content']}" for t in tasks),
        "",
        f"Total: {len(tasks)} | Pending: {counts['pending']} | In Progress: {counts['in_progress']} | Completed: {counts['completed']}",
    ]
    return ToolResult(ok=True, output="\n".join(lines))


todo_write_tool = ToolDefinition(
    name="todo_write",
    affects_workspace=False,
    description="Create or update a list of tasks. Use this to track progress on multi-step tasks. Each task has content (required) and status (pending/in_progress/completed). Pass the complete list each time to update.",
    input_schema=obj_schema(
        {
            "todos": prop(
                "array",
                "Complete list of tasks to track. Each task must have 'content' (string) and optionally 'status' (pending/in_progress/completed).",
                items=obj_schema(
                    {
                        "content": prop("string", "Task description"),
                        "required": prop(
                            "boolean", "False only for optional model-suggested work, never explicit user requirements."
                        ),
                        "reason": prop("string", "Reason optional work is deferred."),
                        "status": prop("string", "Task status", enum=["pending", "in_progress", "completed"]),
                    },
                    ["content"],
                ),
            )
        },
        ["todos"],
    ),
    validator=_validate,
    run=_run,
)
