from __future__ import annotations

import asyncio
import inspect
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Any

from pepsicode.context.context_artifacts import ContextArtifactStore, prepare_tool_result
from pepsicode.execution.runtime import CombinedCancellation
from pepsicode.hooks.models import (
    HookActionResult,
    HookActionType,
    HookContext,
    HookDecision,
    HookDefinition,
    HookDiagnostic,
    HookEvent,
    HookHandler,
    HookNotification,
    HookRegistration,
)

MAX_CONTEXT_MESSAGE_CHARS, MAX_CONTEXT_BATCH_CHARS, MAX_NOTIFICATION_CHARS, MAX_BACKGROUND_WORKERS = (
    2_000,
    6_000,
    4_000,
    4,
)
CommandRunner = Callable[[tuple[str, ...], int, HookContext], HookActionResult]


def _record_reg(reg: HookRegistration, started: float) -> None:
    reg.call_count += 1
    reg.last_called = time.time()
    reg.total_duration_ms += int((time.monotonic() - started) * 1_000)


class HookEngine:
    def __init__(
        self,
        hooks: list[HookDefinition] | None = None,
        *,
        diagnostics: list[HookDiagnostic] | None = None,
        command_runner: CommandRunner | None = None,
        enabled: bool = True,
    ) -> None:
        self.hooks = sorted(hooks or [], key=lambda i: (i.priority, i.id))
        self.diagnostics, self.command_runner, self._enabled = list(diagnostics or []), command_runner, enabled
        self._lock = threading.RLock()
        self._registrations: dict[HookEvent, list[HookRegistration]] = {e: [] for e in HookEvent}
        self._notifications: list[HookNotification] = []
        self._context_messages: list[tuple[str, str]] = []
        self._executor = ThreadPoolExecutor(max_workers=MAX_BACKGROUND_WORKERS, thread_name_prefix="pepsi-hook")
        self._futures: set[Future[Any]] = set()
        self._cancel_events: dict[Future[Any], CombinedCancellation] = {}
        self._reload_callback: Callable[[], tuple[list[HookDefinition], list[HookDiagnostic]]] | None = None
        self._trust_callback: Callable[[], str] | None = None

    def set_management_callbacks(
        self,
        *,
        reload_callback: Callable[[], tuple[list[HookDefinition], list[HookDiagnostic]]] | None = None,
        trust_callback: Callable[[], str] | None = None,
    ) -> None:
        self._reload_callback, self._trust_callback = reload_callback, trust_callback

    def replace_hooks(self, hooks: list[HookDefinition], diagnostics: list[HookDiagnostic]) -> None:
        with self._lock:
            self.hooks, self.diagnostics = sorted(hooks, key=lambda i: (i.priority, i.id)), list(diagnostics)

    def register(self, event: HookEvent, handler: HookHandler, description: str = "") -> Callable[[], None]:
        reg = HookRegistration(
            event=event, handler=handler, is_async=asyncio.iscoroutinefunction(handler), description=description
        )
        with self._lock:
            self._registrations[event].append(reg)

        def unregister() -> None:
            with self._lock:
                if reg in self._registrations[event]:
                    self._registrations[event].remove(reg)

        return unregister

    def enable(self) -> None:
        self._enabled = True

    def disable(self) -> None:
        self._enabled = False

    @property
    def enabled(self) -> bool:
        return self._enabled

    def has_command_actions(self) -> bool:
        with self._lock:
            return self._enabled and any(
                h.enabled and h.trusted and h.action.type == HookActionType.COMMAND for h in self.hooks
            )

    def wait_background(self) -> None:
        with self._lock:
            futures = list(self._futures)
        if futures:
            wait(futures)

    @staticmethod
    def _coerce_event(event: HookEvent | str) -> HookEvent:
        return event if isinstance(event, HookEvent) else HookEvent(str(event))

    def _matches(self, hook: HookDefinition, context: HookContext) -> bool:
        if not self._enabled or not hook.enabled or not hook.trusted or hook.event != context.event:
            return False
        scope = "subagent" if context.agent_scope.startswith("subagent") else "main"
        return (
            scope in hook.scopes
            and not (hook.once and hook.executed)
            and (hook.condition is None or hook.condition.evaluate(context))
        )

    def find_matching_hooks(self, event: HookEvent | str, context: HookContext) -> list[HookDefinition]:
        target = self._coerce_event(event)
        if context.event != target:
            context = HookContext(
                event=target, cwd=context.cwd, data=dict(context.data), metadata=dict(context.metadata)
            )
        with self._lock:
            return [h for h in self.hooks if self._matches(h, context)]

    def _claim(self, hook: HookDefinition, context: HookContext) -> bool:
        with self._lock:
            if not self._matches(hook, context):
                return False
            if hook.once:
                hook.executed = True
            return True

    def _queue_context(self, hook_id: str, message: str) -> None:
        if bounded := message.strip()[:MAX_CONTEXT_MESSAGE_CHARS]:
            with self._lock:
                self._context_messages.append((hook_id, bounded))

    def _queue_notification(self, hook: HookDefinition, context: HookContext, result: HookActionResult) -> None:
        n = HookNotification(
            hook_id=hook.id,
            event=context.event.value,
            output=result.output[:MAX_NOTIFICATION_CHARS],
            success=result.success,
            source=hook.source.value,
            call_index=context.call_index,
        )
        with self._lock:
            self._notifications.append(n)

    def _run_action(self, hook: HookDefinition, context: HookContext) -> HookActionResult:
        action = hook.action
        if action.type in {HookActionType.DENY, HookActionType.NOTIFY}:
            return HookActionResult(output=context.expand(action.message), success=True)
        if action.type == HookActionType.CONTEXT:
            output = context.expand(action.message)
            self._queue_context(hook.id, output)
            return HookActionResult(output=output, success=True)
        if action.type == HookActionType.COMMAND:
            if context.permission_mode == "plan":
                return HookActionResult(output="Command hooks are disabled in Plan mode", success=False)
            if self.command_runner is None:
                return HookActionResult(output="No permission-aware command runner is configured", success=False)
            res = self.command_runner(tuple(context.expand(i) for i in action.argv), action.timeout_seconds, context)
            bounded = prepare_tool_result(
                tool_name=f"hook:{hook.id}",
                output=res.output,
                budget_chars=MAX_NOTIFICATION_CHARS,
                artifact_store=ContextArtifactStore.for_workspace(context.cwd) if context.cwd else None,
            )
            if action.expose_output_to_model:
                self._queue_context(hook.id, bounded)
            return HookActionResult(output=bounded, success=res.success)
        return HookActionResult(output=f"Unsupported hook action: {action.type}", success=False)

    def _record(self, hook: HookDefinition, context: HookContext, started: float, result: HookActionResult) -> None:
        elapsed = int((time.monotonic() - started) * 1_000)
        with self._lock:
            hook.call_count, hook.last_called = hook.call_count + 1, time.time()
            hook.total_duration_ms += elapsed
            hook.last_success, hook.last_output = result.success, result.output[:500]
        if not result.success and hook.on_error == "ignore":
            return
        if (
            hook.action.type in {HookActionType.DENY, HookActionType.NOTIFY, HookActionType.COMMAND}
            or not result.success
        ):
            self._queue_notification(hook, context, result)

    def _execute_claimed(self, hook: HookDefinition, context: HookContext) -> HookActionResult:
        started = time.monotonic()
        try:
            result = self._run_action(hook, context)
        except Exception as error:  # noqa: BLE001
            result = HookActionResult(output=f"Hook execution error: {error}", success=False)
        self._record(hook, context, started, result)
        return result

    def _submit_background(self, hook: HookDefinition, context: HookContext) -> None:
        from pepsicode.execution.runtime import bind_scope, current_scope

        parent = current_scope()
        cancel_event = CombinedCancellation(parent.cancellation_event if parent else None)
        bg_ctx = HookContext(
            event=context.event,
            cwd=context.cwd,
            data=dict(context.data),
            metadata={**context.metadata, "_hook_cancel_event": cancel_event},
            timestamp=context.timestamp,
        )

        def execute():
            with bind_scope(parent.child(cancellation_event=cancel_event) if parent else None):
                return self._execute_claimed(hook, bg_ctx)

        future = self._executor.submit(execute)
        with self._lock:
            self._futures.add(future)
            self._cancel_events[future] = cancel_event

        def _done(completed: Future[Any]) -> None:
            with self._lock:
                self._futures.discard(completed)
                self._cancel_events.pop(completed, None)

        future.add_done_callback(_done)

    def _run_configured(self, context: HookContext) -> list[HookActionResult]:
        results = []
        for hook in self.find_matching_hooks(context.event, context):
            if hook.action.type == HookActionType.DENY or not self._claim(hook, context):
                continue
            if hook.action.background:
                self._submit_background(hook, context)
            else:
                results.append(self._execute_claimed(hook, context))
        return results

    def _run_programmatic_sync(self, context: HookContext) -> list[Any]:
        if not self._enabled:
            return []
        with self._lock:
            regs = list(self._registrations[context.event])
        results = []
        for reg in regs:
            if not reg.enabled or reg.is_async:
                continue
            started = time.monotonic()
            try:
                res = reg.handler(context)
            except Exception as error:  # noqa: BLE001
                res = f"Hook error: {error}"
            _record_reg(reg, started)
            results.append(res)
        return results

    def emit(self, event: HookEvent | str, context: HookContext | None = None, **kwargs: Any) -> list[Any]:
        target = self._coerce_event(event)
        if context is None:
            context = HookContext(event=target, data=kwargs)
        elif context.event != target:
            context = HookContext(
                event=target,
                cwd=context.cwd,
                data=dict(context.data),
                metadata=dict(context.metadata),
                timestamp=context.timestamp,
            )
        return [*self._run_configured(context), *self._run_programmatic_sync(context)]

    def fire_sync(self, event: HookEvent, **kwargs: Any) -> list[Any]:
        return self.emit(event, HookContext(event=event, data=kwargs))

    async def fire(self, event: HookEvent, **kwargs: Any) -> list[Any]:
        context = HookContext(event=event, data=kwargs)
        results: list[Any] = list(self._run_configured(context))
        with self._lock:
            regs = list(self._registrations[event])
        for reg in regs:
            if not reg.enabled:
                continue
            started = time.monotonic()
            try:
                val = reg.handler(context)
                res = await val if inspect.isawaitable(val) else val
            except Exception as error:  # noqa: BLE001
                res = f"Hook error: {error}"
            _record_reg(reg, started)
            results.append(res)
        return results

    def evaluate_pre_tool(self, context: HookContext) -> HookDecision:
        if context.event != HookEvent.PRE_TOOL_USE:
            raise ValueError("evaluate_pre_tool requires a pre_tool_use context")
        for hook in self.find_matching_hooks(HookEvent.PRE_TOOL_USE, context):
            if not self._claim(hook, context):
                continue
            res = self._execute_claimed(hook, context)
            if hook.action.type == HookActionType.DENY or (not res.success and hook.on_error == "deny"):
                return HookDecision(allowed=False, hook_id=hook.id, reason=res.output)
        for res in self._run_programmatic_sync(context):
            if isinstance(res, HookDecision) and not res.allowed:
                return res
        return HookDecision()

    def drain_context_messages(self) -> list[str]:
        with self._lock:
            pending, self._context_messages = list(self._context_messages), []
        messages, used = [], 0
        for hook_id, content in pending:
            prefix, suffix = f'<hook-context hook_id="{hook_id}">\n', "\n</hook-context>"
            if (avail := MAX_CONTEXT_BATCH_CHARS - used - len(prefix) - len(suffix)) <= 0:
                break
            wrapped = prefix + content[:avail] + suffix
            messages.append(wrapped)
            used += len(wrapped)
        return messages

    def drain_notifications(self) -> list[HookNotification]:
        with self._lock:
            items = sorted(self._notifications, key=lambda i: (i.call_index, i.created_at, i.hook_id))
            self._notifications.clear()
        return items

    def get_hook_stats(self, event: HookEvent | None = None) -> dict[str, Any]:
        all_items: list[Any] = [
            *(h for h in self.hooks if event is None or h.event == event),
            *(r for t, items in self._registrations.items() if event is None or t == event for r in items),
        ]
        return {
            "total_hooks": len(all_items),
            "enabled_hooks": sum(1 for i in all_items if i.enabled),
            "total_calls": sum(i.call_count for i in all_items),
            "total_duration_ms": sum(i.total_duration_ms for i in all_items),
            "background_tasks": len(self._futures),
        }

    def format_hook_status(self) -> str:
        lines = ["Hooks v2 Status", "=" * 60, f"engine: {'enabled' if self._enabled else 'disabled'}"]
        if not self.hooks and not any(self._registrations.values()):
            lines.append("No hooks configured.")
        for h in self.hooks:
            status = "on" if h.enabled else ("untrusted" if not h.trusted else "off")
            last = "-" if h.last_success is None else ("ok" if h.last_success else "error")
            lines.append(
                f"{status:9} {h.id:24} {h.event.value:18} {h.action.type.value:8} calls={h.call_count} last={last} source={h.source.value}"
            )
        st = self.get_hook_stats()
        lines.extend(
            [
                "-" * 60,
                f"hooks={st['total_hooks']} enabled={st['enabled_hooks']} calls={st['total_calls']} duration={st['total_duration_ms']}ms background={st['background_tasks']}",
                f"diagnostics={len(self.diagnostics)}",
            ]
        )
        return "\n".join(lines)

    def format_diagnostics(self) -> str:
        if not self.diagnostics:
            return "No hook configuration diagnostics."
        return "\n".join(f"[{i.severity}] {i.path}: {i.message}" for i in self.diagnostics)

    def handle_command(self, command: str) -> str:
        parts = command.strip().split()
        sub = parts[1].lower() if len(parts) > 1 else "list"
        if sub in {"list", "status"}:
            return self.format_hook_status()
        if sub == "errors":
            return self.format_diagnostics()
        if sub == "reload":
            if self._reload_callback is None:
                return "Hook reload is not available."
            hooks, diags = self._reload_callback()
            self.replace_hooks(hooks, diags)
            return f"Reloaded {len(hooks)} hook(s); {len(diags)} diagnostic(s)."
        if sub == "trust":
            return (
                "Project hook trust management is not available."
                if self._trust_callback is None
                else self._trust_callback()
            )
        if sub in {"enable", "disable"}:
            if len(parts) < 3:
                return f"Usage: /hooks {sub} <id>"
            hook_id = parts[2]
            with self._lock:
                if (hook := next((i for i in self.hooks if i.id == hook_id), None)) is None:
                    return f"Unknown hook: {hook_id}"
                if sub == "enable" and not hook.trusted:
                    return f"Hook '{hook_id}' is untrusted; run /hooks trust first."
                hook.enabled = sub == "enable"
            return f"Hook '{hook_id}' {sub}d for this process."
        return "Usage: /hooks [list|errors|reload|trust|enable <id>|disable <id>]"

    def close(self, timeout_seconds: float = 2.0) -> None:
        with self._lock:
            futures = list(self._futures)
        if futures:
            wait(futures, timeout=max(0.0, timeout_seconds))
            if remaining := [f for f in futures if not f.done()]:
                with self._lock:
                    cancels = [self._cancel_events[f] for f in remaining if f in self._cancel_events]
                for c in cancels:
                    c.set()
                wait(remaining, timeout=1.0)
                for f in remaining:
                    if not f.done():
                        f.cancel()
        self._executor.shutdown(wait=False, cancel_futures=True)


class HookManager(HookEngine):
    pass


def hooks_enabled_from_environment() -> bool:
    return os.environ.get("PEPSI_CODE_HOOKS", "1").strip().lower() not in {"0", "false", "off", "no"}
