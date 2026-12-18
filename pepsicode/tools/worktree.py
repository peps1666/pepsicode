from __future__ import annotations

import json

from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import enum_opt, obj_schema, prop, req_str
from pepsicode.worktree import WorktreeError, WorktreeManager

_ACTIONS = ("create", "enter", "exit", "list", "status", "cleanup")


def _validate(input_data: dict) -> dict:
    req_str(input_data, "action")
    action = enum_opt(input_data, "action", _ACTIONS)
    if action in ("create", "enter", "exit"):
        req_str(input_data, "name", strip=True, msg=f"name is required for action '{action}'")
    if action == "exit" and input_data.get("action_on_exit", "keep") not in ("keep", "remove"):
        raise ValueError("action_on_exit must be 'keep' or 'remove'")
    return {
        "action": action,
        "name": input_data.get("name", ""),
        "base_branch": input_data.get("base_branch", "HEAD"),
        "action_on_exit": input_data.get("action_on_exit", "keep"),
        "force_remove": bool(input_data.get("force_remove", False)),
        "symlink_dirs": input_data.get("symlink_dirs", []),
        "cleanup_max_age_hours": float(input_data.get("cleanup_max_age_hours", 24)),
    }


def _run(input_data: dict, context) -> ToolResult:
    action = input_data["action"]
    try:
        manager = WorktreeManager(repo_root=context.cwd, symlink_directories=input_data.get("symlink_dirs", []))
        manager.restore_session()
        manager.list_worktrees()
        if action == "create":
            wt = manager.create(input_data["name"], base_branch=input_data.get("base_branch") or "HEAD")
            return ToolResult(
                ok=True,
                output=(
                    f"Created worktree '{wt.name}':\n  path:   {wt.path}\n  branch: {wt.branch}\n"
                    f"  based:  {wt.based_on}\n  head:   {wt.head_commit[:12]}\n\n"
                    f"Use action='enter' with name='{wt.name}' to switch into it."
                ),
            )
        if action == "enter":
            name = input_data["name"]
            s = manager.enter(name)
            return ToolResult(
                ok=True,
                output=(
                    f"Entered worktree '{name}'.\n  worktree path:  {s.worktree_path}\n"
                    f"  original cwd:   {s.original_cwd}\n  original branch: {s.original_branch}\n\n"
                    f"Subsequent file/command operations should target: {s.worktree_path}\n"
                    f"Use action='exit' with name='{name}' to leave."
                ),
            )
        if action == "exit":
            name, on_exit = input_data["name"], input_data["action_on_exit"]
            manager.exit(name, action=on_exit, discard_changes=input_data["force_remove"])
            suffix = " (worktree removed from disk)" if on_exit == "remove" else " (worktree kept on disk)"
            return ToolResult(ok=True, output=f"Exited worktree '{name}'{suffix}.")
        if action == "list":
            worktrees = manager.list_worktrees()
            if not worktrees:
                return ToolResult(ok=True, output="No active worktrees. Use action='create' to make one.")
            cur = manager.current_session.worktree_name if manager.current_session else None
            lines = [
                "Active worktrees:",
                "",
                *(
                    f"{' *' if cur == wt.name else '  '}{wt.name}\n      path:   {wt.path}\n"
                    f"      branch: {wt.branch}\n      head:   {wt.head_commit[:12]}"
                    for wt in worktrees
                ),
            ]
            return ToolResult(ok=True, output="\n".join(lines))
        if action == "status":
            return ToolResult(ok=True, output=json.dumps(manager.status(), indent=2, ensure_ascii=False))
        if action == "cleanup":
            from pepsicode.worktree.cleanup import cleanup_stale_worktrees

            cutoff = input_data["cleanup_max_age_hours"]
            removed = cleanup_stale_worktrees(manager, cutoff_hours=int(cutoff))
            return ToolResult(ok=True, output=f"Cleaned up {removed} stale worktree(s) older than {cutoff:.0f}h.")
    except WorktreeError as e:
        return ToolResult(ok=False, output=f"Worktree error: {e}")
    except Exception as e:  # noqa: BLE001
        return ToolResult(ok=False, output=f"Unexpected error: {e}")
    return ToolResult(ok=False, output=f"Unknown action: {action}")


worktree_tool = ToolDefinition(
    name="worktree",
    description=(
        "Git worktree isolation tool. Allows working in isolated git worktrees for "
        "parallel experimentation without affecting the main working tree. "
        "Actions: create (new worktree on a branch), enter (switch into a worktree), "
        "exit (leave current worktree, optionally removing it), list (show active worktrees), "
        "status (JSON snapshot), cleanup (remove stale ephemeral worktrees). "
        "Use case: try risky changes in a worktree, then merge or discard without polluting main branch."
    ),
    input_schema=obj_schema(
        {
            "action": prop("string", "Worktree action to perform.", enum=list(_ACTIONS)),
            "name": prop(
                "string",
                "Worktree name (required for create/enter/exit). May contain '/' for grouping (e.g. 'feature/auth').",
            ),
            "base_branch": prop("string", "Base branch or commit for new worktree (default: HEAD)."),
            "action_on_exit": prop(
                "string",
                "On exit: 'keep' leaves worktree on disk; 'remove' deletes it (refuses if dirty unless force_remove=true). Default: keep.",
                enum=["keep", "remove"],
            ),
            "force_remove": prop("boolean", "Force remove worktree even with uncommitted changes (default: false)."),
            "symlink_dirs": prop(
                "array",
                "Directories to symlink from main repo into new worktree (e.g. ['node_modules', '.venv']). Windows requires admin/dev mode.",
                items=prop("string"),
            ),
            "cleanup_max_age_hours": prop(
                "number", "Cleanup: remove ephemeral worktrees older than N hours (default: 24)."
            ),
        },
        ["action"],
    ),
    validator=_validate,
    run=_run,
)
