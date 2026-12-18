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
    def __init__(self, path: Path):
        self.path, self._lock, self._dir_ready = path, threading.RLock(), False

    @staticmethod
    def _requires_fsync(event: str, data: dict[str, Any]) -> bool:
        if event == "tool/started":
            return bool(data.get("mutating", True))
        if event in {"recovery/pending", "tool/reconciled"} or event.endswith(("/prepared", "/committed")):
            return True
        return event == "tool/settled" and (data.get("state") == "unknown" or data.get("effect_state") == "unknown")

    def append(self, event: str, **data: Any) -> None:
        payload = json.dumps({"event": event, "time": time.time(), **data}, ensure_ascii=False, allow_nan=False) + "\n"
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
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    if line.endswith("\n") or stream.read():
                        raise ValueError("Execution journal contains a corrupt committed record") from None
                    break
        return records

    @classmethod
    def interrupted_calls(cls, path: Path) -> list[dict]:
        pending, finished_bg = {}, set()
        for r in cls.read(path):
            ev = r["event"]
            if ev == "recovery/pending":
                pending.update({c["call_id"]: c for c in r["calls"]})
            elif ev == "tool/started":
                pending[r["call_id"]] = r
            elif ev == "tool/reconciled":
                pending.pop(r["call_id"], None)
            elif ev == "background/settled" and r.get("state") == "completed":
                finished_bg.add(r["call_id"])
                pending.pop(r["call_id"], None)
            elif ev == "tool/settled":
                if (r.get("state") == "running" and r["call_id"] in finished_bg) or (
                    r.get("state") not in {"unknown", "running"} and r.get("effect_state") != "unknown"
                ):
                    pending.pop(r["call_id"], None)
        return [
            {**r, "state": "unknown", "retry": "inspect external state before retrying mutations"}
            for r in pending.values()
        ]


def execution_journal_dir(cwd: str) -> Path:
    from pepsicode import config

    digest = hashlib.sha256(os.path.normcase(str(Path(cwd).resolve())).encode("utf-8")).hexdigest()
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
        return [
            {
                "call_id": previous.get("task_id", "unreadable-journal"),
                "tool": "unreadable journal",
                "error": type(error).__name__,
            }
        ]
