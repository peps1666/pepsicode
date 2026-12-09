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
    """根据配置选择 stdio 或 HTTP 传输的 MCP 客户端。"""
    # Resolve the legacy package attributes at call time so monkeypatches apply.
    if config.get("url"):
        return mcp.HttpMcpClient(server_name, config, cwd)
    return mcp.StdioMcpClient(server_name, config, cwd)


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


def _probe_mcp_server(server_name: str, config: dict[str, Any], cwd: str) -> _McpProbe:
    """Connect to one server.  Failures stay on this server."""
    if config.get("enabled") is False:
        return _McpProbe(name=server_name, config=config, status="disabled")
    client: McpClient | None = None
    try:
        client = mcp._create_client(server_name, config, cwd)
        client.start()
        descriptors = client.list_tools()
        try:
            resources = client.list_resources()
        except Exception:  # noqa: BLE001
            resources = []
        try:
            prompts = client.list_prompts()
        except Exception:  # noqa: BLE001
            prompts = []
        return _McpProbe(
            name=server_name,
            config=config,
            status="connected",
            client=client,
            descriptors=descriptors,
            resources=resources,
            prompts=prompts,
        )
    except Exception as error:  # noqa: BLE001
        if client is not None:
            try:
                client.close()
            except Exception as close_error:  # noqa: BLE001
                logging.getLogger(__name__).debug("MCP probe cleanup failed (%s)", type(close_error).__name__)
        return _McpProbe(name=server_name, config=config, status="error", error=str(error))


def _wrap_tool(
    client: McpClient,
    server_name: str,
    descriptor: dict[str, Any],
    read_only_declaration: Any,
    taken_names: set[str],
) -> ToolDefinition:
    descriptor_name = str(descriptor.get("name", "tool"))
    wrapped_name = _wrapped_tool_name(server_name, descriptor_name, taken_names)
    input_schema = _normalize_input_schema(descriptor.get("inputSchema"))
    declared_read_only = _is_declared_read_only(read_only_declaration, descriptor_name)

    def _validator(value: Any) -> Any:
        return value

    def _run(
        input_data: Any,
        _context,
        *,
        _client=client,
        _descriptor_name=descriptor_name,
        _name=wrapped_name,
        _read_only=declared_read_only,
    ):
        if not _read_only:
            if _context.permissions is None:
                raise PermissionError("MCP mutations require an approval provider")
            granted = _context.external_grant == (
                _name,
                json.dumps(input_data, sort_keys=True, ensure_ascii=False),
            )
            _context.external_grant = None
            if not granted:
                outcome = _context.permissions.check_mcp_tool(_name, input_data)
                if not outcome.is_allowed:
                    raise PermissionError(outcome.denial_message(scope=_name))
            _context.effect_state = "unknown"
        result = _client.call_tool(_descriptor_name, input_data)
        if not _read_only and result.ok:
            _context.effect_state = "completed"
        return result

    # Always state the true server/tool identity: the wrapped
    # name may have been truncated to fit the API name limit.
    description = f"[MCP {server_name}/{descriptor_name}] " + str(
        descriptor.get("description") or f"Call MCP tool {descriptor_name} from server {server_name}."
    )

    capabilities: set[ToolCapability] = set()
    if _is_declared_read_only(read_only_declaration, descriptor_name):
        capabilities.add(ToolCapability.READ_ONLY)

    return ToolDefinition(
        name=wrapped_name,
        description=description,
        input_schema=input_schema,
        validator=_validator,
        run=_run,
        capabilities=capabilities,
        observation_trust="external_declaration" if declared_read_only else "unreviewed",
    )


def _register_resource_tools(
    tools: list[ToolDefinition],
    clients: list[McpClient],
    resource_index: dict[str, dict[str, Any]],
) -> None:
    if not resource_index:
        return
    tools.append(
        ToolDefinition(
            name="list_mcp_resources",
            description="List available MCP resources exposed by connected MCP servers.",
            input_schema={"type": "object", "properties": {"server": {"type": "string"}}},
            validator=lambda value: ({"server": value.get("server")} if isinstance(value, dict) else {"server": None}),
            run=lambda input_data, _context: ToolResult(
                ok=True,
                output="\n".join(
                    f"{entry['serverName']}: {entry['resource'].get('uri')}"
                    + (f" ({entry['resource'].get('name')})" if entry["resource"].get("name") else "")
                    + (f" - {entry['resource'].get('description')}" if entry["resource"].get("description") else "")
                    for entry in resource_index.values()
                    if not input_data.get("server") or entry["serverName"] == input_data["server"]
                )
                or "No MCP resources available.",
            ),
            capabilities={ToolCapability.READ_ONLY},
        )
    )

    def _read_resource(input_data: dict, _context) -> ToolResult:
        client = next((item for item in clients if item.server_name == input_data["server"]), None)
        if client is None:
            return ToolResult(ok=False, output=f"Unknown MCP server: {input_data['server']}")
        return client.read_resource(input_data["uri"])

    tools.append(
        ToolDefinition(
            name="read_mcp_resource",
            description="Read a specific MCP resource by server and URI.",
            input_schema={
                "type": "object",
                "properties": {"server": {"type": "string"}, "uri": {"type": "string"}},
                "required": ["server", "uri"],
            },
            validator=lambda value: value,
            run=_read_resource,
            capabilities={ToolCapability.READ_ONLY},
        )
    )


