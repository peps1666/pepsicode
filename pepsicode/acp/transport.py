"""NDJSON stdio JSON-RPC 2.0 transport for the Agent Client Protocol (ACP)."""

from __future__ import annotations

import io
import json
import sys
import threading
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any, TextIO

from pepsicode.logging_config import get_logger

logger = get_logger("acp")

JSONRPC_VERSION = "2.0"

# Standard JSON-RPC 2.0 error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
SERVER_ERROR = -32000


class JsonRpcError(Exception):
    """Structured JSON-RPC 2.0 error returned to the ACP client."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            payload["data"] = self.data
        return payload


def isolate_stdio() -> tuple[TextIO, TextIO]:
    """Capture clean UTF-8 stdio streams for ACP and redirect ``sys.stdout`` to ``sys.stderr``.

    ACP speaks newline-delimited JSON over ``stdin``/``stdout``. Any stray
    ``print()`` call from hooks, plugins, or third-party libraries would
    corrupt the wire stream if ``sys.stdout`` stayed bound to the protocol pipe.
    """
    raw_in = getattr(sys.stdin, "buffer", None)
    raw_out = getattr(sys.stdout, "buffer", None)

    if raw_in is not None:
        protocol_in: TextIO = io.TextIOWrapper(raw_in, encoding="utf-8", errors="replace", newline=None)
    else:
        protocol_in = sys.stdin

    if raw_out is not None:
        protocol_out: TextIO = io.TextIOWrapper(raw_out, encoding="utf-8", errors="replace", newline="\n")
    else:
        protocol_out = sys.stdout

    sys.stdout = sys.stderr
    return protocol_in, protocol_out


class StdioJsonRpcTransport:
    """Bidirectional, thread-safe NDJSON JSON-RPC 2.0 transport over stdio.

    Uses a dedicated reader thread rather than ``asyncio`` stdio pipes so that
    Windows pipes, synchronous worker threads, bidirectional client requests
    (such as ``session/request_permission``), and concurrent ``session/cancel``
    notifications all work reliably without deadlocks.
    """

    def __init__(
        self,
        input_stream: TextIO,
        output_stream: TextIO,
        on_message: Callable[[dict[str, Any]], None],
    ) -> None:
        self._in = input_stream
        self._out = output_stream
        self._on_message = on_message
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int | str, Future[dict[str, Any]]] = {}
        self._next_id = 0
        self._closed = threading.Event()

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def serve_forever(self) -> None:
        """Run the reader loop on the current thread until EOF or close."""
        self._read_loop()

    def close(self) -> None:
        """Mark the transport closed and fail any waiting outbound requests."""
        if self._closed.is_set():
            return
        self._closed.set()
        with self._pending_lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for future in pending:
            if not future.done():
                future.set_exception(ConnectionError("ACP transport closed"))

    def send_message(self, payload: dict[str, Any]) -> None:
        """Serialize and write one newline-delimited JSON-RPC frame."""
        if self._closed.is_set():
            return
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            if self._closed.is_set():
                return
            try:
                self._out.write(line)
                self._out.flush()
            except OSError as error:
                logger.debug("ACP stdout write failed: %s", error)
                self.close()

    def send_response(self, req_id: int | str | None, *, result: Any = None, error: JsonRpcError | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": JSONRPC_VERSION, "id": req_id}
        if error is not None:
            payload["error"] = error.to_dict()
        else:
            payload["result"] = result
        self.send_message(payload)

    def send_notification(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": JSONRPC_VERSION, "method": method}
        if params is not None:
            payload["params"] = params
        self.send_message(payload)

    def start_request(self, method: str, params: dict[str, Any] | None = None) -> tuple[str, Future[dict[str, Any]]]:
        """Send an agent-to-client JSON-RPC request and return its ``(id, future)``."""
        future: Future[dict[str, Any]] = Future()
        with self._pending_lock:
            if self._closed.is_set():
                future.set_exception(ConnectionError("ACP transport closed"))
                return "", future
            self._next_id += 1
            req_id = f"acp-agent-{self._next_id}"
            self._pending[req_id] = future
        payload: dict[str, Any] = {"jsonrpc": JSONRPC_VERSION, "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        self.send_message(payload)
        return req_id, future

    def cancel_outbound_request(self, req_id: int | str) -> None:
        with self._pending_lock:
            future = self._pending.pop(req_id, None)
        if future is not None and not future.done():
            future.cancel()

    def _resolve_response(self, message: dict[str, Any]) -> bool:
        req_id = message.get("id")
        if req_id is None:
            return False
        with self._pending_lock:
            future = self._pending.pop(req_id, None)
        if future is None:
            return False
        if not future.done():
            if "error" in message and message["error"] is not None:
                err = message["error"]
                if isinstance(err, dict):
                    future.set_exception(
                        JsonRpcError(
                            int(err.get("code", SERVER_ERROR)),
                            str(err.get("message", "Client error")),
                            err.get("data"),
                        )
                    )
                else:
                    future.set_exception(JsonRpcError(SERVER_ERROR, str(err)))
            else:
                result = message.get("result")
                future.set_result(result if isinstance(result, dict) else {"value": result})
        return True

    def _read_loop(self) -> None:
        try:
            while not self._closed.is_set():
                raw_line = self._in.readline()
                if not raw_line:
                    break
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError as error:
                    logger.warning("Ignoring malformed ACP JSON line: %s", error)
                    self.send_response(None, error=JsonRpcError(PARSE_ERROR, f"Parse error: {error.msg}"))
                    continue
                if not isinstance(message, dict):
                    self.send_response(None, error=JsonRpcError(INVALID_REQUEST, "JSON-RPC message must be an object"))
                    continue
                if "method" not in message and ("result" in message or "error" in message):
                    self._resolve_response(message)
                    continue
                try:
                    self._on_message(message)
                except Exception as error:  # noqa: BLE001 - keep protocol loop alive on handler errors
                    logger.exception("Unhandled error dispatching ACP message")
                    if "id" in message:
                        self.send_response(
                            message.get("id"),
                            error=JsonRpcError(INTERNAL_ERROR, str(error)),
                        )
        except OSError as error:
            logger.debug("ACP stdin reader stopped: %s", error)
        finally:
            self.close()
