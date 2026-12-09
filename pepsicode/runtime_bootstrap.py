"""Runtime assembly and conversation lifecycle shared by frontends."""

from __future__ import annotations

import os
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Any, Protocol

from pepsicode.agents.trace import TraceManager
from pepsicode.config import load_runtime_config
from pepsicode.context.context_manager import ContextManager
from pepsicode.context.memory import MemoryManager
from pepsicode.core.session import SessionData
from pepsicode.core.session_tree import checkout_entry, copy_session, prepare_regeneration, record_messages
from pepsicode.core.verification import restore_verification_state, snapshot_verification_state
from pepsicode.hooks import HookContext, HookEngine, HookEvent, create_hook_engine
from pepsicode.llm.anthropic_adapter import AnthropicModelAdapter
from pepsicode.llm.cost_tracker import CostTracker
from pepsicode.llm.mock_model import MockModelAdapter
from pepsicode.llm.model_discovery import refresh_model_catalog
from pepsicode.llm.model_settings import apply_model_settings, update_context_window
from pepsicode.llm.provider_setup import save_provider_setup
from pepsicode.llm.providers import model_settings_snapshot
from pepsicode.permissions import PermissionManager
from pepsicode.tooling import ToolRegistry
from pepsicode.tools import create_default_tool_registry
from pepsicode.types import ChatMessage, ModelAdapter
from pepsicode.workspace_permissions import get_workspace_default


@dataclass(frozen=True, slots=True)
class RuntimeFactories:
    load_config: Callable = load_runtime_config
    refresh_catalog: Callable = refresh_model_catalog
    make_cost_tracker: Callable = CostTracker
    make_trace_manager: Callable = TraceManager
    make_tools: Callable = create_default_tool_registry
    make_permissions: Callable = PermissionManager
    make_hooks: Callable = create_hook_engine
    make_mock_model: Callable[[], Any] = MockModelAdapter
    make_model: Callable = AnthropicModelAdapter
    make_context: Callable = ContextManager
    make_memory: Callable | None = None


@dataclass(slots=True)
class RuntimeServices:
    runtime: dict[str, Any] | None
    tools: ToolRegistry
    permissions: PermissionManager
    hook_engine: HookEngine
    model: Any
    context_manager: ContextManager | None
    cost_tracker: CostTracker
    trace_manager: TraceManager
    memory_manager: MemoryManager


def create_context_manager(
    runtime: dict[str, Any] | None,
    model: ModelAdapter,
    *,
    make_context: Callable[..., ContextManager] = ContextManager,
) -> ContextManager | None:
    if not runtime:
        return None
    context = make_context(model=runtime.get("model", "default"))
    update_context_window(runtime, context)
    summarize = getattr(model, "summarize", None)
    if summarize is not None:
        context.summarizer = summarize
    return context


def assemble_runtime(
    cwd: str,
    *,
    factories: RuntimeFactories | None = None,
    prompt: Callable | None = None,
    prepare_permissions: Callable[[PermissionManager], None] | None = None,
    config_failed: Callable[[Exception], None] | None = None,
) -> RuntimeServices:
    from pepsicode.context.memory import create_memory_manager

    factories = factories or RuntimeFactories()
    try:
        runtime = factories.load_config(cwd)
    except Exception as error:  # noqa: BLE001 - unconfigured frontends fall back to the mock adapter
        if config_failed is not None:
            config_failed(error)
        runtime = None

    use_mock = os.environ.get("PEPSI_CODE_MODEL_MODE") == "mock"
    if runtime is not None and not use_mock:
        factories.refresh_catalog(runtime)
    cost_tracker = factories.make_cost_tracker()
    trace_manager = factories.make_trace_manager()
    with ExitStack() as cleanup:
        tools = factories.make_tools(cwd, runtime=runtime, cost_tracker=cost_tracker, trace_manager=trace_manager)
        cleanup.callback(tools.dispose)
        permissions = factories.make_permissions(
            cwd,
            prompt=prompt,
            mode=get_workspace_default(cwd),
            process_sandbox_mode=(runtime or {}).get("processSandboxMode", "danger-full-access"),
        )
        cleanup.callback(permissions.close)
        if prepare_permissions is not None:
            prepare_permissions(permissions)
        hook_engine = factories.make_hooks(cwd, permissions)
        cleanup.callback(hook_engine.close)
        emit_runtime_hook(hook_engine, HookEvent.STARTUP, cwd, permissions)

        model = factories.make_mock_model() if runtime is None or use_mock else factories.make_model(runtime, tools)
        context_manager = create_context_manager(runtime, model, make_context=factories.make_context)

        memory_manager = (factories.make_memory or create_memory_manager)(cwd)
        cleanup.pop_all()
    return RuntimeServices(
        runtime, tools, permissions, hook_engine, model, context_manager, cost_tracker, trace_manager, memory_manager
    )


