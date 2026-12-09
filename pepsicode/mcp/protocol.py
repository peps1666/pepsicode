"""Shared MCP client interface, configuration, and result handling."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from pepsicode.tooling import ToolResult

JsonRpcProtocol = str  # "content-length" | "newline-json" | "streamable-http"

# MCP protocol revision advertised during the initialize handshake.
MCP_PROTOCOL_VERSION = "2024-11-05"

# Anthropic caps tool names at 64 characters (``^[a-zA-Z0-9_-]{1,64}$``).
MAX_TOOL_NAME_LENGTH = 64

# Timeout defaults, in seconds.  These are deliberately generous: ``npx``
# alone costs ~1.7s to start on Windows, and a cold package fetch costs
# several seconds more, so a tight handshake budget makes stdio servers
# fail to connect at all.
DEFAULT_INIT_TIMEOUT = 30.0
DEFAULT_LIST_TIMEOUT = 30.0
DEFAULT_CALL_TIMEOUT = 120.0

# Cap on tools/resources/prompts list pages.  A server that never clears
# nextCursor must not loop forever.
_MAX_LIST_PAGES = 50


@dataclass(slots=True, frozen=True)
class McpTimeouts:
    """Per-server timeout budget, resolved from config with defaults."""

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
    """Read ``initTimeout`` / ``listTimeout`` / ``timeout`` from a server config."""
    return McpTimeouts(
        init=_positive_float(config.get("initTimeout"), DEFAULT_INIT_TIMEOUT),
        list=_positive_float(config.get("listTimeout"), DEFAULT_LIST_TIMEOUT),
        call=_positive_float(config.get("timeout"), DEFAULT_CALL_TIMEOUT),
    )


@runtime_checkable
class McpClient(Protocol):
    """MCP 客户端统一接口，stdio 和 HTTP 传输都实现此协议。"""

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


def _interpolate_env(value: str) -> str:
    """Replace $VAR or ${VAR} with os.environ values."""
    import re

    def _replace(match: re.Match[str]) -> str:
        var_name = match.group(1) or match.group(2)
        return os.environ.get(var_name, match.group(0))

    return re.sub(r"\$([A-Za-z_][A-Za-z0-9_]*)|\$\{([A-Za-z_][A-Za-z0-9_]*)\}", _replace, value)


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
    # Registered (wrapped) tool names, so callers can reference the real
    # names instead of guessing them from the server name.
    toolNames: list[str] | None = None
    # True when the server config declares every tool read-only, which skips
    # the approval gate.  Shown in /mcp so that choice is visible.
    readOnly: bool = False


def _sanitize_tool_segment(value: str) -> str:
    """Make a string safe for use as a tool name component (lowercase, alphanum only)."""
    normalized = "".join(char.lower() if char.isalnum() or char in {"_", "-"} else "_" for char in value)
    normalized = normalized.strip("_")
    return normalized or "tool"


def _wrapped_tool_name(server_name: str, tool_name: str, taken: set[str]) -> str:
    """Build the ``mcp__<server>__<tool>`` alias, respecting the API name limit.

    Names longer than :data:`MAX_TOOL_NAME_LENGTH` are truncated and given a
    short stable hash suffix derived from the full name, so a long server or
    tool name degrades into a unique alias instead of a 400 from the API.
    ``taken`` is mutated with the returned name to guarantee uniqueness within
    a single registry.
    """
    full = f"mcp__{_sanitize_tool_segment(server_name)}__{_sanitize_tool_segment(tool_name)}"

    if len(full) > MAX_TOOL_NAME_LENGTH:
        digest = hashlib.sha1(full.encode("utf-8")).hexdigest()[:6]
        full = f"{full[: MAX_TOOL_NAME_LENGTH - len(digest) - 1]}_{digest}"

    if full not in taken:
        taken.add(full)
        return full

    # Collision (two distinct MCP tools sanitized to the same alias): append a
    # counter, trimming from the left to stay within the limit.
    for counter in range(2, 1000):
        suffix = f"_{counter}"
        candidate = full[: MAX_TOOL_NAME_LENGTH - len(suffix)] + suffix
        if candidate not in taken:
            taken.add(candidate)
            return candidate

    taken.add(full)
    return full


def _is_declared_read_only(declaration: Any, tool_name: str) -> bool:
    """Whether a server config declares ``tool_name`` as side-effect free.

    ``readOnlyTools`` accepts ``"*"`` (the whole server is read-only) or a list
    of tool names.  Anything else — including the field being absent — means
    the tool is treated as potentially side-effecting and goes through the
    approval gate.
    """
    if declaration == "*":
        return True
    if isinstance(declaration, (list, tuple, set)):
        return tool_name in {str(item) for item in declaration}
    return False


def _normalize_input_schema(schema: dict[str, Any] | None) -> dict[str, Any]:
    return schema if isinstance(schema, dict) else {"type": "object", "additionalProperties": True}


def _list_paged(request: Any, method: str, key: str, timeout: float) -> list[dict[str, Any]]:
    """Follow ``nextCursor`` until the list is complete or the page cap is hit."""
    items: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(_MAX_LIST_PAGES):
        params: dict[str, Any] = {}
        if cursor:
            params["cursor"] = cursor
        result = request(method, params, timeout)
        if not isinstance(result, dict):
            break
        batch = result.get(key) or []
        if isinstance(batch, list):
            items.extend(item for item in batch if isinstance(item, dict))
        next_cursor = result.get("nextCursor")
        if not isinstance(next_cursor, str) or not next_cursor:
            break
        cursor = next_cursor
    return items


def _format_content_block(block: Any) -> str:
    if not isinstance(block, dict):
        return json.dumps(block, indent=2, ensure_ascii=False)
    if block.get("type") == "text" and "text" in block:
        return str(block["text"])
    return json.dumps(block, indent=2, ensure_ascii=False)


def _format_tool_call_result(result: Any) -> ToolResult:
    if not isinstance(result, dict):
        return ToolResult(ok=True, output=json.dumps(result, indent=2, ensure_ascii=False))
    parts: list[str] = []
    content = result.get("content")
    if isinstance(content, list) and content:
        parts.append("\n\n".join(_format_content_block(block) for block in content))
    if "structuredContent" in result:
        parts.append("STRUCTURED_CONTENT:\n" + json.dumps(result["structuredContent"], indent=2, ensure_ascii=False))
    if not parts:
        parts.append(json.dumps(result, indent=2, ensure_ascii=False))
    return ToolResult(ok=not bool(result.get("isError")), output="\n\n".join(parts).strip())


def _format_read_resource_result(result: Any) -> ToolResult:
    if not isinstance(result, dict):
        return ToolResult(ok=False, output=json.dumps(result, indent=2, ensure_ascii=False))
    contents = result.get("contents", [])
    if not contents:
        return ToolResult(ok=True, output="No resource contents returned.")
    rendered = []
    for item in contents:
        header_lines = [f"URI: {item.get('uri', '(unknown)')}"]
        if item.get("mimeType"):
            header_lines.append(f"MIME: {item['mimeType']}")
        header = "\n".join(header_lines) + "\n\n"
        if isinstance(item.get("text"), str):
            rendered.append(header + item["text"])
        elif isinstance(item.get("blob"), str):
            rendered.append(header + "BLOB:\n" + item["blob"])
        else:
            rendered.append(header + json.dumps(item, indent=2, ensure_ascii=False))
    return ToolResult(ok=True, output="\n\n".join(rendered))


def _format_prompt_result(result: Any) -> ToolResult:
    if not isinstance(result, dict):
        return ToolResult(ok=False, output=json.dumps(result, indent=2, ensure_ascii=False))
    header = f"DESCRIPTION: {result['description']}\n\n" if result.get("description") else ""
    body_parts = []
    for message in result.get("messages", []):
        role = message.get("role", "unknown")
        content = message.get("content")
        if isinstance(content, str):
            rendered = content
        elif isinstance(content, list):
            rendered = "\n".join(
                str(part["text"])
                if isinstance(part, dict) and "text" in part
                else json.dumps(part, indent=2, ensure_ascii=False)
                for part in content
            )
        else:
            rendered = json.dumps(content, indent=2, ensure_ascii=False)
        body_parts.append(f"[{role}]\n{rendered}")
    output = (header + "\n\n".join(body_parts)).strip()
    return ToolResult(ok=True, output=output or json.dumps(result, indent=2, ensure_ascii=False))
