"""Workspace runtime and conversation state for WebSocket sessions."""

from __future__ import annotations

import asyncio
import sys
import threading
from typing import Any, cast

from pepsicode.agents.status import session_trace_view
from pepsicode.agents.trace import TraceManager
from pepsicode.config import load_runtime_config, save_mini_code_settings
from pepsicode.context.context_manager import ContextManager
from pepsicode.context.prompt import PROMPT_FORMAT_VERSION, build_session_prompt
from pepsicode.core.input_queue import TurnInputQueue
from pepsicode.core.session import SessionData, create_new_session, save_session
from pepsicode.core.session_tree import branch_path, tree_view
from pepsicode.hooks import create_hook_engine
from pepsicode.llm.anthropic_adapter import AnthropicModelAdapter
from pepsicode.llm.cost_tracker import CostTracker
from pepsicode.llm.mock_model import MockModelAdapter
from pepsicode.llm.model_discovery import refresh_model_catalog
from pepsicode.llm.model_settings import (
    apply_model_settings,
    model_catalog,
    model_selection_error,
    validate_model_settings,
)
from pepsicode.llm.providers import provider_catalog, provider_runtime
from pepsicode.logging_config import get_logger
from pepsicode.permissions import PermissionManager
from pepsicode.runtime_bootstrap import RuntimeFactories, assemble_runtime, capture_session_snapshot
from pepsicode.server import protocol
from pepsicode.server.approval_bridges import RemotePermissionBridge as RemotePermissionBridge
from pepsicode.server.approval_bridges import ServiceApprovalBackend as ServiceApprovalBackend
from pepsicode.server.profiles import profile_prompt
from pepsicode.tools import create_default_tool_registry
from pepsicode.types import ChatMessage
from pepsicode.usage import cache_hit_percentage

logger = get_logger("server")


def app_attr(name: str, default: Any) -> Any:
    """Resolve patchable server symbols via ``pepsicode.server.app`` for test compatibility."""
    app_mod = sys.modules.get("pepsicode.server.app")
    if app_mod is not None and hasattr(app_mod, name):
        return getattr(app_mod, name)
    return default


def server_runtime_factories() -> RuntimeFactories:
    return RuntimeFactories(
        load_config=app_attr("load_runtime_config", load_runtime_config),
        refresh_catalog=app_attr("refresh_model_catalog", refresh_model_catalog),
        make_tools=app_attr("create_default_tool_registry", create_default_tool_registry),
        make_hooks=app_attr("create_hook_engine", create_hook_engine),
        make_mock_model=app_attr("MockModelAdapter", MockModelAdapter),
        make_model=app_attr("AnthropicModelAdapter", AnthropicModelAdapter),
        make_context=app_attr("ContextManager", ContextManager),
        make_permissions=PermissionManager,
        make_cost_tracker=CostTracker,
        make_trace_manager=TraceManager,
    )


class ConnectionSession:
    """Per-connection view of the attached :class:`ClientSession`.

    Interactive mode attaches exactly one session created for the connection;
    service mode attaches a resident session owned by the service host, so
    the same object must be re-bound on every request.
    """

    def __init__(self, session: ClientSession | None = None, *, orchestration: bool = True) -> None:
        self.session = session
        self.orchestration = orchestration


