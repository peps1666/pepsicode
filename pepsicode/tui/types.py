from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

TranscriptKind = Literal["user", "assistant", "progress", "thinking", "tool"]


@dataclass(slots=True)
class TranscriptEntry:
    id: int
    kind: TranscriptKind
    body: str
    toolName: str | None = None
    status: Literal["running", "success", "error"] | None = None
    collapsed: bool = False
    collapsedSummary: str | None = None
    collapsePhase: Literal[1, 2, 3] | None = None
    toolSummary: str | None = None
    callId: str | None = None
    traceId: str | None = None
    startedAt: float | None = None
    durationMs: int | None = None
    outputTokens: int | None = None


_entry_pool: list[TranscriptEntry] = []
_POOL_MAX_SIZE = 100


def _create_transcript_entry(
    id: int,
    kind: TranscriptKind,
    body: str,
    toolName: str | None = None,
    status: Literal["running", "success", "error"] | None = None,
    collapsed: bool = False,
    collapsedSummary: str | None = None,
    collapsePhase: Literal[1, 2, 3] | None = None,
    toolSummary: str | None = None,
    callId: str | None = None,
    traceId: str | None = None,
    startedAt: float | None = None,
    durationMs: int | None = None,
    outputTokens: int | None = None,
) -> TranscriptEntry:
    vals = locals()
    if _entry_pool:
        entry = _entry_pool.pop()
        for slot in TranscriptEntry.__slots__:
            setattr(entry, slot, vals[slot])
        return entry
    return TranscriptEntry(**vals)


def _recycle_transcript_entry(entry: TranscriptEntry) -> None:
    if len(_entry_pool) < _POOL_MAX_SIZE:
        _entry_pool.append(entry)
