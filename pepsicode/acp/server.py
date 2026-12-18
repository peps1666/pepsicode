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
from pepsicode.llm.model_settings import apply_model_settings, image_input_error, model_capabilities, model_catalog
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
_MAX_TOOL_OUTPUT_CHARS, _MAX_TITLE_DETAIL_CHARS, _MAX_DIFF_BYTES, _MAX_IMAGE_BYTES, _SESSION_LIST_PAGE_SIZE = (
    10_000,
    120,
    200_000,
    10 * 1024 * 1024,
    50,
)
_SUPPORTED_IMAGE_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
_FILE_MUTATION_TOOLS = frozenset({"write_file", "edit_file", "patch_file", "modify_file", "multi_edit", "delete_file"})
_AVAILABLE_MODES: tuple[dict[str, str], ...] = (
    {"id": "ask", "name": "Ask", "description": "Ask for approval before file edits and commands"},
    {"id": "auto", "name": "Auto", "description": "Auto-approve workspace edits; ask before risky commands"},
    {"id": "plan", "name": "Plan", "description": "Read-only planning mode before making changes"},
    {
        "id": "full_access",
        "name": "Full Access",
        "description": "Auto-approve tool execution within workspace policies",
    },
)
_VALID_MODE_IDS = frozenset(m["id"] for m in _AVAILABLE_MODES)


def _expand_kinds(groups: tuple[tuple[str, str], ...]) -> dict[str, str]:
    return {name: kind for kind, names in groups for name in names.split()}


_TOOL_KIND_MAP = _expand_kinds(
    (
        ("read", "read_file list_files list_directory read_notebook file_outline symbol_definition find_references"),
        ("search", "grep_files glob_files web_search"),
        ("edit", "edit_file write_file patch_file multi_edit edit_notebook"),
        ("delete", "delete_file"),
        ("move", "rename_file move_file"),
        ("execute", "run_command"),
        ("fetch", "web_fetch http_request"),
        ("think", "todo_write enter_plan_mode exit_plan_mode"),
    )
)


def _req_str_param(params: dict[str, Any], key: str) -> str:
    if not isinstance(val := params.get(key), str) or not val.strip():
        raise JsonRpcError(INVALID_PARAMS, f"Missing or invalid '{key}'")
    return val.strip()


def _acp_tool_kind(tool_name: str) -> str:
    if tool_name in _TOOL_KIND_MAP:
        return _TOOL_KIND_MAP[tool_name]
    for prefixes, kind in (
        (("lsp_", "read_"), "read"),
        (("search_", "find_"), "search"),
        (("git_", "docker_"), "execute"),
    ):
        if tool_name.startswith(prefixes):
            return kind
    return "other"


def _acp_tool_title(tool_name: str, tool_input: Any) -> str:
    if isinstance(tool_input, dict):
        for key in ("command", "path", "file_path", "target_path", "pattern", "query", "url"):
            if isinstance(val := tool_input.get(key), str) and val.strip():
                detail = val.strip().splitlines()[0]
                if len(detail) > _MAX_TITLE_DETAIL_CHARS:
                    detail = detail[: _MAX_TITLE_DETAIL_CHARS - 3] + "..."
                return f"{tool_name}: {detail}"
    return tool_name


def _extract_tool_paths(tool_input: Any, cwd: str) -> list[Path]:
    if not isinstance(tool_input, dict):
        return []
    raws = [
        v.strip() for k in ("path", "file_path", "target_path") if isinstance(v := tool_input.get(k), str) and v.strip()
    ]
    if isinstance(edits := tool_input.get("edits"), list):
        for e in edits:
            if isinstance(e, dict) and isinstance(v := (e.get("path") or e.get("file_path")), str) and v.strip():
                raws.append(v.strip())
    paths: list[Path] = []
    seen: set[str] = set()
    for raw in raws:
        cand = Path(raw) if Path(raw).is_absolute() else Path(cwd) / raw
        if (key := str(cand)) not in seen:
            seen.add(key)
            paths.append(cand)
    return paths


def _acp_tool_locations(tool_input: Any, cwd: str) -> list[dict[str, Any]]:
    if not isinstance(tool_input, dict):
        return []
    line = tool_input.get("start_line") or tool_input.get("line")
    return [
        {"path": str(c), **({"line": line} if i == 0 and isinstance(line, int) and line > 0 else {})}
        for i, c in enumerate(_extract_tool_paths(tool_input, cwd))
    ]


def _read_bounded_text(path: Path) -> tuple[bool, str | None]:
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
    return [
        {
            "content": content,
            "priority": "medium" if item.get("required", True) else "low",
            "status": s
            if (s := str(item.get("status", "pending"))) in {"pending", "in_progress", "completed"}
            else "pending",
        }
        for item in todos
        if isinstance(item, dict) and (content := str(item.get("content", "")).strip())
    ]


