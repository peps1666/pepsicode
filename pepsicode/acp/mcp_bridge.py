"""Validate and translate ACP client-supplied ``mcpServers`` into PepsiCode MCP configs."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from pepsicode.logging_config import get_logger
from pepsicode.mcp.security import _validate_mcp_args, _validate_mcp_command

logger = get_logger("acp")
_MAX_CLIENT_MCP_SERVERS = 16


def _parse_kv_pairs(raw: Any) -> dict[str, str]:
    items = (
        raw.items()
        if isinstance(raw, dict)
        else ((i.get("name"), i.get("value")) for i in raw if isinstance(i, dict))
        if isinstance(raw, list)
        else ()
    )
    return {k.strip(): str(v) for k, v in items if isinstance(k, str) and k.strip() and v is not None}


def parse_acp_mcp_servers(raw_servers: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw_servers, list) or not raw_servers:
        return {}
    parsed: dict[str, dict[str, Any]] = {}
    for entry in raw_servers[:_MAX_CLIENT_MCP_SERVERS]:
        if not isinstance(entry, dict):
            continue
        if not isinstance(raw_name := entry.get("name"), str) or not (name := raw_name.strip()):
            logger.warning("Skipping ACP mcpServer entry without a valid name")
            continue
        if name in parsed:
            logger.warning("Skipping duplicate ACP mcpServer name %r", name)
            continue
        ttype = str(entry.get("type") or "").strip().lower() or ("http" if entry.get("url") else "stdio")
        if ttype == "sse":
            logger.warning("Skipping ACP mcpServer %r: legacy SSE transport is not supported", name)
        elif ttype == "http":
            if not isinstance(url := entry.get("url"), str) or not (url := url.strip()):
                logger.warning("Skipping ACP HTTP mcpServer %r: missing url", name)
                continue
            u = urlparse(url)
            if u.scheme not in {"http", "https"} or not u.netloc:
                logger.warning("Skipping ACP HTTP mcpServer %r: Unsupported MCP HTTP URL: %r", name, url)
                continue
            hdrs = _parse_kv_pairs(entry.get("headers"))
            parsed[name] = {"url": url, "protocol": "streamable-http", **({"headers": hdrs} if hdrs else {})}
        elif ttype == "stdio":
            if not isinstance(cmd := entry.get("command"), str) or not (cmd := cmd.strip()):
                logger.warning("Skipping ACP stdio mcpServer %r: missing command", name)
                continue
            raw_args = entry.get("args")
            if raw_args is None:
                args: list[str] = []
            elif isinstance(raw_args, list) and all(isinstance(i, str) for i in raw_args):
                args = list(raw_args)
            else:
                logger.warning("Skipping ACP stdio mcpServer %r: invalid args", name)
                continue
            try:
                _validate_mcp_command(cmd)
                _validate_mcp_args(args)
            except RuntimeError as error:
                logger.warning("Rejected ACP stdio mcpServer %r: %s", name, error)
                continue
            env = _parse_kv_pairs(entry.get("env"))
            parsed[name] = {"command": cmd, "args": args, **({"env": env} if env else {})}
        else:
            logger.warning("Skipping ACP mcpServer %r: unsupported type %r", name, ttype)
    return parsed


def merge_client_mcp_runtime(
    runtime: dict[str, Any] | None, client_servers: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    if not client_servers:
        return runtime
    merged = dict((runtime or {}).get("mcpServers") or {})
    for name, cfg in client_servers.items():
        if name in merged:
            logger.info("Keeping configured MCP server %r instead of ACP client override", name)
        else:
            merged[name] = cfg
    return {**(runtime or {}), "mcpServers": merged}
