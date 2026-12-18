from __future__ import annotations

import uuid

from pepsicode.core.task_control import edit_control
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import bool_opt, obj_schema, prop, req_str


def _validate(input_data: dict) -> dict:
    return {"question": req_str(input_data, "question", strip=True), "required": bool_opt(input_data, "required", True)}


def _run(input_data: dict, _context) -> ToolResult:
    with edit_control(_context) as control:
        task = control.get("task")
        control.setdefault("questions", []).append(
            {
                "id": _context.tool_use_id or uuid.uuid4().hex,
                "task_id": task["id"] if task else None,
                "revision": task["revision"] if task else None,
                "question": input_data["question"],
                "required": input_data.get("required", True),
                "status": "pending",
            }
        )
    return ToolResult(ok=True, output=input_data["question"], awaitUser=input_data.get("required", True))


ask_user_tool = ToolDefinition(
    name="ask_user",
    description="Pause the turn and ask the user a clarifying question.",
    input_schema=obj_schema({"question": prop("string"), "required": prop("boolean")}, ["question"]),
    validator=_validate,
    run=_run,
    affects_workspace=False,
)
