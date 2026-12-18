"""Session ownership, attachment and background tasks for the WebSocket service."""

from __future__ import annotations

import asyncio
import time
from typing import Any, cast

from pepsicode.core.session import SessionData, list_sessions, load_session, normalize_workspace, same_workspace
from pepsicode.core.session_tree import record_messages
from pepsicode.core.verification import restore_verification_state
from pepsicode.llm.mock_model import MockModelAdapter
from pepsicode.logging_config import get_logger
from pepsicode.server.session_runtime import ClientSession, RemotePermissionBridge, ServiceApprovalBackend, app_attr
from pepsicode.service.events import JOURNALED_EVENTS
from pepsicode.types import ChatMessage

logger = get_logger("server")


class ServiceLifecycle:
    @property
    def service_mode(self) -> bool:
        return self.service_host is not None

    def _require_service_host(self) -> Any:
        if self.service_host is None:
            raise ValueError("Service mode is not active")
        return self.service_host

    async def _close_session(self, session: ClientSession, bridge: RemotePermissionBridge) -> None:
        session._closing = True
        session._cancellation_event.set()
        bridge.cancel_pending(close=True)
        if session._close_task is None:

            async def drain():
                try:
                    if session._background_tasks:
                        await asyncio.gather(*list(session._background_tasks), return_exceptions=True)
                finally:
                    try:
                        while session._worker_active.is_set():
                            await asyncio.sleep(0.02)
                        await asyncio.to_thread(session.dispose)
                    except Exception as error:  # noqa: BLE001
                        logger.warning("Session resource cleanup failed: %s", error)
                    self._sessions.discard(session)

            session._close_task = asyncio.create_task(drain())
        try:
            await asyncio.wait_for(asyncio.shield(session._close_task), timeout=5)
        except TimeoutError:
            logger.warning("Cancelled session worker is still finishing; cleanup remains scheduled")

    async def _detach_session(self, session: ClientSession, bridge: RemotePermissionBridge) -> None:
        host = self._require_service_host()
        session._closing = False
        bridge.cancel_pending()
        perms, data = session.permissions, session.session_data
        approval = perms.approval if perms is not None else None
        if isinstance(approval, ServiceApprovalBackend) and approval._bridge is bridge:
            assert perms is not None
            perms.approval = approval.for_client(None, data.session_id if data else None)
        elif approval is bridge and data is not None:
            assert perms is not None
            perms.approval = ServiceApprovalBackend(host, None, data.session_id)
        session._bridge = None
        if data is not None:
            host.detach(data.session_id)
            host.record_event(data.session_id, "service/notice", {"kind": "client_detached", "policy_fallback": True})

    def _bind_control_connection(self, session: ClientSession, bridge: RemotePermissionBridge | None) -> None:
        session._bridge = bridge
        if bridge is not None:
            bridge._cancellation_event = session._cancellation_event
        if self.service_mode:
            sid = session.session_data.session_id if session.session_data else None
            session.require_permissions().approval = ServiceApprovalBackend(self.service_host, bridge, sid)
        elif bridge is not None:
            session.set_permission_handler(bridge)

    def _register_service_session(self, session: ClientSession) -> None:
        host, sid = self._require_service_host(), session.require_session_data().session_id
        host.register_session(sid, session)
        host.attach(sid)
        host.record_event(sid, "service/notice", {"kind": "client_attached"})

    def _session_event_cursor(self, session: ClientSession) -> int:
        return int(
            self._require_service_host().journal.for_session(session.require_session_data().session_id).latest_cursor
        )

    def _orchestration_pending_only(self, session: ClientSession | SessionData) -> bool:
        data = session if isinstance(session, SessionData) else session.session_data
        effects = ((data.task_control.get("orchestration") or {}).get("effects") or []) if data else []
        return bool(effects) and all(e.get("state") == "pending" for e in effects)

    def _hydrate_loaded_session(
        self, session: ClientSession, loaded: SessionData, bridge: RemotePermissionBridge | None
    ) -> None:
        session.initialize(force=session.tools is not None)
        self._bind_control_connection(session, bridge)
        session.session_data = loaded
        session.input_queue.bind_session(loaded)
        session.messages = list(cast(list[ChatMessage], loaded.messages))
        session.tools.restore_loaded_tools(loaded.loaded_tools)
        app_attr("restore_verification_state", restore_verification_state)(
            session.tools, session.runtime, loaded.verification_state, loaded.messages
        )
        if (
            loaded.model_settings
            and session.runtime
            and not isinstance(session.model, app_attr("MockModelAdapter", MockModelAdapter))
        ):
            try:
                session.update_model(loaded.model_settings)
            except ValueError as error:
                logger.warning("Could not restore session model settings: %s", error)
        if session.permissions:
            session.permissions.set_access_mode(loaded.access_mode)
            session.permissions.restore_plan_state(loaded.permission_mode, loaded.plan_file_path)
        session._rebuild_system_prompt()
        app_attr("record_messages", record_messages)(loaded, cast(list[dict[str, Any]], session.messages))

    def _headless_emit(self, session: ClientSession) -> Any:
        host = self._require_service_host()

        async def emit(event_name: str, data: dict[str, Any]) -> None:
            if session.session_data is not None and event_name in JOURNALED_EVENTS:
                host.record_event(session.session_data.session_id, event_name, data)

        return emit

    async def _startup_auto_resume(self) -> None:
        host = self._require_service_host()
        _, effective, reason = host.policy_effective()
        if not effective:
            logger.info("Service startup resume skipped: %s", reason)
            return
        try:
            candidates = await asyncio.to_thread(app_attr("list_sessions", list_sessions), workspace=host.workspace)
        except Exception as error:  # noqa: BLE001
            logger.warning("Service startup resume scan failed: %s", error)
            return
        for meta in candidates:
            if host.shutdown_requested:
                return
            if host.get_session(meta.session_id) is not None:
                continue
            data = await asyncio.to_thread(app_attr("load_session", load_session), meta.session_id)
            if data is None or not app_attr("same_workspace", same_workspace)(data.workspace or "", host.workspace):
                continue
            if not (data.task_control.get("orchestration") or {}).get("work"):
                continue
            if not self._orchestration_pending_only(data):
                host.notify(
                    dedup_key=f"resume:{meta.session_id}",
                    title="Queued work awaits explicit continuation",
                    body="Effects need reconciliation after the service restart; reconnect and continue.",
                )
                continue
            try:
                session = app_attr("ClientSession", ClientSession)(
                    app_attr("normalize_workspace", normalize_workspace)(data.workspace or host.workspace)
                )
                host.register_session(meta.session_id, session)
                await asyncio.to_thread(self._hydrate_loaded_session, session, data, None)
                host.attach(meta.session_id)
                host.record_event(meta.session_id, "service/notice", {"kind": "service_resume_started"})
                await self._run_turn_background(
                    0, {"input": "继续"}, session, self._headless_emit(session), None, asyncio.get_running_loop()
                )
                host.detach(meta.session_id)
            except Exception as error:  # noqa: BLE001
                logger.warning("Service startup resume failed for %s: %s", meta.session_id, error)
                host.notify(
                    dedup_key=f"resume:{meta.session_id}", title="Automatic resume failed", body=str(error)[:300]
                )

    def _maybe_service_resume(self, session: ClientSession, emit: Any, loop: Any) -> None:
        host = self._require_service_host()
        if session.session_data is None or session._worker_active.is_set() or session._background_tasks:
            return
        if not (session.session_data.task_control.get("orchestration") or {}).get("work"):
            return
        sid = session.session_data.session_id
        _, effective, reason = host.policy_effective()
        if not effective:
            logger.info("Service resume skipped for %s: %s", sid, reason)
            host.notify(
                dedup_key=f"resume:{sid}",
                title="Queued work awaits continuation",
                body=f"Automatic resume is unavailable: {reason}. Reconnect and continue explicitly.",
            )
            return
        if not self._orchestration_pending_only(session):
            logger.info("Service resume needs explicit continuation for %s (reconciliation pending)", sid)
            return
        host.record_event(sid, "service/notice", {"kind": "service_resume_started"})
        task = asyncio.create_task(self._run_turn_background(0, {"input": "继续"}, session, emit, None, loop))
        session._background_tasks.add(task)
        task.add_done_callback(session._background_tasks.discard)

    async def _graceful_shutdown(self, reason: str) -> None:
        host = self._require_service_host()
        host.request_shutdown(reason=reason)
        logger.info("Service shutdown requested (%s); draining sessions", reason)
        for sid in host.resident_session_ids():
            if (s := host.get_session(sid)) is not None:
                s._cancellation_event.set()
                s._closing = True
                if s._bridge is not None:
                    s._bridge.cancel_pending(close=True)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if all(
                not s._worker_active.is_set()
                for sid in host.resident_session_ids()
                if (s := host.get_session(sid)) is not None
            ):
                break
            await asyncio.sleep(0.05)
        for sid in host.resident_session_ids():
            if (s := host.get_session(sid)) is not None:
                try:
                    await asyncio.to_thread(s.dispose)
                except Exception as error:  # noqa: BLE001
                    logger.warning("Session dispose failed during shutdown: %s", error)
                host.drop_session(sid)
        host.write_health()
        if self._shutdown_event is not None:
            self._shutdown_event.set()

    async def _run_periodic(self, timeout: float, step: Any) -> None:
        host, stop = self._require_service_host(), self._shutdown_event
        while not host.shutdown_requested:
            await step()
            if stop is None:
                break
            try:
                await asyncio.wait_for(stop.wait(), timeout=timeout)
            except TimeoutError:
                continue

    async def _connector_loop(self) -> None:
        host = self._require_service_host()
        settings = (host.runtime.get("service") or {}).get("connectors", {})
        interval = min((float((settings.get(n) or {}).get("pollIntervalSeconds", 60)) for n in ("github",)), default=60)

        async def poll() -> None:
            try:
                await asyncio.to_thread(
                    host.connectors.poll_once,
                    commit=lambda fresh: host.deliver_external_events(
                        fresh, (host.load_policy() or {}).get("repositories") or []
                    ),
                )
            except Exception as error:  # noqa: BLE001
                logger.warning("Connector poll failed: %s", error)

        await self._run_periodic(interval, poll)

    async def _health_loop(self) -> None:
        host = self._require_service_host()
        await self._run_periodic(5, lambda: asyncio.to_thread(host.write_health))
