from __future__ import annotations

import copy

from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import enum_opt, obj_schema, prop, req_str

_SEARCH_LIMIT = 20
_SCOPES = ("user", "project", "local")


def _scope_enum(scope: str):
    from pepsicode.context.memory import MemoryScope

    return MemoryScope(scope)


def _manager(context):
    if context.memory is not None:
        return context.memory
    from pepsicode.context.memory import create_memory_manager

    return create_memory_manager(context.cwd)


def _change(manager, memory_scope, context, function, *args, **kwargs):
    before = copy.deepcopy(manager.memories[memory_scope].entries)
    try:
        return function(*args, **kwargs)
    except Exception:
        if context.effect_state == "none":
            manager.memories[memory_scope].entries = before
        raise


def _validate_save(input_data: dict) -> dict:
    scope = enum_opt(input_data, "scope", _SCOPES)
    category = req_str(input_data, "category", strip=True)
    content = req_str(input_data, "content", strip=True)
    tags_provided = "tags" in input_data and input_data.get("tags") is not None
    tags = input_data.get("tags", [])
    if tags_provided and (not isinstance(tags, list) or not all(isinstance(t, str) for t in tags)):
        raise ValueError("tags must be a list of strings")
    entry_id = input_data.get("id")
    if entry_id is not None:
        if not isinstance(entry_id, str) or not entry_id.strip():
            raise ValueError("id must be a non-empty string")
        entry_id = entry_id.strip()
    return {
        "scope": scope,
        "category": category,
        "content": content,
        "tags": [str(t) for t in tags] if tags_provided else None,
        "id": entry_id,
    }


def _run_save(input_data: dict, context) -> ToolResult:
    memory_mgr, scope_enum, entry_id = _manager(context), _scope_enum(input_data["scope"]), input_data.get("id")
    if entry_id:
        updated = _change(
            memory_mgr,
            scope_enum,
            context,
            memory_mgr.update_entry,
            scope_enum,
            entry_id,
            input_data["content"],
            category=input_data["category"],
            tags=input_data["tags"],
        )
        if not updated:
            return ToolResult(
                ok=False,
                output=f"No {input_data['scope']} memory entry with id {entry_id}. Search first; do not create a new one.",
            )
        entry = next(item for item in memory_mgr.memories[scope_enum].entries if item.id == entry_id)
        verb = "Updated"
    else:
        entry = _change(
            memory_mgr,
            scope_enum,
            context,
            memory_mgr.add_entry,
            scope=scope_enum,
            category=input_data["category"],
            content=input_data["content"],
            tags=input_data["tags"] or [],
        )
        verb = "Saved to"
    tags_str = f" [{', '.join(entry.tags)}]" if entry.tags else ""
    return ToolResult(
        ok=True,
        output=f"{verb} {entry.scope.value} memory\n  Category: {entry.category}\n  Content: {entry.content[:80]}{tags_str}\n  ID: {entry.id}",
    )


def _validate_forget(input_data: dict) -> dict:
    return {"scope": enum_opt(input_data, "scope", _SCOPES), "id": req_str(input_data, "id", strip=True)}


def _run_forget(input_data: dict, context) -> ToolResult:
    memory_mgr, scope_enum = _manager(context), _scope_enum(input_data["scope"])
    if not _change(memory_mgr, scope_enum, context, memory_mgr.delete_entry, scope_enum, input_data["id"]):
        return ToolResult(ok=False, output=f"No {input_data['scope']} memory entry with id {input_data['id']}.")
    return ToolResult(ok=True, output=f"Forgot {input_data['scope']} memory {input_data['id']}")


def _validate_search(input_data: dict) -> dict:
    scope = input_data.get("scope")
    return {
        "query": req_str(input_data, "query", strip=True),
        "scope": enum_opt(input_data, "scope", _SCOPES) if scope is not None else None,
    }


def _run_search(input_data: dict, context) -> ToolResult:
    scope_enum = _scope_enum(input_data["scope"]) if input_data["scope"] else None
    matches = sorted(
        _manager(context).search(input_data["query"], scope_enum), key=lambda e: e.updated_at, reverse=True
    )[:_SEARCH_LIMIT]
    if not matches:
        return ToolResult(ok=True, output="No matching memory entries.")
    lines = [
        f"{e.id}  {e.scope.value}  {e.category}" + (f" [{', '.join(e.tags)}]" if e.tags else "") + f"\n  {e.content}"
        for e in matches
    ]
    return ToolResult(ok=True, output="\n".join(lines))


save_memory_tool = ToolDefinition(
    name="save_memory",
    affects_workspace=False,
    description=(
        "Persist a durable memory entry (decision, convention, pattern, fact) "
        "that should survive across sessions. Stored under the chosen scope: "
        "'user' (cross-project), 'project' (shared/versioned), or 'local' "
        "(project-specific, not checked in). Pass id to replace that existing "
        "entry instead of appending a second one. Use search_memory when you "
        "need an id that is not already in the prompt."
    ),
    input_schema=obj_schema(
        {
            "scope": prop("string", "Which memory layer to store under.", enum=list(_SCOPES)),
            "category": prop("string", "Grouping label, e.g. 'architecture', 'convention', 'decision', 'pattern'."),
            "content": prop("string", "The memory content to remember, or the replacement text when id is set."),
            "tags": prop(
                "array",
                "Optional tags. When id is set, tags are replaced only if this field is present.",
                items=prop("string"),
            ),
            "id": prop("string", "Existing entry id to replace. Omit to add a new entry."),
        },
        ["scope", "category", "content"],
    ),
    validator=_validate_save,
    run=_run_save,
)

forget_memory_tool = ToolDefinition(
    name="forget_memory",
    affects_workspace=False,
    description=(
        "Delete one memory entry by scope and id. Use this when a remembered "
        "fact should not be kept. Do not leave a contradictory entry beside it."
    ),
    input_schema=obj_schema(
        {
            "scope": prop("string", "Which memory layer the entry is stored in.", enum=list(_SCOPES)),
            "id": prop("string", "Entry id from the prompt or from search_memory."),
        },
        ["scope", "id"],
    ),
    validator=_validate_forget,
    run=_run_forget,
)

search_memory_tool = ToolDefinition(
    name="search_memory",
    description=(
        "Find memory entries by a keyword in content, category, or tags. "
        "Returns id, scope, and category so you can update or forget a match "
        "that is not in the current prompt."
    ),
    input_schema=obj_schema(
        {
            "query": prop("string", "Substring to match against content, category, or tags."),
            "scope": prop("string", "Optional layer to search. Omit to search all layers.", enum=list(_SCOPES)),
        },
        ["query"],
    ),
    validator=_validate_search,
    run=_run_search,
)
