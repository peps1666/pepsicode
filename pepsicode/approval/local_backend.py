from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pepsicode.approval.backend import ApprovalBackend
from pepsicode.approval.types import ApprovalDecision, ApprovalOutcome, ApprovalRequest

PromptHandler = Callable[[dict[str, Any]], dict[str, Any]]


class LocalApprovalBackend(ApprovalBackend):
    def __init__(self, prompt: PromptHandler | None) -> None:
        self._prompt = prompt

    @property
    def prompt(self) -> PromptHandler | None:
        return self._prompt

    @prompt.setter
    def prompt(self, value: PromptHandler | None) -> None:
        self._prompt = value

    def request(self, req: ApprovalRequest) -> ApprovalOutcome:
        if self._prompt is None:
            return ApprovalOutcome(decision=ApprovalDecision.UNAVAILABLE)
        raw = self._prompt(req.to_payload())
        if not isinstance(raw, dict):
            return ApprovalOutcome(decision=ApprovalDecision.DENY_ONCE)
        try:
            decision = ApprovalDecision(str(raw.get("decision", "deny_once")))
        except ValueError:
            decision = ApprovalDecision.DENY_ONCE
        return ApprovalOutcome(decision=decision, feedback=str(raw.get("feedback", "")).strip())