def _register_prompt_tools(
    tools: list[ToolDefinition],
    clients: list[McpClient],
    prompt_index: dict[str, dict[str, Any]],
) -> None:
    if not prompt_index:
        return
    tools.append(
        ToolDefinition(
            name="list_mcp_prompts",
            description="List available MCP prompts exposed by connected MCP servers.",
            input_schema={"type": "object", "properties": {"server": {"type": "string"}}},
            validator=lambda value: ({"server": value.get("server")} if isinstance(value, dict) else {"server": None}),
            run=lambda input_data, _context: ToolResult(
                ok=True,
                output="\n".join(
                    f"{entry['serverName']}: {entry['prompt'].get('name')}"
                    + (
                        " args=["
                        + ", ".join(
                            f"{arg.get('name')}{'*' if arg.get('required') else ''}"
                            for arg in entry["prompt"].get("arguments", [])
                        )
                        + "]"
                        if entry["prompt"].get("arguments")
                        else ""
                    )
                    + (f" - {entry['prompt'].get('description')}" if entry["prompt"].get("description") else "")
                    for entry in prompt_index.values()
                    if not input_data.get("server") or entry["serverName"] == input_data["server"]
                )
                or "No MCP prompts available.",
            ),
            capabilities={ToolCapability.READ_ONLY},
        )
    )

    def _get_prompt(input_data: dict, _context) -> ToolResult:
        client = next((item for item in clients if item.server_name == input_data["server"]), None)
        if client is None:
            return ToolResult(ok=False, output=f"Unknown MCP server: {input_data['server']}")
        return client.get_prompt(input_data["name"], input_data.get("arguments"))

    tools.append(
        ToolDefinition(
            name="get_mcp_prompt",
            description="Fetch a rendered MCP prompt by server, prompt name, and optional arguments.",
            input_schema={
                "type": "object",
                "properties": {
                    "server": {"type": "string"},
                    "name": {"type": "string"},
                    "arguments": {"type": "object"},
                },
                "required": ["server", "name"],
            },
            validator=lambda value: value,
            run=_get_prompt,
            capabilities={ToolCapability.READ_ONLY},
        )
    )


def create_mcp_backed_tools(*, cwd: str, mcp_servers: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Connect to all configured MCP servers and wrap their capabilities as local tools.

    Returns a dict with:
      - tools: list of ToolDefinition (the actual tools the LLM can call)
      - servers: list of server summary dicts (for status display)
      - dispose: callable to shut down all MCP connections
    """
    clients: list[McpClient] = []
    tools: list[ToolDefinition] = []
    servers: list[dict[str, Any]] = []
    resource_index: dict[str, dict[str, Any]] = {}
    prompt_index: dict[str, dict[str, Any]] = {}
    taken_names: set[str] = set()

    try:
        # Connect in parallel.  Tool names are registered afterwards, in config
        # order, so aliases stay deterministic.
        server_items = list(mcp_servers.items())
        probes: list[_McpProbe] = []
        if server_items:
            with ThreadPoolExecutor(max_workers=min(8, len(server_items))) as pool:
                futures = [pool.submit(mcp._probe_mcp_server, name, config, cwd) for name, config in server_items]
                probes = [future.result() for future in futures]

        for probe in probes:
            server_name = probe.name
            config = probe.config
            if probe.status == "disabled":
                servers.append(
                    asdict(
                        McpServerSummary(
                            name=server_name,
                            command=config.get("command", ""),
                            status="disabled",
                            toolCount=0,
                            protocol=config.get("protocol"),
                        )
                    )
                )
                continue
            if probe.status != "connected" or probe.client is None:
                servers.append(
                    asdict(
                        McpServerSummary(
                            name=server_name,
                            command=config.get("command", ""),
                            status="error",
                            toolCount=0,
                            error=probe.error,
                            protocol=config.get("protocol"),
                        )
                    )
                )
                continue

            client = probe.client
            descriptors = probe.descriptors
            resources = probe.resources
            prompts = probe.prompts
            clients.append(client)

            # Index resources and prompts for later meta-tool creation
            for resource in resources:
                resource_index[f"{server_name}:{resource.get('uri')}"] = {
                    "serverName": server_name,
                    "resource": resource,
                }
            for prompt in prompts:
                prompt_index[f"{server_name}:{prompt.get('name')}"] = {"serverName": server_name, "prompt": prompt}

            # Tools the server config declares side-effect free.  These get
            # the READ_ONLY capability, which lets them run in Plan mode and
            # skips the approval prompt.  Everything else is gated.
            read_only_declaration = config.get("readOnlyTools")

            # Wrap each MCP tool as a local ToolDefinition
            # Naming convention: mcp__<server>__<tool>
            server_tool_names: list[str] = []
            for descriptor in descriptors:
                tool = _wrap_tool(client, server_name, descriptor, read_only_declaration, taken_names)
                tools.append(tool)
                server_tool_names.append(tool.name)

            servers.append(
                asdict(
                    McpServerSummary(
                        name=server_name,
                        command=config.get("command", ""),
                        status="connected",
                        toolCount=len(descriptors),
                        protocol=client.protocol,
                        resourceCount=len(resources),
                        promptCount=len(prompts),
                        toolNames=server_tool_names,
                        readOnly=read_only_declaration == "*",
                    )
                )
            )
    except Exception:
        for client in clients:
            try:
                client.close()
            except Exception as error:
                logging.getLogger(__name__).debug(
                    "MCP client cleanup after registry failure failed (%s)", type(error).__name__
                )
        raise

    _register_resource_tools(tools, clients, resource_index)
    _register_prompt_tools(tools, clients, prompt_index)

    def dispose() -> list[None]:
        results: list[None] = []
        for client in clients:
            client.close()
            results.append(None)
        return results

    return {
        "tools": tools,
        "servers": servers,
        "dispose": dispose,
    }