def emit_runtime_hook(hook_engine: HookEngine, event: HookEvent, cwd: str, permissions: PermissionManager) -> None:
    hook_engine.emit(
        event,
        HookContext(event=event, cwd=cwd, metadata={"permission_mode": permissions.mode.value, "agent_scope": "main"}),
    )


class ProviderRuntime(Protocol):
    cwd: str
    runtime: dict[str, Any] | None
    tools: Any
    model: Any
    cost_tracker: CostTracker | None
    trace_manager: TraceManager | None
    messages: list[ChatMessage]
    context_manager: ContextManager | None


def swap_provider_runtime(
    target: ProviderRuntime,
    draft: dict[str, Any],
    candidate: dict[str, Any],
    *,
    session_data: SessionData | None = None,
    factories: RuntimeFactories | None = None,
    mock_model_type: type = MockModelAdapter,
    save_setup: Callable = save_provider_setup,
    snapshot_verification: Callable = snapshot_verification_state,
    restore_verification: Callable = restore_verification_state,
    apply_settings: Callable = apply_model_settings,
    model_snapshot: Callable = model_settings_snapshot,
) -> None:
    factories = factories or RuntimeFactories()
    runtime = target.runtime if target.runtime is not None else {"model": ""}
    save_setup(runtime, draft, candidate)
    target.runtime = runtime
    if target.model is None or isinstance(target.model, mock_model_type):
        old_tools = target.tools
        verification = snapshot_verification(old_tools, runtime)
        new_tools = factories.make_tools(
            target.cwd, runtime=runtime, cost_tracker=target.cost_tracker, trace_manager=target.trace_manager
        )
        try:
            new_model = factories.make_model(runtime, new_tools)
            restore_verification(new_tools, runtime, verification)
        except Exception:
            new_tools.dispose()
            raise
        target.tools = new_tools
        target.model = new_model
        if old_tools:
            old_tools.dispose()
    target.messages[:] = [message for message in target.messages if message.get("role") != "assistant_thinking"]
    if target.context_manager is None:
        target.context_manager = factories.make_context(model=runtime["model"])
    apply_settings(runtime, runtime["model"], "default", context_manager=target.context_manager)
    target.context_manager.summarizer = target.model.summarize
    if session_data is not None:
        session_data.model_settings = model_snapshot(runtime)


def capture_session_snapshot(
    data: SessionData,
    messages: list[ChatMessage],
    *,
    tools: ToolRegistry,
    runtime: dict[str, Any] | None,
    permissions: PermissionManager | None,
    record_tree: bool = True,
    capture_model: bool = True,
    record: Callable = record_messages,
    model_snapshot: Callable = model_settings_snapshot,
) -> None:
    """Capture runtime state before saving, optionally without advancing the branch leaf."""
    if record_tree:
        record(data, messages)
    else:
        data.messages = list(messages)
    data.verification_state = snapshot_verification_state(tools, runtime)
    if permissions is not None:
        data.access_mode = permissions.access_mode.value
        data.permission_mode = permissions.mode.value
        data.plan_file_path = permissions.plan_file_path
    if runtime and capture_model:
        data.model_settings = model_snapshot(runtime)


BRANCH_METHODS = {"/tree": "session/checkout", "/fork": "session/fork", "/clone": "session/clone"}


def parse_branch_command(text: str, *, include_retry: bool = False, usage: str | None = None) -> tuple[str, str | None]:
    parts = text.split()
    command = parts[0]
    if len(parts) > (1 if command in {"/clone", "/retry"} else 2):
        usage = usage or (
            "Usage: /tree [id], /fork [user-id], /clone, /retry"
            if include_retry
            else "Usage: /tree [entry-id], /fork [user-entry-id], /clone"
        )
        raise ValueError(usage)
    return command, parts[1] if len(parts) > 1 else None


def select_session_branch(
    data: SessionData,
    method: str,
    entry_id: str | None,
    *,
    checkout: Callable = checkout_entry,
    copy: Callable = copy_session,
) -> tuple[SessionData, str]:
    if method == "session/checkout":
        if not isinstance(entry_id, str) or not entry_id:
            raise ValueError("Missing entry_id")
        return data, checkout(data, entry_id)
    return copy(data, entry_id=entry_id, clone=method == "session/clone")


def regenerate_session(data: SessionData, entry_id: str | None = None, *, prepare: Callable = prepare_regeneration):
    prompt = prepare(data, entry_id)
    return prompt, prompt.get("displayContent", prompt["content"])
