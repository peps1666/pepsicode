"""Service host: owns resident sessions, policy checkpoints and health."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import asdict
from typing import Any

from pepsicode.core.session import list_sessions, load_session
from pepsicode.service import state as service_state
from pepsicode.service.connectors.base import SEEN_IDS_LIMIT, Connector, ConnectorManager, ExternalEvent, filter_allowed
from pepsicode.service.connectors.github import build_github_connector
from pepsicode.service.events import EventJournal, EventLogError
from pepsicode.service.outbox import NotificationOutbox
from pepsicode.service.policy import load_policy, policy_effective

HEALTH_VERSION = 1


class ServiceHost:
    """Stateful core of the resident service for one workspace."""

    def __init__(self, workspace: str, runtime: dict, *, token: str, port: int, generation: str) -> None:
        self.workspace, self.runtime, self.token, self.port, self.generation = (
            str(workspace),
            runtime or {},
            token,
            int(port),
            generation,
        )
        self.execution_mode = "service"
        self._session_lock, self._sessions, self._attachments = threading.Lock(), {}, {}
        self._storage_error: str | None = None
        self._shutdown_requested, self._started_at = threading.Event(), time.time()
        base = service_state.service_dir(self.workspace)
        self._external_path, self._external_lock = base / "external-events.json", threading.RLock()
        self.journal, self.outbox = EventJournal(base / "events"), NotificationOutbox(base / "outbox.json")
        github = build_github_connector(((self.runtime.get("service") or {}).get("connectors") or {}).get("github", {}))
        connectors: list[Connector] = [github] if github is not None else []
        self.connectors = ConnectorManager(base, connectors)

    def register_session(self, session_id: str, session: Any) -> None:
        with self._session_lock:
            self._sessions[session_id] = session
            self._attachments.setdefault(session_id, 0)

    def get_session(self, session_id: str) -> Any | None:
        with self._session_lock:
            return self._sessions.get(session_id)

    def attached(self, session_id: str) -> int:
        with self._session_lock:
            return self._attachments.get(session_id, 0)

    def attach(self, session_id: str) -> None:
        with self._session_lock:
            self._attachments[session_id] = self._attachments.get(session_id, 0) + 1

    def detach(self, session_id: str) -> int:
        with self._session_lock:
            self._attachments[session_id] = max(0, self._attachments.get(session_id, 0) - 1)
            return self._attachments[session_id]

    def resident_session_ids(self) -> list[str]:
        with self._session_lock:
            return list(self._sessions)

    def drop_session(self, session_id: str) -> None:
        with self._session_lock:
            self._sessions.pop(session_id, None)
            self._attachments.pop(session_id, None)

    def load_policy(self) -> dict | None:
        try:
            return load_policy(self.workspace)
        except Exception:  # noqa: BLE001
            return None

    def policy_effective(self) -> tuple[dict | None, bool, str]:
        policy = self.load_policy()
        return policy, *policy_effective(policy)

    def record_event(self, session_id: str, event_name: str, data: dict) -> None:
        try:
            self.journal.for_session(session_id).append(event_name, data)
            self._storage_error = None
        except EventLogError as error:
            self._storage_error = str(error)

    def storage_ok(self) -> bool:
        return self._storage_error is None

    def notify(self, *, dedup_key: str, title: str, body: str = "") -> dict:
        item = self.outbox.enqueue(dedup_key=dedup_key, title=title, body=body)
        self.record_event(
            "_service", "notification", {"id": item["id"], "dedup_key": dedup_key, "title": title, "body": body}
        )
        return item

    def deliver_external_events(self, events: list[ExternalEvent], allowed_repositories: list[str]) -> dict:
        kept, dropped = filter_allowed(events, allowed_repositories)
        delivered = held = 0
        sessions = {
            sid: s.session_data
            for sid in self.resident_session_ids()
            if (s := self.get_session(sid)) is not None and s.session_data is not None
        }
        for meta in list_sessions(workspace=self.workspace) if kept else ():
            if meta.session_id not in sessions and (data := load_session(meta.session_id)) is not None:
                sessions[meta.session_id] = data
        with self._external_lock:
            stored = service_state._read_json(self._external_path) or {"seen": [], "heads": {}, "pending": {}}
            for event in kept:
                if event.external_id in stored["seen"]:
                    continue
                key, version = (
                    f"{event.repository.lower()}#{event.payload.get('pr')}",
                    event.payload.get("pr_updated_at", ""),
                )
                if event.head_sha:
                    known = stored["heads"].get(key)
                    if known and known["head"] != event.head_sha and version <= known["version"]:
                        continue
                    if not known or version > known["version"]:
                        stored["heads"][key] = {"head": event.head_sha, "version": version}
                targets = [sid for sid, data in sessions.items() if self._owns_external_event(data, event)]
                if not targets:
                    self.notify(dedup_key=f"external:{event.external_id}", title=event.title, body=event.body[:500])
                for sid in targets:
                    stored["pending"].setdefault(sid, {})[event.external_id] = asdict(event)
                stored["seen"] = [*stored["seen"], event.external_id][-SEEN_IDS_LIMIT:]
                service_state.atomic_write_json(self._external_path, stored)
                for sid in targets:
                    if count := self.flush_pending_external(sid):
                        delivered += count
                    else:
                        held += 1
                        self.notify(dedup_key=f"external:{event.external_id}", title=event.title, body=event.body[:500])
                if targets:
                    stored = service_state._read_json(self._external_path) or {"seen": [], "heads": {}, "pending": {}}
        if dropped:
            self.notify(
                dedup_key="external:dropped", title=f"{dropped} external events rejected (source outside the allowlist)"
            )
        return {"delivered": delivered, "held": held, "dropped": dropped}

    @staticmethod
    def _owns_external_event(data, event: ExternalEvent) -> bool:
        with data._tree_lock:
            ctrl = data.task_control
            task_id = (ctrl.get("task") or {}).get("id")
            deliveries = (ctrl.get("orchestration") or {}).get("deliveries", {}).values()
            return any(
                r["kind"] == "pull_request"
                and r["task_id"] == task_id
                and r["target"]["repository"].lower() == event.repository.lower()
                and r["external_refs"].get("pr_number") == event.payload.get("pr")
                and event.payload.get("pr") is not None
                and (not r.get("head_sha") or not event.head_sha or r.get("head_sha") == event.head_sha)
                for r in deliveries
            )

    def flush_pending_external(self, session_id: str) -> int:
        with self._external_lock:
            session, stored = self.get_session(session_id), service_state._read_json(self._external_path)
            if not session or not session.session_data or not stored or not session.input_queue.accepting:
                return 0
            pending, delivered = stored["pending"].get(session_id, {}), 0
            for ext_id, payload in list(pending.items()):
                ev = ExternalEvent(**payload)
                head = stored["heads"].get(f"{ev.repository.lower()}#{ev.payload.get('pr')}")
                if (head and ev.head_sha and ev.head_sha != head["head"]) or not self._owns_external_event(
                    session.session_data, ev
                ):
                    pending.pop(ext_id)
                    continue
                try:
                    session.input_queue.enqueue(
                        f"[{ev.kind}] {ev.title}\n{ev.body}".strip(), external_id=f"external:{ext_id}"
                    )
                    delivered += 1
                except ValueError:
                    break
                pending.pop(ext_id)
            if session_id in stored["pending"]:
                if not pending:
                    stored["pending"].pop(session_id)
                service_state.atomic_write_json(self._external_path, stored)
            return delivered

    def health_snapshot(self) -> dict:
        queue = {"sessions": 0, "queued_effects": 0, "active_effects": 0, "waiting_user": 0}
        workers = {"attempts": 0, "crashes": 0}
        state_map = {"queued": "queued_effects", "active": "active_effects", "waiting_user": "waiting_user"}
        for sid in self.resident_session_ids():
            if (data := getattr(self.get_session(sid), "session_data", None)) is None:
                continue
            queue["sessions"] += 1
            for row in (data.task_control.get("orchestration") or {}).get("work") or []:
                if key := state_map.get(row.get("state")):
                    queue[key] += 1
                if row.get("state") == "failed":
                    workers["crashes"] += 1
                workers["attempts"] += 1
        rt = self.runtime or {}
        conn_health = self.connectors.health()
        components: dict[str, Any] = {
            "storage": {"ok": self.storage_ok(), "error": self._storage_error},
            "queue": queue,
            "model": {
                "ok": bool(rt.get("model") or rt.get("apiKey") or rt.get("authToken")),
                "model": rt.get("model", ""),
                "mock": (rt.get("model") or "") == "mock",
            },
            "workers": workers,
            "connectors": {"ok": all(i.get("last_error") is None for i in conn_health), "connectors": conn_health},
            "notifications": {"ok": True, **self.outbox.snapshot()},
        }
        return {
            "version": HEALTH_VERSION,
            "generation": self.generation,
            "execution_mode": self.execution_mode,
            "workspace": self.workspace,
            "uptime_seconds": int(time.time() - self._started_at),
            "healthy": all(c.get("ok", True) for c in components.values() if isinstance(c, dict)),
            "components": components,
        }

    def write_health(self) -> None:
        try:
            service_state.write_health(self.workspace, self.health_snapshot())
        except Exception as error:
            logging.getLogger(__name__).debug(
                "Service health snapshot could not be persisted (%s)", type(error).__name__
            )

    def rotate_token(self, new_token: str) -> dict:
        if not isinstance(new_token, str) or len(new_token.strip()) < 16:
            raise ValueError("Service token must be at least 16 characters")
        from pepsicode.service.cli import _write_token_file

        self.token = new_token.strip()
        _write_token_file(self.workspace, self.token)
        service_state.write_running_state(
            self.workspace,
            port=self.port,
            token=self.token,
            execution_mode=self.execution_mode,
            generation=self.generation,
        )
        fp = service_state.token_fingerprint(self.token)
        self.record_event("_service", "service/notice", {"kind": "token_rotated", "token_fingerprint": fp})
        return {"rotated": True, "generation": self.generation, "token_fingerprint": fp}

    def request_shutdown(self, *, reason: str = "shutdown") -> None:
        self._shutdown_requested.set()
        service_state.mark_manual_stop(self.workspace, reason=reason)

    @property
    def shutdown_requested(self) -> bool:
        return self._shutdown_requested.is_set()
