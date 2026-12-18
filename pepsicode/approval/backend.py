from __future__ import annotations

from abc import ABC, abstractmethod

from pepsicode.approval.types import ApprovalOutcome, ApprovalRequest


class ApprovalBackend(ABC):
    @abstractmethod
    def request(self, req: ApprovalRequest) -> ApprovalOutcome:
        raise NotImplementedError
