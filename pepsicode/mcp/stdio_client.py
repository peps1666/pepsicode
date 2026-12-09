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
from pepsicode.version import VERSION

from .protocol import (
    MCP_PROTOCOL_VERSION,
    JsonRpcProtocol,
    _format_prompt_result,
    _format_read_resource_result,
    _format_tool_call_result,
    _interpolate_env,
    _list_paged,
    _timeouts,
)
from .security import _validate_mcp_args, _validate_mcp_command


class StdioMcpClient:
    def __init__(self, server_name: str, config: dict[str, Any], cwd: str) -> None:
        self.server_name = server_name
        self.config = config
        self.cwd = cwd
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
        """Pick the framing used for messages we send.

        The MCP stdio transport is newline-delimited JSON; ``content-length``
        framing is an LSP convention that a few servers borrow.  We therefore
        default to newline-json and only use content-length when the server
        config asks for it explicitly.  Unrecognised values (e.g. the legacy
        ``"auto"``) fall back to the default rather than triggering a probe:
        re-spawning to test a second framing costs a full ``npx`` cold start.

        Inbound framing is still auto-detected in :meth:`_consume_stdout`, so
        a content-length server remains readable either way.
        """
        return "content-length" if self.config.get("protocol") == "content-length" else "newline-json"

    def start(self) -> None:
        if self.process is not None:
            return
        try:
            self._spawn_process()
            self.protocol = self._outbound_protocol()
            self.request(
                "initialize",
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "pepsicode", "version": VERSION},
                },
                timeout_seconds=self.timeouts.init,
            )
            self.notify("notifications/initialized", {})
        except Exception as error:  # noqa: BLE001
            self.close()
            raise RuntimeError(str(error)) from error

    def _spawn_process(self) -> None:
        command = str(self.config.get("command", "")).strip()
        if not command:
            raise RuntimeError(f'MCP server "{self.server_name}" has no command configured.')

        _validate_mcp_command(command)
        _validate_mcp_args(list(self.config.get("args", []) or []))

        process_cwd = Path(self.cwd)
        if self.config.get("cwd"):
            process_cwd = (process_cwd / str(self.config["cwd"])).resolve()
        env = os.environ.copy()
        for key, value in dict(self.config.get("env", {}) or {}).items():
            env[str(key)] = _interpolate_env(str(value))

        args = list(self.config.get("args", []) or [])
        popen_kwargs: dict = {}
        argv: list[str]
        if os.name == "nt":
            # On Windows the Electron host spawns us with no real console
            # (windowsHide). Launching grandchild commands like ``npx`` (a
            # ``.cmd`` batch wrapper that itself spawns node) under the
            # inherited no-console state has been observed to crash the
            # parent Python process with 0xC0000005 (access violation) via
            # cmd.exe handle/console inheritance.
            #
            # Mitigation: CREATE_NO_WINDOW gives the child its own console
            # that is never displayed, so it neither inherits nor pops up the
            # parent's console state.
            #
            # Do NOT use DETACHED_PROCESS here.  Combined with the cmd.exe
            # wrapper below it silently severs the child's stdin/stdout
            # redirection, so every request times out and no stdio MCP server
            # can connect at all.  CREATE_NO_WINDOW provides the same console
            # isolation while keeping the pipes intact.
            CREATE_NEW_PROCESS_GROUP = 0x00000200
            CREATE_NO_WINDOW = 0x08000000
            popen_kwargs["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP

            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = subprocess.SW_HIDE
            popen_kwargs["startupinfo"] = startupinfo

            # Route commands through cmd.exe /c so batch wrappers (npx.cmd,
            # etc.) resolve and run in the child's own context instead of
            # relying on Python's implicit PATHEXT extension resolution.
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
                text = line.decode("utf-8", errors="replace").strip()
                if text:
                    self.stderr_lines.append(text)
                    self.stderr_lines = self.stderr_lines[-8:]
            except Exception:
                continue

    def _ensure_stdout_thread(self) -> None:
        if self._stdout_thread is not None:
            return
        self._stdout_thread = threading.Thread(target=self._consume_stdout, daemon=True)
        self._stdout_thread.start()

    def _consume_stdout(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        try:
            while True:
                line_bytes = self.process.stdout.readline()
                if not line_bytes:
                    break

                try:
                    line = line_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    continue

                if not line.strip():
                    continue

                # Inbound framing is decided per message.  Outbound framing
                # stays on ``self.protocol`` and is not changed by what the
                # server sends back.
                if line.lower().startswith("content-length:"):
                    if not self._read_content_length_message(line):
                        return
                else:
                    try:
                        self._handle_message(json.loads(line.strip()))
                    except json.JSONDecodeError:
                        continue
        finally:
            # Notify pending requests when the process exits.
            if self.process:
                exit_code = self.process.poll()
                error_msg = {"error": {"code": -1, "message": f"MCP server process exited (code={exit_code})"}}
                with self._lock:
                    for req_id, q in list(self._pending.items()):
                        q.put(error_msg)
                    self._pending.clear()

    def _read_content_length_message(self, first_header: str) -> bool:
        """Read one Content-Length framed message.  Return False at EOF."""
        assert self.process is not None and self.process.stdout is not None
        header_lines = [first_header.rstrip("\r\n")]
        while True:
            next_line_bytes = self.process.stdout.readline()
            if not next_line_bytes:
                return False
            try:
                next_line = next_line_bytes.decode("utf-8")
            except UnicodeDecodeError:
                return False
            if next_line.rstrip("\r\n") == "":
                break
            header_lines.append(next_line.rstrip("\r\n"))

        content_length = 0
        for header in header_lines:
            if header.lower().startswith("content-length:"):
                try:
                    content_length = int(header.split(":", 1)[1].strip())
                except ValueError:
                    pass
                break

        if content_length <= 0:
            return True
        body_bytes = self.process.stdout.read(content_length)
        if len(body_bytes) < content_length:
            return False
        try:
            self._handle_message(json.loads(body_bytes.decode("utf-8")))
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass
        return True

    def _process_alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def _restart(self) -> ToolResult | None:
        """Close a dead server and initialize it again.  None means it is up."""
        self.close()
        try:
            self.start()
        except Exception as error:  # noqa: BLE001 - caller returns this to the model
            return ToolResult(ok=False, output=str(error))
        return None

    def _handle_message(self, message: dict[str, Any]) -> None:
        message_id = message.get("id")
        if not isinstance(message_id, int):
            return
        with self._lock:
            queue = self._pending.pop(message_id, None)
            if queue is not None:
                queue.put(message)

    def send(self, message: dict[str, Any]) -> None:
        if self.process is None or self.process.stdin is None:
            raise RuntimeError(f'MCP server "{self.server_name}" is not running.')

        payload_bytes = json.dumps(message, ensure_ascii=False).encode("utf-8")

        if self.protocol == "newline-json":
            self.process.stdin.write(payload_bytes + b"\n")
            self.process.stdin.flush()
            self._ensure_stdout_thread()
            return

        header = f"Content-Length: {len(payload_bytes)}\r\n\r\n".encode()
        self.process.stdin.write(header + payload_bytes)
        self.process.stdin.flush()
        self._ensure_stdout_thread()

    def notify(self, method: str, params: Any) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method: str, params: Any, timeout_seconds: float | None = None) -> Any:
        if timeout_seconds is None:
            timeout_seconds = self.timeouts.call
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
                scope = current_scope()
                if scope:
                    scope.check_cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Empty()
                try:
                    message = response_queue.get(timeout=min(0.05, remaining))
                    break
                except Empty:
                    continue
        except Empty as error:
            with self._lock:
                self._pending.pop(message_id, None)
            stderr = "\n".join(self.stderr_lines)
            raise RuntimeError(
                f"MCP {self.server_name}: request timed out for {method}" + (f"\n{stderr}" if stderr else "")
            ) from error
        finally:
            with self._lock:
                self._pending.pop(message_id, None)
        if message.get("error"):
            details = message["error"].get("data")
            suffix = f"\n{json.dumps(details, indent=2, ensure_ascii=False)}" if details else ""
            raise RuntimeError(f"MCP {self.server_name}: {message['error']['message']}{suffix}")
        return message.get("result")

    def list_tools(self) -> list[dict[str, Any]]:
        return _list_paged(
            lambda method, params, timeout: self.request(method, params, timeout_seconds=timeout),
            "tools/list",
            "tools",
            self.timeouts.list,
        )

    def list_resources(self) -> list[dict[str, Any]]:
        return _list_paged(
            lambda method, params, timeout: self.request(method, params, timeout_seconds=timeout),
            "resources/list",
            "resources",
            self.timeouts.list,
        )

    def read_resource(self, uri: str) -> ToolResult:
        return _format_read_resource_result(
            self.request("resources/read", {"uri": uri}, timeout_seconds=self.timeouts.call)
        )

    def list_prompts(self) -> list[dict[str, Any]]:
        return _list_paged(
            lambda method, params, timeout: self.request(method, params, timeout_seconds=timeout),
            "prompts/list",
            "prompts",
            self.timeouts.list,
        )

    def get_prompt(self, name: str, args: dict[str, str] | None = None) -> ToolResult:
        return _format_prompt_result(
            self.request("prompts/get", {"name": name, "arguments": args or {}}, timeout_seconds=self.timeouts.call)
        )

    def call_tool(self, name: str, input_data: Any) -> ToolResult:
        def _invoke() -> ToolResult:
            return _format_tool_call_result(
                self.request(
                    "tools/call",
                    {"name": name, "arguments": input_data or {}},
                    timeout_seconds=self.timeouts.call,
                )
            )

        if not self._process_alive():
            failure = self._restart()
            if failure is not None:
                return failure
            try:
                return _invoke()
            except Exception as error:  # noqa: BLE001 - restart already used its one attempt
                return ToolResult(ok=False, output=str(error))

        try:
            return _invoke()
        except Exception as error:  # noqa: BLE001
            # A server may commit before its connection dies. Restarting and
            # replaying tools/call would duplicate an external mutation.
            return ToolResult(ok=False, output=str(error), status="unknown")

    def close(self) -> None:
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
            for queue in pending:
                queue.put(
                    {"error": {"message": f'MCP server "{self.server_name}" closed before completing the request.'}}
                )

        if self.process is not None:
            process = self.process
            job = getattr(process, "_pepsi_job", None)
            try:
                process_service.stop(process, job)
            finally:
                if job is not None:
                    job.close()
                self.process = None

        self.protocol = None
        self._stdout_thread = None
        self._stderr_thread = None