def _format_verification_details(report: dict[str, Any]) -> str:
    lines = [f"Status: {report.get('status', 'unknown')}"]
    if reason := str(report.get("reason", "")).strip():
        lines.append(f"Summary: {reason}")
    for check in report.get("checks") if isinstance(report.get("checks"), list) else ():
        if not isinstance(check, dict):
            continue
        name = str(check.get("name") or check.get("command") or "check")
        status = str(check.get("status") or ("passed" if check.get("ok") else "failed"))
        lines.append(f"- {name}: {status}")
        if output := str(check.get("output") or "").strip():
            lines.append(output[:2000] + ("\n...[truncated]" if len(output) > 2000 else ""))
    return "\n".join(lines)


def _decode_acp_image_block(block: dict[str, Any]) -> dict[str, str]:
    mime = str(block.get("mimeType") or block.get("mediaType") or "").strip().lower()
    mime = "image/jpeg" if mime == "image/jpg" else mime
    if mime not in _SUPPORTED_IMAGE_MIME_TYPES:
        raise JsonRpcError(
            INVALID_PARAMS, f"Unsupported image mimeType {mime!r}. Supported: {sorted(_SUPPORTED_IMAGE_MIME_TYPES)}"
        )
    if not isinstance(raw_data := block.get("data"), str) or not raw_data.strip():
        raise JsonRpcError(INVALID_PARAMS, "Image content block requires base64 'data'")
    try:
        decoded = base64.b64decode("".join(raw_data.split()), validate=True)
    except (binascii.Error, ValueError) as error:
        raise JsonRpcError(INVALID_PARAMS, f"Invalid base64 image data: {error}") from error
    if not decoded or len(decoded) > _MAX_IMAGE_BYTES:
        raise JsonRpcError(INVALID_PARAMS, f"Image size must be between 1 byte and {_MAX_IMAGE_BYTES} bytes")
    return {"media_type": mime, "data": base64.b64encode(decoded).decode("ascii")}


def _extract_prompt_input(prompt_param: Any) -> tuple[str, list[dict[str, str]]]:
    if isinstance(prompt_param, str):
        if not (text := prompt_param.strip()):
            raise JsonRpcError(INVALID_PARAMS, "Prompt text must not be empty")
        return text, []
    if not isinstance(prompt_param, list):
        raise JsonRpcError(INVALID_PARAMS, "'prompt' must be a list of content blocks")
    parts: list[str] = []
    images: list[dict[str, str]] = []
    for block in prompt_param:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type", "")).strip()
        if btype == "text":
            if isinstance(tv := block.get("text"), str) and tv:
                parts.append(tv)
        elif btype == "image":
            images.append(_decode_acp_image_block(block))
        elif btype == "resource" and isinstance(res := block.get("resource"), dict):
            uri, res_text = str(res.get("uri", "")).strip(), res.get("text")
            if isinstance(res_text, str) and res_text:
                parts.append(f"[Resource: {uri}]\n{res_text}" if uri else res_text)
            elif uri:
                parts.append(f"[Resource: {uri}]")
        elif btype == "resource_link":
            uri, name, desc = (str(block.get(k, "")).strip() for k in ("uri", "name", "description"))
            if uri or name:
                label = f"{name} ({uri})" if name and uri else (name or uri)
                parts.append(f"[Resource: {label} - {desc}]" if desc else f"[Resource: {label}]")
        elif btype == "audio":
            parts.append("[Unsupported audio content block omitted]")
    combined = "\n\n".join(p for p in parts if p.strip()).strip() or (
        "Please inspect the attached image(s)." if images else ""
    )
    if not combined:
        raise JsonRpcError(INVALID_PARAMS, "Prompt contains no supported content")
    return combined, images


def _current_mode_id(permissions: PermissionManager) -> str:
    if permissions.is_plan_mode:
        return "plan"
    if permissions.access_mode in (PermissionMode.AUTO, PermissionMode.TRUST_COMMANDS):
        return "auto"
    return "full_access" if permissions.access_mode == PermissionMode.FULL_ACCESS else "ask"


def _tool_call_payload(call_id: str, tool_name: str, tool_input: Any, cwd: str) -> dict[str, Any]:
    locs = _acp_tool_locations(tool_input, cwd)
    return {
        "sessionUpdate": "tool_call",
        "toolCallId": call_id,
        "title": _acp_tool_title(tool_name, tool_input),
        "kind": _acp_tool_kind(tool_name),
        "status": "in_progress",
        "rawInput": tool_input,
        **({"locations": locs} if locs else {}),
    }


