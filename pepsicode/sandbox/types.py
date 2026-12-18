from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class SandboxMode(str, Enum):
    READ_ONLY = "read-only"
    WORKSPACE_WRITE = "workspace-write"
    DANGER_FULL_ACCESS = "danger-full-access"


@dataclass(frozen=True)
class SandboxPolicy:
    mode: SandboxMode
    workspace_root: str
    extra_allowed_dirs: set[str] = field(default_factory=set)
    cwd: str | None = None


@dataclass(frozen=True)
class ConfinedArgs:
    argv: list[str]
    enforcement: str = "none"
    denial_signatures: list[str] = field(default_factory=list)
