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


# TranscriptEntry 对象池，减少频繁创建和 GC 压力
# Placed after the class definition so that runtime references resolve correctly.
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
) -> TranscriptEntry:
    """创建 TranscriptEntry，使用对象池减少 GC 压力"""
    if _entry_pool:
        entry = _entry_pool.pop()
        entry.id = id
        entry.kind = kind
        entry.body = body
        entry.toolName = toolName
        entry.status = status
        entry.collapsed = collapsed
        entry.collapsedSummary = collapsedSummary
        entry.collapsePhase = collapsePhase
        entry.toolSummary = toolSummary
        entry.callId = callId
        entry.traceId = traceId
        return entry
    else:
        return TranscriptEntry(
            id=id,
            kind=kind,
            body=body,
            toolName=toolName,
            status=status,
            collapsed=collapsed,
            collapsedSummary=collapsedSummary,
            collapsePhase=collapsePhase,
            toolSummary=toolSummary,
            callId=callId,
            traceId=traceId,
        )


def _recycle_transcript_entry(entry: TranscriptEntry) -> None:
    """回收 TranscriptEntry 到对象池"""
    if len(_entry_pool) < _POOL_MAX_SIZE:
        _entry_pool.append(entry)
