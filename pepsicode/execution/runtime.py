"""Turn lifecycle and the compatibility surface for execution primitives."""

from __future__ import annotations

import hashlib as hashlib
import json as json
import math
import os as os
import threading
import time
import uuid as uuid
from collections.abc import Callable, Sequence
from contextlib import contextmanager as contextmanager
from contextvars import ContextVar as ContextVar
from dataclasses import dataclass as dataclass
from dataclasses import field as field
from functools import wraps
from pathlib import Path
from typing import Any

from pepsicode.cancellation import TurnCancelledError
from pepsicode.execution import session_bridge
from pepsicode.execution.budget import ModelRequestLimitError as ModelRequestLimitError
from pepsicode.execution.budget import RequestBudget
from pepsicode.execution.journal import ExecutionJournal, execution_journal_dir, recover_execution_calls
from pepsicode.execution.scope import CombinedCancellation as CombinedCancellation
from pepsicode.execution.scope import ExecutionScope, bind_scope, current_scope
from pepsicode.execution.scope import _scope as _scope
from pepsicode.execution.scope import _tool_context as _tool_context
from pepsicode.execution.scope import bind_tool_context as bind_tool_context
from pepsicode.execution.scope import current_tool_context as current_tool_context
from pepsicode.execution.scope import run_policy_checkpoint as run_policy_checkpoint
from pepsicode.llm.cost_tracker import MODEL_PRICING as MODEL_PRICING
from pepsicode.llm.cost_tracker import BudgetExceededError as BudgetExceededError
from pepsicode.llm.cost_tracker import CostTracker


def _recover(scope, previous):
    if isinstance(previous, dict) and previous.get("usage_uncertain") and scope.budget:
        scope.budget.unmetered = True
    calls = recover_execution_calls(scope.cwd, previous)
    for call in calls:
        scope.unresolved[call["call_id"]] = call
    if calls:
        scope.state = "unknown"
        scope.record("recovery/pending", calls=calls)


