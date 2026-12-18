"""Loop-engineering orchestration layer."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol

from pepsicode.core.agent_loop import run_agent_turn
from pepsicode.llm.cost_tracker import BudgetExceededError, CostTracker
from pepsicode.permissions import PermissionManager
from pepsicode.tooling import ToolRegistry
from pepsicode.types import ChatMessage, ModelAdapter

__all__ = ["BudgetExceededError", "Verifier", "VerificationResult", "IterationStrategy", "LoopResult", "run_loop"]


@dataclass
class VerificationResult:
    ok: bool
    reason: str
    details: str = ""
    status: str = ""
    reason_code: str = ""
    state: dict | None = None
    progress: str = ""

    @property
    def fingerprint(self) -> str:
        return self.reason + "\n" + re.sub(r"\b\d+(?:\.\d+)?s\b", "<duration>", self.details)


class Verifier(Protocol):
    def verify(
        self, *, messages: list[ChatMessage], tools: ToolRegistry, cwd: str, permissions: PermissionManager | None
    ) -> VerificationResult: ...


class IterationStrategy:
    @staticmethod
    def nudge(retry_count: int, reason: str) -> str:
        if retry_count <= 1:
            return f"Verification failed: {reason}. Fix the issue and retry the task."
        if retry_count == 2:
            return f"{reason}. Investigate the root cause before retrying; do not repeat the same fix that just failed."
        return f"{reason}. Previous retries did not resolve this. Reconsider the approach entirely, or conclude the task cannot be completed."


class TaskStatus(str, Enum):
    PENDING, IN_PROGRESS, COMPLETED, CANCELLED, FAILED, UNVERIFIED = (
        "pending",
        "in_progress",
        "completed",
        "cancelled",
        "failed",
        "unverified",
    )


@dataclass
class Task:
    id: str
    description: str
    status: TaskStatus = TaskStatus.PENDING
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    completed_at: float | None = None
    error: str | None = None
    retry_count: int = 0
    max_retries: int = 3
    last_error: str | None = None

    def complete(self) -> None:
        self.status, self.completed_at, self.updated_at = TaskStatus.COMPLETED, time.time(), time.time()

    def fail(self, error: str) -> None:
        self.status, self.error, self.updated_at = TaskStatus.FAILED, error, time.time()

    def cancel(self) -> None:
        self.status, self.updated_at = TaskStatus.CANCELLED, time.time()

    def start(self) -> None:
        self.status, self.updated_at = TaskStatus.IN_PROGRESS, time.time()

    def increment_retry(self, error: str) -> bool:
        self.retry_count += 1
        self.last_error, self.updated_at = error, time.time()
        return self.retry_count < self.max_retries

    @property
    def is_blocked(self) -> bool:
        return self.retry_count >= self.max_retries


@dataclass
class LoopResult:
    ok: bool
    iterations: int
    messages: list[ChatMessage]
    verification: VerificationResult | None = None
    task: Task | None = None
    stop_reason: str = ""


def run_loop(
    *,
    model: ModelAdapter,
    tools: ToolRegistry,
    messages: list[ChatMessage],
    cwd: str,
    task: Task | None = None,
    cost_tracker: CostTracker | None = None,
    cost_limit_usd: float | None = None,
    max_iterations: int = 3,
    no_progress_limit: int = 2,
    verifier: Verifier | None = None,
    permissions: PermissionManager | None = None,
    context_manager=None,
    memory: Any | None = None,
    on_iteration: Callable[[int, VerificationResult], None] | None = None,
    on_verify: Callable[[VerificationResult], None] | None = None,
    runner: Callable | None = None,
    turn_options: dict | None = None,
    cancellation_event: Any | None = None,
    model_recovery_limit: int = 0,
) -> LoopResult:
    for name, value in (("max_iterations", max_iterations), ("no_progress_limit", no_progress_limit)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{name} must be a positive integer")
    if isinstance(model_recovery_limit, bool) or not isinstance(model_recovery_limit, int) or model_recovery_limit < 0:
        raise ValueError("model_recovery_limit must be a non-negative integer")
    messages, task = list(messages), task if task is not None else Task(id="1", description="loop task")
    task.start()
    last_reason: str | None = None
    repeated_failures = model_recoveries = 0
    last_verification: VerificationResult | None = None

    for iteration in range(1, max_iterations + 1):
        if cost_tracker is not None and cost_limit_usd is not None and cost_tracker.total_cost_usd >= cost_limit_usd:
            raise BudgetExceededError(limit=cost_limit_usd, spent=cost_tracker.total_cost_usd)
        if cancellation_event is not None and cancellation_event.is_set():
            task.cancel()
            return LoopResult(False, iteration - 1, messages, stop_reason="cancelled")
        messages = (runner or run_agent_turn)(
            model=model,
            tools=tools,
            messages=messages,
            cwd=cwd,
            permissions=permissions,
            context_manager=context_manager,
            cost_tracker=cost_tracker,
            cost_limit_usd=cost_limit_usd,
            memory=memory,
            **({"cancellation_event": cancellation_event} if cancellation_event is not None else {}),
            **(turn_options or {}),
        )
        if cancellation_event is not None and cancellation_event.is_set():
            task.cancel()
            return LoopResult(False, iteration, messages, stop_reason="cancelled")
        if messages and messages[-1].get("isError"):
            reason = messages[-1].get("finishReason")
            if (
                reason in {"max_tokens", "pause_turn", "stream_incomplete", "model_transport_failure"}
                and model_recoveries < model_recovery_limit
                and iteration < max_iterations
            ):
                from pepsicode.execution.runtime import current_scope

                scope = current_scope()
                if scope and scope.has_unknown:
                    task.fail("Reconcile unknown outcomes before model recovery")
                    return LoopResult(False, iteration, messages, stop_reason="unknown_outcome")
                if scope and scope.budget:
                    scope.budget.check()
                model_recoveries += 1
                extra = (
                    "Use a much smaller next step: create a compact working file first, then use small, complete edits to expand it over separate tool calls. Avoid long thinking or emitting the whole implementation in one response. "
                    if reason == "max_tokens"
                    else ""
                )
                messages.append(
                    {
                        "role": "user",
                        "internal": True,
                        "content": f"Harness bounded recovery ({reason}). The previous response was incomplete; none of its tools were dispatched. Rebuild the next request from current state. Do not concatenate or replay incomplete tool arguments. {extra}",
                    }
                )
                continue
            task.fail(messages[-1].get("content", "Agent turn failed"))
            return LoopResult(False, iteration, messages, stop_reason="agent_error")
        if messages and messages[-1].get("awaitingUser"):
            paused = VerificationResult(
                False, "Waiting for user clarification", status="not_run", reason_code="awaiting_user"
            )
            if on_verify is not None:
                on_verify(paused)
            return LoopResult(False, iteration, messages, paused, task, "awaiting_user")
        if verifier is None:
            task.complete()
            return LoopResult(True, iteration, messages, None, task, "completed")
        last_verification = verifier.verify(messages=messages, tools=tools, cwd=cwd, permissions=permissions)
        if on_verify is not None:
            on_verify(last_verification)
        if last_verification.status in {"not_run", "blocked", "cancelled"}:
            if last_verification.status == "cancelled":
                task.cancel()
            elif last_verification.status == "blocked":
                task.fail(last_verification.reason)
            else:
                task.status = TaskStatus.UNVERIFIED
            return LoopResult(False, iteration, messages, last_verification, task, last_verification.status)
        if last_verification.ok:
            task.complete()
            return LoopResult(True, iteration, messages, last_verification, task, "verified")
        fkey = (
            f"{last_verification.reason_code or last_verification.reason}\n{last_verification.progress}"
            if last_verification.progress
            else last_verification.fingerprint
        )
        repeated_failures = repeated_failures + 1 if fkey == last_reason else 1
        if repeated_failures >= no_progress_limit:
            task.fail(f"no progress: {last_verification.reason}")
            return LoopResult(False, iteration, messages, last_verification, task, "no_progress")
        last_reason = fkey
        if on_iteration is not None:
            on_iteration(iteration, last_verification)
        task.increment_retry(last_verification.reason)
        if last_verification.reason_code in {"task_incomplete", "stale_acceptance", "missing_artifact_acceptance"}:
            nudge = (
                "Inspect task_state and define or review concrete acceptance for the current user objective. "
                + last_verification.reason
            )
        elif last_verification.reason_code == "verification_state_changed":
            nudge = "Verification changed its inputs. Separate preparation from checking, then verify a stable state within the remaining budget."
        else:
            nudge = IterationStrategy.nudge(task.retry_count, last_verification.reason)
        if last_verification.details:
            nudge += "\nVerification output:\n" + last_verification.details[:12000]
        if iteration < max_iterations:
            messages.append({"role": "user", "content": nudge, "internal": True})

    task.fail(f"max iterations ({max_iterations}) exceeded")
    return LoopResult(False, max_iterations, messages, last_verification, task, "max_iterations")
