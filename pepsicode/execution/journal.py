"""Durable execution records and recovery of interrupted calls."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any


class ExecutionJournal:
    """Append-before-dispatch events; an unfinished operation has an unknown outcome."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self._dir_ready = False

    @staticmethod
    def _requires_fsync(event: str, data: dict[str, Any]) -> bool:
        if event == "tool/started":
            return bool(data.get("mutating", True))
        if event in {"recovery/pending", "tool/reconciled"} or event.endswith(("/prepared", "/committed")):
            return True
        if event == "tool/settled":
            return data.get("state") == "unknown" or data.get("effect_state") == "unknown"
        return False

    def append(self, event: str, **data: Any) -> None:
        record = {"event": event, "time": time.time(), **data}
        payload = json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n"
        sync = self._requires_fsync(event, data)
        with self._lock:
            if not self._dir_ready:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._dir_ready = True
            with self.path.open("a", encoding="utf-8", newline="") as stream:
                stream.write(payload)
                stream.flush()
                if sync:
                    os.fsync(stream.fileno())

    @staticmethod
    def read(path: Path) -> list[dict]:
        records = []
        with Path(path).open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    # Only an unterminated final record can be a torn tail.
                    if line.endswith("\n") or stream.read():
                        raise ValueError("Execution journal contains a corrupt committed record") from None
                    break
                records.append(record)
        return records

    @classmethod
    def interrupted_calls(cls, path: Path) -> list[dict]:
        pending = {}
        finished_background = set()
        for record in cls.read(path):
            if record["event"] == "recovery/pending":
                pending.update({call["call_id"]: call for call in record["calls"]})
            elif record["event"] == "tool/started":
                pending[record["call_id"]] = record
            elif record["event"] == "tool/reconciled":
                pending.pop(record["call_id"], None)
            elif record["event"] == "background/settled" and record.get("state") == "completed":
                finished_background.add(record["call_id"])
                pending.pop(record["call_id"], None)
            elif record["event"] == "tool/settled":
                if record.get("state") == "running" and record["call_id"] in finished_background:
                    pending.pop(record["call_id"], None)
                if record.get("state") not in {"unknown", "running"} and record.get("effect_state") != "unknown":
                    pending.pop(record["call_id"], None)
        return [
            {**record, "state": "unknown", "retry": "inspect external state before retrying mutations"}
            for record in pending.values()
        ]


def execution_journal_dir(cwd: str) -> Path:
    """Keep per-workspace journals outside the user's project tree."""
    from pepsicode import config

    workspace = os.path.normcase(str(Path(cwd).resolve()))
    digest = hashlib.sha256(workspace.encode("utf-8")).hexdigest()
    return (config.PEPSI_CODE_DIR / "executions" / digest).resolve()


def recover_execution_calls(cwd, previous):
    if not isinstance(previous, dict) or not previous.get("journal"):
        return []
    path = Path(previous["journal"]).resolve()
    reserved = (Path(cwd) / ".pepsi-code" / "executions").resolve()
    if path.parent not in {reserved, execution_journal_dir(cwd)} or path.suffix != ".jsonl":
        raise ValueError("Recovery journal must belong to this workspace's execution directory")
    try:
        return ExecutionJournal.interrupted_calls(path)
    except (OSError, ValueError, KeyError, TypeError) as error:
        # A missing/corrupt audit trail cannot prove that effects did not run.
        return [
            {
                "call_id": previous.get("task_id", "unreadable-journal"),
                "tool": "unreadable journal",
                "error": type(error).__name__,
            }
        ]
