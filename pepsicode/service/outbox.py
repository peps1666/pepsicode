"""Durable notification outbox for low-disturbance human delivery."""

from __future__ import annotations

import json
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path

from pepsicode.atomic_io import atomic_write_json

OUTBOX_VERSION, MAX_ITEMS = 1, 512


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class NotificationOutbox:
    def __init__(self, path: Path) -> None:
        self._path, self._lock, self._items = Path(path), threading.Lock(), []
        self._load()

    def _load(self) -> None:
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if (
            isinstance(payload, dict)
            and payload.get("version") == OUTBOX_VERSION
            and isinstance(payload.get("items"), list)
        ):
            self._items = [i for i in payload["items"] if isinstance(i, dict)]

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(
            self._path, {"version": OUTBOX_VERSION, "items": self._items}, trailing_newline=False, fsync=True
        )

    def enqueue(self, *, dedup_key: str, title: str, body: str = "") -> dict:
        if not dedup_key or not isinstance(dedup_key, str):
            raise ValueError("dedup_key must be a non-empty string")
        with self._lock:
            for item in self._items:
                if item.get("dedup_key") == dedup_key:
                    item.update(title=title, body=body, updated_at=_now())
                    self._save()
                    return item
            now = _now()
            item = {
                "id": uuid.uuid4().hex[:16],
                "sequence": (self._items[-1]["sequence"] + 1) if self._items else 1,
                "dedup_key": dedup_key,
                "title": title,
                "body": body,
                "status": "pending",
                "created_at": now,
                "updated_at": now,
            }
            self._items.append(item)
            if len(self._items) > MAX_ITEMS:
                self._items = self._items[-MAX_ITEMS:]
                self._renumber()
            self._save()
            return item

    def _renumber(self) -> None:
        for idx, item in enumerate(self._items, start=1):
            item["sequence"] = idx

    def fetch_after(self, cursor: int, *, limit: int = 100) -> tuple[list[dict], int]:
        cursor = cursor if isinstance(cursor, int) and cursor >= 0 else 0
        with self._lock:
            items = [i for i in self._items if i["sequence"] > cursor][:limit]
            return items, (items[-1]["sequence"] if items else cursor)

    def mark_status(self, item_id: str, status: str) -> dict | None:
        if status not in {"pending", "uncertain"}:
            raise ValueError("status must be pending or uncertain")
        with self._lock:
            for item in self._items:
                if item.get("id") == item_id:
                    item["status"], item["updated_at"] = status, _now()
                    self._save()
                    return item
        return None

    def discard(self, item_id: str) -> bool:
        with self._lock:
            before = len(self._items)
            self._items = [i for i in self._items if i.get("id") != item_id]
            if len(self._items) != before:
                self._renumber()
                self._save()
                return True
            return False

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "total": len(self._items),
                "pending": sum(1 for i in self._items if i["status"] == "pending"),
                "uncertain": sum(1 for i in self._items if i["status"] == "uncertain"),
            }
