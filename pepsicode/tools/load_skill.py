from __future__ import annotations

from pepsicode.context.skills import load_skill
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import obj_schema, prop, req_str


def _validate(input_data: dict) -> dict:
    return {"name": req_str(input_data, "name", strip=True)}


def create_load_skill_tool(cwd: str) -> ToolDefinition:
    def _run(input_data: dict, _context) -> ToolResult:
        if (skill := load_skill(cwd, input_data["name"])) is None:
            return ToolResult(ok=False, output=f"Unknown skill: {input_data['name']}")
        return ToolResult(
            ok=True, output=f"SKILL: {skill.name}\nSOURCE: {skill.source}\nPATH: {skill.path}\n\n{skill.content}"
        )

    return ToolDefinition(
        name="load_skill",
        description="Load a local SKILL.md by name.",
        input_schema=obj_schema({"name": prop("string")}, ["name"]),
        validator=_validate,
        run=_run,
        affects_workspace=False,
    )
