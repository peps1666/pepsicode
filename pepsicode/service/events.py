"""Per-session durable event journal with cursor replay."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path

MAX_FILE_ENTRIES, MAX_BATCH = 5000, 200
JOURNALED_EVENTS = frozenset(
    {
        "message/end",
        "turn/end",
        "permission/request",
        "permission/withdrawn",
        "verification/update",
        "input/queue",
        "cost/update",
        "agent/notice",
        "notification",
        "service/notice",
    }
)


class EventLogError(RuntimeError):
    """A journaled event could not be durably appended."""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class SessionEventLog:
    def __init__(self, directory: Path, session_id: str) -> None:
        self._path = Path(directory) / f"{session_id}.jsonl"
        self._lock = threading.Lock()
        self._sequence = self._scan_last_sequence()

    @property
    def path(self) -> Path:
        return self._path

    def _scan_last_sequence(self) -> int:
        if not self._path.exists():
            return 0
        try:
            lines = self._path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return 0
        last = 0
        for line in lines:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict) and isinstance(entry.get("sequence"), int):
                last = max(last, entry["sequence"])
        return last

    @property
    def latest_cursor(self) -> int:
        with self._lock:
            return self._sequence

    def append(self, event_name: str, data: dict) -> int:
        if not isinstance(data, dict):
            raise TypeError("event data must be a dict")
        with self._lock:
            seq = self._sequence + 1
            line = json.dumps(
                {"sequence": seq, "event": event_name, "data": data, "ts": _now()}, ensure_ascii=False, default=str
            )
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with open(self._path, "a", encoding="utf-8") as stream:
                    stream.write(line + "\n")
                    stream.flush()
            except OSError as error:
                raise EventLogError(f"event journal write failed: {error}") from error
            self._sequence = seq
            self._compact_if_needed()
        return seq

    def _compact_if_needed(self) -> None:
        try:
            with open(self._path, encoding="utf-8", errors="replace") as stream:
                lines = stream.readlines()
        except OSError:
            return
        if len(lines) <= MAX_FILE_ENTRIES:
            return
        tmp = self._path.with_suffix(".tmp")
        try:
            tmp.write_text("".join(ln for ln in lines[-MAX_FILE_ENTRIES // 2 :] if ln.strip()), encoding="utf-8")
            tmp.replace(self._path)
        except OSError:
            tmp.unlink(missing_ok=True)

    def read_from(self, cursor: int, *, limit: int = MAX_BATCH) -> tuple[list[dict], int]:
        cursor = cursor if isinstance(cursor, int) and cursor >= 0 else 0
        with self._lock:
            try:
                lines = self._path.read_text(encoding="utf-8", errors="replace").splitlines()
            except FileNotFoundError:
                return [], self._sequence
            except OSError as error:
                raise EventLogError(f"event journal read failed: {error}") from error
        events: list[dict] = []
        for line in lines:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict) and entry.get("sequence", 0) > cursor:
                events.append(entry)
                if len(events) >= limit:
                    break
        return events, (events[-1]["sequence"] if events else cursor)


class EventJournal:
    def __init__(self, directory: Path) -> None:
        self._directory, self._logs, self._lock = Path(directory), {}, threading.Lock()

    def for_session(self, session_id: str) -> SessionEventLog:
        with self._lock:
            if (log := self._logs.get(session_id)) is None:
                log = self._logs[session_id] = SessionEventLog(self._directory, session_id)
            return log
