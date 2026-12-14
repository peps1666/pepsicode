"""Agent Client Protocol (ACP) v1 stdio server for PepsiCode."""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, TextIO, cast

from pepsicode.acp.approval import AcpApprovalBackend
from pepsicode.acp.transport import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    METHOD_NOT_FOUND,
    SERVER_ERROR,
    JsonRpcError,
    StdioJsonRpcTransport,
    isolate_stdio,
)
from pepsicode.cancellation import TurnCancelledError
from pepsicode.context.prompt import PROMPT_FORMAT_VERSION, build_session_prompt
from pepsicode.core.agent_loop import run_agent_turn_stream
from pepsicode.core.session import SessionData, create_new_session, save_session
from pepsicode.core.session_tree import record_messages, recording_session
from pepsicode.core.verification import run_verified_turn
from pepsicode.execution.runtime import ModelRequestLimitError
from pepsicode.hooks import HookEvent
from pepsicode.llm.cost_tracker import BudgetExceededError
from pepsicode.logging_config import get_logger, setup_logging
from pepsicode.permissions import PermissionManager, PermissionMode, normalize_access_mode
from pepsicode.runtime_bootstrap import (
    RuntimeFactories,
    RuntimeServices,
    assemble_runtime,
    capture_session_snapshot,
    emit_runtime_hook,
)
from pepsicode.types import ChatMessage, StreamToken
from pepsicode.version import VERSION

logger = get_logger("acp")

ACP_PROTOCOL_VERSION = 1
_MAX_TOOL_OUTPUT_CHARS = 10_000
_MAX_TITLE_DETAIL_CHARS = 120

_AVAILABLE_MODES: tuple[dict[str, str], ...] = (
    {
        "id": "ask",
        "name": "Ask",
        "description": "Ask for approval before file edits and commands",
    },
    {
        "id": "auto",
        "name": "Auto",
        "description": "Auto-approve workspace edits; ask before risky commands",
    },
    {
        "id": "plan",
        "name": "Plan",
        "description": "Read-only planning mode before making changes",
    },
    {
        "id": "full_access",
        "name": "Full Access",
        "description": "Auto-approve tool execution within workspace policies",
    },
)
_VALID_MODE_IDS = frozenset(mode["id"] for mode in _AVAILABLE_MODES)

_TOOL_KIND_MAP: dict[str, str] = {
    "read_file": "read",
    "list_files": "read",
    "list_directory": "read",
    "read_notebook": "read",
    "file_outline": "read",
    "symbol_definition": "read",
    "find_references": "read",
    "grep_files": "search",
    "glob_files": "search",
    "web_search": "search",
    "edit_file": "edit",
    "write_file": "edit",
    "patch_file": "edit",
    "multi_edit": "edit",
    "edit_notebook": "edit",
    "delete_file": "delete",
    "rename_file": "move",
    "move_file": "move",
    "run_command": "execute",
    "web_fetch": "fetch",
    "http_request": "fetch",
    "todo_write": "think",
    "enter_plan_mode": "think",
    "exit_plan_mode": "think",
}


def _acp_tool_kind(tool_name: str) -> str:
    if tool_name in _TOOL_KIND_MAP:
        return _TOOL_KIND_MAP[tool_name]
    if tool_name.startswith("lsp_") or tool_name.startswith("read_"):
        return "read"
    if tool_name.startswith("search_") or tool_name.startswith("find_"):
        return "search"
    if tool_name.startswith("git_") or tool_name.startswith("docker_"):
        return "execute"
    return "other"


def _acp_tool_title(tool_name: str, tool_input: Any) -> str:
    if isinstance(tool_input, dict):
        for key in ("command", "path", "file_path", "target_path", "pattern", "query", "url"):
            value = tool_input.get(key)
            if isinstance(value, str) and value.strip():
                detail = value.strip().splitlines()[0]
                if len(detail) > _MAX_TITLE_DETAIL_CHARS:
                    detail = detail[: _MAX_TITLE_DETAIL_CHARS - 3] + "..."
                return f"{tool_name}: {detail}"
    return tool_name


