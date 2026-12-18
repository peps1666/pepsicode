"""Connect configured MCP servers and register their tools in the harness."""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Any

from pepsicode import mcp
from pepsicode.tooling import ToolCapability, ToolDefinition, ToolResult

from .protocol import (
    McpClient,
    McpServerSummary,
    _is_declared_read_only,
    _normalize_input_schema,
    _wrapped_tool_name,
)


def _create_client(server_name: str, config: dict[str, Any], cwd: str) -> McpClient:
    return (mcp.HttpMcpClient if config.get("url") else mcp.StdioMcpClient)(server_name, config, cwd)


@dataclass(slots=True)
class _McpProbe:
    name: str
    config: dict[str, Any]
    status: str
    client: McpClient | None = None
    descriptors: list[dict[str, Any]] = field(default_factory=list)
    resources: list[dict[str, Any]] = field(default_factory=list)
    prompts: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None


def _try_list(fn):
    try:
        return fn()
    except Exception:  # noqa: BLE001
        return []


def _probe_mcp_server(server_name: str, config: dict[str, Any], cwd: str) -> _McpProbe:
    if config.get("enabled") is False:
        return _McpProbe(name=server_name, config=config, status="disabled")
    client: McpClient | None = None
    try:
        client = mcp._create_client(server_name, config, cwd)
        client.start()
        return _McpProbe(
            name=server_name,
            config=config,
            status="connected",
            client=client,
            descriptors=client.list_tools(),
            resources=_try_list(client.list_resources),
            prompts=_try_list(client.list_prompts),
        )
    except Exception as error:  # noqa: BLE001
        if client is not None:
            try:
                client.close()
            except Exception as ce:  # noqa: BLE001
                logging.getLogger(__name__).debug("MCP probe cleanup failed (%s)", type(ce).__name__)
        return _McpProbe(name=server_name, config=config, status="error", error=str(error))


def _wrap_tool(
    client: McpClient, server_name: str, descriptor: dict[str, Any], read_only_decl: Any, taken_names: set[str]
) -> ToolDefinition:
    desc_name = str(descriptor.get("name", "tool"))
    wrapped = _wrapped_tool_name(server_name, desc_name, taken_names)
    read_only = _is_declared_read_only(read_only_decl, desc_name)

    def _run(input_data: Any, _context, *, _c=client, _dn=desc_name, _n=wrapped, _ro=read_only):
        if not _ro:
            if _context.permissions is None:
                raise PermissionError("MCP mutations require an approval provider")
            granted = _context.external_grant == (_n, json.dumps(input_data, sort_keys=True, ensure_ascii=False))
            _context.external_grant = None
            if not granted and not (outcome := _context.permissions.check_mcp_tool(_n, input_data)).is_allowed:
                raise PermissionError(outcome.denial_message(scope=_n))
            _context.effect_state = "unknown"
        result = _c.call_tool(_dn, input_data)
        if not _ro and result.ok:
            _context.effect_state = "completed"
        return result

    return ToolDefinition(
        name=wrapped,
        description=f"[MCP {server_name}/{desc_name}] "
        + str(descriptor.get("description") or f"Call MCP tool {desc_name} from server {server_name}."),
        input_schema=_normalize_input_schema(descriptor.get("inputSchema")),
        validator=lambda v: v,
        run=_run,
        capabilities={ToolCapability.READ_ONLY} if read_only else set(),
        observation_trust="external_declaration" if read_only else "unreviewed",
    )


def _find_client(clients: list[McpClient], server: str) -> McpClient | None:
    return next((c for c in clients if c.server_name == server), None)


_OPT_SERVER_SCHEMA = {"type": "object", "properties": {"server": {"type": "string"}}}


def _opt_server(v: Any) -> dict[str, Any]:
    return {"server": v.get("server")} if isinstance(v, dict) else {"server": None}


def _ro_tool(name: str, desc: str, schema: dict[str, Any], run, validator=lambda v: v) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        description=desc,
        input_schema=schema,
        validator=validator,
        run=run,
        capabilities={ToolCapability.READ_ONLY},
    )


def _register_resource_tools(
    tools: list[ToolDefinition], clients: list[McpClient], resource_index: dict[str, dict[str, Any]]
) -> None:
    if not resource_index:
        return

    def _read_resource(input_data: dict, _context) -> ToolResult:
        if (c := _find_client(clients, input_data["server"])) is None:
            return ToolResult(ok=False, output=f"Unknown MCP server: {input_data['server']}")
        return c.read_resource(input_data["uri"])

    tools.extend(
        [
            _ro_tool(
                "list_mcp_resources",
                "List available MCP resources exposed by connected MCP servers.",
                _OPT_SERVER_SCHEMA,
                lambda d, _ctx: ToolResult(
                    ok=True,
                    output="\n".join(
                        f"{e['serverName']}: {e['resource'].get('uri')}"
                        + (f" ({e['resource'].get('name')})" if e["resource"].get("name") else "")
                        + (f" - {e['resource'].get('description')}" if e["resource"].get("description") else "")
                        for e in resource_index.values()
                        if not d.get("server") or e["serverName"] == d["server"]
                    )
                    or "No MCP resources available.",
                ),
                _opt_server,
            ),
            _ro_tool(
                "read_mcp_resource",
                "Read a specific MCP resource by server and URI.",
                {
                    "type": "object",
                    "properties": {"server": {"type": "string"}, "uri": {"type": "string"}},
                    "required": ["server", "uri"],
                },
                _read_resource,
            ),
        ]
    )