class ClientSession:
    """Holds all mutable state for a single connected client."""

    def __init__(self, cwd: str) -> None:
        self.cwd = cwd
        self.session_data: SessionData | None = None
        self.messages: list[ChatMessage] = []
        self.runtime: dict[str, Any] | None = None
        self.model: Any = None
        self.tools: Any = None
        self.permissions: PermissionManager | None = None
        self.hook_engine: Any = None
        self.context_manager: ContextManager | None = None
        self.cost_tracker: CostTracker | None = None
        self.trace_manager: TraceManager | None = None
        self.memory_manager: Any = None
        self._turn_lock = asyncio.Lock()
        self._current_turn_task: asyncio.Future[Any] | None = None
        self._worker_active = threading.Event()
        self._cancellation_event = threading.Event()
        self._provider_setup: dict[str, Any] | None = None
        self._closing = False
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._close_task: asyncio.Task[Any] | None = None
        self._bridge: RemotePermissionBridge | None = None
        self.input_queue = TurnInputQueue()

    def require_session_data(self) -> SessionData:
        if self.session_data is None:
            raise ValueError("Create or resume a session first")
        return self.session_data

    def require_permissions(self) -> PermissionManager:
        if self.permissions is None:
            raise RuntimeError("Session not initialized. Call session/create first.")
        return self.permissions

    def require_tools(self) -> Any:
        if self.tools is None:
            raise RuntimeError("Session not initialized. Call session/create first.")
        return self.tools

    def require_trace_manager(self) -> TraceManager:
        if self.trace_manager is None:
            raise RuntimeError("Session not initialized. Call session/create first.")
        return self.trace_manager

    def require_cost_tracker(self) -> CostTracker:
        if self.cost_tracker is None:
            raise RuntimeError("Session not initialized. Call session/create first.")
        return self.cost_tracker

    def initialize(self, *, force: bool = False) -> None:
        """Initialize workspace-bound services, rebuilding them when requested."""
        if self.tools is not None and not force:
            return
        if self.tools is not None:
            try:
                self.tools.dispose()
            except Exception as error:  # noqa: BLE001
                logger.warning("Failed to dispose tools while switching workspace: %s", error)

        self.messages = []
        self._provider_setup = None
        self.runtime = None
        self.model = None
        self.tools = None
        self.permissions = None
        self.hook_engine = None
        self.context_manager = None
        self.cost_tracker = None
        self.trace_manager = None
        self.memory_manager = None
        services = assemble_runtime(
            self.cwd,
            factories=server_runtime_factories(),
            config_failed=lambda error: logger.warning("Failed to load runtime config: %s", error),
        )
        self.runtime = services.runtime
        self.cost_tracker = services.cost_tracker
        self.trace_manager = services.trace_manager
        self.tools = services.tools
        self.permissions = services.permissions
        self.hook_engine = services.hook_engine
        self.model = services.model
        self.context_manager = services.context_manager
        self.memory_manager = services.memory_manager
        self.session_data = create_new_session(self.cwd)
        self.input_queue.bind_session(self.session_data)
        self._rebuild_system_prompt()

    def _rebuild_system_prompt(self) -> None:
        if not self.permissions or not self.tools:
            return
        profile = self.session_data.profile if self.session_data else "default"
        if (
            self.messages
            and self.messages[0].get("role") == "system"
            and self.messages[0].get("_prompt_format") == PROMPT_FORMAT_VERSION
            and self.messages[0].get("_prompt_profile") == profile
        ):
            return
        prompt = app_attr("build_session_prompt", build_session_prompt)(
            self.cwd,
            self.permissions.get_summary(),
            skills=self.tools.get_skills(),
            mcp_servers=self.tools.get_mcp_servers(),
            memory_manager=self.memory_manager,
            plan_mode=self.permissions.is_plan_mode,
            plan_file_path=self.permissions.plan_file_path,
            dynamic_sections=[],
        )
        presentation = profile_prompt(profile)
        if presentation:
            prompt += "\n\n" + presentation
        # Replace existing system prompt or prepend
        if self.messages and self.messages[0].get("role") == "system":
            self.messages[0] = {
                "role": "system",
                "content": prompt,
                "_prompt_format": PROMPT_FORMAT_VERSION,
                "_prompt_profile": profile,
            }
        else:
            self.messages.insert(
                0,
                {
                    "role": "system",
                    "content": prompt,
                    "_prompt_format": PROMPT_FORMAT_VERSION,
                    "_prompt_profile": profile,
                },
            )

    def snapshot(self, *, record_tree: bool = True) -> None:
        data = self.require_session_data()
        capture_session_snapshot(
            data,
            self.messages,
            tools=self.tools,
            runtime=self.runtime,
            permissions=self.permissions,
            record_tree=record_tree,
            capture_model=bool(self.runtime)
            and not isinstance(self.model, app_attr("MockModelAdapter", MockModelAdapter)),
        )
        save_session(data)

    def conversation_view(self, draft: str = "") -> dict[str, Any]:
        data = self.require_session_data()
        view = tree_view(data)
        return {
            "session_id": data.session_id,
            "workspace": self.cwd,
            "history": protocol.serialize_session_history([node["message"] for node in branch_path(data)]),
            "tree": view,
            "draft": draft,
            "verification": (self.runtime or {}).get("_lastVerification"),
            "execution": data.execution_state,
            "task": data.task_control.get("task"),
            "agents": session_trace_view(data, live_first=True),
            "pending_inputs": data.task_control.get("inbox", {}).get("pending", []),
        }

    def set_permission_handler(self, handler: RemotePermissionBridge) -> None:
        permissions = self.require_permissions()
        # RemotePermissionBridge now implements ApprovalBackend directly.
        permissions.approval = handler
        self._bridge = handler

    def dispose(self) -> None:
        try:
            if self.tools is not None:
                self.tools.dispose()
        finally:
            try:
                if self.hook_engine is not None:
                    self.hook_engine.close()
            finally:
                if self.permissions is not None:
                    self.permissions.close()

    def cost_snapshot(self) -> dict[str, Any]:
        tracker = self.cost_tracker
        entries = [{"model": model, **vars(usage)} for model, usage in (tracker.model_usage.items() if tracker else [])]
        total_input = sum(entry["input_tokens"] for entry in entries)
        total_read = sum(entry["cache_read_tokens"] for entry in entries)
        total_write = sum(entry["cache_write_tokens"] for entry in entries)
        return {
            "total_cost_usd": tracker.total_cost_usd if tracker else 0,
            "total_tokens": tracker.get_total_tokens() if tracker else 0,
            "total_input_tokens": total_input,
            "total_output_tokens": sum(entry["output_tokens"] for entry in entries),
            "total_cache_read_tokens": total_read,
            "total_cache_write_tokens": total_write,
            "total_prompt_tokens": total_input + total_read + total_write,
            "cache_hit_percentage": cache_hit_percentage(getattr(self.model, "last_usage", None)),
            "total_calls": tracker.get_total_calls() if tracker else 0,
            "total_errors": tracker.get_total_errors() if tracker else 0,
            "entries": entries,
            "approval_metrics": dict(self.permissions.approval_metrics) if self.permissions else {},
        }

    def model_settings(self, provider: str | None = None) -> dict[str, Any]:
        """Return public model settings only; credentials never cross the socket."""
        active = self.runtime or {"model": "mock"}
        runtime = provider_runtime(active, provider)
        return {
            "provider": runtime.get("provider", ""),
            "providers": provider_catalog(active),
            "model": runtime["model"],
            "reasoningEffort": runtime.get("reasoningEffort", "default"),
            "models": model_catalog(runtime),
            "catalogError": runtime.get("catalogError", ""),
            "catalogSource": "api" if runtime.get("_catalogAuthoritative") else "config",
            "isMock": isinstance(self.model, app_attr("MockModelAdapter", MockModelAdapter)),
        }

    def update_model(self, params: dict[str, Any]) -> dict[str, Any]:
        if self._turn_lock.locked() or self._worker_active.is_set():
            raise ValueError("Wait for the current turn to finish before changing model settings")
        if not self.runtime or isinstance(self.model, app_attr("MockModelAdapter", MockModelAdapter)):
            raise ValueError("Model settings are unavailable in mock mode. Configure an API and restart the server.")
        provider = params.get("provider")
        candidate = provider_runtime(self.runtime, provider)
        model = params.get("model", candidate["model"])
        # A model change resets effort unless the caller explicitly picks a compatible level.
        effort = params.get(
            "reasoningEffort",
            "default"
            if model != self.runtime["model"] or candidate is not self.runtime
            else self.runtime.get("reasoningEffort", "default"),
        )
        if self.permissions:
            self.permissions.ensure_local_command_allowed(f"/model {model}")
        validate_model_settings(candidate, model, effort)
        problem = model_selection_error(candidate, model)
        if problem:
            raise ValueError(problem)
        updates = {"model": model, "reasoningEffort": effort}
        if candidate.get("provider"):
            updates["provider"] = candidate["provider"]
        persist = params.get("persist", False)
        if not isinstance(persist, bool):
            raise ValueError("persist must be a boolean")
        if persist:
            app_attr("save_mini_code_settings", save_mini_code_settings)(updates)
        apply_model_settings(
            self.runtime,
            model,
            effort,
            messages=cast(list[dict[str, Any]], self.messages),
            context_manager=self.context_manager,
            provider=provider,
        )
        if self.session_data:
            self.session_data.model_settings = updates
        return self.model_settings()