def _acp_tool_locations(tool_input: Any, cwd: str) -> list[dict[str, Any]]:
    if not isinstance(tool_input, dict):
        return []
    locations: list[dict[str, Any]] = []
    seen: set[str] = set()
    for key in ("path", "file_path", "target_path"):
        value = tool_input.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = Path(cwd) / candidate
        resolved = str(candidate)
        if resolved in seen:
            continue
        seen.add(resolved)
        loc: dict[str, Any] = {"path": resolved}
        line = tool_input.get("start_line") or tool_input.get("line")
        if isinstance(line, int) and line > 0:
            loc["line"] = line
        locations.append(loc)
    return locations


def _extract_prompt_text(prompt_param: Any) -> str:
    """Convert ACP ``prompt`` ContentBlock[] into user prompt text."""
    if isinstance(prompt_param, str):
        text = prompt_param.strip()
        if not text:
            raise JsonRpcError(INVALID_PARAMS, "Prompt text must not be empty")
        return text

    if not isinstance(prompt_param, list):
        raise JsonRpcError(INVALID_PARAMS, "'prompt' must be a list of content blocks")

    parts: list[str] = []
    for block in prompt_param:
        if not isinstance(block, dict):
            continue
        block_type = str(block.get("type", "")).strip()
        if block_type == "text":
            text_value = block.get("text")
            if isinstance(text_value, str) and text_value:
                parts.append(text_value)
        elif block_type == "resource":
            resource = block.get("resource")
            if isinstance(resource, dict):
                uri = str(resource.get("uri", "")).strip()
                res_text = resource.get("text")
                if isinstance(res_text, str) and res_text:
                    header = f"[Resource: {uri}]\n" if uri else ""
                    parts.append(f"{header}{res_text}")
                elif uri:
                    parts.append(f"[Resource: {uri}]")
        elif block_type == "resource_link":
            uri = str(block.get("uri", "")).strip()
            name = str(block.get("name", "")).strip()
            description = str(block.get("description", "")).strip()
            if uri or name:
                label = f"{name} ({uri})" if name and uri else (name or uri)
                if description:
                    parts.append(f"[Resource: {label} - {description}]")
                else:
                    parts.append(f"[Resource: {label}]")
        elif block_type in {"image", "audio"}:
            parts.append(f"[Unsupported {block_type} content block omitted]")

    combined = "\n\n".join(part for part in parts if part.strip()).strip()
    if not combined:
        raise JsonRpcError(INVALID_PARAMS, "Prompt contains no supported text content")
    return combined


def _current_mode_id(permissions: PermissionManager) -> str:
    if permissions.is_plan_mode:
        return "plan"
    access = permissions.access_mode
    if access in (PermissionMode.ASK, PermissionMode.DEFAULT, PermissionMode.READ_ONLY):
        return "ask"
    if access in (PermissionMode.AUTO, PermissionMode.TRUST_COMMANDS):
        return "auto"
    if access == PermissionMode.FULL_ACCESS:
        return "full_access"
    return "ask"


