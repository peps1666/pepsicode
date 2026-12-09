"""Shared request allocation and model cost accounting."""

from __future__ import annotations

import json
import math
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pepsicode.llm.cost_tracker import MODEL_PRICING, BudgetExceededError, CostTracker

if TYPE_CHECKING:
    from pepsicode.execution.scope import ExecutionScope


class ModelRequestLimitError(RuntimeError):
    """The task chain exhausted its model-request allowance."""


@dataclass
class RequestBudget:
    tracker: CostTracker
    limit: float | None = None
    max_requests: int = 200
    requests: int = 0
    unmetered: bool = False
    coordinator_reserve: int = 0
    _lock: Any = field(default_factory=threading.RLock, repr=False)

    def __post_init__(self):
        if self.limit is not None and (not math.isfinite(self.limit) or self.limit <= 0):
            raise ValueError("Task budget must be a positive finite USD estimate")
        if isinstance(self.max_requests, bool) or not isinstance(self.max_requests, int) or self.max_requests < 1:
            raise ValueError("modelRequestLimit must be a positive integer")

    def check(self):
        if self.limit is not None:
            if self.unmetered:
                raise RuntimeError("Model usage unavailable; cannot safely continue a budget-limited task")
            if self.tracker.total_cost_usd >= self.limit:
                raise BudgetExceededError(self.limit, self.tracker.total_cost_usd)
        if self.requests >= self.max_requests:
            raise ModelRequestLimitError("Shared model request limit reached")

    def check_worker(self):
        self.check()
        if self.max_requests - self.requests <= self.coordinator_reserve:
            raise ModelRequestLimitError("Remaining requests are reserved for the coordinator")

    @staticmethod
    def _allocate_child(scope):
        if scope.request_limit is not None and scope.requests >= scope.request_limit:
            raise ModelRequestLimitError("Sub-agent model request limit reached")
        scope.requests += 1

    @contextmanager
    def request(self, scope: ExecutionScope, body: dict):
        if self.limit is None:
            # With no money cap there is no in-flight balance to reserve.
            # Allocate the request slot atomically, then release for transport.
            while not self._lock.acquire(timeout=0.05):
                scope.check_cancelled()
            try:
                scope.check_cancelled()
                (self.check_worker if scope.parent_task_id is not None else self.check)()
                self._allocate_child(scope)
                self.requests += 1
            finally:
                self._lock.release()
            yield
            return
        # Serialize priced requests, including children and summaries, so no
        # sibling can spend against an unaccounted in-flight response.
        while not self._lock.acquire(timeout=0.05):
            scope.check_cancelled()
        try:
            scope.check_cancelled()
            (self.check_worker if scope.parent_task_id is not None else self.check)()
            if self.limit is not None:
                pricing = MODEL_PRICING.get(body["model"], MODEL_PRICING["default"])
                # Conservative preflight estimate; vendor tokenizers/prices
                # still determine the actual bill, not this local guard.
                projected = (
                    len(json.dumps(body, ensure_ascii=False).encode("utf-8")) * pricing["input"]
                    + body.get("max_tokens", 4096) * pricing["output"]
                ) / 1_000_000
                if self.tracker.total_cost_usd + projected > self.limit:
                    raise BudgetExceededError(self.limit, self.tracker.total_cost_usd + projected)
            self._allocate_child(scope)
            self.requests += 1
            yield
        finally:
            self._lock.release()

    def record(self, model: str, usage: dict | None):
        with self._lock:
            self._record(model, usage)

    def _record(self, model: str, usage: dict | None):
        if not isinstance(usage, dict) or not all(
            isinstance(usage.get(key), int) and not isinstance(usage.get(key), bool) and usage[key] >= 0
            for key in ("input_tokens", "output_tokens")
        ):
            self.unmetered = True
            return
        self.tracker.add_usage(
            model,
            usage["input_tokens"],
            usage["output_tokens"],
            cache_read_tokens=usage.get("cache_read_tokens", 0),
            cache_write_tokens=usage.get("cache_write_tokens", 0),
        )
