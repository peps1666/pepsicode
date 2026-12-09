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


class HttpMcpClient:
    """通过 Streamable HTTP（HTTP POST）与 MCP 服务器通信的客户端。"""

    def __init__(self, server_name: str, config: dict[str, Any], cwd: str) -> None:
        self.server_name = server_name
        self.config = config
        self.cwd = cwd
        self.url: str = str(config.get("url", ""))
        self.protocol: JsonRpcProtocol = "streamable-http"
        self.timeouts = _timeouts(config)
        self.next_id = 1
        self._headers: dict[str, str] = {}
        # Assigned from the initialize response; the Streamable HTTP transport
        # requires it to be echoed on every subsequent request.
        self._session_id: str | None = None
        self._build_headers()

    def _build_headers(self) -> None:
        """构建请求头：先注入 Bearer Token，再合并用户自定义 headers。"""
        # 从 token 存储注入 Bearer Token
        try:
            from pepsicode.config import read_mcp_tokens

            tokens = read_mcp_tokens()
            token = tokens.get(self.server_name)
            if token:
                self._headers["Authorization"] = f"Bearer {token}"
        except (OSError, ValueError) as error:
            logging.getLogger(__name__).debug("MCP token loading failed (%s)", type(error).__name__)

        # 合并用户自定义 headers（支持 $ENV_VAR 插值）
        for key, value in self.config.get("headers", {}).items():
            self._headers[str(key)] = _interpolate_env(str(value))

    def start(self) -> None:
        """发送 initialize 握手请求，并记录服务器返回的会话 ID。"""
        if not self.url:
            raise RuntimeError(f'MCP server "{self.server_name}" has no url configured.')
        self._request(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "pepsicode", "version": VERSION},
            },
            timeout_seconds=self.timeouts.init,
            capture_session=True,
        )
        self._notify("notifications/initialized", {})

    def _request_headers(self) -> dict[str, str]:
        """构建每次请求的头部：基础头 + 协议版本 + 会话 ID。"""
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
            **self._headers,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    def _request(
        self,
        method: str,
        params: Any,
        timeout_seconds: float | None = None,
        *,
        capture_session: bool = False,
    ) -> Any:
        """发送 JSON-RPC 请求并等待响应。"""
        if timeout_seconds is None:
            timeout_seconds = self.timeouts.call
        scope = current_scope()
        if scope:
            scope.check_cancelled()
            if scope.deadline is not None:
                timeout_seconds = min(timeout_seconds, max(0.01, scope.deadline - time.monotonic()))
        message_id = self.next_id
        self.next_id += 1
        payload = {
            "jsonrpc": "2.0",
            "id": message_id,
            "method": method,
            "params": params,
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.url, data=body, headers=self._request_headers(), method="POST")
        try:
            with cancellable_response(urllib.request.urlopen(req, timeout=timeout_seconds)) as resp:
                raw = resp.read().decode("utf-8")
                if capture_session:
                    session_id = resp.headers.get("Mcp-Session-Id")
                    if session_id:
                        self._session_id = str(session_id)
        except urllib.error.HTTPError as e:
            error_body = ""
            try:
                error_body = e.read().decode("utf-8", errors="replace")
            except (OSError, http.client.HTTPException) as error:
                logging.getLogger(__name__).debug("MCP HTTP error body could not be read (%s)", type(error).__name__)
            raise RuntimeError(
                f"MCP {self.server_name}: HTTP {e.code} {e.reason}" + (f"\n{error_body}" if error_body else "")
            ) from e
        except urllib.error.URLError as e:
            raise RuntimeError(f"MCP {self.server_name}: connection failed: {e.reason}") from e

        # 解析响应（可能是 SSE 格式或纯 JSON）
        result = self._parse_response(raw, message_id=message_id)
        if result.get("error"):
            details = result["error"].get("data")
            suffix = f"\n{json.dumps(details, indent=2, ensure_ascii=False)}" if details else ""
            raise RuntimeError(f"MCP {self.server_name}: {result['error']['message']}{suffix}")
        return result.get("result")

    def _parse_response(self, raw: str, *, message_id: int | None = None) -> dict[str, Any]:
        """解析 HTTP 响应体。SSE 里取 id 与本次请求匹配的 JSON-RPC 消息。"""
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
        messages: list[dict[str, Any]] = []
        for line in raw.split("\n"):
            line = line.strip()
            if not line.startswith("data:"):
                continue
            data_str = line[len("data:") :].strip()
            if not data_str or data_str == "[DONE]":
                continue
            try:
                payload = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                messages.append(payload)
        if message_id is not None:
            for item in messages:
                if item.get("id") == message_id:
                    return item
            raise RuntimeError(f"MCP {self.server_name}: response did not include JSON-RPC id {message_id}")
        if messages:
            return messages[-1]
        raise RuntimeError(f"MCP {self.server_name}: failed to parse response:\n{raw[:500]}")

    def _notify(self, method: str, params: Any) -> None:
        """发送 JSON-RPC 通知（无 id，不等待响应）。"""
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.url, data=body, headers=self._request_headers(), method="POST")
        try:
            urllib.request.urlopen(req, timeout=self.timeouts.list).read()
        except (OSError, http.client.HTTPException) as error:
            logging.getLogger(__name__).debug("MCP notification delivery failed (%s)", type(error).__name__)

    def list_tools(self) -> list[dict[str, Any]]:
        return _list_paged(
            lambda method, params, timeout: self._request(method, params, timeout_seconds=timeout),
            "tools/list",
            "tools",
            self.timeouts.list,
        )

    def list_resources(self) -> list[dict[str, Any]]:
        return _list_paged(
            lambda method, params, timeout: self._request(method, params, timeout_seconds=timeout),
            "resources/list",
            "resources",
            self.timeouts.list,
        )

    def read_resource(self, uri: str) -> ToolResult:
        return _format_read_resource_result(
            self._request("resources/read", {"uri": uri}, timeout_seconds=self.timeouts.call)
        )

    def list_prompts(self) -> list[dict[str, Any]]:
        return _list_paged(
            lambda method, params, timeout: self._request(method, params, timeout_seconds=timeout),
            "prompts/list",
            "prompts",
            self.timeouts.list,
        )

    def get_prompt(self, name: str, args: dict[str, str] | None = None) -> ToolResult:
        return _format_prompt_result(
            self._request("prompts/get", {"name": name, "arguments": args or {}}, timeout_seconds=self.timeouts.call)
        )

    def call_tool(self, name: str, input_data: Any) -> ToolResult:
        return _format_tool_call_result(
            self._request(
                "tools/call",
                {"name": name, "arguments": input_data or {}},
                timeout_seconds=self.timeouts.call,
            )
        )

    def close(self) -> None:
        """结束 Streamable HTTP 会话（若服务器分配了 session id）。"""
        if not self._session_id or not self.url:
            return
        req = urllib.request.Request(self.url, headers=self._request_headers(), method="DELETE")
        try:
            urllib.request.urlopen(req, timeout=self.timeouts.list).read()
        except (OSError, http.client.HTTPException) as error:
            logging.getLogger(__name__).debug("MCP HTTP session cleanup failed (%s)", type(error).__name__)
        finally:
            self._session_id = None
