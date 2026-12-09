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
    """Bridges synchronous approval requests to async WebSocket events.

    The agent loop runs in a worker thread and calls :meth:`request`
    synchronously.  We stash an ``asyncio.Future`` keyed by a prompt id,
    emit a ``permission/request`` event to the client, and block the worker
    thread on ``future.result()`` until the client replies with
    ``tool/approve``.

    Implements :class:`ApprovalBackend` so the server can be injected
    directly into :class:`PermissionManager` via the ``approval=`` parameter,
    without going through the legacy ``prompt`` callable.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop, emit: Any, cancellation_event: Any = None) -> None:
        self._loop = loop
        self._emit = emit  # async callable: emit(event_name, data)
        self._pending: dict[str, Future[dict[str, Any]]] = {}
        self._lock = threading.Lock()
        self._cancellation_event = cancellation_event
        self._closed = False

    def __call__(self, request: dict[str, Any]) -> dict[str, Any]:
        """Legacy callable entry point — kept for backward compatibility."""
        return self._raw_prompt(request)

    def request(self, req: ApprovalRequest) -> ApprovalOutcome:
        """Typed entry point required by :class:`ApprovalBackend`."""
        raw = self._raw_prompt(req.to_payload())
        decision_str = str(raw.get("decision", "deny_once"))
        try:
            decision = ApprovalDecision(decision_str)
        except ValueError:
            decision = ApprovalDecision.DENY_ONCE
        feedback = str(raw.get("feedback", "")).strip()
        return ApprovalOutcome(decision=decision, feedback=feedback)

    def _raw_prompt(self, request: dict[str, Any]) -> dict[str, Any]:
        """Shared synchronous implementation used by both entry points."""
        from pepsicode.execution.runtime import current_scope

        scope = current_scope()
        prompt_id = uuid.uuid4().hex[:12]
        future: Future[dict[str, Any]] = Future()
        with self._lock:
            if self._closed or (self._cancellation_event is not None and self._cancellation_event.is_set()):
                return {"decision": "deny_once"}
            self._pending[prompt_id] = future

        # Emit the permission request to the client (thread-safe schedule).
        payload = {
            "prompt_id": prompt_id,
            "kind": request.get("kind", "unknown"),
            "summary": request.get("summary", ""),
            "details": request.get("details", []),
            "scope": request.get("scope", ""),
            "choices": request.get("choices", []),
        }
        if request.get("metadata"):
            payload["metadata"] = request["metadata"]
        asyncio.run_coroutine_threadsafe(self._emit("permission/request", payload), self._loop)

        deadline = time.monotonic() + 300
        try:
            while True:
                if scope:
                    scope.check_cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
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
        """Resolve a pending permission prompt (called from async context)."""
        with self._lock:
            future = self._pending.get(prompt_id)
            if future is None or future.done():
                return False
            future.set_result(response)
        return True

    def cancel_pending(self, *, close: bool = False) -> None:
        with self._lock:
            self._closed = self._closed or close
            for future in self._pending.values():
                if not future.done():
                    future.set_result({"decision": "deny_once", "feedback": "Turn cancelled or connection closed"})


class ServiceApprovalBackend(ApprovalBackend):
    """Policy-first approval backend for service mode (M3 §19.2).

    Requests inside the *effective* unattended policy are allowed
    automatically and recorded for audit — the policy is reloaded from disk on
    every request so revocation and expiry take effect at the next
    side-effect entrance.  Everything else asks the attached control client;
    with no client attached it is denied and filed as a merged outbox
    notification — never retried silently, never surfaced as a plain model
    error.
    """

    def __init__(self, host: Any, bridge: RemotePermissionBridge | None, session_id: str | None) -> None:
        self._host = host
        self._bridge = bridge
        self._session_id = session_id

    def for_client(self, bridge: RemotePermissionBridge | None, session_id: str | None) -> ServiceApprovalBackend:
        return ServiceApprovalBackend(self._host, bridge, session_id)

    def request(self, req: ApprovalRequest) -> ApprovalOutcome:
        payload = req.to_payload()
        policy = self._host.load_policy()
        effective, _reason = policy_effective(policy)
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
        self._host.notify(
            dedup_key=f"approval:{self._session_id or 'service'}:{payload.get('kind', 'unknown')}",
            title=f"Service session needs approval: {payload.get('kind', 'unknown')}",
            body=str(payload.get("summary", ""))[:300],
        )
        return ApprovalOutcome(
            decision=ApprovalDecision.DENY_ONCE,
            feedback="No control client is attached and the action is outside the unattended policy",
        )