def _register_prompt_tools(
    tools: list[ToolDefinition], clients: list[McpClient], prompt_index: dict[str, dict[str, Any]]
) -> None:
    if not prompt_index:
        return

    def _get_prompt(input_data: dict, _context) -> ToolResult:
        if (c := _find_client(clients, input_data["server"])) is None:
            return ToolResult(ok=False, output=f"Unknown MCP server: {input_data['server']}")
        return c.get_prompt(input_data["name"], input_data.get("arguments"))

    tools.extend(
        [
            _ro_tool(
                "list_mcp_prompts",
                "List available MCP prompts exposed by connected MCP servers.",
                _OPT_SERVER_SCHEMA,
                lambda d, _ctx: ToolResult(
                    ok=True,
                    output="\n".join(
                        f"{e['serverName']}: {e['prompt'].get('name')}"
                        + (
                            " args=["
                            + ", ".join(
                                f"{a.get('name')}{'*' if a.get('required') else ''}"
                                for a in e["prompt"].get("arguments", [])
                            )
                            + "]"
                            if e["prompt"].get("arguments")
                            else ""
                        )
                        + (f" - {e['prompt'].get('description')}" if e["prompt"].get("description") else "")
                        for e in prompt_index.values()
                        if not d.get("server") or e["serverName"] == d["server"]
                    )
                    or "No MCP prompts available.",
                ),
                _opt_server,
            ),
            _ro_tool(
                "get_mcp_prompt",
                "Fetch a rendered MCP prompt by server, prompt name, and optional arguments.",
                {
                    "type": "object",
                    "properties": {
                        "server": {"type": "string"},
                        "name": {"type": "string"},
                        "arguments": {"type": "object"},
                    },
                    "required": ["server", "name"],
                },
                _get_prompt,
            ),
        ]
    )


def create_mcp_backed_tools(*, cwd: str, mcp_servers: dict[str, dict[str, Any]]) -> dict[str, Any]:
    clients: list[McpClient] = []
    tools: list[ToolDefinition] = []
    servers: list[dict[str, Any]] = []
    resource_index: dict[str, dict[str, Any]] = {}
    prompt_index: dict[str, dict[str, Any]] = {}
    taken_names: set[str] = set()
    try:
        items = list(mcp_servers.items())
        probes: list[_McpProbe] = []
        if items:
            with ThreadPoolExecutor(max_workers=min(8, len(items))) as pool:
                probes = [
                    f.result() for f in [pool.submit(mcp._probe_mcp_server, name, cfg, cwd) for name, cfg in items]
                ]
        for probe in probes:
            name, cfg = probe.name, probe.config
            if probe.status == "disabled" or probe.status != "connected" or probe.client is None:
                servers.append(
                    asdict(
                        McpServerSummary(
                            name=name,
                            command=cfg.get("command", ""),
                            status="disabled" if probe.status == "disabled" else "error",
                            toolCount=0,
                            error=None if probe.status == "disabled" else probe.error,
                            protocol=cfg.get("protocol"),
                        )
                    )
                )
                continue
            clients.append(probe.client)
            for res in probe.resources:
                resource_index[f"{name}:{res.get('uri')}"] = {"serverName": name, "resource": res}
            for pr in probe.prompts:
                prompt_index[f"{name}:{pr.get('name')}"] = {"serverName": name, "prompt": pr}
            ro_decl = cfg.get("readOnlyTools")
            wrapped = [_wrap_tool(probe.client, name, d, ro_decl, taken_names) for d in probe.descriptors]
            tools.extend(wrapped)
            servers.append(
                asdict(
                    McpServerSummary(
                        name=name,
                        command=cfg.get("command", ""),
                        status="connected",
                        toolCount=len(probe.descriptors),
                        protocol=probe.client.protocol,
                        resourceCount=len(probe.resources),
                        promptCount=len(probe.prompts),
                        toolNames=[t.name for t in wrapped],
                        readOnly=ro_decl == "*",
                    )
                )
            )
    except Exception:
        for client in clients:
            try:
                client.close()
            except Exception as err:
                logging.getLogger(__name__).debug(
                    "MCP client cleanup after registry failure failed (%s)", type(err).__name__
                )
        raise
    _register_resource_tools(tools, clients, resource_index)
    _register_prompt_tools(tools, clients, prompt_index)

    def dispose() -> list[None]:
        return [client.close() for client in clients]

    return {"tools": tools, "servers": servers, "dispose": dispose}
