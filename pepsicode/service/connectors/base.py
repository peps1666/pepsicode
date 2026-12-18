"""External event connectors."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from pepsicode.atomic_io import atomic_write_json

SEEN_IDS_LIMIT = 2048


@dataclass(frozen=True)
class ExternalEvent:
    external_id: str
    kind: str
    repository: str
    title: str
    body: str
    head_sha: str | None = None
    payload: dict = field(default_factory=dict)


class ConnectorError(RuntimeError):
    """A poll failed; the manager records it and backs off."""


class Connector:
    name: str = "connector"

    def poll(self) -> list[ExternalEvent]:
        raise NotImplementedError

    def health(self) -> dict:
        return {"name": self.name, "enabled": True}


class ConnectorManager:
    def __init__(self, state_dir: Path, connectors: list[Connector]) -> None:
        self._state_dir = Path(state_dir)
        self._connectors = [c for c in connectors if c is not None]
        self._lock = threading.Lock()
        self._seen: dict[str, set[str]] = {c.name: self._load_seen(c.name) for c in self._connectors}
        self._last_poll: dict[str, float] = {}
        self._backoff: dict[str, float] = {}
        self._last_error: dict[str, str] = {}

    def _state_path(self, name: str) -> Path:
        return self._state_dir / f"connector-{name}.json"

    def _load_seen(self, name: str) -> set[str]:
        try:
            payload = json.loads(self._state_path(name).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return set()
        seen = payload.get("seen") if isinstance(payload, dict) else None
        return {str(i) for i in seen} if isinstance(seen, list) else set()

    def _persist_seen(self, name: str) -> None:
        path = self._state_path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            atomic_write_json(
                path,
                {"version": 1, "seen": sorted(self._seen.get(name, set()))[-SEEN_IDS_LIMIT:]},
                indent=None,
                trailing_newline=False,
                fsync=True,
            )
        except OSError:
            pass

    def due(self, name: str, interval: float) -> bool:
        return time.monotonic() - self._last_poll.get(name, 0.0) >= max(interval, self._backoff.get(name, 0.0))

    def poll_once(self, *, commit=None) -> list[ExternalEvent]:
        fresh: list[ExternalEvent] = []
        with self._lock:
            for c in self._connectors:
                self._last_poll[c.name] = time.monotonic()
                try:
                    events = c.poll()
                except Exception as error:  # noqa: BLE001
                    self._last_error[c.name] = str(error)[:300]
                    self._backoff[c.name] = min(600.0, max(5.0, self._backoff.get(c.name, 5.0) * 2))
                    continue
                self._last_error.pop(c.name, None)
                self._backoff.pop(c.name, None)
                seen = self._seen[c.name]
                if new_events := {e.external_id: e for e in events if e.external_id not in seen}:
                    if commit is not None:
                        commit(list(new_events.values()))
                    fresh.extend(new_events.values())
                    self._seen[c.name] = set([*sorted(seen), *new_events][-SEEN_IDS_LIMIT:])
                    self._persist_seen(c.name)
        return fresh

    def health(self) -> list[dict]:
        with self._lock:
            return [
                {
                    "name": c.name,
                    "last_error": self._last_error.get(c.name),
                    "backoff_seconds": self._backoff.get(c.name),
                    **c.health(),
                }
                for c in self._connectors
            ]


def filter_allowed(events: list[ExternalEvent], allowed_repositories: list[str]) -> tuple[list[ExternalEvent], int]:
    allowed = {i.strip().lower() for i in allowed_repositories if i.strip()}
    kept = [e for e in events if e.repository.lower() in allowed]
    return kept, len(events) - len(kept)
