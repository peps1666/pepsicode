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
from pepsicode.runtime_bootstrap import BRANCH_METHODS, parse_branch_command, regenerate_session, select_session_branch
from pepsicode.tooling import ToolContext
from pepsicode.types import ChatMessage

if TYPE_CHECKING:
    from pepsicode.acp.server import AcpSession

logger = get_logger("acp")
_EXCLUDED_ACP_COMMANDS = frozenset({"/exit", "/clear", "/panel", "/paste-image", "/image", "/transcript-save"})


@dataclass(slots=True)
class SlashCommandResult:
    handled: bool
    output: str = ""
    prompt_override: str | None = None
    prompt_message: ChatMessage | None = None
    answer_to: list[str] = field(default_factory=list)
    mode_changed: bool = False
    config_changed: bool = False
    commands_changed: bool = False
    plan_changed: bool = False


def build_available_commands(cwd: str) -> list[dict[str, Any]]:
    ordered: list[str] = []
    descs: dict[str, str] = {}
    hints: dict[str, list[str]] = {}
    for cmd in get_slash_commands(cwd):
        if cmd.name in _EXCLUDED_ACP_COMMANDS or not (acp_name := cmd.name.lstrip("/").strip()):
            continue
        if acp_name not in descs:
            ordered.append(acp_name)
            descs[acp_name], hints[acp_name] = cmd.description, []
        usage = cmd.usage.strip()
        hint = usage[len(cmd.name) :].strip() if usage.startswith(cmd.name) else ""
        hint = hint or ("[latest | <session-id>]" if acp_name == "resume" else "")
        if hint and hint not in hints[acp_name]:
            hints[acp_name].append(hint)
    return [
        {"name": n, "description": descs[n], **({"input": {"hint": " | ".join(hints[n])}} if hints[n] else {})}
        for n in ordered
    ]


def _handle_resume_command(user_text: str, session: AcpSession) -> SlashCommandResult:
    if not (arg := user_text[len("/resume") :].strip()):
        sessions = list_sessions(workspace=session.cwd)[:20]
        out = format_session_list(sessions) + (
            "\n\nUse `/resume latest` or `/resume <session-id>` to load a session." if sessions else ""
        )
        return SlashCommandResult(handled=True, output=out)
    if arg == "latest":
        loaded = get_latest_session(workspace=session.cwd)
    else:
        loaded = load_session(arg)
        if loaded is None and arg.isdecimal():
            sessions = list_sessions(workspace=session.cwd)[:20]
            if 0 <= (idx := int(arg) - 1) < len(sessions):
                loaded = load_session(sessions[idx].session_id)
    if loaded is None:
        return SlashCommandResult(handled=True, output=f"Session not found: {arg!r}. Use `/resume` to list sessions.")
    if loaded.workspace and not same_workspace(session.cwd, loaded.workspace):
        return SlashCommandResult(
            handled=True, output=f"Session {loaded.session_id!r} belongs to another workspace ({loaded.workspace})."
        )
    session.restore_from_data(loaded)
    summary = format_session_resume(loaded)
    if last := next(
        (str(m.get("content", "")).strip() for m in reversed(session.messages) if m.get("role") == "assistant"), ""
    ):
        summary += f"\n\nLast response:\n{last[:400]}{'...' if len(last) > 400 else ''}"
    return SlashCommandResult(handled=True, output=summary, mode_changed=True, config_changed=True, plan_changed=True)


def _handle_branch_command(user_text: str, session: AcpSession) -> SlashCommandResult:
    try:
        cmd, entry_id = parse_branch_command(user_text)
    except ValueError as error:
        return SlashCommandResult(handled=True, output=str(error))
    session.persist()
    if entry_id is None and cmd != "/clone":
        return SlashCommandResult(handled=True, output=format_tree(session.session_data, users_only=cmd == "/fork"))
    try:
        updated, selected = select_session_branch(session.session_data, BRANCH_METHODS[cmd], entry_id)
    except ValueError as error:
        return SlashCommandResult(handled=True, output=str(error))
    if cmd == "/tree":
        session.messages = list(cast(list[ChatMessage], updated.messages))
        if session.services.context_manager is not None:
            session.services.context_manager.select_branch(
                cast(list[dict[str, Any]], session.messages), session.cwd, session.services.permissions
            )
        save_session(updated)
        return SlashCommandResult(handled=True, output=f"Checked out branch entry {selected}.")
    save_session(updated)
    return SlashCommandResult(
        handled=True,
        output=f"{'Cloned' if cmd == '/clone' else 'Forked'} session {updated.session_id} at entry {selected}.",
    )


