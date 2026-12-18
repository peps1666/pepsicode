"""Transport and service-policy approval backends."""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from concurrent.futures import Future
from typing import Any

from pepsicode.approval import ApprovalBackend, ApprovalDecision, ApprovalOutcome, ApprovalRequest
from pepsicode.cancellation import TurnCancelledError
from pepsicode.logging_config import get_logger
from pepsicode.service.policy import evaluate_request, policy_effective

logger = get_logger("server")


class RemotePermissionBridge(ApprovalBackend):
    """Bridges synchronous approval requests to async WebSocket events."""

    def __init__(self, loop: asyncio.AbstractEventLoop, emit: Any, cancellation_event: Any = None) -> None:
        self._loop, self._emit, self._cancellation_event = loop, emit, cancellation_event
        self._pending: dict[str, Future[dict[str, Any]]] = {}
        self._lock, self._closed = threading.Lock(), False

    def __call__(self, request: dict[str, Any]) -> dict[str, Any]:
        return self._raw_prompt(request)

    def request(self, req: ApprovalRequest) -> ApprovalOutcome:
        raw = self._raw_prompt(req.to_payload())
        try:
            decision = ApprovalDecision(str(raw.get("decision", "deny_once")))
        except ValueError:
            decision = ApprovalDecision.DENY_ONCE
        return ApprovalOutcome(decision=decision, feedback=str(raw.get("feedback", "")).strip())

    def _raw_prompt(self, request: dict[str, Any]) -> dict[str, Any]:
        from pepsicode.execution.runtime import current_scope

        scope, prompt_id, future = current_scope(), uuid.uuid4().hex[:12], Future()
        with self._lock:
            if self._closed or (self._cancellation_event is not None and self._cancellation_event.is_set()):
                return {"decision": "deny_once"}
            self._pending[prompt_id] = future
        payload = {
            "prompt_id": prompt_id,
            "kind": request.get("kind", "unknown"),
            "summary": request.get("summary", ""),
            "details": request.get("details", []),
            "scope": request.get("scope", ""),
            "choices": request.get("choices", []),
            **({"metadata": request["metadata"]} if request.get("metadata") else {}),
        }
        asyncio.run_coroutine_threadsafe(self._emit("permission/request", payload), self._loop)
        deadline = time.monotonic() + 300
        try:
            while True:
                if scope:
                    scope.check_cancelled()
                if (remaining := deadline - time.monotonic()) <= 0:
                    logger.warning("Permission prompt %s timed out after 300s", prompt_id)
                    break
                try:
                    return future.result(timeout=min(0.05, remaining) if scope else remaining)
                except TimeoutError:
                    continue
        except (TurnCancelledError, PermissionError):
            asyncio.run_coroutine_threadsafe(self._emit("permission/withdrawn", {"prompt_id": prompt_id}), self._loop)
            raise
        finally:
            with self._lock:
                self._pending.pop(prompt_id, None)
        asyncio.run_coroutine_threadsafe(self._emit("permission/withdrawn", {"prompt_id": prompt_id}), self._loop)
        return {"decision": "deny_once"}

    def resolve(self, prompt_id: str, response: dict[str, Any]) -> bool:
        with self._lock:
            fut = self._pending.get(prompt_id)
            if fut is None or fut.done():
                return False
            fut.set_result(response)
        return True

    def cancel_pending(self, *, close: bool = False) -> None:
        with self._lock:
            self._closed = self._closed or close
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_result({"decision": "deny_once", "feedback": "Turn cancelled or connection closed"})


class ServiceApprovalBackend(ApprovalBackend):
    """Policy-first approval backend for service mode."""

    def __init__(self, host: Any, bridge: RemotePermissionBridge | None, session_id: str | None) -> None:
        self._host, self._bridge, self._session_id = host, bridge, session_id

    def for_client(self, bridge: RemotePermissionBridge | None, session_id: str | None) -> ServiceApprovalBackend:
        return ServiceApprovalBackend(self._host, bridge, session_id)

    def request(self, req: ApprovalRequest) -> ApprovalOutcome:
        payload, policy = req.to_payload(), self._host.load_policy()
        effective, _ = policy_effective(policy)
        if effective and policy is not None and evaluate_request(policy, payload) == "allow":
            self._host.record_event(
                self._session_id or "*",
                "service/notice",
                {
                    "kind": "policy_allow",
                    "approval_kind": payload.get("kind", ""),
                    "summary": str(payload.get("summary", ""))[:200],
                },
            )
            return ApprovalOutcome(decision=ApprovalDecision.ALLOW_ONCE, feedback="allowed by unattended policy")
        if self._bridge is not None:
            return self._bridge.request(req)
        kind = payload.get("kind", "unknown")
        self._host.notify(
            dedup_key=f"approval:{self._session_id or 'service'}:{kind}",
            title=f"Service session needs approval: {kind}",
            body=str(payload.get("summary", ""))[:300],
        )
        return ApprovalOutcome(
            decision=ApprovalDecision.DENY_ONCE,
            feedback="No control client is attached and the action is outside the unattended policy",
        )