@dataclass
class AcpSession:
    """Mutable state for one ACP conversation session."""

    session_id: str
    cwd: str
    services: RuntimeServices
    approval_backend: AcpApprovalBackend
    session_data: SessionData
    messages: list[ChatMessage]
    turn_lock: threading.Lock = field(default_factory=threading.Lock)
    turn_active: bool = False
    cancellation_event: threading.Event = field(default_factory=threading.Event)
    closed: bool = False

    def rebuild_system_prompt(self) -> None:
        system_content = build_session_prompt(
            self.cwd,
            self.services.permissions.get_summary(),
            skills=self.services.tools.get_skills(),
            mcp_servers=self.services.tools.get_mcp_servers(),
            memory_manager=self.services.memory_manager,
            governance=bool(self.services.runtime.get("governance")) if self.services.runtime else False,
            plan_mode=self.services.permissions.is_plan_mode,
            plan_file_path=self.services.permissions.plan_file_path,
            dynamic_sections=[],
        )
        system_message: ChatMessage = {
            "role": "system",
            "_prompt_format": PROMPT_FORMAT_VERSION,
            "content": system_content,
        }
        if self.messages and self.messages[0].get("role") == "system":
            self.messages[0] = system_message
        else:
            self.messages.insert(0, system_message)

    def mode_state(self) -> dict[str, Any]:
        return {
            "currentModeId": _current_mode_id(self.services.permissions),
            "availableModes": [dict(mode) for mode in _AVAILABLE_MODES],
        }

    def set_mode(self, mode_id: str) -> str:
        if mode_id not in _VALID_MODE_IDS:
            raise JsonRpcError(
                INVALID_PARAMS, f"Unsupported modeId {mode_id!r}. Choose one of {sorted(_VALID_MODE_IDS)}"
            )
        permissions = self.services.permissions
        if mode_id == "plan":
            permissions.enter_plan_mode()
        else:
            if permissions.is_plan_mode:
                permissions.leave_plan_mode()
            permissions.set_access_mode(normalize_access_mode(mode_id, allow_read_only=False).value)
        self.rebuild_system_prompt()
        return _current_mode_id(permissions)

    def cancel(self) -> None:
        self.cancellation_event.set()
        self.approval_backend.cancel_pending()

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.cancel()
        self.approval_backend.close()
        try:
            emit_runtime_hook(
                self.services.hook_engine,
                HookEvent.SHUTDOWN,
                self.cwd,
                self.services.permissions,
            )
        except Exception as error:  # noqa: BLE001 - best-effort shutdown hook
            logger.debug("ACP session shutdown hook failed: %s", error)
        closers: tuple[Callable[[], Any], ...] = (
            self.services.hook_engine.close,
            self.services.permissions.close,
            self.services.tools.dispose,
        )
        for closer in closers:
            try:
                closer()
            except Exception as error:  # noqa: BLE001 - continue releasing remaining resources
                logger.debug("ACP resource cleanup failed: %s", error)


