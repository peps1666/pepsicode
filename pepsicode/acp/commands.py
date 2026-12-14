"""ACP slash-command catalog broadcast and local command execution."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from pepsicode.agents.status import format_trace_view, session_trace_view
from pepsicode.cli.cli_commands import expand_prompt_command, get_slash_commands, try_handle_local_command
from pepsicode.cli.local_tool_shortcuts import SKILL_INSTALL_USAGE, skill_install_shortcut
from pepsicode.core.session import (
    format_session_list,
    format_session_resume,
    get_latest_session,
    list_sessions,
    load_session,
    same_workspace,
    save_session,
)
from pepsicode.core.session_tree import format_tree, recording_session
from pepsicode.core.task_control import pending_questions
from pepsicode.llm.mock_model import MockModelAdapter
from pepsicode.llm.providers import model_settings_snapshot
from pepsicode.logging_config import get_logger
from pepsicode.runtime_bootstrap import (
    BRANCH_METHODS,
    parse_branch_command,
    regenerate_session,
    select_session_branch,
)
from pepsicode.tooling import ToolContext
from pepsicode.types import ChatMessage

if TYPE_CHECKING:
    from pepsicode.acp.server import AcpSession

logger = get_logger("acp")

# Commands that rely on terminal TUI chrome or local clipboard/image paths.
_EXCLUDED_ACP_COMMANDS = frozenset(
    {
        "/exit",
        "/clear",
        "/panel",
        "/paste-image",
        "/image",
        "/transcript-save",
    }
)


@dataclass(slots=True)
class SlashCommandResult:
    """Outcome of inspecting or executing a leading ``/`` input in ACP."""

    handled: bool
    output: str = ""
    prompt_override: str | None = None
    prompt_message: ChatMessage | None = None
    answer_to: list[str] = field(default_factory=list)
    mode_changed: bool = False
    config_changed: bool = False
    commands_changed: bool = False
    plan_changed: bool = False


def _extract_usage_hint(name: str, usage: str) -> str:
    stripped = usage.strip()
    if stripped.startswith(name):
        return stripped[len(name) :].strip()
    return ""


def build_available_commands(cwd: str) -> list[dict[str, Any]]:
    """Build the ACP ``availableCommands`` list from PepsiCode built-in and custom commands."""
    ordered_names: list[str] = []
    descriptions: dict[str, str] = {}
    hints: dict[str, list[str]] = {}

    for command in get_slash_commands(cwd):
        if command.name in _EXCLUDED_ACP_COMMANDS:
            continue
        acp_name = command.name.lstrip("/").strip()
        if not acp_name:
            continue
        if acp_name not in descriptions:
            ordered_names.append(acp_name)
            descriptions[acp_name] = command.description
            hints[acp_name] = []
        hint = _extract_usage_hint(command.name, command.usage)
        if not hint and acp_name == "resume":
            hint = "[latest | <session-id>]"
        if hint and hint not in hints[acp_name]:
            hints[acp_name].append(hint)

    result: list[dict[str, Any]] = []
    for acp_name in ordered_names:
        entry: dict[str, Any] = {
            "name": acp_name,
            "description": descriptions[acp_name],
        }
        if hints[acp_name]:
            entry["input"] = {"hint": " | ".join(hints[acp_name])}
        result.append(entry)
    return result


def _handle_resume_command(user_text: str, session: AcpSession) -> SlashCommandResult:
    arg = user_text[len("/resume") :].strip()
    if not arg:
        sessions = list_sessions(workspace=session.cwd)[:20]
        output = format_session_list(sessions)
        if sessions:
            output += "\n\nUse `/resume latest` or `/resume <session-id>` to load a session."
        return SlashCommandResult(handled=True, output=output)

    loaded = None
    if arg == "latest":
        loaded = get_latest_session(workspace=session.cwd)
    else:
        loaded = load_session(arg)
        if loaded is None and arg.isdecimal():
            sessions = list_sessions(workspace=session.cwd)[:20]
            index = int(arg) - 1
            if 0 <= index < len(sessions):
                loaded = load_session(sessions[index].session_id)

    if loaded is None:
        return SlashCommandResult(handled=True, output=f"Session not found: {arg!r}. Use `/resume` to list sessions.")
    if loaded.workspace and not same_workspace(session.cwd, loaded.workspace):
        return SlashCommandResult(
            handled=True,
            output=f"Session {loaded.session_id!r} belongs to another workspace ({loaded.workspace}).",
        )

    session.restore_from_data(loaded)
    summary = format_session_resume(loaded)
    last_assistant = next(
        (str(msg.get("content", "")).strip() for msg in reversed(session.messages) if msg.get("role") == "assistant"),
        "",
    )
    if last_assistant:
        preview = last_assistant[:400] + ("..." if len(last_assistant) > 400 else "")
        summary += f"\n\nLast response:\n{preview}"
    return SlashCommandResult(
        handled=True,
        output=summary,
        mode_changed=True,
        config_changed=True,
        plan_changed=True,
    )


def _handle_branch_command(user_text: str, session: AcpSession) -> SlashCommandResult:
    try:
        command, entry_id = parse_branch_command(user_text)
    except ValueError as error:
        return SlashCommandResult(handled=True, output=str(error))

    session.persist()
    if entry_id is None and command != "/clone":
        return SlashCommandResult(
            handled=True,
            output=format_tree(session.session_data, users_only=command == "/fork"),
        )

    try:
        updated_data, selected_entry = select_session_branch(session.session_data, BRANCH_METHODS[command], entry_id)
    except ValueError as error:
        return SlashCommandResult(handled=True, output=str(error))

    if command == "/tree":
        session.messages = list(cast(list[ChatMessage], updated_data.messages))
        if session.services.context_manager is not None:
            session.services.context_manager.select_branch(
                cast(list[dict[str, Any]], session.messages),
                session.cwd,
                session.services.permissions,
            )
        save_session(updated_data)
        return SlashCommandResult(handled=True, output=f"Checked out branch entry {selected_entry}.")

    save_session(updated_data)
    verb = "Cloned" if command == "/clone" else "Forked"
    return SlashCommandResult(
        handled=True,
        output=f"{verb} session {updated_data.session_id} at entry {selected_entry}.",
    )


def handle_acp_slash_command(user_text: str, session: AcpSession) -> SlashCommandResult:
    """Resolve and execute a slash command or custom prompt command for an ACP session."""
    stripped = user_text.strip()
    if not stripped.startswith("/"):
        return SlashCommandResult(handled=False)

    head = stripped.split(maxsplit=1)[0]
    permissions = session.services.permissions
    try:
        permissions.ensure_local_command_allowed(stripped)
    except (PermissionError, RuntimeError) as error:
        return SlashCommandResult(handled=True, output=str(error))

    if head == "/answer":
        parts = stripped.split(maxsplit=2)
        if len(parts) != 3:
            return SlashCommandResult(handled=True, output="Usage: /answer <question-id> <reply>")
        qid, reply = parts[1], parts[2]
        with recording_session(session.session_data):
            control = session.session_data.task_control
            task = control.get("task") or {}
            valid_ids = {q["id"] for q in pending_questions(control, task.get("id"))}
        if qid not in valid_ids:
            return SlashCommandResult(handled=True, output=f"Question {qid!r} is not pending in the current task.")
        return SlashCommandResult(handled=False, prompt_override=reply, answer_to=[qid])

    if head == "/retry":
        session.persist()
        try:
            prompt_msg, prompt_text = regenerate_session(session.session_data)
        except ValueError as error:
            return SlashCommandResult(handled=True, output=str(error))
        session.messages = list(cast(list[ChatMessage], session.session_data.messages))
        if session.services.context_manager is not None:
            session.services.context_manager.select_branch(
                cast(list[dict[str, Any]], session.messages),
                session.cwd,
                permissions,
            )
        if session.services.runtime is not None:
            session.services.runtime.pop("_lastVerification", None)
        return SlashCommandResult(
            handled=False,
            prompt_override=prompt_text,
            prompt_message=cast(ChatMessage, prompt_msg),
        )

    if head == "/resume":
        return _handle_resume_command(stripped, session)

    if head in BRANCH_METHODS:
        return _handle_branch_command(stripped, session)

    # Custom Markdown prompt commands expand into a model turn.
    expanded = expand_prompt_command(stripped, session.cwd)
    if expanded is not None:
        return SlashCommandResult(handled=False, prompt_message=cast(ChatMessage, expanded))

    if head in _EXCLUDED_ACP_COMMANDS:
        return SlashCommandResult(
            handled=True,
            output=f"Command {head} is not supported in ACP mode.",
        )

    if head == "/plan":
        plan_path = permissions.enter_plan_mode()
        session.rebuild_system_prompt()
        session.persist()
        task = stripped[len("/plan") :].strip()
        notice = f"Plan mode active. Plan file: {plan_path}"
        if task:
            return SlashCommandResult(
                handled=False,
                output=f"{notice}\n\n",
                prompt_override=task,
                mode_changed=True,
                config_changed=True,
            )
        return SlashCommandResult(handled=True, output=notice, mode_changed=True, config_changed=True)

    if head == "/tools":
        lines = [f"{tool.name}: {tool.description}" for tool in session.services.tools.list()]
        return SlashCommandResult(handled=True, output="\n".join(lines) or "No tools available.")

    if head == "/hooks":
        output = session.services.hook_engine.handle_command(stripped)
        return SlashCommandResult(handled=True, output=output)

    if head == "/agents":
        token = stripped.partition(" ")[2].strip()
        paged = token.isdecimal() and len(token) < 9
        view = session_trace_view(
            session.session_data,
            trace_id=token if token and not paged else None,
            offset=int(token) if paged else 0,
            limit=5,
        )
        output = format_trace_view(view)
        if view["next_offset"] is not None:
            output += f"\nMore: /agents {view['next_offset']}"
        return SlashCommandResult(handled=True, output=output)

    if stripped.split()[:2] == ["/skills", "install"]:
        shortcut = skill_install_shortcut(stripped)
        if shortcut is None:
            return SlashCommandResult(handled=True, output=SKILL_INSTALL_USAGE)
        result = session.services.tools.execute(
            shortcut["toolName"],
            shortcut["input"],
            context=ToolContext(
                cwd=session.cwd,
                permissions=permissions,
                hooks=session.services.hook_engine,
                memory=session.services.memory_manager,
                cancellation_event=session.cancellation_event,
            ),
        )
        if result.ok:
            session.services.tools.refresh_skills(session.cwd)
        suffix = "\nSkills refreshed. Use /skills to view them." if result.ok else ""
        return SlashCommandResult(
            handled=True,
            output=result.output + suffix,
            commands_changed=bool(result.ok),
        )

    try:
        local_output = try_handle_local_command(
            stripped,
            tools=session.services.tools,
            permissions=permissions,
            runtime=session.services.runtime,
            model_adapter=session.services.model,
            messages=session.messages,
            context_manager=session.services.context_manager,
            cwd=session.cwd,
        )
    except Exception as error:  # noqa: BLE001 - report local command error cleanly
        logger.warning("ACP local command %s failed: %s", head, error)
        return SlashCommandResult(handled=True, output=f"Command failed: {error}")

    if local_output is not None:
        mode_changed = False
        config_changed = False
        commands_changed = False
        if head == "/permissions":
            session.rebuild_system_prompt()
            session.persist()
            mode_changed = True
            config_changed = True
        elif head == "/commands":
            commands_changed = True
        elif head in {"/model", "/effort", "/provider"}:
            if session.services.runtime is not None and not isinstance(session.services.model, MockModelAdapter):
                session.session_data.model_settings = model_settings_snapshot(session.services.runtime)
            session.persist()
            config_changed = True
        return SlashCommandResult(
            handled=True,
            output=local_output,
            mode_changed=mode_changed,
            config_changed=config_changed,
            commands_changed=commands_changed,
        )

    return SlashCommandResult(
        handled=True,
        output=f"Unknown command: {head}. Use /help or /commands.",
    )
