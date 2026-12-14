"""Agent Client Protocol (ACP) v1 stdio server for PepsiCode."""

from __future__ import annotations

import base64
import binascii
import os
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO, cast

from pepsicode.acp.approval import AcpApprovalBackend
from pepsicode.acp.commands import build_available_commands, handle_acp_slash_command
from pepsicode.acp.mcp_bridge import merge_client_mcp_runtime, parse_acp_mcp_servers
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
from pepsicode.core.session import (
    SessionData,
    create_new_session,
    list_sessions,
    load_session,
    same_workspace,
    save_session,
)
from pepsicode.core.session_tree import record_messages, recording_session
from pepsicode.core.task_control import pending_questions
from pepsicode.core.verification import restore_verification_state, run_verified_turn
from pepsicode.execution.runtime import ModelRequestLimitError
from pepsicode.hooks import HookEvent
from pepsicode.llm.cost_tracker import BudgetExceededError
from pepsicode.llm.mock_model import MockModelAdapter
from pepsicode.llm.model_settings import (
    apply_model_settings,
    image_input_error,
    model_capabilities,
    model_catalog,
)
from pepsicode.llm.providers import model_settings_snapshot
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
_MAX_DIFF_BYTES = 200_000
_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_SESSION_LIST_PAGE_SIZE = 50
_SUPPORTED_IMAGE_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
_FILE_MUTATION_TOOLS = frozenset({"write_file", "edit_file", "patch_file", "modify_file", "multi_edit", "delete_file"})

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