class AcpServer:
    """ACP v1 JSON-RPC 2.0 server backed by PepsiCode's shared kernel."""

    def __init__(
        self,
        input_stream: TextIO,
        output_stream: TextIO,
        *,
        default_cwd: str | None = None,
        factories: RuntimeFactories | None = None,
        runner: Callable[..., list[ChatMessage]] = run_agent_turn_stream,
        verified_runner: Callable[..., list[ChatMessage]] = run_verified_turn,
        approval_timeout_seconds: float = 300.0,
    ) -> None:
        self._default_cwd = str(Path(default_cwd or os.getcwd()).resolve())
        self._factories = factories
        self._runner = runner
        self._verified_runner = verified_runner
        self._approval_timeout_seconds = approval_timeout_seconds
        self._transport = StdioJsonRpcTransport(input_stream, output_stream, self._dispatch_message)
        self._sessions_lock = threading.Lock()
        self._sessions: dict[str, AcpSession] = {}
        self._workers_lock = threading.Lock()
        self._workers: set[threading.Thread] = set()

    def serve_forever(self) -> None:
        """Serve ACP requests until stdin closes, then clean up active sessions."""
        try:
            self._transport.serve_forever()
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        """Cancel active turns, wait briefly for workers, and release all sessions."""
        self._transport.close()
        with self._sessions_lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            session.cancel()

        with self._workers_lock:
            workers = list(self._workers)
        for worker in workers:
            if worker is not threading.current_thread():
                worker.join(timeout=5.0)

        with self._sessions_lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            session.close()

    def _spawn_worker(self, target: Callable[[], None], *, name: str) -> None:
        def wrapped() -> None:
            try:
                target()
            finally:
                with self._workers_lock:
                    self._workers.discard(threading.current_thread())

        worker = threading.Thread(target=wrapped, name=name, daemon=True)
        with self._workers_lock:
            self._workers.add(worker)
        worker.start()

    def _send_session_update(self, session_id: str, update: dict[str, Any]) -> None:
        self._transport.send_notification(
            "session/update",
            {
                "sessionId": session_id,
                "update": update,
            },
        )

    def _get_session(self, session_id: Any) -> AcpSession:
        if not isinstance(session_id, str) or not session_id.strip():
            raise JsonRpcError(INVALID_PARAMS, "Missing or invalid 'sessionId'")
        with self._sessions_lock:
            session = self._sessions.get(session_id)
        if session is None or session.closed:
            raise JsonRpcError(INVALID_PARAMS, f"Unknown sessionId: {session_id!r}")
        return session

    def _dispatch_message(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        has_id = "id" in message
        req_id = message.get("id")
        params = message.get("params")
        if params is None:
            params = {}
        elif not isinstance(params, dict):
            if has_id:
                self._transport.send_response(req_id, error=JsonRpcError(INVALID_PARAMS, "'params' must be an object"))
            return

        if not isinstance(method, str) or not method:
            if has_id:
                self._transport.send_response(req_id, error=JsonRpcError(INVALID_PARAMS, "Missing 'method'"))
            return

        if method == "initialize":
            self._reply_sync(req_id, has_id, lambda: self._handle_initialize(params))
            return
        if method == "authenticate":
            self._reply_sync(req_id, has_id, lambda: {})
            return
        if method == "session/new":
            self._spawn_worker(
                lambda: self._reply_sync(req_id, has_id, lambda: self._handle_session_new(params)),
                name="acp-session-new",
            )
            return
        if method == "session/set_mode":
            self._reply_sync(req_id, has_id, lambda: self._handle_session_set_mode(params))
            return
        if method == "session/cancel":
            self._reply_sync(req_id, has_id, lambda: self._handle_session_cancel(params))
            return
        if method == "session/prompt":
            self._spawn_worker(
                lambda: self._reply_sync(req_id, has_id, lambda: self._handle_session_prompt(params)),
                name="acp-session-prompt",
            )
            return

        if has_id:
            self._transport.send_response(req_id, error=JsonRpcError(METHOD_NOT_FOUND, f"Method not found: {method}"))

    def _reply_sync(self, req_id: Any, has_id: bool, handler: Callable[[], Any]) -> None:
        try:
            result = handler()
        except JsonRpcError as error:
            if has_id:
                self._transport.send_response(req_id, error=error)
            return
        except Exception as error:  # noqa: BLE001 - report structured JSON-RPC error instead of crashing
            logger.exception("ACP request handler failed")
            if has_id:
                self._transport.send_response(req_id, error=JsonRpcError(INTERNAL_ERROR, str(error)))
            return
        if has_id:
            self._transport.send_response(req_id, result=result)

    def _handle_initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        if isinstance(requested, int) and requested < 1:
            raise JsonRpcError(INVALID_PARAMS, f"Unsupported protocolVersion: {requested}")
        return {
            "protocolVersion": ACP_PROTOCOL_VERSION,
            "agentCapabilities": {
                "loadSession": False,
                "promptCapabilities": {
                    "image": False,
                    "audio": False,
                    "embeddedContext": True,
                },
            },
            "agentInfo": {
                "name": "pepsicode",
                "title": "PepsiCode",
                "version": VERSION,
            },
            "authMethods": [],
        }

    def _handle_session_new(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_cwd = params.get("cwd")
        if raw_cwd is None:
            cwd_path = Path(self._default_cwd)
        elif isinstance(raw_cwd, str) and raw_cwd.strip():
            cwd_path = Path(raw_cwd).expanduser()
            if not cwd_path.is_absolute():
                cwd_path = Path(self._default_cwd) / cwd_path
        else:
            raise JsonRpcError(INVALID_PARAMS, "'cwd' must be a non-empty directory path")

        try:
            resolved_cwd = cwd_path.resolve()
        except OSError as error:
            raise JsonRpcError(INVALID_PARAMS, f"Invalid cwd: {error}") from error
        if not resolved_cwd.is_dir():
            raise JsonRpcError(INVALID_PARAMS, f"Workspace directory does not exist: {resolved_cwd}")

        cwd = str(resolved_cwd)
        mcp_servers = params.get("mcpServers")
        if isinstance(mcp_servers, list) and mcp_servers:
            logger.info("Ignoring %d client-supplied ACP mcpServers in v1", len(mcp_servers))

        session_data = create_new_session(cwd)
        session_id = session_data.session_id
        approval_backend = AcpApprovalBackend(
            self._transport,
            session_id,
            timeout_seconds=self._approval_timeout_seconds,
        )

        base_factories = self._factories or RuntimeFactories()

        def make_permissions(
            workspace_root: str,
            *,
            prompt: Any = None,
            mode: Any = PermissionMode.DEFAULT,
            process_sandbox_mode: str = "danger-full-access",
        ) -> PermissionManager:
            del prompt
            return PermissionManager(
                workspace_root,
                approval=approval_backend,
                mode=mode,
                process_sandbox_mode=process_sandbox_mode,
            )

        effective_factories = replace(base_factories, make_permissions=make_permissions)

        def on_config_failed(error: Exception) -> None:
            logger.warning("ACP runtime config failed for %s; falling back to mock model: %s", cwd, error)

        services = assemble_runtime(
            cwd,
            factories=effective_factories,
            prompt=None,
            config_failed=on_config_failed,
        )

        session = AcpSession(
            session_id=session_id,
            cwd=cwd,
            services=services,
            approval_backend=approval_backend,
            session_data=session_data,
            messages=[],
        )
        session.rebuild_system_prompt()
        with self._sessions_lock:
            self._sessions[session_id] = session

        return {
            "sessionId": session_id,
            "modes": session.mode_state(),
        }

    def _handle_session_set_mode(self, params: dict[str, Any]) -> dict[str, Any]:
        session = self._get_session(params.get("sessionId"))
        mode_id = params.get("modeId")
        if not isinstance(mode_id, str) or not mode_id.strip():
            raise JsonRpcError(INVALID_PARAMS, "Missing or invalid 'modeId'")
        effective_mode = session.set_mode(mode_id.strip())
        self._send_session_update(
            session.session_id,
            {
                "sessionUpdate": "current_mode_update",
                "currentModeId": effective_mode,
            },
        )
        return {}

    def _handle_session_cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = params.get("sessionId")
        if isinstance(session_id, str):
            with self._sessions_lock:
                session = self._sessions.get(session_id)
            if session is not None:
                session.cancel()
        return {}

    def _handle_session_prompt(self, params: dict[str, Any]) -> dict[str, Any]:
        session = self._get_session(params.get("sessionId"))
        user_text = _extract_prompt_text(params.get("prompt"))

        with session.turn_lock:
            if session.closed:
                raise JsonRpcError(SERVER_ERROR, "Session is closed")
            if session.turn_active:
                raise JsonRpcError(SERVER_ERROR, "Another prompt is already running for this session")
            session.turn_active = True
            session.cancellation_event = threading.Event()
            session.approval_backend.set_cancellation_event(session.cancellation_event)

        try:
            return self._execute_prompt_turn(session, user_text)
        finally:
            with session.turn_lock:
                session.turn_active = False

    def _execute_prompt_turn(self, session: AcpSession, user_text: str) -> dict[str, Any]:
        session.rebuild_system_prompt()
        session.messages.append({"role": "user", "content": user_text})
        record_messages(session.session_data, cast(list[dict[str, Any]], session.messages))

        permissions = session.services.permissions
        permissions.begin_turn()
        stream_state = {"emitted_text": False}

        def emit_text_chunk(text: str) -> None:
            if not text:
                return
            self._send_session_update(
                session.session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": text},
                },
            )

        def emit_thought_chunk(text: str) -> None:
            if not text:
                return
            self._send_session_update(
                session.session_id,
                {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": text},
                },
            )

        def on_token(token: StreamToken) -> None:
            if token.type == "text" and token.content:
                stream_state["emitted_text"] = True
                emit_text_chunk(token.content)
            elif token.type == "thinking" and token.content:
                emit_thought_chunk(token.content)

        def on_fallback_message(content: str) -> None:
            if not stream_state["emitted_text"] and content:
                emit_text_chunk(content)
            stream_state["emitted_text"] = False

        def on_error_message(content: str) -> None:
            if content:
                emit_text_chunk(f"\n{content}" if stream_state["emitted_text"] else content)
            stream_state["emitted_text"] = False

        def on_tool_event(event_name: str, data: dict[str, Any]) -> None:
            stream_state["emitted_text"] = False
            tool_name = str(data.get("tool", "tool"))
            call_id = str(data.get("call_id") or "").strip() or f"call_{uuid.uuid4().hex[:12]}"
            if event_name == "tool/call":
                tool_input = data.get("input")
                update: dict[str, Any] = {
                    "sessionUpdate": "tool_call",
                    "toolCallId": call_id,
                    "title": _acp_tool_title(tool_name, tool_input),
                    "kind": _acp_tool_kind(tool_name),
                    "status": "in_progress",
                    "rawInput": tool_input,
                }
                locations = _acp_tool_locations(tool_input, session.cwd)
                if locations:
                    update["locations"] = locations
                self._send_session_update(session.session_id, update)
            elif event_name == "tool/result":
                output = str(data.get("output", ""))
                if len(output) > _MAX_TOOL_OUTPUT_CHARS:
                    output = output[:_MAX_TOOL_OUTPUT_CHARS] + "\n...[truncated]"
                is_error = bool(data.get("is_error"))
                status = "failed" if is_error else "completed"
                update = {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": call_id,
                    "status": status,
                    "rawOutput": {"output": output, "isError": is_error, "status": str(data.get("status", status))},
                }
                if output:
                    update["content"] = [
                        {
                            "type": "content",
                            "content": {"type": "text", "text": output},
                        }
                    ]
                self._send_session_update(session.session_id, update)

        stop_reason_override: str | None = None
        try:
            with recording_session(session.session_data):
                new_messages = self._verified_runner(
                    runtime=session.services.runtime,
                    runner=self._runner,
                    cancellation_event=session.cancellation_event,
                    model=session.services.model,
                    tools=session.services.tools,
                    messages=list(session.messages),
                    cwd=session.cwd,
                    permissions=permissions,
                    context_manager=session.services.context_manager,
                    cost_tracker=session.services.cost_tracker,
                    hook_engine=session.services.hook_engine,
                    memory=session.services.memory_manager,
                    on_token=on_token,
                    on_tool_event=on_tool_event,
                    on_assistant_message=on_fallback_message,
                    on_error_message=on_error_message,
                    on_progress_message=on_fallback_message,
                )
            session.messages = new_messages
        except TurnCancelledError:
            stop_reason_override = "cancelled"
        except (BudgetExceededError, ModelRequestLimitError) as error:
            emit_text_chunk(f"\n{error}" if stream_state["emitted_text"] else str(error))
            stop_reason_override = "max_turn_requests"
        finally:
            permissions.end_turn()
            try:
                capture_session_snapshot(
                    session.session_data,
                    session.messages,
                    tools=session.services.tools,
                    runtime=session.services.runtime,
                    permissions=permissions,
                    record_tree=False,
                )
                save_session(session.session_data)
            except Exception as error:  # noqa: BLE001 - persistence failure should not break protocol response
                logger.warning("Failed to save ACP session %s: %s", session.session_id, error)

        return {"stopReason": stop_reason_override or self._determine_stop_reason(session)}

    @staticmethod
    def _determine_stop_reason(session: AcpSession) -> str:
        if session.cancellation_event.is_set():
            return "cancelled"
        last_assistant = next((msg for msg in reversed(session.messages) if msg.get("role") == "assistant"), None)
        if last_assistant is not None and last_assistant.get("finishReason") == "max_tokens":
            return "max_tokens"
        return "end_turn"


def run_acp_stdio(*, cwd: str | None = None, log_level: str = "WARNING") -> int:
    """Entry point for ``pepsicode --acp`` and ``pepsicode acp``."""
    protocol_in, protocol_out = isolate_stdio()
    setup_logging(level=log_level, log_to_console=False)
    server = AcpServer(protocol_in, protocol_out, default_cwd=cwd)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    return 0
