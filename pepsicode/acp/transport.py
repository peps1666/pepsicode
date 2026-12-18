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
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR, SERVER_ERROR = (
    -32700,
    -32600,
    -32601,
    -32602,
    -32603,
    -32000,
)


class JsonRpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code, self.message, self.data = code, message, data

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **({"data": self.data} if self.data is not None else {})}


def isolate_stdio() -> tuple[TextIO, TextIO]:
    raw_in, raw_out = getattr(sys.stdin, "buffer", None), getattr(sys.stdout, "buffer", None)
    proto_in: TextIO = (
        io.TextIOWrapper(raw_in, encoding="utf-8", errors="replace", newline=None) if raw_in is not None else sys.stdin
    )
    proto_out: TextIO = (
        io.TextIOWrapper(raw_out, encoding="utf-8", errors="replace", newline="\n")
        if raw_out is not None
        else sys.stdout
    )
    sys.stdout = sys.stderr
    return proto_in, proto_out


class StdioJsonRpcTransport:
    def __init__(
        self, input_stream: TextIO, output_stream: TextIO, on_message: Callable[[dict[str, Any]], None]
    ) -> None:
        self._in, self._out, self._on_message = input_stream, output_stream, on_message
        self._write_lock, self._pending_lock = threading.Lock(), threading.Lock()
        self._pending: dict[int | str, Future[dict[str, Any]]] = {}
        self._next_id, self._closed = 0, threading.Event()

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def serve_forever(self) -> None:
        self._read_loop()

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        with self._pending_lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(ConnectionError("ACP transport closed"))

    def send_message(self, payload: dict[str, Any]) -> None:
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
        self.send_message(
            {
                "jsonrpc": JSONRPC_VERSION,
                "id": req_id,
                **({"error": error.to_dict()} if error is not None else {"result": result}),
            }
        )

    def send_notification(self, method: str, params: dict[str, Any] | None = None) -> None:
        self.send_message(
            {"jsonrpc": JSONRPC_VERSION, "method": method, **({"params": params} if params is not None else {})}
        )

    def start_request(self, method: str, params: dict[str, Any] | None = None) -> tuple[str, Future[dict[str, Any]]]:
        future: Future[dict[str, Any]] = Future()
        with self._pending_lock:
            if self._closed.is_set():
                future.set_exception(ConnectionError("ACP transport closed"))
                return "", future
            self._next_id += 1
            req_id = f"acp-agent-{self._next_id}"
            self._pending[req_id] = future
        self.send_message(
            {
                "jsonrpc": JSONRPC_VERSION,
                "id": req_id,
                "method": method,
                **({"params": params} if params is not None else {}),
            }
        )
        return req_id, future

    def cancel_outbound_request(self, req_id: int | str) -> None:
        with self._pending_lock:
            fut = self._pending.pop(req_id, None)
        if fut is not None and not fut.done():
            fut.cancel()

    def _resolve_response(self, message: dict[str, Any]) -> bool:
        if (req_id := message.get("id")) is None:
            return False
        with self._pending_lock:
            fut = self._pending.pop(req_id, None)
        if fut is None:
            return False
        if not fut.done():
            if (err := message.get("error")) is not None:
                fut.set_exception(
                    JsonRpcError(
                        int(err.get("code", SERVER_ERROR)), str(err.get("message", "Client error")), err.get("data")
                    )
                    if isinstance(err, dict)
                    else JsonRpcError(SERVER_ERROR, str(err))
                )
            else:
                res = message.get("result")
                fut.set_result(res if isinstance(res, dict) else {"value": res})
        return True

    def _read_loop(self) -> None:
        try:
            while not self._closed.is_set() and (raw_line := self._in.readline()):
                if not (line := raw_line.strip()):
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError as error:
                    logger.warning("Ignoring malformed ACP JSON line: %s", error)
                    self.send_response(None, error=JsonRpcError(PARSE_ERROR, f"Parse error: {error.msg}"))
                    continue
                if not isinstance(msg, dict):
                    self.send_response(None, error=JsonRpcError(INVALID_REQUEST, "JSON-RPC message must be an object"))
                    continue
                if "method" not in msg and ("result" in msg or "error" in msg):
                    self._resolve_response(msg)
                    continue
                try:
                    self._on_message(msg)
                except Exception as error:  # noqa: BLE001
                    logger.exception("Unhandled error dispatching ACP message")
                    if "id" in msg:
                        self.send_response(msg.get("id"), error=JsonRpcError(INTERNAL_ERROR, str(error)))
        except OSError as error:
            logger.debug("ACP stdin reader stopped: %s", error)
        finally:
            self.close()
