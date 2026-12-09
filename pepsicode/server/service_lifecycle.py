"""Session ownership, attachment and background tasks for the WebSocket service."""

from __future__ import annotations

import asyncio
import time
from typing import Any, cast

from pepsicode.core.session import (
    SessionData,
    list_sessions,
    load_session,
    normalize_workspace,
    same_workspace,
)
from pepsicode.core.session_tree import (
    record_messages,
)
from pepsicode.core.verification import restore_verification_state
from pepsicode.llm.mock_model import MockModelAdapter
from pepsicode.logging_config import get_logger
from pepsicode.server.session_runtime import (
    ClientSession,
    RemotePermissionBridge,
    ServiceApprovalBackend,
    app_attr,
)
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
                        # Cancelling the asyncio wrapper doesn't terminate its
                        # executor thread. Wait for the actual worker to exit.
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
            # Keep cleanup attached to the still-running worker; never dispose
            # its tools while it can still be using them.
            logger.warning("Cancelled session worker is still finishing; cleanup remains scheduled")

    async def _detach_session(self, session: ClientSession, bridge: RemotePermissionBridge) -> None:
        """Service-mode detach: unsubscribe without cancelling owned work.

        Closing a control connection only removes this client's subscription —
        the authorized turn keeps running, prompts fall back to the policy
        backend, and a reconnecting client reads the journal replay.
        """
        host = self._require_service_host()
        session._closing = False  # the session outlives this connection
        bridge.cancel_pending()  # deny prompts queued for the dead socket
        perms = session.permissions
        data = session.session_data
        approval = perms.approval if perms is not None else None
        if isinstance(approval, ServiceApprovalBackend) and approval._bridge is bridge:
            # Fall back to the clientless policy backend while nobody is attached.
            assert perms is not None
            perms.approval = approval.for_client(None, data.session_id if data is not None else None)
        elif approval is bridge and data is not None:
            assert perms is not None
            perms.approval = ServiceApprovalBackend(host, None, data.session_id)
        session._bridge = None
        if data is not None:
            host.detach(data.session_id)
            host.record_event(
                data.session_id,
                "service/notice",
                {"kind": "client_detached", "policy_fallback": True},
            )

    # -- service-mode helpers ------------------------------------------------

    def _bind_control_connection(self, session: ClientSession, bridge: RemotePermissionBridge | None) -> None:
        """Bind a control connection to a (resident) session.

        Approvals always flow through :class:`ServiceApprovalBackend` in
        service mode: policy-covered actions are auto-allowed (audited), the
        rest is forwarded to this client while it stays attached.
        """
        session._bridge = bridge
        if bridge is not None:
            bridge._cancellation_event = session._cancellation_event
        if self.service_mode:
            session_id = session.session_data.session_id if session.session_data else None
            session.require_permissions().approval = ServiceApprovalBackend(self.service_host, bridge, session_id)
        elif bridge is not None:
            session.set_permission_handler(bridge)

    def _register_service_session(self, session: ClientSession) -> None:
        host = self._require_service_host()
        data = session.require_session_data()
        host.register_session(data.session_id, session)
        host.attach(data.session_id)
        host.record_event(data.session_id, "service/notice", {"kind": "client_attached"})

    def _session_event_cursor(self, session: ClientSession) -> int:
        host = self._require_service_host()
        data = session.require_session_data()
        return int(host.journal.for_session(data.session_id).latest_cursor)

    def _orchestration_pending_only(self, session: ClientSession | SessionData) -> bool:
        """True when the session has queued orchestration work and nothing
        that requires reconciliation (claimed or recovery_pending)."""
        data = session if isinstance(session, SessionData) else session.session_data
        if data is None:
            return False
        orchestration = data.task_control.get("orchestration") or {}
        effects = orchestration.get("effects") or []
        if not effects:
            return False
        return all(effect.get("state") == "pending" for effect in effects)

    def _hydrate_loaded_session(
        self, session: ClientSession, loaded: SessionData, bridge: RemotePermissionBridge | None
    ) -> None:
        """Bind a freshly loaded session into a (possibly headless) ClientSession.

        A resumed conversation owns independent permissions, cost, hook,
        model, and tool state even when it shares the same workspace.
        """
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
        """Emit closure for client-less turns: journal key events only."""
        host = self._require_service_host()

        async def emit(event_name: str, data: dict[str, Any]) -> None:
            if session.session_data is not None and event_name in JOURNALED_EVENTS:
                host.record_event(session.session_data.session_id, event_name, data)

        return emit

    async def _startup_auto_resume(self) -> None:
        """B09: resume accepted work after a service restart with no client.

        Only sessions whose orchestration effects are all still ``pending``
        resume autonomously; anything claimed or awaiting reconciliation is
        left for explicit human continuation and surfaced as a notification.
        Resumes run sequentially so the per-workspace orchestration lock is
        never contended between two resident sessions.
        """
        host = self._require_service_host()
        _policy, effective, reason = host.policy_effective()
        if not effective:
            logger.info("Service startup resume skipped: %s", reason)
            return
        try:
            candidates = await asyncio.to_thread(app_attr("list_sessions", list_sessions), workspace=host.workspace)
        except Exception as error:  # noqa: BLE001 — a scan failure must not stop the service
            logger.warning("Service startup resume scan failed: %s", error)
            return
        for meta in candidates:
            if host.shutdown_requested:
                return
            if host.get_session(meta.session_id) is not None:
                continue  # already resident (client attached first)
            data = await asyncio.to_thread(app_attr("load_session", load_session), meta.session_id)
            if data is None or not app_attr("same_workspace", same_workspace)(data.workspace or "", host.workspace):
                continue
            orchestration = data.task_control.get("orchestration") or {}
            if not orchestration.get("work"):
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
                    0,
                    {"input": "继续"},
                    session,
                    self._headless_emit(session),
                    None,
                    asyncio.get_running_loop(),
                )
                host.detach(meta.session_id)
            except Exception as error:  # noqa: BLE001 — one session must not block the rest
                logger.warning("Service startup resume failed for %s: %s", meta.session_id, error)
                host.notify(
                    dedup_key=f"resume:{meta.session_id}",
                    title="Automatic resume failed",
                    body=str(error)[:300],
                )

    def _maybe_service_resume(self, session: ClientSession, emit: Any, loop: Any) -> None:
        """Auto-resume accepted work after a service restart (M3 §19.1).

        With an effective unattended policy, queued orchestration work is
        resumed by driving the same continuation path a user would trigger —
        as a background task on the resident session.  Anything requiring
        reconciliation (claimed/recovery_pending effects, unknown side
        effects) is left for explicit human continuation.
        """
        host = self._require_service_host()
        if session.session_data is None or session._worker_active.is_set() or session._background_tasks:
            return
        orchestration = session.session_data.task_control.get("orchestration") or {}
        if not orchestration.get("work"):
            return
        _policy, effective, reason = host.policy_effective()
        if not effective:
            logger.info("Service resume skipped for %s: %s", session.session_data.session_id, reason)
            host.notify(
                dedup_key=f"resume:{session.session_data.session_id}",
                title="Queued work awaits continuation",
                body=f"Automatic resume is unavailable: {reason}. Reconnect and continue explicitly.",
            )
            return
        if not self._orchestration_pending_only(session):
            logger.info(
                "Service resume needs explicit continuation for %s (reconciliation pending)",
                session.session_data.session_id,
            )
            return
        host.record_event(session.session_data.session_id, "service/notice", {"kind": "service_resume_started"})
        task = asyncio.create_task(self._run_turn_background(0, {"input": "继续"}, session, emit, None, loop))
        session._background_tasks.add(task)
        task.add_done_callback(session._background_tasks.discard)

    async def _graceful_shutdown(self, reason: str) -> None:
        """Drain resident sessions, persist the stop marker, stop the loop."""
        host = self._require_service_host()
        host.request_shutdown(reason=reason)
        logger.info("Service shutdown requested (%s); draining sessions", reason)
        for session in [host.get_session(sid) for sid in host.resident_session_ids()]:
            if session is None:
                continue
            session._cancellation_event.set()
            session._closing = True
            if session._bridge is not None:
                session._bridge.cancel_pending(close=True)
        # Give running turns a bounded window to converge.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if all(
                not session._worker_active.is_set()
                for session in (host.get_session(sid) for sid in host.resident_session_ids())
                if session is not None
            ):
                break
            await asyncio.sleep(0.05)
        for sid in host.resident_session_ids():
            session = host.get_session(sid)
            if session is None:
                continue
            try:
                await asyncio.to_thread(session.dispose)
            except Exception as error:  # noqa: BLE001
                logger.warning("Session dispose failed during shutdown: %s", error)
            host.drop_session(sid)
        host.write_health()
        if self._shutdown_event is not None:
            self._shutdown_event.set()

    async def _connector_loop(self) -> None:
        """Poll external connectors and route validated events (M3 §19.3).

        Polling is host-side Python — the Orchestrator model never polls.
        Events steer an active coordination turn or are held pending; they
        never start work or grant authorization on their own.
        """
        host = self._require_service_host()
        shutdown_event = self._shutdown_event
        settings = (host.runtime.get("service") or {}).get("connectors", {})
        intervals = {name: float((settings.get(name) or {}).get("pollIntervalSeconds", 60)) for name in ("github",)}
        while not host.shutdown_requested:
            try:

                def commit(fresh: Any) -> None:
                    policy = host.load_policy()
                    allowed = (policy or {}).get("repositories") or []
                    host.deliver_external_events(fresh, allowed)

                await asyncio.to_thread(host.connectors.poll_once, commit=commit)
            except Exception as error:  # noqa: BLE001 — a connector failure must not kill the loop
                logger.warning("Connector poll failed: %s", error)
            if shutdown_event is None:
                break
            try:
                await asyncio.wait_for(shutdown_event.wait(), timeout=min(intervals.values(), default=60))
            except TimeoutError:
                continue

    async def _health_loop(self) -> None:
        """Periodically persist the component-health snapshot for the CLI."""
        host = self._require_service_host()
        shutdown_event = self._shutdown_event
        while not host.shutdown_requested:
            await asyncio.to_thread(host.write_health)
            if shutdown_event is None:
                break
            try:
                await asyncio.wait_for(shutdown_event.wait(), timeout=5)
            except TimeoutError:
                continue
