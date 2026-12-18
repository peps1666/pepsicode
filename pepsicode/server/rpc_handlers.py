"""JSON-RPC handler table and domain operations."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from pepsicode.agents.status import session_trace_view
from pepsicode.cli.cli_commands import expand_prompt_command, get_slash_commands, prompt_catalog
from pepsicode.core.session import list_sessions, load_session, normalize_workspace, same_workspace, save_session
from pepsicode.core.session_tree import branch_path, record_messages, tree_view
from pepsicode.core.verification import restore_verification_state, snapshot_verification_state
from pepsicode.hooks import create_hook_engine
from pepsicode.llm.mock_model import MockModelAdapter
from pepsicode.llm.model_discovery import refresh_model_catalog
from pepsicode.llm.model_settings import (
    apply_model_settings,
    model_capabilities,
    update_context_window,
    validate_model_settings,
)
from pepsicode.llm.provider_setup import probe_provider_setup, public_setup_result, save_provider_setup
from pepsicode.llm.providers import model_settings_snapshot, provider_runtime
from pepsicode.runtime_bootstrap import swap_provider_runtime
from pepsicode.server import protocol
from pepsicode.server.profiles import profile_prompt
from pepsicode.server.session_runtime import (
    ClientSession,
    ConnectionSession,
    RemotePermissionBridge,
    app_attr,
    server_runtime_factories,
)
from pepsicode.usage import usage_snapshot

if TYPE_CHECKING:
    from pepsicode.server.app import PepsiCodeServer


@dataclass(slots=True)
class RpcCall:
    server: PepsiCodeServer
    method: str
    params: dict[str, Any]
    attachment: ConnectionSession
    bridge: RemotePermissionBridge
    emit: Any
    loop: asyncio.AbstractEventLoop

    def require_session(self) -> ClientSession:
        assert self.attachment.session is not None
        return self.attachment.session


Handler = Callable[[RpcCall], Awaitable[Any]]
_SESSIONLESS_METHODS = frozenset(
    {
        "session/create",
        "session/list",
        "session/resume",
        "service/health",
        "service/status",
        "service/rotate_token",
        "service/shutdown",
        "notifications/fetch",
    }
)


def _perm_fields(session: ClientSession) -> dict[str, Any]:
    p = session.permissions
    return {
        "permission_mode": p.mode.value if p else "default",
        "access_mode": p.access_mode.value if p else "auto",
        "plan_file": p.plan_file_path if p else None,
    }


def _check_idle(session: ClientSession | None, msg: str) -> None:
    if session is not None and (session._turn_lock.locked() or session._worker_active.is_set()):
        raise ValueError(msg)


async def _status(call: RpcCall) -> Any:
    return {"status": "ok", "cwd": call.attachment.session.cwd if call.attachment.session else str(Path.cwd())}


async def _service_health(call: RpcCall) -> Any:
    return call.server._require_service_host().health_snapshot()


async def _service_status(call: RpcCall) -> Any:
    host = call.server._require_service_host()
    return {
        "generation": host.generation,
        "execution_mode": host.execution_mode,
        "workspace": host.workspace,
        "sessions": host.resident_session_ids(),
        "shutdown_requested": host.shutdown_requested,
        "health": host.health_snapshot(),
    }


async def _service_rotate_token(call: RpcCall) -> Any:
    host = call.server._require_service_host()
    result = host.rotate_token(call.params.get("new_token", ""))
    call.server.token = host.token
    return result


async def _service_shutdown(call: RpcCall) -> Any:
    host = call.server._require_service_host()
    call.server._shutdown_task = asyncio.create_task(
        call.server._graceful_shutdown(reason=str(call.params.get("reason", "shutdown")))
    )
    return {"status": "shutting_down", "generation": host.generation}


async def _notifications_fetch(call: RpcCall) -> Any:
    host = call.server._require_service_host()
    items, cursor = host.outbox.fetch_after(call.params.get("cursor", 0), limit=int(call.params.get("limit", 100)))
    return {"notifications": items, "cursor": cursor}


async def _session_events(call: RpcCall) -> Any:
    host, session = call.server._require_service_host(), call.attachment.session
    if session is None or session.session_data is None:
        raise ValueError("Create or resume a session first")
    cursor = call.params.get("cursor", 0)
    if type(cursor) is not int or cursor < 0:
        raise ValueError("cursor must be a non-negative integer")
    events, next_cursor = host.journal.for_session(session.session_data.session_id).read_from(
        cursor, limit=int(call.params.get("limit", 200))
    )
    return {"events": events, "cursor": next_cursor}


async def _session_detach(call: RpcCall) -> Any:
    s = call.attachment.session
    return (
        {"detached": False}
        if s is None or s.session_data is None
        else {"detached": True, "session_id": s.session_data.session_id}
    )


async def _session_list(call: RpcCall) -> Any:
    s = call.attachment.session
    workspace = call.params.get("workspace") or (s.cwd if s else str(Path.cwd()))
    return {
        "sessions": [
            {
                k: getattr(item, k)
                for k in ("session_id", "created_at", "updated_at", "first_message", "message_count", "workspace")
            }
            for item in app_attr("list_sessions", list_sessions)(workspace=workspace)
        ]
    }


async def _agent_snapshot(call: RpcCall) -> Any:
    data = call.require_session().session_data
    if data is None or call.params.get("session_id", data.session_id) != data.session_id:
        raise ValueError("Agent status is available for the active session only")
    offset, trace_id = call.params.get("offset", 0), call.params.get("trace_id")
    if type(offset) is not int or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    if trace_id is not None and (not isinstance(trace_id, str) or not 0 < len(trace_id) <= 64):
        raise ValueError("Invalid trace_id")
    return await asyncio.to_thread(
        app_attr("session_trace_view", session_trace_view),
        data,
        offset=offset,
        trace_id=trace_id,
        live_first=trace_id is None,
    )


async def _agent_cancel(call: RpcCall) -> Any:
    session = call.require_session()
    data, trace_id = session.session_data, call.params.get("trace_id")
    if data is None or call.params.get("session_id", data.session_id) != data.session_id:
        raise ValueError("Worker cancellation is available for the active session only")
    if not isinstance(trace_id, str) or not 0 < len(trace_id) <= 64:
        raise ValueError("Invalid trace_id")
    return {"trace_id": trace_id, "state": await asyncio.to_thread(session.input_queue.stop_worker, trace_id)}


async def _session_tree(call: RpcCall) -> Any:
    session = call.require_session()
    data = session.require_session_data()
    if not session._worker_active.is_set():
        app_attr("record_messages", record_messages)(data, cast(list[dict[str, Any]], session.messages))
    return app_attr("tree_view", tree_view)(data)


async def _session_change_branch(call: RpcCall) -> Any:
    session = call.require_session()
    if session._turn_lock.locked() or session._worker_active.is_set() or session._background_tasks:
        raise ValueError("Wait for the current turn to finish before changing branches")
    async with session._turn_lock:
        return await call.server._change_branch(call.method, call.params, session, call.emit)


async def _session_create(call: RpcCall) -> Any:
    server, params, session, host = call.server, call.params, call.attachment.session, call.server.service_host
    _check_idle(session, "Wait for the current turn to finish before creating a session")
    profile = params.get("profile", "default")
    app_attr("profile_prompt", profile_prompt)(profile)
    cwd = app_attr("normalize_workspace", normalize_workspace)(
        params.get("cwd", host.workspace if host else str(Path.cwd()))
    )
    if host is not None and not app_attr("same_workspace", same_workspace)(cwd, host.workspace):
        raise ValueError("Create a session in the workspace owned by this service")
    previous = session
    if host is not None or session is None:
        session = app_attr("ClientSession", ClientSession)(cwd)
    session.cwd = cwd
    session.initialize(force=session.tools is not None)
    if host is not None:
        if previous is not None:
            await server._detach_session(previous, call.bridge)
        call.attachment.session = session
    server._bind_control_connection(session, call.bridge)
    data = session.require_session_data()
    data.profile = profile
    session._rebuild_system_prompt()
    if profile != "default":
        session.snapshot()
    if host is not None:
        server._register_service_session(session)
        server._maybe_service_resume(session, call.emit, call.loop)
    return {
        "session_id": data.session_id,
        "agents": app_attr("session_trace_view", session_trace_view)(data, live_first=True),
        "cwd": session.cwd,
        **(
            {
                "event_cursor": server._session_event_cursor(session),
                "service": True,
                "generation": host.generation,
                "execution_mode": host.execution_mode,
            }
            if host is not None
            else {}
        ),
        **session.model_settings(),
        "tools": [t.name for t in session.tools.list()],
        "permissions": session.permissions.get_summary() if session.permissions else [],
        "access_mode": session.permissions.access_mode.value if session.permissions else "auto",
        "profile": data.profile,
    }


async def _session_resume(call: RpcCall) -> Any:
    server, params, session, host = call.server, call.params, call.attachment.session, call.server.service_host
    session_id = params.get("session_id", "")
    if host is not None and (resident := host.get_session(session_id)) is not None:
        if host.attached(session_id) > 0:
            raise PermissionError("Another control client is attached to this session")
        call.attachment.session = resident
        server._bind_control_connection(resident, call.bridge)
        host.attach(session_id)
        host.flush_pending_external(session_id)
        server._maybe_service_resume(resident, call.emit, call.loop)
        return {
            "session_id": session_id,
            **resident.conversation_view(),
            "workspace": resident.cwd,
            "profile": resident.require_session_data().profile,
            **resident.model_settings(),
            **_perm_fields(resident),
            "event_cursor": server._session_event_cursor(resident),
            "service": True,
        }
    _check_idle(session, "Wait for the current turn to finish before resuming a session")
    if (loaded := app_attr("load_session", load_session)(session_id)) is None:
        raise ValueError(f"Session not found: {session_id}")
    app_attr("profile_prompt", profile_prompt)(loaded.profile)
    if (expected := params.get("workspace")) and not app_attr("same_workspace", same_workspace)(
        loaded.workspace, expected
    ):
        raise ValueError("Session does not belong to the current workspace")
    workspace = app_attr("normalize_workspace", normalize_workspace)(
        loaded.workspace or (session.cwd if session else str(Path.cwd()))
    )
    if host is not None:
        if session is not None:
            raise ValueError("This connection already controls a session; detach first")
        session = call.attachment.session = app_attr("ClientSession", ClientSession)(workspace)
        host.register_session(loaded.session_id, session)
    elif session is None:
        session = call.attachment.session = app_attr("ClientSession", ClientSession)(workspace)
    session.cwd = workspace
    server._hydrate_loaded_session(session, loaded, call.bridge)
    if host is not None:
        server._register_service_session(session)
        server._maybe_service_resume(session, call.emit, call.loop)
    return {
        "session_id": loaded.session_id,
        "messages": len(session.messages),
        "message_count": len(session.messages),
        "history": protocol.serialize_session_history(
            [n["message"] for n in app_attr("branch_path", branch_path)(loaded)]
        ),
        "tree": app_attr("tree_view", tree_view)(loaded),
        "verification": (session.runtime or {}).get("_lastVerification"),
        "pending_inputs": loaded.task_control.get("inbox", {}).get("pending", []),
        "task": loaded.task_control.get("task"),
        "agents": app_attr("session_trace_view", session_trace_view)(loaded, live_first=True),
        "workspace": session.cwd,
        "profile": loaded.profile,
        **session.model_settings(),
        **_perm_fields(session),
        **({"event_cursor": server._session_event_cursor(session)} if host is not None else {}),
    }


async def _permissions_set_workspace_default(call: RpcCall) -> Any:
    session = call.require_session()
    _check_idle(session, "Wait for the current turn to finish before changing permissions")
    from pepsicode.workspace_permissions import set_workspace_default

    mode = call.params.get("mode", "")
    set_workspace_default(session.cwd, mode)
    return {"workspace_default": mode}


async def _permissions_set(call: RpcCall) -> Any:
    session = call.require_session()
    _check_idle(session, "Wait for the current turn to finish before changing permissions")
    perms, data = session.require_permissions(), session.require_session_data()
    perms.set_access_mode(call.params.get("mode", ""))
    data.access_mode, data.permission_mode, data.plan_file_path = (
        perms.access_mode.value,
        perms.mode.value,
        perms.plan_file_path,
    )
    session._rebuild_system_prompt()
    data.messages = list(cast(list[dict[str, Any]], session.messages))
    app_attr("save_session", save_session)(data)
    return {"access_mode": perms.access_mode.value}


async def _model_settings(call: RpcCall) -> Any:
    params, session = call.params, call.require_session()
    candidate = app_attr("provider_runtime", provider_runtime)(
        session.runtime or {"model": "mock"}, params.get("provider")
    )
    if (
        (params.get("refresh") or params.get("provider"))
        and session.runtime
        and not isinstance(session.model, app_attr("MockModelAdapter", MockModelAdapter))
    ):
        await asyncio.to_thread(
            app_attr("refresh_model_catalog", refresh_model_catalog), candidate, force=bool(params.get("refresh"))
        )
        if candidate is session.runtime:
            app_attr("update_context_window", update_context_window)(candidate, session.context_manager)
    settings = session.model_settings(params.get("provider"))
    if (model := params.get("model")) is not None:
        app_attr("validate_model_settings", validate_model_settings)(candidate, model, "default")
        settings["capabilities"] = app_attr("model_capabilities", model_capabilities)(candidate, model)
    return settings


async def _model_update(call: RpcCall) -> Any:
    session = call.require_session()
    if call.params.get("provider") and session.runtime:
        await asyncio.to_thread(
            app_attr("refresh_model_catalog", refresh_model_catalog),
            app_attr("provider_runtime", provider_runtime)(session.runtime, call.params["provider"]),
        )
    return session.update_model(call.params)


async def _provider_setup(call: RpcCall) -> Any:
    session, params = call.require_session(), call.params
    _check_idle(session, "请等待当前对话结束后再配置厂商")
    if session.permissions:
        session.permissions.ensure_local_command_allowed("/provider add")
    if call.method == "provider/cancel":
        session._provider_setup = None
        return {"cancelled": True}
    if call.method == "provider/probe":
        session._provider_setup = None
        if not isinstance(draft := params.get("draft"), dict):
            raise ValueError("配置内容必须为对象")
        candidate = await asyncio.to_thread(app_attr("probe_provider_setup", probe_provider_setup), dict(draft))
        token = uuid.uuid4().hex
        session._provider_setup = {"token": token, "draft": dict(draft), "candidate": candidate}
        return {"token": token, **app_attr("public_setup_result", public_setup_result)(candidate)}
    pending = session._provider_setup
    if not pending or params.get("token") != pending["token"]:
        raise ValueError("请先读取模型列表，再确认保存")
    swap_provider_runtime(
        session,
        {**pending["draft"], "model": params.get("model")},
        pending["candidate"],
        session_data=session.session_data,
        factories=server_runtime_factories(),
        mock_model_type=app_attr("MockModelAdapter", MockModelAdapter),
        save_setup=app_attr("save_provider_setup", save_provider_setup),
        snapshot_verification=app_attr("snapshot_verification_state", snapshot_verification_state),
        restore_verification=app_attr("restore_verification_state", restore_verification_state),
        apply_settings=app_attr("apply_model_settings", apply_model_settings),
        model_snapshot=app_attr("model_settings_snapshot", model_settings_snapshot),
    )
    session._provider_setup = None
    return session.model_settings()


async def _session_delete(call: RpcCall) -> Any:
    from pepsicode.core.session import delete_session

    return {"deleted": delete_session(call.params.get("session_id", ""))}


async def _turn_run(call: RpcCall) -> Any:
    return await call.server._run_turn(call.params, call.require_session(), call.emit, call.loop)


async def _turn_cancel(call: RpcCall) -> Any:
    session = call.require_session()
    if session._background_tasks or (session._current_turn_task and not session._current_turn_task.done()):
        session._cancellation_event.set()
        if (handler := session._bridge or call.bridge) is not None:
            handler.cancel_pending()
        return {"cancelled": True}
    return {"cancelled": False}


async def _turn_enqueue(call: RpcCall) -> Any:
    session, params = call.require_session(), call.params
    if session.session_data is None:
        raise ValueError("Session is still initializing; input has not been accepted")
    if session._closing or session._cancellation_event.is_set():
        raise ValueError("The task is stopping; keep this input for the next task")
    if not isinstance(raw_input := params.get("input", ""), str):
        raise ValueError("Input must contain text")
    expanded = app_attr("expand_prompt_command", expand_prompt_command)(raw_input.strip(), session.cwd)
    item = session.input_queue.enqueue(
        expanded["content"] if expanded else raw_input,
        params.get("mode", "steer"),
        display_content=raw_input if expanded else None,
        command_path=expanded["commandPath"] if expanded else None,
        answer_to=params.get("answer_to", ()),
    )
    if item is None:
        raise ValueError("Input was not queued")
    return {"id": item.id, "mode": item.mode}


async def _turn_dequeue(call: RpcCall) -> Any:
    return {"removed": call.require_session().input_queue.remove(call.params.get("id", ""))}


async def _tool_approve(call: RpcCall) -> Any:
    result = {"decision": call.params.get("decision", "deny_once")}
    if feedback := call.params.get("feedback", ""):
        result["feedback"] = feedback
    return {"resolved": call.bridge.resolve(call.params.get("prompt_id", ""), result)}


async def _hooks_list(call: RpcCall) -> Any:
    h = call.require_session().hook_engine
    return {"hooks": h.list_hooks() if h is not None and hasattr(h, "list_hooks") else []}


async def _hooks_reload(call: RpcCall) -> Any:
    session = call.require_session()
    if session.hook_engine is None:
        return {"reloaded": False}
    session.hook_engine = app_attr("create_hook_engine", create_hook_engine)(session.cwd, session.permissions)
    return {"reloaded": True}


async def _plan_action(call: RpcCall) -> Any:
    session = call.require_session()
    assert session.permissions is not None
    if call.method == "plan/enter":
        res: Any = {"plan_file": session.permissions.enter_plan_mode()}
    elif call.method == "plan/exit":
        session.permissions.leave_plan_mode()
        res = {"mode": session.permissions.mode.value}
    else:
        res = session.permissions.request_plan_approval()
    session._rebuild_system_prompt()
    return res


async def _cost_query(call: RpcCall) -> Any:
    return call.require_session().cost_snapshot()


async def _context_query(call: RpcCall) -> Any:
    session = call.require_session()
    if session.context_manager is None:
        return {"total_tokens": 0, "usage_percentage": 0, "messages_count": len(session.messages)}
    if not session._worker_active.is_set() and not session._turn_lock.locked():
        session.context_manager.messages = list(cast(list[dict[str, Any]], session.messages))
    s = session.context_manager.get_stats()
    return {
        "total_tokens": s.total_tokens,
        "usage_percentage": s.usage_percentage,
        "messages_count": s.messages_count,
        "max_tokens": s.context_window,
        "context_window": s.context_window,
        "tool_calls_count": s.tool_calls_count,
        "is_near_limit": s.is_near_limit,
        "should_compact": s.should_compact,
        **(app_attr("usage_snapshot", usage_snapshot)(session.context_manager, None)["context"] or {}),
    }


async def _tools_list(call: RpcCall) -> Any:
    tools = call.require_session().tools
    return {
        "tools": [{"name": t.name, "description": t.description, "is_read_only": t.is_read_only} for t in tools.list()]
        if tools
        else []
    }


async def _commands_list(call: RpcCall) -> Any:
    cwd = call.require_session().cwd
    catalog = app_attr("prompt_catalog", prompt_catalog)(cwd, refresh=bool(call.params.get("refresh")))
    return {
        "commands": [
            {"name": c.name, "usage": c.usage, "description": c.description, "source": c.source}
            for c in app_attr("get_slash_commands", get_slash_commands)(cwd)
        ],
        "diagnostics": list(catalog.diagnostics),
    }


async def _config_validate(call: RpcCall) -> Any:
    from pepsicode.config import validate_config

    valid, messages = validate_config(call.require_session().cwd)
    return {"valid": valid, "messages": messages}


HANDLERS: dict[str, Handler] = {
    "status": _status,
    "service/health": _service_health,
    "service/status": _service_status,
    "service/rotate_token": _service_rotate_token,
    "service/shutdown": _service_shutdown,
    "notifications/fetch": _notifications_fetch,
    "session/events": _session_events,
    "session/detach": _session_detach,
    "session/list": _session_list,
    "session/tree": _session_tree,
    "session/checkout": _session_change_branch,
    "session/fork": _session_change_branch,
    "session/clone": _session_change_branch,
    "session/create": _session_create,
    "session/resume": _session_resume,
    "session/delete": _session_delete,
    "agent/snapshot": _agent_snapshot,
    "agent/cancel": _agent_cancel,
    "permissions/set_workspace_default": _permissions_set_workspace_default,
    "permissions/set": _permissions_set,
    "model/settings": _model_settings,
    "model/update": _model_update,
    "provider/probe": _provider_setup,
    "provider/save": _provider_setup,
    "provider/cancel": _provider_setup,
    "turn/run": _turn_run,
    "turn/cancel": _turn_cancel,
    "turn/enqueue": _turn_enqueue,
    "turn/dequeue": _turn_dequeue,
    "tool/approve": _tool_approve,
    "hooks/list": _hooks_list,
    "hooks/reload": _hooks_reload,
    "plan/enter": _plan_action,
    "plan/exit": _plan_action,
    "plan/approve": _plan_action,
    "cost/query": _cost_query,
    "context/query": _context_query,
    "tools/list": _tools_list,
    "commands/list": _commands_list,
    "config/validate": _config_validate,
}


async def dispatch(
    server: PepsiCodeServer,
    method: str,
    params: dict[str, Any],
    target: ClientSession | ConnectionSession,
    bridge: RemotePermissionBridge,
    emit: Any,
    loop: asyncio.AbstractEventLoop,
) -> Any:
    attachment = target if isinstance(target, ConnectionSession) else ConnectionSession(target)
    if attachment.session is None and method not in _SESSIONLESS_METHODS:
        raise ValueError("Create or resume a session first")
    if (handler := HANDLERS.get(method)) is None:
        raise ValueError(f"Unknown method: {method}")
    return await handler(RpcCall(server, method, params, attachment, bridge, emit, loop))
