"""Shared MCP client interface, configuration, and result handling."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from pepsicode.tooling import ToolResult
from pepsicode.version import VERSION

JsonRpcProtocol = str
MCP_PROTOCOL_VERSION = "2024-11-05"
_INIT_PARAMS = {
    "protocolVersion": MCP_PROTOCOL_VERSION,
    "capabilities": {},
    "clientInfo": {"name": "pepsicode", "version": VERSION},
}
MAX_TOOL_NAME_LENGTH = 64
DEFAULT_INIT_TIMEOUT, DEFAULT_LIST_TIMEOUT, DEFAULT_CALL_TIMEOUT = 30.0, 30.0, 120.0
_MAX_LIST_PAGES = 50


@dataclass(slots=True, frozen=True)
class McpTimeouts:
    init: float = DEFAULT_INIT_TIMEOUT
    list: float = DEFAULT_LIST_TIMEOUT
    call: float = DEFAULT_CALL_TIMEOUT


def _positive_float(value: Any, fallback: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return fallback
    return parsed if parsed > 0 else fallback


def _timeouts(config: dict[str, Any]) -> McpTimeouts:
    return McpTimeouts(
        init=_positive_float(config.get("initTimeout"), DEFAULT_INIT_TIMEOUT),
        list=_positive_float(config.get("listTimeout"), DEFAULT_LIST_TIMEOUT),
        call=_positive_float(config.get("timeout"), DEFAULT_CALL_TIMEOUT),
    )


@runtime_checkable
class McpClient(Protocol):
    server_name: str

    @property
    def protocol(self) -> JsonRpcProtocol | None: ...
    def start(self) -> None: ...
    def list_tools(self) -> list[dict[str, Any]]: ...
    def list_resources(self) -> list[dict[str, Any]]: ...
    def read_resource(self, uri: str) -> ToolResult: ...
    def list_prompts(self) -> list[dict[str, Any]]: ...
    def get_prompt(self, name: str, args: dict[str, str] | None = None) -> ToolResult: ...
    def call_tool(self, name: str, input_data: Any) -> ToolResult: ...
    def close(self) -> None: ...


class _McpRpcMixin:
    timeouts: McpTimeouts

    def _rpc(self, method: str, params: Any, timeout: float) -> Any:
        raise NotImplementedError

    def list_tools(self) -> list[dict[str, Any]]:
        return _list_paged(self._rpc, "tools/list", "tools", self.timeouts.list)

    def list_resources(self) -> list[dict[str, Any]]:
        return _list_paged(self._rpc, "resources/list", "resources", self.timeouts.list)

    def read_resource(self, uri: str) -> ToolResult:
        return _format_read_resource_result(self._rpc("resources/read", {"uri": uri}, self.timeouts.call))

    def list_prompts(self) -> list[dict[str, Any]]:
        return _list_paged(self._rpc, "prompts/list", "prompts", self.timeouts.list)

    def get_prompt(self, name: str, args: dict[str, str] | None = None) -> ToolResult:
        return _format_prompt_result(
            self._rpc("prompts/get", {"name": name, "arguments": args or {}}, self.timeouts.call)
        )


def _raise_rpc_error(server_name: str, error: dict[str, Any]) -> None:
    details = error.get("data")
    suffix = f"\n{json.dumps(details, indent=2, ensure_ascii=False)}" if details else ""
    raise RuntimeError(f"MCP {server_name}: {error['message']}{suffix}")


def _interpolate_env(value: str) -> str:
    return re.sub(
        r"\$([A-Za-z_][A-Za-z0-9_]*)|\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
        lambda m: os.environ.get(m.group(1) or m.group(2), m.group(0)),
        value,
    )


@dataclass(slots=True)
class McpServerSummary:
    name: str
    command: str
    status: str
    toolCount: int
    error: str | None = None
    protocol: str | None = None
    resourceCount: int | None = None
    promptCount: int | None = None
    toolNames: list[str] | None = None
    readOnly: bool = False


def _sanitize_tool_segment(value: str) -> str:
    return "".join(c.lower() if c.isalnum() or c in {"_", "-"} else "_" for c in value).strip("_") or "tool"


def _wrapped_tool_name(server_name: str, tool_name: str, taken: set[str]) -> str:
    full = f"mcp__{_sanitize_tool_segment(server_name)}__{_sanitize_tool_segment(tool_name)}"
    if len(full) > MAX_TOOL_NAME_LENGTH:
        digest = hashlib.sha1(full.encode("utf-8")).hexdigest()[:6]
        full = f"{full[: MAX_TOOL_NAME_LENGTH - len(digest) - 1]}_{digest}"
    if full not in taken:
        taken.add(full)
        return full
    for counter in range(2, 1000):
        suffix = f"_{counter}"
        if (cand := full[: MAX_TOOL_NAME_LENGTH - len(suffix)] + suffix) not in taken:
            taken.add(cand)
            return cand
    taken.add(full)
    return full


def _is_declared_read_only(declaration: Any, tool_name: str) -> bool:
    if declaration == "*":
        return True
    return isinstance(declaration, (list, tuple, set)) and tool_name in {str(i) for i in declaration}


def _normalize_input_schema(schema: dict[str, Any] | None) -> dict[str, Any]:
    return schema if isinstance(schema, dict) else {"type": "object", "additionalProperties": True}


def _list_paged(request: Any, method: str, key: str, timeout: float) -> list[dict[str, Any]]:
    items, cursor = [], None
    for _ in range(_MAX_LIST_PAGES):
        result = request(method, {"cursor": cursor} if cursor else {}, timeout)
        if not isinstance(result, dict):
            break
        if isinstance(batch := result.get(key) or [], list):
            items.extend(i for i in batch if isinstance(i, dict))
        if not isinstance(next_cursor := result.get("nextCursor"), str) or not next_cursor:
            break
        cursor = next_cursor
    return items


def _jdump(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False)


def _format_content_block(block: Any) -> str:
    return (
        str(block["text"])
        if isinstance(block, dict) and block.get("type") == "text" and "text" in block
        else _jdump(block)
    )


def _format_tool_call_result(result: Any) -> ToolResult:
    if not isinstance(result, dict):
        return ToolResult(ok=True, output=_jdump(result))
    parts = []
    if isinstance(content := result.get("content"), list) and content:
        parts.append("\n\n".join(_format_content_block(b) for b in content))
    if "structuredContent" in result:
        parts.append("STRUCTURED_CONTENT:\n" + _jdump(result["structuredContent"]))
    return ToolResult(ok=not bool(result.get("isError")), output="\n\n".join(parts or [_jdump(result)]).strip())


def _format_read_resource_result(result: Any) -> ToolResult:
    if not isinstance(result, dict):
        return ToolResult(ok=False, output=_jdump(result))
    if not (contents := result.get("contents", [])):
        return ToolResult(ok=True, output="No resource contents returned.")
    rendered = []
    for item in contents:
        hdr = (
            "\n".join(
                [
                    f"URI: {item.get('uri', '(unknown)')}",
                    *([f"MIME: {item['mimeType']}"] if item.get("mimeType") else []),
                ]
            )
            + "\n\n"
        )
        body = (
            item["text"]
            if isinstance(item.get("text"), str)
            else ("BLOB:\n" + item["blob"] if isinstance(item.get("blob"), str) else _jdump(item))
        )
        rendered.append(hdr + body)
    return ToolResult(ok=True, output="\n\n".join(rendered))


def _format_prompt_result(result: Any) -> ToolResult:
    if not isinstance(result, dict):
        return ToolResult(ok=False, output=_jdump(result))
    header = f"DESCRIPTION: {result['description']}\n\n" if result.get("description") else ""
    body_parts = []
    for msg in result.get("messages", []):
        content = msg.get("content")
        rendered = (
            content
            if isinstance(content, str)
            else "\n".join(str(p["text"]) if isinstance(p, dict) and "text" in p else _jdump(p) for p in content)
            if isinstance(content, list)
            else _jdump(content)
        )
        body_parts.append(f"[{msg.get('role', 'unknown')}]\n{rendered}")
    return ToolResult(ok=True, output=(header + "\n\n".join(body_parts)).strip() or _jdump(result))
