"""Local slash commands exposed through a server turn."""

from __future__ import annotations

import asyncio
from typing import Any, cast

from pepsicode.agents.status import session_trace_view
from pepsicode.core.session import save_session
from pepsicode.core.session_tree import checkout_entry, copy_session, record_messages
from pepsicode.core.verification import restore_verification_state
from pepsicode.llm.mock_model import MockModelAdapter
from pepsicode.llm.providers import model_settings_snapshot
from pepsicode.logging_config import get_logger
from pepsicode.runtime_bootstrap import select_session_branch
from pepsicode.server.session_runtime import ClientSession, app_attr
from pepsicode.types import ChatMessage

logger = get_logger("server")


async def handle_local_command(user_input: str, session: ClientSession, emit: Any) -> dict[str, Any]:
    """Handle slash commands like /plan, /hooks, /tools."""
    if session.permissions:
        session.permissions.ensure_local_command_allowed(user_input)
    if user_input.partition(" ")[0] == "/agents":
        from pepsicode.agents.status import format_trace_view

        token = user_input.partition(" ")[2].strip()
        paged = token.isdecimal() and len(token) < 9
        view = await asyncio.to_thread(
            app_attr("session_trace_view", session_trace_view),
            session.session_data,
            trace_id=token if token and not paged else None,
            offset=int(token) if paged else 0,
            limit=5,
        )
        output = format_trace_view(view)
        if view["next_offset"] is not None:
            output += f"\nMore: /agents {view['next_offset']}"
        return {"output": output}
    if user_input.split()[:2] == ["/skills", "install"]:
        from pepsicode.cli.local_tool_shortcuts import SKILL_INSTALL_USAGE, skill_install_shortcut
        from pepsicode.tooling import ToolContext

        shortcut = skill_install_shortcut(user_input)
        if shortcut is None:
            return {"output": SKILL_INSTALL_USAGE}
        result = await asyncio.to_thread(
            session.tools.execute,
            shortcut["toolName"],
            shortcut["input"],
            context=ToolContext(
                cwd=session.cwd,
                permissions=session.permissions,
                hooks=session.hook_engine,
                memory=session.memory_manager,
                cancellation_event=session._cancellation_event,
            ),
        )
        if result.ok:
            session.tools.refresh_skills(session.cwd)
        return {"output": result.output + ("\nSkills refreshed. Use /skills to view them." if result.ok else "")}
    if user_input == "/plan" or user_input.startswith("/plan "):
        assert session.permissions is not None
        plan_path = session.permissions.enter_plan_mode()
        task = user_input[len("/plan") :].strip()
        session._rebuild_system_prompt()
        return {"status": "plan_mode", "plan_file": plan_path, "task": task}

    if user_input == "/tools" and session.tools:
        return {"tools": [{"name": t.name, "description": t.description} for t in session.tools.list()]}

    if user_input == "/hooks" or user_input.startswith("/hooks "):
        if session.hook_engine and hasattr(session.hook_engine, "handle_command"):
            result = session.hook_engine.handle_command(user_input)
            return {"output": result}
        return {"output": "Hooks unavailable."}

    # Fall through: try cli_commands
    try:
        from pepsicode.cli.cli_commands import try_handle_local_command

        result = try_handle_local_command(
            user_input,
            tools=session.tools,
            permissions=session.permissions,
            runtime=session.runtime,
            model_adapter=session.model,
            messages=session.messages,
            context_manager=session.context_manager,
            cwd=session.cwd,
        )
        if result is not None:
            if user_input.split()[0] == "/permissions":
                permissions = session.require_permissions()
                data = session.require_session_data()
                session._rebuild_system_prompt()
                data.access_mode = permissions.access_mode.value
                data.permission_mode = permissions.mode.value
                data.plan_file_path = permissions.plan_file_path
                data.messages = list(cast(list[dict[str, Any]], session.messages))
                app_attr("save_session", save_session)(data)
                await emit("permissions/settings", {"access_mode": permissions.access_mode.value})
            if user_input.split()[0] in {"/model", "/effort", "/provider"}:
                if (
                    session.session_data
                    and session.runtime
                    and not isinstance(session.model, app_attr("MockModelAdapter", MockModelAdapter))
                ):
                    session.session_data.model_settings = app_attr("model_settings_snapshot", model_settings_snapshot)(
                        session.runtime
                    )
                await emit("model/settings", session.model_settings())
            return {"output": result}
    except Exception as error:  # noqa: BLE001
        logger.warning("Local command failed: %s", error)

    return {"status": "unknown_command", "input": user_input}


async def change_branch(method: str, params: dict[str, Any], session: ClientSession, emit: Any) -> dict[str, Any]:
    session.snapshot()
    data = session.require_session_data()
    data, draft = select_session_branch(
        data,
        method,
        params.get("entry_id"),
        checkout=app_attr("checkout_entry", checkout_entry),
        copy=app_attr("copy_session", copy_session),
    )
    session.session_data = data
    session.messages = list(cast(list[ChatMessage], data.messages))
    session.tools.restore_loaded_tools(data.loaded_tools)
    session.input_queue.bind_session(data)
    app_attr("restore_verification_state", restore_verification_state)(
        session.tools, session.runtime, data.verification_state, data.messages
    )
    session._rebuild_system_prompt()
    if session.context_manager:
        session.context_manager.select_branch(
            cast(list[dict[str, Any]], session.messages), session.cwd, session.permissions
        )
    app_attr("record_messages", record_messages)(data, cast(list[dict[str, Any]], session.messages))
    app_attr("save_session", save_session)(data)
    view = session.conversation_view(draft)
    await emit("session/view", view)
    await emit("session/saved", {"session_id": data.session_id})
    return view
