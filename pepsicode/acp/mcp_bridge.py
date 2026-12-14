"""Validate and translate ACP client-supplied ``mcpServers`` into PepsiCode MCP configs."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from pepsicode.logging_config import get_logger
from pepsicode.mcp.security import _validate_mcp_args, _validate_mcp_command

logger = get_logger("acp")

_MAX_CLIENT_MCP_SERVERS = 16


def _parse_kv_pairs(raw: Any) -> dict[str, str]:
    """Parse ACP ``[{name, value}]`` lists (or plain dicts) into ``dict[str, str]``."""
    pairs: dict[str, str] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(key, str) and key.strip() and value is not None:
                pairs[key.strip()] = str(value)
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            value = item.get("value")
            if isinstance(name, str) and name.strip() and value is not None:
                pairs[name.strip()] = str(value)
    return pairs


def _validate_http_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Unsupported MCP HTTP URL: {url!r}")


def parse_acp_mcp_servers(raw_servers: Any) -> dict[str, dict[str, Any]]:
    """Translate ACP ``mcpServers`` entries into validated PepsiCode MCP server configs.

    - Supports stdio servers (``type`` omitted or ``"stdio"``) and Streamable HTTP
      servers (``type == "http"``). Legacy ``"sse"`` entries are skipped with a warning.
    - Every stdio server is validated through :mod:`pepsicode.mcp.security`.
    - Client-supplied servers never receive ``readOnlyTools`` so mutating MCP tool
      calls always stay gated by :class:`PermissionManager`.
    """
    if not isinstance(raw_servers, list) or not raw_servers:
        return {}

    parsed: dict[str, dict[str, Any]] = {}
    for entry in raw_servers[:_MAX_CLIENT_MCP_SERVERS]:
        if not isinstance(entry, dict):
            continue
        raw_name = entry.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            logger.warning("Skipping ACP mcpServer entry without a valid name")
            continue
        name = raw_name.strip()
        if name in parsed:
            logger.warning("Skipping duplicate ACP mcpServer name %r", name)
            continue

        transport_type = str(entry.get("type") or "").strip().lower()
        if not transport_type:
            transport_type = "http" if entry.get("url") else "stdio"

        if transport_type == "sse":
            logger.warning("Skipping ACP mcpServer %r: legacy SSE transport is not supported", name)
            continue

        if transport_type == "http":
            url = entry.get("url")
            if not isinstance(url, str) or not url.strip():
                logger.warning("Skipping ACP HTTP mcpServer %r: missing url", name)
                continue
            try:
                _validate_http_url(url.strip())
            except ValueError as error:
                logger.warning("Skipping ACP HTTP mcpServer %r: %s", name, error)
                continue
            config: dict[str, Any] = {
                "url": url.strip(),
                "protocol": "streamable-http",
            }
            headers = _parse_kv_pairs(entry.get("headers"))
            if headers:
                config["headers"] = headers
            parsed[name] = config
            continue

        if transport_type == "stdio":
            command = entry.get("command")
            if not isinstance(command, str) or not command.strip():
                logger.warning("Skipping ACP stdio mcpServer %r: missing command", name)
                continue
            raw_args = entry.get("args")
            args: list[str] = []
            if isinstance(raw_args, list):
                if any(not isinstance(item, str) for item in raw_args):
                    logger.warning("Skipping ACP stdio mcpServer %r: non-string args", name)
                    continue
                args = list(raw_args)
            elif raw_args is not None:
                logger.warning("Skipping ACP stdio mcpServer %r: invalid args", name)
                continue
            try:
                _validate_mcp_command(command.strip())
                _validate_mcp_args(args)
            except RuntimeError as error:
                logger.warning("Rejected ACP stdio mcpServer %r: %s", name, error)
                continue
            stdio_config: dict[str, Any] = {
                "command": command.strip(),
                "args": args,
            }
            env = _parse_kv_pairs(entry.get("env"))
            if env:
                stdio_config["env"] = env
            parsed[name] = stdio_config
            continue

        logger.warning("Skipping ACP mcpServer %r: unsupported type %r", name, transport_type)

    return parsed


def merge_client_mcp_runtime(
    runtime: dict[str, Any] | None, client_servers: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    """Return a shallow runtime copy with client-supplied MCP servers merged non-destructively.

    User-configured MCP servers keep priority on name collisions so an IDE client
    cannot shadow an explicitly configured local server.
    """
    if not client_servers:
        return runtime
    existing = dict((runtime or {}).get("mcpServers") or {})
    merged = dict(existing)
    for name, config in client_servers.items():
        if name in merged:
            logger.info("Keeping configured MCP server %r instead of ACP client override", name)
            continue
        merged[name] = config
    base = dict(runtime) if runtime is not None else {}
    base["mcpServers"] = merged
    return base
