"""WebSocket server exposing pepsicode's agent loop to external clients.

Runs the synchronous :func:`run_agent_turn_stream` in a background thread and
bridges its callbacks to asynchronous WebSocket events.  Permission prompts are
forwarded to the client as ``permission/request`` events; the client must reply
with a ``tool/approve`` request whose ``id`` matches the prompt id.

Usage::

    python -m pepsicode.server --port 8765

The server listens on ``ws://127.0.0.1:<port>`` and speaks the JSON-RPC
envelope defined in :mod:`pepsicode.server.protocol`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import sys
import time  # noqa: F401
import uuid  # noqa: F401
from pathlib import Path
from typing import Any

# Retain the original app bindings for patching and direct imports.
from pepsicode.agents.status import session_trace_view
from pepsicode.cli.cli_commands import expand_prompt_command, get_slash_commands, prompt_catalog  # noqa: F401
from pepsicode.config import (  # noqa: F401 - re-exported for test monkeypatching
    load_runtime_config,
    save_mini_code_settings,
)
from pepsicode.context.context_manager import ContextManager  # noqa: F401
from pepsicode.context.prompt import build_session_prompt  # noqa: F401 - re-exported for test monkeypatching
from pepsicode.core.agent_loop import run_agent_turn_stream  # noqa: F401 - re-exported for test monkeypatching
from pepsicode.core.session import (  # noqa: F401
    SessionData,
    list_sessions,
    load_session,
    normalize_workspace,
    same_workspace,
    save_session,
)
from pepsicode.core.session_tree import (  # noqa: F401
    branch_path,
    checkout_entry,
    copy_session,
    record_messages,
    tree_view,
)
from pepsicode.core.verification import (  # noqa: F401
    restore_verification_state,
    run_verified_turn,  # noqa: F401 - re-exported for test monkeypatching
    snapshot_verification_state,
)
from pepsicode.hooks import create_hook_engine  # noqa: F401
from pepsicode.llm.anthropic_adapter import AnthropicModelAdapter  # noqa: F401
from pepsicode.llm.mock_model import MockModelAdapter  # noqa: F401
from pepsicode.llm.model_discovery import refresh_model_catalog  # noqa: F401
from pepsicode.llm.model_settings import (  # noqa: F401
    apply_model_settings,
    model_capabilities,
    update_context_window,
    validate_model_settings,
)
from pepsicode.llm.provider_setup import probe_provider_setup, public_setup_result, save_provider_setup  # noqa: F401
from pepsicode.llm.providers import model_settings_snapshot, provider_runtime  # noqa: F401
from pepsicode.logging_config import get_logger, setup_logging
from pepsicode.server import local_commands, protocol, rpc_handlers, turn_runner
from pepsicode.server.profiles import profile_prompt  # noqa: F401
from pepsicode.server.security import authenticate
from pepsicode.server.service_lifecycle import ServiceLifecycle
from pepsicode.server.session_runtime import (
    ClientSession,
    ConnectionSession,
    RemotePermissionBridge,
    ServiceApprovalBackend,
)
from pepsicode.service.events import JOURNALED_EVENTS
from pepsicode.tools import create_default_tool_registry  # noqa: F401
from pepsicode.types import ChatMessage  # noqa: F401
from pepsicode.usage import usage_snapshot  # noqa: F401

__all__ = [
    "ClientSession",
    "ConnectionSession",
    "PepsiCodeServer",
    "RemotePermissionBridge",
    "ServiceApprovalBackend",
    "main",
]

logger = get_logger("server")


class PepsiCodeServer(ServiceLifecycle):
    def __init__(
        self,
        port: int = 8765,
        host: str = "127.0.0.1",
        *,
        token: str | None = None,
        allowed_origins=None,
        service_host: Any | None = None,
    ) -> None:
        self.port = port
        self.host = host
        self.token = token or os.environ.get("PEPSI_CODE_SERVER_TOKEN") or secrets.token_urlsafe(32)
        if allowed_origins is None:
            allowed_origins = json.loads(os.environ.get("PEPSI_CODE_SERVER_ORIGINS", '["null", "file://"]'))
        if not isinstance(allowed_origins, (list, set, tuple)) or not all(
            isinstance(origin, str) and origin and origin != "*" for origin in allowed_origins
        ):
            raise ValueError("Server origins must be an explicit array of origins")
        self.allowed_origins = set(allowed_origins)
        self._sessions: set[ClientSession] = set()
        self._bound_port: int | None = None
        # Service mode (M3): sessions are owned by the ServiceHost and survive
        # client disconnects.  None means the classic per-connection mode.
        self.service_host = service_host
        self._shutdown_event: asyncio.Event | None = None
        self._shutdown_task: asyncio.Task | None = None

    async def handle_ws(self, websocket: Any) -> None:
        """Main WebSocket message loop for one client connection."""
        auth = await authenticate(websocket, self.token, self.allowed_origins)
        if auth is None:
            return
        cwd = self.service_host.workspace if self.service_host is not None else str(Path.cwd())
        attachment = ConnectionSession(
            None if self.service_mode else ClientSession(cwd), orchestration=auth.get("orchestration") == 1
        )
        loop = asyncio.get_running_loop()

        async def emit(event_name: str, data: dict[str, Any]) -> None:
            msg = protocol.make_event(event_name, data)
            try:
                await websocket.send(json.dumps(msg, ensure_ascii=False, default=str))
            except Exception as error:  # noqa: BLE001
                logger.warning("Failed to send event %s: %s", event_name, error)
            if self.service_host is not None:
                # Service mode journals key events so detached clients can
                # catch up after reconnecting.
                attached = attachment.session
                if attached is not None and attached.session_data is not None and event_name in JOURNALED_EVENTS:
                    self.service_host.record_event(attached.session_data.session_id, event_name, data)

        cancellation = attachment.session._cancellation_event if attachment.session is not None else None
        bridge = RemotePermissionBridge(loop, emit, cancellation)
        if attachment.session is not None:
            attachment.session._bridge = bridge
            self._sessions.add(attachment.session)

        # Defer initialization until the first session/create request so the
        # client can pick a cwd.  But we need a default cwd to start.
        try:
            from pepsicode.build_info import build_identity
            from pepsicode.version import VERSION

            ready = {"cwd": cwd, "version": VERSION, "build": build_identity(), "capabilities": {"orchestration": 1}}
            if self.service_host is not None:
                ready.update(
                    {
                        "service": True,
                        "execution_mode": self.service_host.execution_mode,
                        "generation": self.service_host.generation,
                    }
                )
            await emit("connection/ready", ready)
        except Exception as error:
            logger.debug("Connection-ready notification failed (%s)", type(error).__name__)

        async def publish_agents():
            last = None
            while True:
                await asyncio.sleep(0.25)
                session = attachment.session
                if session is None:
                    continue
                data = session.session_data
                if data is None:
                    continue
                if (data.session_id, data.agent_traces.sequence) == last:
                    continue
                view = await asyncio.to_thread(session_trace_view, data, live_first=True)
                key = (view["session_id"], view["sequence"])
                current = attachment.session
                if current is not None and data is current.session_data and key != last:
                    last = key
                    await emit("agent/update", view)

        publisher = asyncio.create_task(publish_agents())
        try:
            async for raw in websocket:
                try:
                    message = json.loads(raw)
                except json.JSONDecodeError:
                    await websocket.send(
                        json.dumps(
                            protocol.make_response(
                                0, error=protocol.make_error(protocol.ERR_PARSE_ERROR, "Invalid JSON")
                            )
                        )
                    )
                    continue

                kind = message.get("kind", "request")
                if kind == "request":
                    await self._handle_request(message, attachment, bridge, emit, websocket, loop)
                elif kind == "response":
                    # Client replying to a permission request
                    prompt_id = message.get("id")
                    result = message.get("result", {})
                    if prompt_id and isinstance(result, dict):
                        bridge.resolve(str(prompt_id), result)
        finally:
            publisher.cancel()
            await asyncio.gather(publisher, return_exceptions=True)
            if attachment.session is not None:
                if self.service_mode:
                    await self._detach_session(attachment.session, bridge)
                else:
                    await self._close_session(attachment.session, bridge)

    async def _handle_request(
        self,
        request: dict[str, Any],
        target: ClientSession | ConnectionSession,
        bridge: RemotePermissionBridge,
        emit: Any,
        websocket: Any,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        req_id = request.get("id", 0)
        method = request.get("method", "")
        params = request.get("params", {})
        # Direct callers (tests, embeddings) may pass a bare ClientSession;
        # the WebSocket loop passes the per-connection attachment holder.
        attachment = target if isinstance(target, ConnectionSession) else ConnectionSession(target)
        session = attachment.session

        # turn/run is long-running: don't block the WebSocket loop.
        # Run it as a background task and send the response when done.
        if method in {"turn/run", "turn/regenerate"}:
            if session is None or session._closing or session._background_tasks or session._turn_lock.locked():
                await websocket.send(
                    json.dumps(
                        protocol.make_response(
                            req_id,
                            error=protocol.make_error(
                                protocol.ERR_INTERNAL, "A turn is already running or the connection is closing"
                            ),
                        )
                    )
                )
                return
            session._cancellation_event.clear()
            if method == "turn/regenerate":
                params = {"regenerate_entry_id": params.get("entry_id")}
            params = {**params, "_orchestration_client": attachment.orchestration}

            def on_queue_update(update: dict[str, Any]) -> None:
                asyncio.run_coroutine_threadsafe(emit("input/queue", update), loop)

            session.input_queue.start(on_queue_update)
            task = asyncio.create_task(self._run_turn_background(req_id, params, session, emit, websocket, loop))
            session._background_tasks.add(task)
            task.add_done_callback(session._background_tasks.discard)
            return

        try:
            result = await self._dispatch(method, params, attachment, bridge, emit, loop)
            response = protocol.make_response(req_id, result=result)
        except Exception as error:  # noqa: BLE001
            logger.exception("Error handling %s", method)
            response = protocol.make_response(req_id, error=protocol.make_error(protocol.ERR_INTERNAL, str(error)))
        try:
            await websocket.send(json.dumps(response, ensure_ascii=False, default=str))
        except Exception as error:  # noqa: BLE001
            logger.warning("Failed to send response for %s: %s", method, error)
        if method == "session/detach" and "error" not in response:
            # An explicit detach ends this control connection cleanly.
            try:
                await websocket.close()
            except Exception as error:
                logger.debug("Detached WebSocket cleanup failed (%s)", type(error).__name__)

    async def _run_turn_background(
        self,
        req_id: int | str,
        params: dict[str, Any],
        session: ClientSession,
        emit: Any,
        websocket: Any,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        """Run a turn in the background, send response when complete."""
        await turn_runner.run_turn_background(self, req_id, params, session, emit, websocket, loop)

    async def _dispatch(
        self,
        method: str,
        params: dict[str, Any],
        target: ClientSession | ConnectionSession,
        bridge: RemotePermissionBridge,
        emit: Any,
        loop: asyncio.AbstractEventLoop,
    ) -> Any:
        return await rpc_handlers.dispatch(self, method, params, target, bridge, emit, loop)

    async def _run_turn(
        self,
        params: dict[str, Any],
        session: ClientSession,
        emit: Any,
        loop: asyncio.AbstractEventLoop,
    ) -> dict[str, Any]:
        """Run an agent turn in a worker thread, streaming events back."""
        return await turn_runner.run_turn(self, params, session, emit, loop)

    def _record_service_turn_notifications(self, session: ClientSession, task: dict[str, Any] | None) -> None:
        turn_runner.record_service_turn_notifications(self, session, task)

    async def _change_branch(
        self, method: str, params: dict[str, Any], session: ClientSession, emit: Any
    ) -> dict[str, Any]:
        return await local_commands.change_branch(method, params, session, emit)

    async def _handle_local_command(self, user_input: str, session: ClientSession, emit: Any) -> dict[str, Any]:
        return await local_commands.handle_local_command(user_input, session, emit)

    async def start(self) -> None:
        """Start the WebSocket server."""
        try:
            import websockets
        except ImportError:
            logger.error("The 'websockets' package is required. Install it with: pip install websockets")
            sys.exit(1)

        async def handler(websocket: Any) -> None:
            try:
                await self.handle_ws(websocket)
            except Exception as error:  # noqa: BLE001
                if "connection" not in str(error).lower():
                    logger.exception("Client handler error")

        logger.info("Starting pepsicode server on ws://%s:%d", self.host, self.port)
        shutdown_event = asyncio.Event()
        self._shutdown_event = shutdown_event
        background_tasks: set[asyncio.Task[Any]] = set()
        try:
            async with websockets.serve(
                handler, self.host, self.port, origins=[None, *self.allowed_origins], max_size=50 * 1024 * 1024
            ) as listener:
                bound_port = next(iter(listener.sockets)).getsockname()[1]
                self._bound_port = bound_port
                print(f"pepsicode server listening on ws://{self.host}:{bound_port}", flush=True)
                if self.service_mode:
                    background_tasks.add(asyncio.create_task(self._connector_loop()))
                    background_tasks.add(asyncio.create_task(self._health_loop()))
                    background_tasks.add(asyncio.create_task(self._startup_auto_resume()))
                run_forever: asyncio.Future[Any] = asyncio.ensure_future(asyncio.Future())
                shutdown_wait = asyncio.create_task(shutdown_event.wait())
                try:
                    await asyncio.wait({run_forever, shutdown_wait}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    run_forever.cancel()
                    shutdown_wait.cancel()
        finally:
            for task in background_tasks:
                task.cancel()
            await asyncio.gather(*background_tasks, return_exceptions=True)
            await asyncio.gather(
                *(
                    self._close_session(session, session._bridge)
                    for session in list(self._sessions)
                    if session._bridge is not None
                )
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="pepsicode WebSocket server")
    parser.add_argument("--port", type=int, default=8765, help="Port to listen on")
    parser.add_argument("--host", default="127.0.0.1", help="Host to bind")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args()

    if not os.environ.get("PEPSI_CODE_SERVER_TOKEN"):
        parser.error("Set PEPSI_CODE_SERVER_TOKEN before starting the standalone server")

    setup_logging(level=args.log_level)
    server = PepsiCodeServer(port=args.port, host=args.host)
    try:
        asyncio.run(server.start())
    except KeyboardInterrupt:
        logger.info("Server shutdown requested")
    finally:
        logger.info("Server stopped")


if __name__ == "__main__":
    main()