def _tool_update_payload(
    call_id: str, status: str, raw_output: Any, blocks: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    return {
        "sessionUpdate": "tool_call_update",
        "toolCallId": call_id,
        "status": status,
        "rawOutput": raw_output,
        **({"content": blocks} if blocks else {}),
    }


def _clip_tool_output(raw: Any) -> str:
    text = str(raw or "")
    return text[:_MAX_TOOL_OUTPUT_CHARS] + "\n...[truncated]" if len(text) > _MAX_TOOL_OUTPUT_CHARS else text


def _select_opt(cid: str, name: str, desc: str, current: str, opts: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "id": cid,
        "name": name,
        "description": desc,
        "category": cid,
        "type": "select",
        "currentValue": current,
        "options": opts,
    }


@dataclass
class AcpSession:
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
        p = self.services.permissions
        sys_msg: ChatMessage = {
            "role": "system",
            "_prompt_format": PROMPT_FORMAT_VERSION,
            "content": build_session_prompt(
                self.cwd,
                p.get_summary(),
                skills=self.services.tools.get_skills(),
                mcp_servers=self.services.tools.get_mcp_servers(),
                memory_manager=self.services.memory_manager,
                governance=bool(self.services.runtime.get("governance")) if self.services.runtime else False,
                plan_mode=p.is_plan_mode,
                plan_file_path=p.plan_file_path,
                dynamic_sections=[],
            ),
        }
        if self.messages and self.messages[0].get("role") == "system":
            self.messages[0] = sys_msg
        else:
            self.messages.insert(0, sys_msg)

    def mode_state(self) -> dict[str, Any]:
        return {
            "currentModeId": _current_mode_id(self.services.permissions),
            "availableModes": [dict(m) for m in _AVAILABLE_MODES],
        }

    def model_state(self) -> dict[str, Any] | None:
        rt = self.services.runtime
        if not rt or not rt.get("model") or not (catalog := model_catalog(rt)):
            return None
        return {
            "currentModelId": str(rt["model"]),
            "availableModels": [{"modelId": str(i["id"]), "name": str(i.get("name") or i["id"])} for i in catalog],
        }

    def config_options(self) -> list[dict[str, Any]]:
        options = [
            _select_opt(
                "mode",
                "Mode",
                "Permission and planning mode for this session",
                _current_mode_id(self.services.permissions),
                [{"value": m["id"], "name": m["name"], "description": m["description"]} for m in _AVAILABLE_MODES],
            )
        ]
        rt = self.services.runtime
        if rt and rt.get("model"):
            if catalog := model_catalog(rt):
                options.append(
                    _select_opt(
                        "model",
                        "Model",
                        "Active LLM model for this session",
                        str(rt["model"]),
                        [{"value": str(i["id"]), "name": str(i.get("name") or i["id"])} for i in catalog],
                    )
                )
            try:
                levels = model_capabilities(rt, str(rt["model"]))["reasoningLevels"]
            except ValueError:
                levels = ["default"]
            if len(levels) > 1:
                cur = str(rt.get("reasoningEffort", "default"))
                options.append(
                    _select_opt(
                        "thought_level",
                        "Reasoning Effort",
                        "Thinking depth / reasoning effort level",
                        cur if cur in levels else "default",
                        [{"value": lvl, "name": lvl} for lvl in levels],
                    )
                )
        return options

    def session_descriptors(self) -> dict[str, Any]:
        models = self.model_state()
        return {
            "modes": self.mode_state(),
            "configOptions": self.config_options(),
            **({"models": models} if models is not None else {}),
        }

    def set_mode(self, mode_id: str) -> str:
        if mode_id not in _VALID_MODE_IDS:
            raise JsonRpcError(
                INVALID_PARAMS, f"Unsupported modeId {mode_id!r}. Choose one of {sorted(_VALID_MODE_IDS)}"
            )
        perms = self.services.permissions
        if mode_id == "plan":
            perms.enter_plan_mode()
        else:
            if perms.is_plan_mode:
                perms.leave_plan_mode()
            perms.set_access_mode(normalize_access_mode(mode_id, allow_read_only=False).value)
        self.rebuild_system_prompt()
        return _current_mode_id(perms)

    def _apply_model(self, model_id: str, effort: str) -> None:
        rt = self.services.runtime
        assert rt is not None
        try:
            apply_model_settings(
                rt, model_id, effort, messages=self.messages, context_manager=self.services.context_manager
            )
        except ValueError as error:
            raise JsonRpcError(INVALID_PARAMS, str(error)) from error
        if not isinstance(self.services.model, MockModelAdapter):
            self.session_data.model_settings = model_settings_snapshot(rt)

    def set_model(self, model_id: str) -> None:
        if not (rt := self.services.runtime):
            raise JsonRpcError(INVALID_PARAMS, "No model runtime configured for this session")
        cur_effort = str(rt.get("reasoningEffort", "default"))
        try:
            levels = model_capabilities(rt, model_id)["reasoningLevels"]
        except ValueError as error:
            raise JsonRpcError(INVALID_PARAMS, str(error)) from error
        self._apply_model(model_id, cur_effort if cur_effort in levels else "default")

    def set_reasoning_effort(self, effort: str) -> None:
        if not (rt := self.services.runtime) or not rt.get("model"):
            raise JsonRpcError(INVALID_PARAMS, "No model runtime configured for this session")
        self._apply_model(str(rt["model"]), effort)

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
        except Exception as error:  # noqa: BLE001
            logger.warning("Failed to save ACP session %s: %s", self.session_id, error)

    def restore_from_data(self, session_data: SessionData) -> None:
        self.session_data, perms = session_data, self.services.permissions
        perms.set_access_mode(session_data.access_mode)
        perms.restore_plan_state(session_data.permission_mode, session_data.plan_file_path)
        messages = list(cast(list[ChatMessage], session_data.messages))
        restore_verification_state(
            self.services.tools, self.services.runtime, session_data.verification_state, messages
        )
        if self.services.runtime is not None and session_data.model_settings:
            if isinstance(saved_model := session_data.model_settings.get("model"), str) and saved_model:
                try:
                    apply_model_settings(
                        self.services.runtime,
                        saved_model,
                        session_data.model_settings.get("reasoningEffort", "default"),
                        messages=messages,
                        context_manager=self.services.context_manager,
                    )
                except ValueError as error:
                    logger.warning("Could not restore saved model settings for %s: %s", session_data.session_id, error)
        if self.services.context_manager is not None:
            self.services.context_manager.select_branch(cast(list[dict[str, Any]], messages), self.cwd, perms)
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
            emit_runtime_hook(self.services.hook_engine, HookEvent.SHUTDOWN, self.cwd, self.services.permissions)
        except Exception as error:  # noqa: BLE001
            logger.debug("ACP session shutdown hook failed: %s", error)
        for closer in (self.services.hook_engine.close, self.services.permissions.close, self.services.tools.dispose):
            try:
                closer()
            except Exception as error:  # noqa: BLE001
                logger.debug("ACP resource cleanup failed: %s", error)


class AcpServer:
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
        self._factories, self._runner, self._verified_runner = factories, runner, verified_runner
        self._approval_timeout_seconds = approval_timeout_seconds
        self._transport = StdioJsonRpcTransport(input_stream, output_stream, self._dispatch_message)
        self._sessions_lock, self._sessions = threading.Lock(), {}
        self._workers_lock, self._workers = threading.Lock(), set()

    def serve_forever(self) -> None:
        try:
            self._transport.serve_forever()
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        self._transport.close()
        with self._sessions_lock:
            sessions = list(self._sessions.values())
        for s in sessions:
            s.cancel()
        with self._workers_lock:
            workers = list(self._workers)
        for w in workers:
            if w is not threading.current_thread():
                w.join(timeout=5.0)
        with self._sessions_lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for s in sessions:
            s.close()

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
        self._transport.send_notification("session/update", {"sessionId": session_id, "update": update})

    def _send_available_commands(self, session_id: str, cwd: str) -> None:
        try:
            commands = build_available_commands(cwd)
        except Exception as error:  # noqa: BLE001
            logger.warning("Failed to build ACP available commands for %s: %s", cwd, error)
            return
        self._send_session_update(
            session_id, {"sessionUpdate": "available_commands_update", "availableCommands": commands}
        )

    def _send_mode_update(self, session: AcpSession) -> None:
        self._send_session_update(
            session.session_id,
            {"sessionUpdate": "current_mode_update", "currentModeId": _current_mode_id(session.services.permissions)},
        )

    def _send_config_update(self, session: AcpSession) -> None:
        self._send_session_update(
            session.session_id, {"sessionUpdate": "config_option_update", "configOptions": session.config_options()}
        )

    def _replay_session_history(self, session: AcpSession) -> None:
        sid = session.session_id
        for msg in session.messages:
            if msg.get("internal") or (role := msg.get("role")) == "system":
                continue
            if role == "user":
                if text := str(msg.get("displayContent") or msg.get("content") or ""):
                    self._send_session_update(
                        sid, {"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": text}}
                    )
                for img in msg.get("images") or []:
                    if isinstance(img, dict) and img.get("data") and img.get("media_type"):
                        self._send_session_update(
                            sid,
                            {
                                "sessionUpdate": "user_message_chunk",
                                "content": {
                                    "type": "image",
                                    "data": str(img["data"]),
                                    "mimeType": str(img["media_type"]),
                                },
                            },
                        )
            elif role == "assistant":
                if content := str(msg.get("content") or ""):
                    self._send_session_update(
                        sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": content}}
                    )
            elif role == "assistant_tool_call":
                call_id = str(msg.get("toolUseId") or f"call_{uuid.uuid4().hex[:12]}")
                self._send_session_update(
                    sid, _tool_call_payload(call_id, str(msg.get("toolName") or "tool"), msg.get("input"), session.cwd)
                )
            elif role == "tool_result" and (call_id := str(msg.get("toolUseId") or "")):
                is_err, output = bool(msg.get("isError")), _clip_tool_output(msg.get("content"))
                blocks = [{"type": "content", "content": {"type": "text", "text": output}}] if output else None
                self._send_session_update(
                    sid,
                    _tool_update_payload(
                        call_id, "failed" if is_err else "completed", {"output": output, "isError": is_err}, blocks
                    ),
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
        method, has_id, req_id = message.get("method"), "id" in message, message.get("id")
        params = {} if (raw := message.get("params")) is None else raw
        if not isinstance(params, dict):
            if has_id:
                self._transport.send_response(req_id, error=JsonRpcError(INVALID_PARAMS, "'params' must be an object"))
            return
        if not isinstance(method, str) or not method:
            if has_id:
                self._transport.send_response(req_id, error=JsonRpcError(INVALID_PARAMS, "Missing 'method'"))
            return
        sync_handlers: dict[str, Callable[[dict[str, Any]], Any]] = {
            "initialize": self._handle_initialize,
            "authenticate": lambda _: {},
            "session/list": self._handle_session_list,
            "session/set_mode": self._handle_session_set_mode,
            "session/set_config_option": self._handle_session_set_config_option,
            "session/set_model": self._handle_session_set_model,
            "session/cancel": self._handle_session_cancel,
        }
        if handler := sync_handlers.get(method):
            self._reply_sync(req_id, has_id, lambda: handler(params))
        elif method == "session/new":
            self._spawn_worker(lambda: self._reply_session_new(req_id, has_id, params), name="acp-session-new")
        elif method == "session/load":
            self._spawn_worker(lambda: self._reply_session_load(req_id, has_id, params), name="acp-session-load")
        elif method == "session/prompt":
            self._spawn_worker(
                lambda: self._reply_sync(req_id, has_id, lambda: self._handle_session_prompt(params)),
                name="acp-session-prompt",
            )
        elif has_id:
            self._transport.send_response(req_id, error=JsonRpcError(METHOD_NOT_FOUND, f"Method not found: {method}"))

    def _run_rpc(self, req_id: Any, has_id: bool, fn: Callable[[], Any], label: str) -> tuple[bool, Any]:
        try:
            return True, fn()
        except JsonRpcError as error:
            if has_id:
                self._transport.send_response(req_id, error=error)
        except Exception as error:  # noqa: BLE001
            logger.exception("ACP %s failed", label)
            if has_id:
                self._transport.send_response(req_id, error=JsonRpcError(INTERNAL_ERROR, str(error)))
        return False, None

    def _reply_session_new(self, req_id: Any, has_id: bool, params: dict[str, Any]) -> None:
        ok, result = self._run_rpc(req_id, has_id, lambda: self._handle_session_new(params), "session/new")
        if not ok:
            return
        if has_id:
            self._transport.send_response(req_id, result=result)
        if isinstance(sid := result.get("sessionId"), str):
            with self._sessions_lock:
                session = self._sessions.get(sid)
            if session is not None and not session.closed:
                self._send_available_commands(session.session_id, session.cwd)

    def _reply_session_load(self, req_id: Any, has_id: bool, params: dict[str, Any]) -> None:
        ok, payload = self._run_rpc(req_id, has_id, lambda: self._handle_session_load(params), "session/load")
        if not ok:
            return
        session, result = payload
        self._replay_session_history(session)
        if has_id:
            self._transport.send_response(req_id, result=result)
        if not session.closed:
            self._send_available_commands(session.session_id, session.cwd)
            if entries := _build_plan_entries(session.session_data):
                self._send_session_update(session.session_id, {"sessionUpdate": "plan", "entries": entries})

    def _reply_sync(self, req_id: Any, has_id: bool, handler: Callable[[], Any]) -> None:
        ok, result = self._run_rpc(req_id, has_id, handler, "request handler")
        if ok and has_id:
            self._transport.send_response(req_id, result=result)

    def _handle_initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        if isinstance(req := params.get("protocolVersion"), int) and req < 1:
            raise JsonRpcError(INVALID_PARAMS, f"Unsupported protocolVersion: {req}")
        return {
            "protocolVersion": ACP_PROTOCOL_VERSION,
            "agentCapabilities": {
                "loadSession": True,
                "sessionCapabilities": {"list": {}},
                "mcpCapabilities": {"http": True, "sse": False},
                "promptCapabilities": {"image": True, "audio": False, "embeddedContext": True},
            },
            "agentInfo": {"name": "pepsicode", "title": "PepsiCode", "version": VERSION},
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
            resolved = cwd_path.resolve()
        except OSError as error:
            raise JsonRpcError(INVALID_PARAMS, f"Invalid cwd: {error}") from error
        if not resolved.is_dir():
            raise JsonRpcError(INVALID_PARAMS, f"Workspace directory does not exist: {resolved}")
        return str(resolved)

    def _build_session(
        self, cwd: str, session_data: SessionData, *, raw_mcp_servers: Any = None, restore_saved: bool = False
    ) -> AcpSession:
        session_id, client_mcp = session_data.session_id, parse_acp_mcp_servers(raw_mcp_servers)
        approval = AcpApprovalBackend(self._transport, session_id, timeout_seconds=self._approval_timeout_seconds)
        base = self._factories or RuntimeFactories()

        def make_permissions(workspace_root: str, *, prompt: Any = None, **kw: Any) -> PermissionManager:
            del prompt
            return PermissionManager(workspace_root, approval=approval, **kw)

        def make_tools(workspace_root: str, *, runtime: dict[str, Any] | None = None, **kw: Any) -> Any:
            return base.make_tools(workspace_root, runtime=merge_client_mcp_runtime(runtime, client_mcp), **kw)

        def prepare_permissions(permissions: PermissionManager) -> None:
            if restore_saved:
                permissions.set_access_mode(session_data.access_mode)
                permissions.restore_plan_state(session_data.permission_mode, session_data.plan_file_path)

        services = assemble_runtime(
            cwd,
            factories=replace(base, make_permissions=make_permissions, make_tools=make_tools),
            prompt=None,
            prepare_permissions=prepare_permissions,
            config_failed=lambda err: logger.warning(
                "ACP runtime config failed for %s; falling back to mock model: %s", cwd, err
            ),
        )
        session = AcpSession(session_id, cwd, services, approval, session_data, [])
        if restore_saved:
            session.restore_from_data(session_data)
        else:
            session.rebuild_system_prompt()
        with self._sessions_lock:
            previous, self._sessions[session_id] = self._sessions.get(session_id), session
        if previous is not None and previous is not session:
            previous.close()
        return session

    def _handle_session_list(self, params: dict[str, Any]) -> dict[str, Any]:
        workspace: str | None = None
        if (raw_cwd := params.get("cwd")) is not None:
            if not isinstance(raw_cwd, str) or not raw_cwd.strip():
                raise JsonRpcError(INVALID_PARAMS, "'cwd' must be a non-empty directory path")
            workspace = str(Path(raw_cwd).expanduser().resolve(strict=False))
        offset = 0
        if (raw_cursor := params.get("cursor")) is not None:
            if not isinstance(raw_cursor, str) or not raw_cursor.isdecimal():
                raise JsonRpcError(INVALID_PARAMS, "Invalid 'cursor'")
            offset = int(raw_cursor)
        all_sessions = list_sessions(workspace=workspace)
        page = all_sessions[offset : offset + _SESSION_LIST_PAGE_SIZE]
        items = [
            {
                "sessionId": m.session_id,
                "cwd": m.workspace,
                "updatedAt": datetime.fromtimestamp(m.updated_at, tz=UTC).isoformat().replace("+00:00", "Z"),
                **({"title": m.first_message} if m.first_message else {}),
            }
            for m in page
        ]
        next_off = offset + len(page)
        return {"sessions": items, **({"nextCursor": str(next_off)} if next_off < len(all_sessions) else {})}

    def _handle_session_new(self, params: dict[str, Any]) -> dict[str, Any]:
        cwd = self._resolve_cwd(params.get("cwd"))
        session = self._build_session(cwd, create_new_session(cwd), raw_mcp_servers=params.get("mcpServers"))
        return {"sessionId": session.session_id, **session.session_descriptors()}

    def _handle_session_load(self, params: dict[str, Any]) -> tuple[AcpSession, dict[str, Any]]:
        session_id = _req_str_param(params, "sessionId")
        if (loaded := load_session(session_id)) is None:
            raise JsonRpcError(INVALID_PARAMS, f"Session not found: {session_id!r}")
        if (raw_cwd := params.get("cwd")) is not None:
            cwd = self._resolve_cwd(raw_cwd)
            if loaded.workspace and not same_workspace(cwd, loaded.workspace):
                raise JsonRpcError(
                    INVALID_PARAMS, f"Session {session_id!r} belongs to workspace {loaded.workspace!r}, not {cwd!r}"
                )
        else:
            cwd = self._resolve_cwd(loaded.workspace or None)
        session = self._build_session(cwd, loaded, raw_mcp_servers=params.get("mcpServers"), restore_saved=True)
        return session, session.session_descriptors()

    def _handle_session_set_mode(self, params: dict[str, Any]) -> dict[str, Any]:
        session = self._get_session(params.get("sessionId"))
        session.set_mode(_req_str_param(params, "modeId"))
        self._send_mode_update(session)
        self._send_config_update(session)
        return {}

    def _handle_session_set_config_option(self, params: dict[str, Any]) -> dict[str, Any]:
        session = self._get_session(params.get("sessionId"))
        target_id, target_value = _req_str_param(params, "configId"), _req_str_param(params, "value")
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
        session.set_model(_req_str_param(params, "modelId"))
        session.persist()
        self._send_config_update(session)
        return {}

    def _handle_session_cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        if isinstance(sid := params.get("sessionId"), str):
            with self._sessions_lock:
                session = self._sessions.get(sid)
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
            session.turn_active, session.cancellation_event = True, threading.Event()
            session.approval_backend.set_cancellation_event(session.cancellation_event)
        try:
            return self._execute_prompt_turn(session, user_text, images=images)
        finally:
            with session.turn_lock:
                session.turn_active = False

    def _execute_prompt_turn(
        self, session: AcpSession, user_text: str, *, images: list[dict[str, str]] | None = None
    ) -> dict[str, Any]:
        sid = session.session_id

        def emit_chunk(kind: str, text: str) -> None:
            if text:
                self._send_session_update(sid, {"sessionUpdate": kind, "content": {"type": "text", "text": text}})

        slash = handle_acp_slash_command(user_text, session)
        if slash.mode_changed:
            self._send_mode_update(session)
        if slash.config_changed:
            self._send_config_update(session)
        if slash.commands_changed:
            self._send_available_commands(sid, session.cwd)
        if slash.plan_changed:
            self._send_session_update(
                sid, {"sessionUpdate": "plan", "entries": _build_plan_entries(session.session_data)}
            )
        emit_chunk("agent_message_chunk", slash.output)
        if slash.handled:
            return {"stopReason": "end_turn"}
        if images and session.services.runtime is not None and (img_err := image_input_error(session.services.runtime)):
            emit_chunk("agent_message_chunk", img_err)
            return {"stopReason": "end_turn"}

        session.rebuild_system_prompt()
        next_msg: ChatMessage = slash.prompt_message or {
            "role": "user",
            "content": slash.prompt_override if slash.prompt_override is not None else user_text,
        }
        if images or slash.answer_to:
            next_msg = cast(ChatMessage, dict(next_msg))
            if images:
                next_msg["images"] = [*(next_msg.get("images") or []), *images]
            if slash.answer_to:
                cast(dict[str, Any], next_msg).setdefault("source", {"kind": "human", "id": uuid.uuid4().hex})[
                    "answerTo"
                ] = list(slash.answer_to)
        session.messages.append(next_msg)
        record_messages(session.session_data, cast(list[dict[str, Any]], session.messages))

        permissions = session.services.permissions
        permissions.begin_turn()
        emitted_text, verify_counter = False, 0
        pre_edit: dict[str, dict[str, tuple[bool, str | None]]] = {}

        def on_token(token: StreamToken) -> None:
            nonlocal emitted_text
            if token.type == "text" and token.content:
                emitted_text = True
                emit_chunk("agent_message_chunk", token.content)
            elif token.type == "thinking" and token.content:
                emit_chunk("agent_thought_chunk", token.content)

        def on_fallback(content: str) -> None:
            nonlocal emitted_text
            if not emitted_text and content:
                emit_chunk("agent_message_chunk", content)
            emitted_text = False

        def on_error(content: str) -> None:
            nonlocal emitted_text
            if content:
                emit_chunk("agent_message_chunk", f"\n{content}" if emitted_text else content)
            emitted_text = False

        def on_verification(report: dict[str, Any]) -> None:
            nonlocal verify_counter
            if (status := str(report.get("status", "not_run"))) == "not_run":
                return
            verify_counter += 1
            vid = f"verify_{verify_counter}_{uuid.uuid4().hex[:6]}"
            reason = str(report.get("reason", "")).strip()
            self._send_session_update(
                sid,
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": vid,
                    "title": f"Verification ({status})" + (f": {reason[:80]}" if reason else ""),
                    "kind": "execute",
                    "status": "in_progress",
                },
            )
            self._send_session_update(
                sid,
                _tool_update_payload(
                    vid,
                    "completed" if status == "passed" else "failed",
                    report,
                    [{"type": "content", "content": {"type": "text", "text": _format_verification_details(report)}}],
                ),
            )

        def on_tool_event(event_name: str, data: dict[str, Any]) -> None:
            nonlocal emitted_text
            emitted_text = False
            tool_name = str(data.get("tool", "tool"))
            call_id = str(data.get("call_id") or "").strip() or f"call_{uuid.uuid4().hex[:12]}"
            if event_name == "tool/call":
                tool_input = data.get("input")
                if tool_name in _FILE_MUTATION_TOOLS and (
                    snaps := {str(c): _read_bounded_text(c) for c in _extract_tool_paths(tool_input, session.cwd)}
                ):
                    pre_edit[call_id] = snaps
                self._send_session_update(sid, _tool_call_payload(call_id, tool_name, tool_input, session.cwd))
            elif event_name == "tool/result":
                output, is_err = _clip_tool_output(data.get("output")), bool(data.get("is_error"))
                status, blocks = "failed" if is_err else "completed", []
                if not is_err and (before_map := pre_edit.pop(call_id, None)):
                    for path_str, (had_before, old_text) in before_map.items():
                        if had_before and old_text is None:
                            continue
                        had_after, new_text = _read_bounded_text(Path(path_str))
                        if had_after and new_text is None:
                            continue
                        final_new = new_text if had_after else ""
                        if not (had_before and had_after and old_text == final_new):
                            blocks.append(
                                {
                                    "type": "diff",
                                    "path": path_str,
                                    "oldText": old_text if had_before else None,
                                    "newText": final_new,
                                }
                            )
                if output:
                    blocks.append({"type": "content", "content": {"type": "text", "text": output}})
                self._send_session_update(
                    sid,
                    _tool_update_payload(
                        call_id,
                        status,
                        {"output": output, "isError": is_err, "status": str(data.get("status", status))},
                        blocks or None,
                    ),
                )
                if tool_name == "todo_write" and not is_err:
                    self._send_session_update(
                        sid, {"sessionUpdate": "plan", "entries": _build_plan_entries(session.session_data)}
                    )

        stop_override: str | None = None
        try:
            with recording_session(session.session_data):
                session.messages = self._verified_runner(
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
                    on_assistant_message=on_fallback,
                    on_error_message=on_error,
                    on_progress_message=on_fallback,
                )
                control = session.session_data.task_control or {}
                unanswered = pending_questions(control, (control.get("task") or {}).get("id"))
            if unanswered and not session.cancellation_event.is_set():
                last_asst = next((m for m in reversed(session.messages) if m.get("role") == "assistant"), None)
                last_text = str(last_asst.get("content", "")) if last_asst else ""
                if missing := [q for q in unanswered if q["id"] not in last_text]:
                    lines = [
                        "",
                        "Waiting for your clarification:",
                        *(f"- [{i['id']}] {i['question']}" for i in missing),
                    ]
                    lines.append(
                        "Reply directly in chat, or use `/answer <id> <reply>`."
                        if len(unanswered) == 1
                        else "Reply using `/answer <id> <reply>`."
                    )
                    emit_chunk("agent_message_chunk", "\n".join(lines))
        except TurnCancelledError:
            stop_override = "cancelled"
        except (BudgetExceededError, ModelRequestLimitError) as error:
            emit_chunk("agent_message_chunk", f"\n{error}" if emitted_text else str(error))
            stop_override = "max_turn_requests"
        finally:
            permissions.end_turn()
            session.persist()
        return {"stopReason": stop_override or self._determine_stop_reason(session)}

    @staticmethod
    def _determine_stop_reason(session: AcpSession) -> str:
        if session.cancellation_event.is_set():
            return "cancelled"
        last_asst = next((m for m in reversed(session.messages) if m.get("role") == "assistant"), None)
        return "max_tokens" if last_asst is not None and last_asst.get("finishReason") == "max_tokens" else "end_turn"


def run_acp_stdio(*, cwd: str | None = None, log_level: str = "WARNING") -> int:
    protocol_in, protocol_out = isolate_stdio()
    setup_logging(level=log_level, log_to_console=False)
    server = AcpServer(protocol_in, protocol_out, default_cwd=cwd)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    return 0
