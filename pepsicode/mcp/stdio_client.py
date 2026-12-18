"""MCP client for the subprocess stdio transport."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path
from queue import Empty, Queue
from typing import Any

from pepsicode.cancellation import raise_if_cancelled
from pepsicode.execution import process as process_service
from pepsicode.execution.runtime import current_scope
from pepsicode.tooling import ToolResult

from .protocol import (
    _INIT_PARAMS,
    JsonRpcProtocol,
    _format_tool_call_result,
    _interpolate_env,
    _McpRpcMixin,
    _raise_rpc_error,
    _timeouts,
)
from .security import _validate_mcp_args, _validate_mcp_command


class StdioMcpClient(_McpRpcMixin):
    def __init__(self, server_name: str, config: dict[str, Any], cwd: str) -> None:
        self.server_name, self.config, self.cwd = server_name, config, cwd
        self.timeouts = _timeouts(config)
        self.process: subprocess.Popen[bytes] | None = None
        self.protocol: JsonRpcProtocol | None = None
        self.next_id = 1
        self._pending: dict[int, Queue[Any]] = {}
        self._lock = threading.Lock()
        self.stderr_lines: list[str] = []
        self._stderr_thread: threading.Thread | None = None
        self._stdout_thread: threading.Thread | None = None

    def _outbound_protocol(self) -> JsonRpcProtocol:
        return "content-length" if self.config.get("protocol") == "content-length" else "newline-json"

    def _rpc(self, method: str, params: Any, timeout: float) -> Any:
        return self.request(method, params, timeout_seconds=timeout)

    def start(self) -> None:
        if self.process is not None:
            return
        try:
            self._spawn_process()
            self.protocol = self._outbound_protocol()
            self.request("initialize", _INIT_PARAMS, timeout_seconds=self.timeouts.init)
            self.notify("notifications/initialized", {})
        except Exception as error:  # noqa: BLE001
            self.close()
            raise RuntimeError(str(error)) from error

    def _spawn_process(self) -> None:
        command = str(self.config.get("command", "")).strip()
        if not command:
            raise RuntimeError(f'MCP server "{self.server_name}" has no command configured.')
        args = list(self.config.get("args", []) or [])
        _validate_mcp_command(command)
        _validate_mcp_args(args)
        process_cwd = (Path(self.cwd) / str(self.config["cwd"])).resolve() if self.config.get("cwd") else Path(self.cwd)
        env = {
            **os.environ,
            **{str(k): _interpolate_env(str(v)) for k, v in dict(self.config.get("env", {}) or {}).items()},
        }
        popen_kwargs: dict[str, Any] = {}
        if os.name == "nt":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = subprocess.SW_HIDE
            popen_kwargs = {"creationflags": 0x08000000 | 0x00000200, "startupinfo": si}
            argv = ["cmd.exe", "/c", command, *args]
        else:
            argv = [command, *args]
        try:
            self.process = process_service.Popen(  # noqa: S603
                argv,
                persistent=True,
                cwd=str(process_cwd),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                **popen_kwargs,
            )
        except FileNotFoundError:
            raise RuntimeError(
                f"Command not found: {command}. Install it first and ensure it is available in PATH."
            ) from None
        self.stderr_lines = []
        with self._lock:
            self._pending = {}
        self._stderr_thread = threading.Thread(target=self._consume_stderr, daemon=True)
        self._stderr_thread.start()

    def _consume_stderr(self) -> None:
        assert self.process is not None and self.process.stderr is not None
        for line in self.process.stderr:
            try:
                if text := line.decode("utf-8", errors="replace").strip():
                    self.stderr_lines = [*self.stderr_lines, text][-8:]
            except Exception:
                continue

    def _ensure_stdout_thread(self) -> None:
        if self._stdout_thread is None:
            self._stdout_thread = threading.Thread(target=self._consume_stdout, daemon=True)
            self._stdout_thread.start()

    def _consume_stdout(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        try:
            while line_bytes := self.process.stdout.readline():
                try:
                    line = line_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                if not line.strip():
                    continue
                if line.lower().startswith("content-length:"):
                    if not self._read_content_length_message(line):
                        return
                else:
                    try:
                        self._handle_message(json.loads(line.strip()))
                    except json.JSONDecodeError:
                        continue
        finally:
            if self.process:
                err = {"error": {"code": -1, "message": f"MCP server process exited (code={self.process.poll()})"}}
                with self._lock:
                    for q in list(self._pending.values()):
                        q.put(err)
                    self._pending.clear()

    def _read_content_length_message(self, first_header: str) -> bool:
        assert self.process is not None and self.process.stdout is not None
        headers = [first_header.rstrip("\r\n")]
        while True:
            if not (next_bytes := self.process.stdout.readline()):
                return False
            try:
                next_line = next_bytes.decode("utf-8").rstrip("\r\n")
            except UnicodeDecodeError:
                return False
            if not next_line:
                break
            headers.append(next_line)
        content_length = 0
        for hdr in headers:
            if hdr.lower().startswith("content-length:"):
                try:
                    content_length = int(hdr.split(":", 1)[1].strip())
                except ValueError:
                    pass
                break
        if content_length <= 0:
            return True
        if len(body := self.process.stdout.read(content_length)) < content_length:
            return False
        try:
            self._handle_message(json.loads(body.decode("utf-8")))
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass
        return True

    def _process_alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def _restart(self) -> ToolResult | None:
        self.close()
        try:
            self.start()
        except Exception as error:  # noqa: BLE001
            return ToolResult(ok=False, output=str(error))
        return None

    def _handle_message(self, message: dict[str, Any]) -> None:
        if isinstance(mid := message.get("id"), int):
            with self._lock:
                if (q := self._pending.pop(mid, None)) is not None:
                    q.put(message)

    def send(self, message: dict[str, Any]) -> None:
        if self.process is None or self.process.stdin is None:
            raise RuntimeError(f'MCP server "{self.server_name}" is not running.')
        payload = json.dumps(message, ensure_ascii=False).encode("utf-8")
        frame = (
            payload + b"\n"
            if self.protocol == "newline-json"
            else f"Content-Length: {len(payload)}\r\n\r\n".encode() + payload
        )
        self.process.stdin.write(frame)
        self.process.stdin.flush()
        self._ensure_stdout_thread()

    def notify(self, method: str, params: Any) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method: str, params: Any, timeout_seconds: float | None = None) -> Any:
        timeout_seconds = self.timeouts.call if timeout_seconds is None else timeout_seconds
        message_id = self.next_id
        self.next_id += 1
        response_queue: Queue[Any] = Queue(maxsize=1)
        with self._lock:
            self._pending[message_id] = response_queue
        self.send({"jsonrpc": "2.0", "id": message_id, "method": method, "params": params})
        try:
            deadline = time.monotonic() + timeout_seconds
            while True:
                raise_if_cancelled()
                if scope := current_scope():
                    scope.check_cancelled()
                if (remaining := deadline - time.monotonic()) <= 0:
                    raise Empty()
                try:
                    message = response_queue.get(timeout=min(0.05, remaining))
                    break
                except Empty:
                    continue
        except Empty as error:
            stderr = "\n".join(self.stderr_lines)
            raise RuntimeError(
                f"MCP {self.server_name}: request timed out for {method}" + (f"\n{stderr}" if stderr else "")
            ) from error
        finally:
            with self._lock:
                self._pending.pop(message_id, None)
        if message.get("error"):
            _raise_rpc_error(self.server_name, message["error"])
        return message.get("result")

    def call_tool(self, name: str, input_data: Any) -> ToolResult:
        def _invoke() -> ToolResult:
            return _format_tool_call_result(
                self.request(
                    "tools/call", {"name": name, "arguments": input_data or {}}, timeout_seconds=self.timeouts.call
                )
            )

        if not self._process_alive():
            if (failure := self._restart()) is not None:
                return failure
            try:
                return _invoke()
            except Exception as error:  # noqa: BLE001
                return ToolResult(ok=False, output=str(error))
        try:
            return _invoke()
        except Exception as error:  # noqa: BLE001
            return ToolResult(ok=False, output=str(error), status="unknown")

    def close(self) -> None:
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
            for q in pending:
                q.put({"error": {"message": f'MCP server "{self.server_name}" closed before completing the request.'}})
        if self.process is not None:
            proc, job = self.process, getattr(self.process, "_pepsi_job", None)
            try:
                process_service.stop(proc, job)
            finally:
                if job is not None:
                    job.close()
                self.process = None
        self.protocol = self._stdout_thread = self._stderr_thread = None
