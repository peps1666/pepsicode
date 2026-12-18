from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ApprovalKind(str, Enum):
    PATH = "path"
    COMMAND = "command"
    EDIT = "edit"
    PLAN = "plan"
    MCP = "mcp"


class ApprovalDecision(str, Enum):
    ALLOW_ONCE = "allow_once"
    ALLOW_TASK = "allow_task"
    ALLOW_ALWAYS = "allow_always"
    ALLOW_TURN = "allow_turn"
    ALLOW_ALL_TURN = "allow_all_turn"
    DENY_ONCE = "deny_once"
    DENY_ALWAYS = "deny_always"
    DENY_WITH_FEEDBACK = "deny_with_feedback"
    UNAVAILABLE = "unavailable"
    CANCELLED = "cancelled"

    def is_allowed(self) -> bool:
        return self.value.startswith("allow")

    def is_denied(self) -> bool:
        return self.value.startswith("deny")

    def is_persistent(self) -> bool:
        return self in (ApprovalDecision.ALLOW_ALWAYS, ApprovalDecision.DENY_ALWAYS)


@dataclass(frozen=True)
class ApprovalRequest:
    kind: ApprovalKind
    summary: str
    details: list[str]
    scope: str
    choices: list[dict[str, Any]]
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": self.kind.value,
            "summary": self.summary,
            "details": list(self.details),
            "scope": self.scope,
            "choices": list(self.choices),
        }
        if self.metadata:
            payload["metadata"] = dict(self.metadata)
        return payload


@dataclass(frozen=True)
class ApprovalOutcome:
    decision: ApprovalDecision
    feedback: str = ""

    @property
    def is_allowed(self) -> bool:
        return self.decision.is_allowed()

    @property
    def is_denied(self) -> bool:
        return self.decision.is_denied()

    @property
    def is_unavailable(self) -> bool:
        return self.decision in (ApprovalDecision.UNAVAILABLE, ApprovalDecision.CANCELLED)

    @property
    def is_persistent(self) -> bool:
        return self.decision.is_persistent()

    def denial_message(self, *, scope: str = "") -> str:
        if not self.is_denied and not self.is_unavailable:
            return ""
        base = "Approval required but no interactive prompt is available" if self.is_unavailable else "Denied"
        if scope:
            base = f"{base}: {scope}"
        return f"{base}\nUser guidance: {self.feedback}" if self.feedback else base