def _extract_tool_paths(tool_input: Any, cwd: str) -> list[Path]:
    if not isinstance(tool_input, dict):
        return []
    raw_paths: list[str] = []
    for key in ("path", "file_path", "target_path"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            raw_paths.append(value.strip())
    edits = tool_input.get("edits")
    if isinstance(edits, list):
        for entry in edits:
            if isinstance(entry, dict):
                value = entry.get("path") or entry.get("file_path")
                if isinstance(value, str) and value.strip():
                    raw_paths.append(value.strip())
    paths: list[Path] = []
    seen: set[str] = set()
    for raw in raw_paths:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = Path(cwd) / candidate
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        paths.append(candidate)
    return paths


def _acp_tool_locations(tool_input: Any, cwd: str) -> list[dict[str, Any]]:
    if not isinstance(tool_input, dict):
        return []
    line = tool_input.get("start_line") or tool_input.get("line")
    locations: list[dict[str, Any]] = []
    for idx, candidate in enumerate(_extract_tool_paths(tool_input, cwd)):
        loc: dict[str, Any] = {"path": str(candidate)}
        if idx == 0 and isinstance(line, int) and line > 0:
            loc["line"] = line
        locations.append(loc)
    return locations


def _read_bounded_text(path: Path) -> tuple[bool, str | None]:
    """Return ``(exists, text_or_none)`` for regular UTF-8 files within the diff budget."""
    try:
        if not path.exists():
            return False, None
        if not path.is_file() or path.stat().st_size > _MAX_DIFF_BYTES:
            return True, None
        return True, path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return True, None


def _build_plan_entries(session_data: SessionData) -> list[dict[str, str]]:
    todos = (session_data.task_control or {}).get("todos")
    if not isinstance(todos, list):
        return []
    entries: list[dict[str, str]] = []
    for item in todos:
        if not isinstance(item, dict):
            continue
        content = str(item.get("content", "")).strip()
        if not content:
            continue
        status = str(item.get("status", "pending"))
        if status not in {"pending", "in_progress", "completed"}:
            status = "pending"
        priority = "medium" if item.get("required", True) else "low"
        entries.append({"content": content, "priority": priority, "status": status})
    return entries


def _format_verification_details(report: dict[str, Any]) -> str:
    status = str(report.get("status", "unknown"))
    reason = str(report.get("reason", "")).strip()
    lines = [f"Status: {status}"]
    if reason:
        lines.append(f"Summary: {reason}")
    checks = report.get("checks")
    if isinstance(checks, list):
        for check in checks:
            if not isinstance(check, dict):
                continue
            name = str(check.get("name") or check.get("command") or "check")
            check_status = str(check.get("status") or ("passed" if check.get("ok") else "failed"))
            lines.append(f"- {name}: {check_status}")
            output = str(check.get("output") or "").strip()
            if output:
                snippet = output[:2000] + ("\n...[truncated]" if len(output) > 2000 else "")
                lines.append(snippet)
    return "\n".join(lines)


def _decode_acp_image_block(block: dict[str, Any]) -> dict[str, str]:
    mime_type = str(block.get("mimeType") or block.get("mediaType") or "").strip().lower()
    if mime_type == "image/jpg":
        mime_type = "image/jpeg"
    if mime_type not in _SUPPORTED_IMAGE_MIME_TYPES:
        raise JsonRpcError(
            INVALID_PARAMS,
            f"Unsupported image mimeType {mime_type!r}. Supported: {sorted(_SUPPORTED_IMAGE_MIME_TYPES)}",
        )
    raw_data = block.get("data")
    if not isinstance(raw_data, str) or not raw_data.strip():
        raise JsonRpcError(INVALID_PARAMS, "Image content block requires base64 'data'")
    compact = "".join(raw_data.split())
    try:
        decoded = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as error:
        raise JsonRpcError(INVALID_PARAMS, f"Invalid base64 image data: {error}") from error
    if not decoded or len(decoded) > _MAX_IMAGE_BYTES:
        raise JsonRpcError(INVALID_PARAMS, f"Image size must be between 1 byte and {_MAX_IMAGE_BYTES} bytes")
    return {"media_type": mime_type, "data": base64.b64encode(decoded).decode("ascii")}


def _extract_prompt_input(prompt_param: Any) -> tuple[str, list[dict[str, str]]]:
    """Convert ACP ``prompt`` ContentBlock[] into ``(text, images)``."""
    if isinstance(prompt_param, str):
        text = prompt_param.strip()
        if not text:
            raise JsonRpcError(INVALID_PARAMS, "Prompt text must not be empty")
        return text, []

    if not isinstance(prompt_param, list):
        raise JsonRpcError(INVALID_PARAMS, "'prompt' must be a list of content blocks")

    parts: list[str] = []
    images: list[dict[str, str]] = []
    for block in prompt_param:
        if not isinstance(block, dict):
            continue
        block_type = str(block.get("type", "")).strip()
        if block_type == "text":
            text_value = block.get("text")
            if isinstance(text_value, str) and text_value:
                parts.append(text_value)
        elif block_type == "image":
            images.append(_decode_acp_image_block(block))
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
        elif block_type == "audio":
            parts.append("[Unsupported audio content block omitted]")

    combined = "\n\n".join(part for part in parts if part.strip()).strip()
    if not combined and images:
        combined = "Please inspect the attached image(s)."
    if not combined:
        raise JsonRpcError(INVALID_PARAMS, "Prompt contains no supported content")
    return combined, images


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

    def model_state(self) -> dict[str, Any] | None:
        runtime = self.services.runtime
        if not runtime or not runtime.get("model"):
            return None
        catalog = model_catalog(runtime)
        if not catalog:
            return None
        return {
            "currentModelId": str(runtime["model"]),
            "availableModels": [
                {
                    "modelId": str(item["id"]),
                    "name": str(item.get("name") or item["id"]),
                }
                for item in catalog
            ],
        }

    def config_options(self) -> list[dict[str, Any]]:
        options: list[dict[str, Any]] = [
            {
                "id": "mode",
                "name": "Mode",
                "description": "Permission and planning mode for this session",
                "category": "mode",
                "type": "select",
                "currentValue": _current_mode_id(self.services.permissions),
                "options": [
                    {
                        "value": mode["id"],
                        "name": mode["name"],
                        "description": mode["description"],
                    }
                    for mode in _AVAILABLE_MODES
                ],
            }
        ]
        runtime = self.services.runtime
        if runtime and runtime.get("model"):
            catalog = model_catalog(runtime)
            if catalog:
                options.append(
                    {
                        "id": "model",
                        "name": "Model",
                        "description": "Active LLM model for this session",
                        "category": "model",
                        "type": "select",
                        "currentValue": str(runtime["model"]),
                        "options": [
                            {"value": str(item["id"]), "name": str(item.get("name") or item["id"])} for item in catalog
                        ],
                    }
                )
            try:
                levels = model_capabilities(runtime, str(runtime["model"]))["reasoningLevels"]
            except ValueError:
                levels = ["default"]
            if len(levels) > 1:
                current_effort = str(runtime.get("reasoningEffort", "default"))
                if current_effort not in levels:
                    current_effort = "default"
                options.append(
                    {
                        "id": "thought_level",
                        "name": "Reasoning Effort",
                        "description": "Thinking depth / reasoning effort level",
                        "category": "thought_level",
                        "type": "select",
                        "currentValue": current_effort,
                        "options": [{"value": lvl, "name": lvl} for lvl in levels],
                    }
                )
        return options

    def session_descriptors(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "modes": self.mode_state(),
            "configOptions": self.config_options(),
        }
        models = self.model_state()
        if models is not None:
            payload["models"] = models
        return payload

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

    def set_model(self, model_id: str) -> None:
        runtime = self.services.runtime
        if not runtime:
            raise JsonRpcError(INVALID_PARAMS, "No model runtime configured for this session")
        current_effort = str(runtime.get("reasoningEffort", "default"))
        try:
            supported_levels = model_capabilities(runtime, model_id)["reasoningLevels"]
        except ValueError as error:
            raise JsonRpcError(INVALID_PARAMS, str(error)) from error
        next_effort = current_effort if current_effort in supported_levels else "default"
        try:
            apply_model_settings(
                runtime,
                model_id,
                next_effort,
                messages=self.messages,
                context_manager=self.services.context_manager,
            )
        except ValueError as error:
            raise JsonRpcError(INVALID_PARAMS, str(error)) from error
        if not isinstance(self.services.model, MockModelAdapter):
            self.session_data.model_settings = model_settings_snapshot(runtime)

    def set_reasoning_effort(self, effort: str) -> None:
        runtime = self.services.runtime
        if not runtime or not runtime.get("model"):
            raise JsonRpcError(INVALID_PARAMS, "No model runtime configured for this session")
        try:
            apply_model_settings(
                runtime,
                str(runtime["model"]),
                effort,
                messages=self.messages,
                context_manager=self.services.context_manager,
            )
        except ValueError as error:
            raise JsonRpcError(INVALID_PARAMS, str(error)) from error
        if not isinstance(self.services.model, MockModelAdapter):
            self.session_data.model_settings = model_settings_snapshot(runtime)

    def persist(self, *, capture_model: bool = True) -> None:
        try:
            capture_session_snapshot(
                self.session_data,
                self.messages,
                tools=self.services.tools,
                runtime=self.services.runtime,
                permissions=self.services.permissions,
                record_tree=False,
                capture_model=capture_model,
            )
            save_session(self.session_data)
        except Exception as error:  # noqa: BLE001 - persistence failure should not break protocol responses
            logger.warning("Failed to save ACP session %s: %s", self.session_id, error)

    def restore_from_data(self, session_data: SessionData) -> None:
        """Restore permissions, verification, model settings, and messages from persisted session data."""
        self.session_data = session_data
        permissions = self.services.permissions
        permissions.set_access_mode(session_data.access_mode)
        permissions.restore_plan_state(session_data.permission_mode, session_data.plan_file_path)

        messages = list(cast(list[ChatMessage], session_data.messages))
        restore_verification_state(
            self.services.tools,
            self.services.runtime,
            session_data.verification_state,
            messages,
        )
        if self.services.runtime is not None and session_data.model_settings:
            saved_model = session_data.model_settings.get("model")
            saved_effort = session_data.model_settings.get("reasoningEffort", "default")
            if isinstance(saved_model, str) and saved_model:
                try:
                    apply_model_settings(
                        self.services.runtime,
                        saved_model,
                        saved_effort,
                        messages=messages,
                        context_manager=self.services.context_manager,
                    )
                except ValueError as error:
                    logger.warning("Could not restore saved model settings for %s: %s", session_data.session_id, error)
        if self.services.context_manager is not None:
            self.services.context_manager.select_branch(
                cast(list[dict[str, Any]], messages),
                self.cwd,
                permissions,
            )
        self.messages = messages
        self.rebuild_system_prompt()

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

    def _send_available_commands(self, session_id: str, cwd: str) -> None:
        try:
            commands = build_available_commands(cwd)
        except Exception as error:  # noqa: BLE001 - command discovery must not break sessions
            logger.warning("Failed to build ACP available commands for %s: %s", cwd, error)
            return
        self._send_session_update(
            session_id,
            {
                "sessionUpdate": "available_commands_update",
                "availableCommands": commands,
            },
        )

    def _send_mode_update(self, session: AcpSession) -> None:
        self._send_session_update(
            session.session_id,
            {
                "sessionUpdate": "current_mode_update",
                "currentModeId": _current_mode_id(session.services.permissions),
            },
        )

    def _send_config_update(self, session: AcpSession) -> None:
        self._send_session_update(
            session.session_id,
            {
                "sessionUpdate": "config_option_update",
                "configOptions": session.config_options(),
            },
        )

    def _replay_session_history(self, session: AcpSession) -> None:
        """Stream saved conversation history to the client during ``session/load``."""
        for message in session.messages:
            if message.get("internal"):
                continue
            role = message.get("role")
            if role == "system":
                continue
            if role == "user":
                text = str(message.get("displayContent") or message.get("content") or "")
                if text:
                    self._send_session_update(
                        session.session_id,
                        {
                            "sessionUpdate": "user_message_chunk",
                            "content": {"type": "text", "text": text},
                        },
                    )
                for image in message.get("images") or []:
                    if isinstance(image, dict) and image.get("data") and image.get("media_type"):
                        self._send_session_update(
                            session.session_id,
                            {
                                "sessionUpdate": "user_message_chunk",
                                "content": {
                                    "type": "image",
                                    "data": str(image["data"]),
                                    "mimeType": str(image["media_type"]),
                                },
                            },
                        )
            elif role == "assistant":
                content = str(message.get("content") or "")
                if content:
                    self._send_session_update(
                        session.session_id,
                        {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": content},
                        },
                    )
            elif role == "assistant_tool_call":
                tool_name = str(message.get("toolName") or "tool")
                tool_input = message.get("input")
                call_id = str(message.get("toolUseId") or f"call_{uuid.uuid4().hex[:12]}")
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
            elif role == "tool_result":
                call_id = str(message.get("toolUseId") or "")
                if not call_id:
                    continue
                is_error = bool(message.get("isError"))
                output = str(message.get("content") or "")
                if len(output) > _MAX_TOOL_OUTPUT_CHARS:
                    output = output[:_MAX_TOOL_OUTPUT_CHARS] + "\n...[truncated]"
                result_update: dict[str, Any] = {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": call_id,
                    "status": "failed" if is_error else "completed",
                    "rawOutput": {"output": output, "isError": is_error},
                }
                if output:
                    result_update["content"] = [
                        {
                            "type": "content",
                            "content": {"type": "text", "text": output},
                        }
                    ]
                self._send_session_update(session.session_id, result_update)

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
                lambda: self._reply_session_new(req_id, has_id, params),
                name="acp-session-new",
            )
            return
        if method == "session/load":
            self._spawn_worker(
                lambda: self._reply_session_load(req_id, has_id, params),
                name="acp-session-load",
            )
            return
        if method == "session/list":
            self._reply_sync(req_id, has_id, lambda: self._handle_session_list(params))
            return
        if method == "session/set_mode":
            self._reply_sync(req_id, has_id, lambda: self._handle_session_set_mode(params))
            return
        if method == "session/set_config_option":
            self._reply_sync(req_id, has_id, lambda: self._handle_session_set_config_option(params))
            return
        if method == "session/set_model":
            self._reply_sync(req_id, has_id, lambda: self._handle_session_set_model(params))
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

    def _reply_session_new(self, req_id: Any, has_id: bool, params: dict[str, Any]) -> None:
        try:
            result = self._handle_session_new(params)
        except JsonRpcError as error:
            if has_id:
                self._transport.send_response(req_id, error=error)
            return
        except Exception as error:  # noqa: BLE001 - report structured JSON-RPC error instead of crashing
            logger.exception("ACP session/new failed")
            if has_id:
                self._transport.send_response(req_id, error=JsonRpcError(INTERNAL_ERROR, str(error)))
            return
        if has_id:
            self._transport.send_response(req_id, result=result)
        session_id = result.get("sessionId")
        if isinstance(session_id, str):
            with self._sessions_lock:
                session = self._sessions.get(session_id)
            if session is not None and not session.closed:
                self._send_available_commands(session.session_id, session.cwd)

    def _reply_session_load(self, req_id: Any, has_id: bool, params: dict[str, Any]) -> None:
        try:
            session, result = self._handle_session_load(params)
        except JsonRpcError as error:
            if has_id:
                self._transport.send_response(req_id, error=error)
            return
        except Exception as error:  # noqa: BLE001 - report structured JSON-RPC error instead of crashing
            logger.exception("ACP session/load failed")
            if has_id:
                self._transport.send_response(req_id, error=JsonRpcError(INTERNAL_ERROR, str(error)))
            return
        # ACP requires replaying historical session updates before resolving session/load.
        self._replay_session_history(session)
        if has_id:
            self._transport.send_response(req_id, result=result)
        if not session.closed:
            self._send_available_commands(session.session_id, session.cwd)
            entries = _build_plan_entries(session.session_data)
            if entries:
                self._send_session_update(
                    session.session_id,
                    {"sessionUpdate": "plan", "entries": entries},
                )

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
                "loadSession": True,
                "sessionCapabilities": {
                    "list": {},
                },
                "mcpCapabilities": {
                    "http": True,
                    "sse": False,
                },
                "promptCapabilities": {
                    "image": True,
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

    def _resolve_cwd(self, raw_cwd: Any, *, fallback: str | None = None) -> str:
        default_dir = fallback or self._default_cwd
        if raw_cwd is None:
            cwd_path = Path(default_dir)
        elif isinstance(raw_cwd, str) and raw_cwd.strip():
            cwd_path = Path(raw_cwd).expanduser()
            if not cwd_path.is_absolute():
                cwd_path = Path(default_dir) / cwd_path
        else:
            raise JsonRpcError(INVALID_PARAMS, "'cwd' must be a non-empty directory path")

        try:
            resolved_cwd = cwd_path.resolve()
        except OSError as error:
            raise JsonRpcError(INVALID_PARAMS, f"Invalid cwd: {error}") from error
        if not resolved_cwd.is_dir():
            raise JsonRpcError(INVALID_PARAMS, f"Workspace directory does not exist: {resolved_cwd}")
        return str(resolved_cwd)

    def _build_session(
        self,
        cwd: str,
        session_data: SessionData,
        *,
        raw_mcp_servers: Any = None,
        restore_saved: bool = False,
    ) -> AcpSession:
        session_id = session_data.session_id
        client_mcp = parse_acp_mcp_servers(raw_mcp_servers)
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

        def make_tools(
            workspace_root: str,
            *,
            runtime: dict[str, Any] | None = None,
            cost_tracker: Any = None,
            trace_manager: Any = None,
        ) -> Any:
            effective_runtime = merge_client_mcp_runtime(runtime, client_mcp)
            return base_factories.make_tools(
                workspace_root,
                runtime=effective_runtime,
                cost_tracker=cost_tracker,
                trace_manager=trace_manager,
            )

        effective_factories = replace(
            base_factories,
            make_permissions=make_permissions,
            make_tools=make_tools,
        )

        def prepare_permissions(permissions: PermissionManager) -> None:
            if restore_saved:
                permissions.set_access_mode(session_data.access_mode)
                permissions.restore_plan_state(session_data.permission_mode, session_data.plan_file_path)

        def on_config_failed(error: Exception) -> None:
            logger.warning("ACP runtime config failed for %s; falling back to mock model: %s", cwd, error)

        services = assemble_runtime(
            cwd,
            factories=effective_factories,
            prompt=None,
            prepare_permissions=prepare_permissions,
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
        if restore_saved:
            session.restore_from_data(session_data)
        else:
            session.rebuild_system_prompt()
        with self._sessions_lock:
            previous = self._sessions.get(session_id)
            self._sessions[session_id] = session
        if previous is not None and previous is not session:
            previous.close()
        return session

    def _handle_session_list(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_cwd = params.get("cwd")
        workspace: str | None = None
        if raw_cwd is not None:
            if not isinstance(raw_cwd, str) or not raw_cwd.strip():
                raise JsonRpcError(INVALID_PARAMS, "'cwd' must be a non-empty directory path")
            workspace = str(Path(raw_cwd).expanduser().resolve(strict=False))

        offset = 0
        raw_cursor = params.get("cursor")
        if raw_cursor is not None:
            if not isinstance(raw_cursor, str) or not raw_cursor.isdecimal():
                raise JsonRpcError(INVALID_PARAMS, "Invalid 'cursor'")
            offset = int(raw_cursor)

        all_sessions = list_sessions(workspace=workspace)
        page = all_sessions[offset : offset + _SESSION_LIST_PAGE_SIZE]
        items: list[dict[str, Any]] = []
        for meta in page:
            entry: dict[str, Any] = {
                "sessionId": meta.session_id,
                "cwd": meta.workspace,
                "updatedAt": datetime.fromtimestamp(meta.updated_at, tz=UTC).isoformat().replace("+00:00", "Z"),
            }
            if meta.first_message:
                entry["title"] = meta.first_message
            items.append(entry)

        payload: dict[str, Any] = {"sessions": items}
        next_offset = offset + len(page)
        if next_offset < len(all_sessions):
            payload["nextCursor"] = str(next_offset)
        return payload

    def _handle_session_new(self, params: dict[str, Any]) -> dict[str, Any]:
        cwd = self._resolve_cwd(params.get("cwd"))
        session_data = create_new_session(cwd)
        session = self._build_session(cwd, session_data, raw_mcp_servers=params.get("mcpServers"))
        return {
            "sessionId": session.session_id,
            **session.session_descriptors(),
        }

    def _handle_session_load(self, params: dict[str, Any]) -> tuple[AcpSession, dict[str, Any]]:
        session_id = params.get("sessionId")
        if not isinstance(session_id, str) or not session_id.strip():
            raise JsonRpcError(INVALID_PARAMS, "Missing or invalid 'sessionId'")
        loaded = load_session(session_id.strip())
        if loaded is None:
            raise JsonRpcError(INVALID_PARAMS, f"Session not found: {session_id!r}")

        raw_cwd = params.get("cwd")
        if raw_cwd is not None:
            cwd = self._resolve_cwd(raw_cwd)
            if loaded.workspace and not same_workspace(cwd, loaded.workspace):
                raise JsonRpcError(
                    INVALID_PARAMS,
                    f"Session {session_id!r} belongs to workspace {loaded.workspace!r}, not {cwd!r}",
                )
        else:
            cwd = self._resolve_cwd(loaded.workspace or None)

        session = self._build_session(
            cwd,
            loaded,
            raw_mcp_servers=params.get("mcpServers"),
            restore_saved=True,
        )
        return session, session.session_descriptors()

    def _handle_session_set_mode(self, params: dict[str, Any]) -> dict[str, Any]:
        session = self._get_session(params.get("sessionId"))
        mode_id = params.get("modeId")
        if not isinstance(mode_id, str) or not mode_id.strip():
            raise JsonRpcError(INVALID_PARAMS, "Missing or invalid 'modeId'")
        session.set_mode(mode_id.strip())
        self._send_mode_update(session)
        self._send_config_update(session)
        return {}

    def _handle_session_set_config_option(self, params: dict[str, Any]) -> dict[str, Any]:
        session = self._get_session(params.get("sessionId"))
        config_id = params.get("configId")
        value = params.get("value")
        if not isinstance(config_id, str) or not config_id.strip():
            raise JsonRpcError(INVALID_PARAMS, "Missing or invalid 'configId'")
        if not isinstance(value, str) or not value.strip():
            raise JsonRpcError(INVALID_PARAMS, "Missing or invalid 'value'")
        target_id = config_id.strip()
        target_value = value.strip()

        if target_id == "mode":
            session.set_mode(target_value)
            self._send_mode_update(session)
        elif target_id == "model":
            session.set_model(target_value)
        elif target_id == "thought_level":
            session.set_reasoning_effort(target_value)
        else:
            raise JsonRpcError(INVALID_PARAMS, f"Unsupported configId: {target_id!r}")

        session.persist()
        self._send_config_update(session)
        return {"configOptions": session.config_options()}

    def _handle_session_set_model(self, params: dict[str, Any]) -> dict[str, Any]:
        session = self._get_session(params.get("sessionId"))
        model_id = params.get("modelId")
        if not isinstance(model_id, str) or not model_id.strip():
            raise JsonRpcError(INVALID_PARAMS, "Missing or invalid 'modelId'")
        session.set_model(model_id.strip())
        session.persist()
        self._send_config_update(session)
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
        user_text, images = _extract_prompt_input(params.get("prompt"))

        with session.turn_lock:
            if session.closed:
                raise JsonRpcError(SERVER_ERROR, "Session is closed")
            if session.turn_active:
                raise JsonRpcError(SERVER_ERROR, "Another prompt is already running for this session")
            session.turn_active = True
            session.cancellation_event = threading.Event()
            session.approval_backend.set_cancellation_event(session.cancellation_event)

        try:
            return self._execute_prompt_turn(session, user_text, images=images)
        finally:
            with session.turn_lock:
                session.turn_active = False

    def _execute_prompt_turn(
        self,
        session: AcpSession,
        user_text: str,
        *,
        images: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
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

        slash_result = handle_acp_slash_command(user_text, session)
        if slash_result.mode_changed:
            self._send_mode_update(session)
        if slash_result.config_changed:
            self._send_config_update(session)
        if slash_result.commands_changed:
            self._send_available_commands(session.session_id, session.cwd)
        if slash_result.plan_changed:
            self._send_session_update(
                session.session_id,
                {"sessionUpdate": "plan", "entries": _build_plan_entries(session.session_data)},
            )
        if slash_result.output:
            emit_text_chunk(slash_result.output)
        if slash_result.handled:
            return {"stopReason": "end_turn"}

        if images and session.services.runtime is not None:
            img_error = image_input_error(session.services.runtime)
            if img_error:
                emit_text_chunk(img_error)
                return {"stopReason": "end_turn"}

        session.rebuild_system_prompt()
        next_message: ChatMessage = slash_result.prompt_message or {
            "role": "user",
            "content": slash_result.prompt_override if slash_result.prompt_override is not None else user_text,
        }
        if images:
            next_message = cast(ChatMessage, dict(next_message))
            next_message["images"] = [*(next_message.get("images") or []), *images]
        if slash_result.answer_to:
            next_message = cast(ChatMessage, dict(next_message))
            cast(dict[str, Any], next_message).setdefault("source", {"kind": "human", "id": uuid.uuid4().hex})[
                "answerTo"
            ] = list(slash_result.answer_to)
        session.messages.append(next_message)
        record_messages(session.session_data, cast(list[dict[str, Any]], session.messages))

        permissions = session.services.permissions
        permissions.begin_turn()
        stream_state = {"emitted_text": False}
        pre_edit_snapshots: dict[str, dict[str, tuple[bool, str | None]]] = {}
        verify_counter = 0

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

        def on_verification(report: dict[str, Any]) -> None:
            nonlocal verify_counter
            status = str(report.get("status", "not_run"))
            if status == "not_run":
                return
            verify_counter += 1
            verify_id = f"verify_{verify_counter}_{uuid.uuid4().hex[:6]}"
            reason = str(report.get("reason", "")).strip()
            title = f"Verification ({status})" + (f": {reason[:80]}" if reason else "")
            details = _format_verification_details(report)
            self._send_session_update(
                session.session_id,
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": verify_id,
                    "title": title,
                    "kind": "execute",
                    "status": "in_progress",
                },
            )
            self._send_session_update(
                session.session_id,
                {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": verify_id,
                    "status": "completed" if status == "passed" else "failed",
                    "rawOutput": report,
                    "content": [
                        {
                            "type": "content",
                            "content": {"type": "text", "text": details},
                        }
                    ],
                },
            )

        def on_tool_event(event_name: str, data: dict[str, Any]) -> None:
            stream_state["emitted_text"] = False
            tool_name = str(data.get("tool", "tool"))
            call_id = str(data.get("call_id") or "").strip() or f"call_{uuid.uuid4().hex[:12]}"
            if event_name == "tool/call":
                tool_input = data.get("input")
                if tool_name in _FILE_MUTATION_TOOLS:
                    snapshots: dict[str, tuple[bool, str | None]] = {}
                    for candidate in _extract_tool_paths(tool_input, session.cwd):
                        snapshots[str(candidate)] = _read_bounded_text(candidate)
                    if snapshots:
                        pre_edit_snapshots[call_id] = snapshots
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
                content_blocks: list[dict[str, Any]] = []
                before_map = pre_edit_snapshots.pop(call_id, None)
                if not is_error and before_map:
                    for path_str, (existed_before, old_text) in before_map.items():
                        if existed_before and old_text is None:
                            continue
                        existed_after, new_text = _read_bounded_text(Path(path_str))
                        if existed_after and new_text is None:
                            continue
                        final_new = new_text if existed_after else ""
                        if existed_before and existed_after and old_text == final_new:
                            continue
                        content_blocks.append(
                            {
                                "type": "diff",
                                "path": path_str,
                                "oldText": old_text if existed_before else None,
                                "newText": final_new,
                            }
                        )
                if output:
                    content_blocks.append(
                        {
                            "type": "content",
                            "content": {"type": "text", "text": output},
                        }
                    )
                if content_blocks:
                    update["content"] = content_blocks
                self._send_session_update(session.session_id, update)

                if tool_name == "todo_write" and not is_error:
                    entries = _build_plan_entries(session.session_data)
                    self._send_session_update(
                        session.session_id,
                        {
                            "sessionUpdate": "plan",
                            "entries": entries,
                        },
                    )

        stop_reason_override: str | None = None
        try:
            with recording_session(session.session_data):
                new_messages = self._verified_runner(
                    runtime=session.services.runtime,
                    runner=self._runner,
                    cancellation_event=session.cancellation_event,
                    on_verification=on_verification,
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
            with recording_session(session.session_data):
                control = session.session_data.task_control or {}
                active_task = control.get("task") or {}
                unanswered = pending_questions(control, active_task.get("id"))
            if unanswered and not session.cancellation_event.is_set():
                last_assistant = next(
                    (msg for msg in reversed(session.messages) if msg.get("role") == "assistant"), None
                )
                last_text = str(last_assistant.get("content", "")) if last_assistant else ""
                missing = [q for q in unanswered if q["id"] not in last_text]
                if missing:
                    lines = ["", "Waiting for your clarification:"]
                    for item in missing:
                        lines.append(f"- [{item['id']}] {item['question']}")
                    if len(unanswered) == 1:
                        lines.append("Reply directly in chat, or use `/answer <id> <reply>`.")
                    else:
                        lines.append("Reply using `/answer <id> <reply>`.")
                    emit_text_chunk("\n".join(lines))
        except TurnCancelledError:
            stop_reason_override = "cancelled"
        except (BudgetExceededError, ModelRequestLimitError) as error:
            emit_text_chunk(f"\n{error}" if stream_state["emitted_text"] else str(error))
            stop_reason_override = "max_turn_requests"
        finally:
            permissions.end_turn()
            session.persist()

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