def scoped_turn(
    function,
    *,
    previous_execution: Callable[[dict], dict | None] | None = None,
    checkpoint_messages: Callable[[Sequence[Any]], None] | None = None,
    checkpoint_execution: Callable[[dict], None] | None = None,
):
    """Own the turn's policy and journal, using host session callbacks by default."""
    load_previous = session_bridge.previous_execution if previous_execution is None else previous_execution
    save_messages = session_bridge.checkpoint_messages if checkpoint_messages is None else checkpoint_messages
    save_execution = session_bridge.checkpoint_execution if checkpoint_execution is None else checkpoint_execution

    @wraps(function)
    def wrapped(*args, **kwargs):
        scope_observer = kwargs.pop("_scope_observer", None)
        parent = current_scope()
        runtime = kwargs.get("runtime")
        if not isinstance(runtime, dict):
            runtime = getattr(kwargs.get("model"), "runtime", {})
        if not isinstance(runtime, dict):
            runtime = {}
        owns_task = parent is None or str(kwargs.get("agent_scope", "main")).startswith("subagent")
        if parent is not None and not str(kwargs.get("agent_scope", "main")).startswith("subagent"):
            scope = parent
        elif parent is not None:
            scope = parent.child(kwargs.get("cwd"), kwargs.get("permissions"), kwargs.get("cancellation_event"))
            scope.agent_scope = str(kwargs.get("agent_scope", "subagent"))
            limit = runtime.get("subagentRequestLimit", kwargs.get("max_steps", 15))
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
                raise ValueError("subagentRequestLimit must be a positive integer")
            scope.request_limit = min(limit, kwargs.get("max_steps") or limit)
        else:
            cwd = kwargs["cwd"]
            tracker = kwargs.get("cost_tracker") or CostTracker()
            limit = kwargs.get("cost_limit_usd", runtime.get("budgetLimitUsd"))
            scope = ExecutionScope(
                cwd,
                kwargs.get("permissions"),
                kwargs.get("cancellation_event"),
                RequestBudget(tracker, limit, runtime.get("modelRequestLimit", 200)),
                control=runtime.setdefault("_taskControl", {}),
                policy_checkpoint=runtime.get("_servicePolicyCheckpoint"),
            )
            if Path(cwd).is_dir():
                scope.journal = ExecutionJournal(execution_journal_dir(cwd) / f"{scope.task_id}.jsonl")
            thresholds = runtime.get("repeatToolThresholds", [3, 5, 8])
            if (
                not isinstance(thresholds, (list, tuple))
                or not thresholds
                or any(isinstance(n, bool) or not isinstance(n, int) or n < 2 for n in thresholds)
                or list(thresholds) != sorted(set(thresholds))
            ):
                raise ValueError("repeatToolThresholds must be increasing unique integers >= 2")
            scope.repeat_thresholds = tuple(thresholds)
            _recover(scope, load_previous(runtime))
            timeout = runtime.get("taskTimeout")
            if timeout is not None:
                if (
                    isinstance(timeout, bool)
                    or not isinstance(timeout, (int, float))
                    or not math.isfinite(timeout)
                    or timeout <= 0
                ):
                    raise ValueError("taskTimeout must be a positive finite duration")
                scope.deadline = time.monotonic() + timeout
        with bind_scope(scope):
            if scope_observer is not None:
                scope_observer(scope)
            if kwargs.get("input_queue") is not None:
                scope.input_queue = kwargs["input_queue"]
            if scope.cancellation_event is None:
                scope.cancellation_event = threading.Event()
            if kwargs.get("cancellation_event") is None:
                kwargs["cancellation_event"] = scope.cancellation_event
            if kwargs.get("cost_tracker") is None and scope.budget:
                kwargs["cost_tracker"] = scope.budget.tracker
            scope.check_cancelled()
            if owns_task:
                scope.record("task/started")
            if parent is None:
                if scope.has_unknown:
                    kwargs["messages"] = [
                        *kwargs.get("messages", []),
                        {
                            "role": "user",
                            "internal": True,
                            "content": "Harness recovery: previous operations have unknown outcomes. "
                            "Do not replay mutations. Use execution_status to inspect pending calls, "
                            "read the affected state, then reconcile with evidence and approval. "
                            "Further writes, processes and external mutations are blocked until reconciliation.",
                        },
                    ]
                runtime["_lastExecution"] = scope.snapshot()
                save_messages(kwargs.get("messages", []))
                save_execution(scope.snapshot())
            timer = None
            if owns_task and scope.deadline is not None:
                timer = threading.Timer(max(0, scope.deadline - time.monotonic()), scope.cancellation_event.set)
                timer.daemon = True
                timer.start()
            try:
                result = function(*args, **kwargs)
                last = result[-1] if isinstance(result, list) and result else {}
                if owns_task:
                    scope.state = (
                        "unknown"
                        if scope.has_unknown
                        else "cancelled"
                        if scope.cancellation_event.is_set()
                        else (
                            "awaiting_user"
                            if last.get("awaitingUser")
                            else "failed"
                            if last.get("isError")
                            else "succeeded"
                        )
                    )
                    scope.record("task/settled", state=scope.state)
                if owns_task and scope.has_unknown and isinstance(result, list):
                    notice = (
                        "Execution has unresolved outcomes. Inspect the affected state before retrying; "
                        "use execution_status to reconcile with evidence and approval."
                    )
                    result.append({"role": "assistant", "content": notice, "isError": True, "turnStatus": "unknown"})
                    callback = kwargs.get("on_error_message")
                    if callback:
                        callback(notice)
                return result
            except BaseException as error:
                if owns_task:
                    scope.state = (
                        "unknown"
                        if scope.has_unknown
                        else "cancelled"
                        if isinstance(error, (TurnCancelledError, KeyboardInterrupt))
                        else "failed"
                    )
                    scope.record("task/settled", state=scope.state, error_type=type(error).__name__)
                raise
            finally:
                if timer is not None:
                    timer.cancel()
                if parent is None:
                    runtime["_lastExecution"] = scope.snapshot()
                    save_execution(scope.snapshot())

    return wrapped