def handle_acp_slash_command(user_text: str, session: AcpSession) -> SlashCommandResult:
    stripped = user_text.strip()
    if not stripped.startswith("/"):
        return SlashCommandResult(handled=False)
    head, perms = stripped.split(maxsplit=1)[0], session.services.permissions
    try:
        perms.ensure_local_command_allowed(stripped)
    except (PermissionError, RuntimeError) as error:
        return SlashCommandResult(handled=True, output=str(error))
    if head == "/answer":
        parts = stripped.split(maxsplit=2)
        if len(parts) != 3:
            return SlashCommandResult(handled=True, output="Usage: /answer <question-id> <reply>")
        qid, reply = parts[1], parts[2]
        with recording_session(session.session_data):
            control = session.session_data.task_control
            valid = {q["id"] for q in pending_questions(control, (control.get("task") or {}).get("id"))}
        if qid not in valid:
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
                cast(list[dict[str, Any]], session.messages), session.cwd, perms
            )
        if session.services.runtime is not None:
            session.services.runtime.pop("_lastVerification", None)
        return SlashCommandResult(
            handled=False, prompt_override=prompt_text, prompt_message=cast(ChatMessage, prompt_msg)
        )
    if head == "/resume":
        return _handle_resume_command(stripped, session)
    if head in BRANCH_METHODS:
        return _handle_branch_command(stripped, session)
    if (expanded := expand_prompt_command(stripped, session.cwd)) is not None:
        return SlashCommandResult(handled=False, prompt_message=cast(ChatMessage, expanded))
    if head in _EXCLUDED_ACP_COMMANDS:
        return SlashCommandResult(handled=True, output=f"Command {head} is not supported in ACP mode.")
    if head == "/plan":
        plan_path = perms.enter_plan_mode()
        session.rebuild_system_prompt()
        session.persist()
        task, notice = stripped[len("/plan") :].strip(), f"Plan mode active. Plan file: {plan_path}"
        if task:
            return SlashCommandResult(
                handled=False, output=f"{notice}\n\n", prompt_override=task, mode_changed=True, config_changed=True
            )
        return SlashCommandResult(handled=True, output=notice, mode_changed=True, config_changed=True)
    if head == "/tools":
        return SlashCommandResult(
            handled=True,
            output="\n".join(f"{t.name}: {t.description}" for t in session.services.tools.list())
            or "No tools available.",
        )
    if head == "/hooks":
        return SlashCommandResult(handled=True, output=session.services.hook_engine.handle_command(stripped))
    if head == "/agents":
        token = stripped.partition(" ")[2].strip()
        paged = token.isdecimal() and len(token) < 9
        view = session_trace_view(
            session.session_data,
            trace_id=token if token and not paged else None,
            offset=int(token) if paged else 0,
            limit=5,
        )
        out = format_trace_view(view) + (
            f"\nMore: /agents {view['next_offset']}" if view["next_offset"] is not None else ""
        )
        return SlashCommandResult(handled=True, output=out)
    if stripped.split()[:2] == ["/skills", "install"]:
        if (shortcut := skill_install_shortcut(stripped)) is None:
            return SlashCommandResult(handled=True, output=SKILL_INSTALL_USAGE)
        res = session.services.tools.execute(
            shortcut["toolName"],
            shortcut["input"],
            context=ToolContext(
                cwd=session.cwd,
                permissions=perms,
                hooks=session.services.hook_engine,
                memory=session.services.memory_manager,
                cancellation_event=session.cancellation_event,
            ),
        )
        if res.ok:
            session.services.tools.refresh_skills(session.cwd)
        return SlashCommandResult(
            handled=True,
            output=res.output + ("\nSkills refreshed. Use /skills to view them." if res.ok else ""),
            commands_changed=bool(res.ok),
        )
    try:
        local_out = try_handle_local_command(
            stripped,
            tools=session.services.tools,
            permissions=perms,
            runtime=session.services.runtime,
            model_adapter=session.services.model,
            messages=session.messages,
            context_manager=session.services.context_manager,
            cwd=session.cwd,
        )
    except Exception as error:  # noqa: BLE001
        logger.warning("ACP local command %s failed: %s", head, error)
        return SlashCommandResult(handled=True, output=f"Command failed: {error}")
    if local_out is not None:
        mode_changed = config_changed = commands_changed = False
        if head == "/permissions":
            session.rebuild_system_prompt()
            session.persist()
            mode_changed = config_changed = True
        elif head == "/commands":
            commands_changed = True
        elif head in {"/model", "/effort", "/provider"}:
            if session.services.runtime is not None and not isinstance(session.services.model, MockModelAdapter):
                session.session_data.model_settings = model_settings_snapshot(session.services.runtime)
            session.persist()
            config_changed = True
        return SlashCommandResult(
            handled=True,
            output=local_out,
            mode_changed=mode_changed,
            config_changed=config_changed,
            commands_changed=commands_changed,
        )
    return SlashCommandResult(handled=True, output=f"Unknown command: {head}. Use /help or /commands.")
