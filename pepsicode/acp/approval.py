"""ACP ``session/request_permission`` approval backend."""

from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import CancelledError, Future
from typing import Any

from pepsicode.acp.transport import StdioJsonRpcTransport
from pepsicode.approval import ApprovalBackend, ApprovalDecision, ApprovalKind, ApprovalOutcome, ApprovalRequest
from pepsicode.cancellation import TurnCancelledError
from pepsicode.execution.scope import current_scope, current_tool_context
from pepsicode.logging_config import get_logger

logger = get_logger("acp")

_APPROVAL_TIMEOUT_SECONDS = 300.0
_POLL_INTERVAL_SECONDS = 0.05

_APPROVAL_KIND_TO_ACP_TOOL_KIND: dict[ApprovalKind, str] = {
    ApprovalKind.PATH: "edit",
    ApprovalKind.EDIT: "edit",
    ApprovalKind.COMMAND: "execute",
    ApprovalKind.PLAN: "think",
    ApprovalKind.MCP: "other",
}

_DECISION_TO_ACP_OPTION_KIND: dict[str, str] = {
    ApprovalDecision.ALLOW_ONCE.value: "allow_once",
    ApprovalDecision.ALLOW_TASK.value: "allow_always",
    ApprovalDecision.ALLOW_TURN.value: "allow_always",
    ApprovalDecision.ALLOW_ALL_TURN.value: "allow_always",
    ApprovalDecision.ALLOW_ALWAYS.value: "allow_always",
    ApprovalDecision.DENY_ONCE.value: "reject_once",
    ApprovalDecision.DENY_WITH_FEEDBACK.value: "reject_once",
    ApprovalDecision.DENY_ALWAYS.value: "reject_always",
}

_DEFAULT_CHOICES: tuple[dict[str, str], ...] = (
    {"decision": ApprovalDecision.ALLOW_ONCE.value, "label": "Allow once"},
    {"decision": ApprovalDecision.DENY_ONCE.value, "label": "Reject"},
)


def _build_acp_options(req: ApprovalRequest) -> tuple[list[dict[str, str]], dict[str, ApprovalDecision]]:
    """Map PepsiCode approval choices into ACP ``PermissionOption`` objects.

    ``optionId`` preserves the exact PepsiCode decision value so scoped grants
    like ``allow_task`` never widen into ``allow_always``.
    """
    raw_choices = req.choices or list(_DEFAULT_CHOICES)
    options: list[dict[str, str]] = []
    option_map: dict[str, ApprovalDecision] = {}
    seen_ids: set[str] = set()

    for choice in raw_choices:
        decision_str = str(choice.get("decision", "")).strip()
        if not decision_str or decision_str in seen_ids:
            continue
        try:
            decision = ApprovalDecision(decision_str)
        except ValueError:
            continue
        if decision in (ApprovalDecision.UNAVAILABLE, ApprovalDecision.CANCELLED):
            continue
        option_kind = _DECISION_TO_ACP_OPTION_KIND.get(decision.value, "reject_once")
        label = str(choice.get("label") or decision.value.replace("_", " ").title()).strip()
        seen_ids.add(decision.value)
        option_map[decision.value] = decision
        options.append(
            {
                "optionId": decision.value,
                "name": label,
                "kind": option_kind,
            }
        )

    if not options:
        return _build_acp_options(
            ApprovalRequest(
                kind=req.kind,
                summary=req.summary,
                details=req.details,
                scope=req.scope,
                choices=list(_DEFAULT_CHOICES),
            )
        )
    return options, option_map


def _parse_permission_response(result: dict[str, Any], option_map: dict[str, ApprovalDecision]) -> ApprovalOutcome:
    """Parse an ACP ``RequestPermissionResponse`` fail-closed."""
    outcome_obj: Any = result.get("outcome")
    if isinstance(outcome_obj, dict):
        outcome_kind = str(outcome_obj.get("outcome", "")).strip()
        option_id = outcome_obj.get("optionId")
    else:
        # Defensive fallback for clients that flatten outcome fields at top level.
        outcome_kind = str(outcome_obj or "").strip()
        option_id = result.get("optionId")

    if outcome_kind == "cancelled":
        return ApprovalOutcome(ApprovalDecision.CANCELLED)

    if outcome_kind == "selected" and isinstance(option_id, str):
        decision = option_map.get(option_id)
        if decision is not None:
            return ApprovalOutcome(decision=decision)

    return ApprovalOutcome(ApprovalDecision.UNAVAILABLE)


def _is_cancelled(cancel_event: threading.Event | None, scope: Any) -> bool:
    if cancel_event is not None and cancel_event.is_set():
        return True
    if scope is not None:
        try:
            scope.check_cancelled()
        except TurnCancelledError:
            return True
    return False


