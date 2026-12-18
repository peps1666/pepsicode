"""MCP client for the Streamable HTTP transport."""

from __future__ import annotations

import http.client
import json
import logging
import time
import urllib.error
import urllib.request
from typing import Any

from pepsicode.cancellation import cancellable_response
from pepsicode.execution.runtime import current_scope
from pepsicode.tooling import ToolResult

from .protocol import (
    _INIT_PARAMS,
    MCP_PROTOCOL_VERSION,
    JsonRpcProtocol,
    _format_tool_call_result,
    _interpolate_env,
    _McpRpcMixin,
    _raise_rpc_error,
    _timeouts,
)


class HttpMcpClient(_McpRpcMixin):
    def __init__(self, server_name: str, config: dict[str, Any], cwd: str) -> None:
        self.server_name, self.config, self.cwd = server_name, config, cwd
        self.url: str = str(config.get("url", ""))
        self.protocol: JsonRpcProtocol = "streamable-http"
        self.timeouts = _timeouts(config)
        self.next_id, self._headers, self._session_id = 1, {}, None
        self._build_headers()

    def _rpc(self, method: str, params: Any, timeout: float) -> Any:
        return self._request(method, params, timeout_seconds=timeout)

    def _build_headers(self) -> None:
        try:
            from pepsicode.config import read_mcp_tokens

            if token := read_mcp_tokens().get(self.server_name):
                self._headers["Authorization"] = f"Bearer {token}"
        except (OSError, ValueError) as error:
            logging.getLogger(__name__).debug("MCP token loading failed (%s)", type(error).__name__)
        for k, v in self.config.get("headers", {}).items():
            self._headers[str(k)] = _interpolate_env(str(v))

    def start(self) -> None:
        if not self.url:
            raise RuntimeError(f'MCP server "{self.server_name}" has no url configured.')
        self._request("initialize", _INIT_PARAMS, timeout_seconds=self.timeouts.init, capture_session=True)
        self._notify("notifications/initialized", {})

    def _request_headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
            **self._headers,
            **({"Mcp-Session-Id": self._session_id} if self._session_id else {}),
        }

    def _request(
        self, method: str, params: Any, timeout_seconds: float | None = None, *, capture_session: bool = False
    ) -> Any:
        timeout_seconds = self.timeouts.call if timeout_seconds is None else timeout_seconds
        if scope := current_scope():
            scope.check_cancelled()
            if scope.deadline is not None:
                timeout_seconds = min(timeout_seconds, max(0.01, scope.deadline - time.monotonic()))
        message_id = self.next_id
        self.next_id += 1
        body = json.dumps(
            {"jsonrpc": "2.0", "id": message_id, "method": method, "params": params}, ensure_ascii=False
        ).encode("utf-8")
        req = urllib.request.Request(self.url, data=body, headers=self._request_headers(), method="POST")
        try:
            with cancellable_response(urllib.request.urlopen(req, timeout=timeout_seconds)) as resp:
                raw = resp.read().decode("utf-8")
                if capture_session and (sid := resp.headers.get("Mcp-Session-Id")):
                    self._session_id = str(sid)
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="replace")
            except (OSError, http.client.HTTPException) as err:
                logging.getLogger(__name__).debug("MCP HTTP error body could not be read (%s)", type(err).__name__)
            raise RuntimeError(
                f"MCP {self.server_name}: HTTP {e.code} {e.reason}" + (f"\n{err_body}" if err_body else "")
            ) from e
        except urllib.error.URLError as e:
            raise RuntimeError(f"MCP {self.server_name}: connection failed: {e.reason}") from e
        result = self._parse_response(raw, message_id=message_id)
        if result.get("error"):
            _raise_rpc_error(self.server_name, result["error"])
        return result.get("result")

    def _parse_response(self, raw: str, *, message_id: int | None = None) -> dict[str, Any]:
        try:
            if isinstance(parsed := json.loads(raw), dict):
                return parsed
        except json.JSONDecodeError:
            pass
        messages: list[dict[str, Any]] = []
        for line in raw.split("\n"):
            if not (stripped := line.strip()).startswith("data:"):
                continue
            data_str = stripped[5:].strip()
            if not data_str or data_str == "[DONE]":
                continue
            try:
                if isinstance(payload := json.loads(data_str), dict):
                    messages.append(payload)
            except json.JSONDecodeError:
                continue
        if message_id is not None:
            for item in messages:
                if item.get("id") == message_id:
                    return item
            raise RuntimeError(f"MCP {self.server_name}: response did not include JSON-RPC id {message_id}")
        if messages:
            return messages[-1]
        raise RuntimeError(f"MCP {self.server_name}: failed to parse response:\n{raw[:500]}")

    def _notify(self, method: str, params: Any) -> None:
        body = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}, ensure_ascii=False).encode("utf-8")
        try:
            urllib.request.urlopen(
                urllib.request.Request(self.url, data=body, headers=self._request_headers(), method="POST"),
                timeout=self.timeouts.list,
            ).read()
        except (OSError, http.client.HTTPException) as err:
            logging.getLogger(__name__).debug("MCP notification delivery failed (%s)", type(err).__name__)

    def call_tool(self, name: str, input_data: Any) -> ToolResult:
        return _format_tool_call_result(
            self._request(
                "tools/call", {"name": name, "arguments": input_data or {}}, timeout_seconds=self.timeouts.call
            )
        )

    def close(self) -> None:
        if not self._session_id or not self.url:
            return
        try:
            urllib.request.urlopen(
                urllib.request.Request(self.url, headers=self._request_headers(), method="DELETE"),
                timeout=self.timeouts.list,
            ).read()
        except (OSError, http.client.HTTPException) as err:
            logging.getLogger(__name__).debug("MCP HTTP session cleanup failed (%s)", type(err).__name__)
        finally:
            self._session_id = None
