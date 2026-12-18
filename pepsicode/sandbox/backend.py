from __future__ import annotations

from abc import ABC, abstractmethod

from pepsicode.sandbox.types import ConfinedArgs, SandboxPolicy


class SandboxBackend(ABC):
    @abstractmethod
    def confine(self, argv: list[str], policy: SandboxPolicy) -> ConfinedArgs:
        raise NotImplementedError


class SandboxUnavailableError(RuntimeError):
    """Raised when the requested sandbox mode cannot be enforced."""