class AcpApprovalBackend(ApprovalBackend):
    """Bridges synchronous PepsiCode approval requests to ACP ``session/request_permission``.

    Follows the same fail-closed contract as :class:`RemotePermissionBridge`:
    disconnects, timeouts, invalid responses, and cancellations never grant access.
    """

    include_edit_diff_texts = True

    def __init__(
        self,
        transport: StdioJsonRpcTransport,
        session_id: str,
        *,
        cancellation_event: threading.Event | None = None,
        timeout_seconds: float = _APPROVAL_TIMEOUT_SECONDS,
    ) -> None:
        self._transport = transport
        self._session_id = session_id
        self._cancellation_event = cancellation_event
        self._timeout_seconds = timeout_seconds
        self._lock = threading.Lock()
        self._active_requests: dict[str, Future[dict[str, Any]]] = {}
        self._closed = False

    def set_cancellation_event(self, event: threading.Event | None) -> None:
        with self._lock:
            self._cancellation_event = event

    def cancel_pending(self) -> None:
        """Cancel all in-flight approval prompts (e.g. on ``session/cancel``)."""
        with self._lock:
            pending = list(self._active_requests.items())
            self._active_requests.clear()
        for req_id, future in pending:
            self._transport.cancel_outbound_request(req_id)
            if not future.done():
                future.cancel()

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self.cancel_pending()

    def request(self, req: ApprovalRequest) -> ApprovalOutcome:
        scope = current_scope()
        with self._lock:
            cancel_event = self._cancellation_event
            if self._closed or self._transport.closed:
                return ApprovalOutcome(ApprovalDecision.UNAVAILABLE)
        if _is_cancelled(cancel_event, scope):
            return ApprovalOutcome(ApprovalDecision.CANCELLED)

        options, option_map = _build_acp_options(req)
        tool_ctx = current_tool_context()
        tool_call_id = str(getattr(tool_ctx, "tool_use_id", "") or "").strip() or f"perm_{uuid.uuid4().hex[:12]}"

        raw_metadata = {k: v for k, v in req.metadata.items() if k not in {"old_text", "new_text"}}
        tool_call_payload: dict[str, Any] = {
            "toolCallId": tool_call_id,
            "title": req.summary or f"Approve {req.kind.value}",
            "kind": _APPROVAL_KIND_TO_ACP_TOOL_KIND.get(req.kind, "other"),
            "status": "pending",
            "rawInput": raw_metadata if raw_metadata else {"scope": req.scope, "details": list(req.details)},
        }
        target_path = req.metadata.get("target")
        if isinstance(target_path, str) and target_path:
            tool_call_payload["locations"] = [{"path": target_path}]
        if (
            req.kind == ApprovalKind.EDIT
            and isinstance(target_path, str)
            and isinstance(req.metadata.get("new_text"), str)
        ):
            tool_call_payload["content"] = [
                {
                    "type": "diff",
                    "path": target_path,
                    "oldText": req.metadata.get("old_text"),
                    "newText": req.metadata["new_text"],
                }
            ]
        elif req.details:
            tool_call_payload["content"] = [
                {
                    "type": "content",
                    "content": {
                        "type": "text",
                        "text": "\n".join(req.details),
                    },
                }
            ]

        params: dict[str, Any] = {
            "sessionId": self._session_id,
            "toolCall": tool_call_payload,
            "options": options,
        }

        req_id, future = self._transport.start_request("session/request_permission", params)
        if not req_id:
            return ApprovalOutcome(ApprovalDecision.UNAVAILABLE)

        with self._lock:
            if self._closed:
                self._transport.cancel_outbound_request(req_id)
                return ApprovalOutcome(ApprovalDecision.UNAVAILABLE)
            self._active_requests[req_id] = future

        deadline = time.monotonic() + self._timeout_seconds
        try:
            while True:
                if _is_cancelled(cancel_event, scope):
                    return ApprovalOutcome(ApprovalDecision.CANCELLED)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    logger.warning("ACP permission prompt %s timed out after %.0fs", req_id, self._timeout_seconds)
                    return ApprovalOutcome(ApprovalDecision.UNAVAILABLE)
                try:
                    result = future.result(timeout=min(_POLL_INTERVAL_SECONDS, remaining))
                except TimeoutError:
                    continue
                return _parse_permission_response(result, option_map)
        except CancelledError:
            return ApprovalOutcome(ApprovalDecision.CANCELLED)
        except Exception as error:  # noqa: BLE001 - fail closed on transport or protocol errors
            logger.warning("ACP permission request %s failed: %s", req_id, error)
            return ApprovalOutcome(ApprovalDecision.UNAVAILABLE)
        finally:
            with self._lock:
                self._active_requests.pop(req_id, None)
            self._transport.cancel_outbound_request(req_id)
