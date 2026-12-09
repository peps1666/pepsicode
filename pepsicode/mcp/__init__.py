"""MCP clients and tool registration with the legacy module's import surface.

Private re-exports support explicit imports by existing consumers and tests.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
import urllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from queue import Empty, Queue
from typing import Any, Protocol, runtime_checkable

from pepsicode.cancellation import cancellable_response, raise_if_cancelled
from pepsicode.execution import process as process_service
from pepsicode.execution.runtime import current_scope
from pepsicode.tooling import ToolCapability, ToolDefinition, ToolResult
from pepsicode.version import VERSION

from .http_client import HttpMcpClient
from .protocol import (  # noqa: F401
    _MAX_LIST_PAGES,
    DEFAULT_CALL_TIMEOUT,
    DEFAULT_INIT_TIMEOUT,
    DEFAULT_LIST_TIMEOUT,
    MAX_TOOL_NAME_LENGTH,
    MCP_PROTOCOL_VERSION,
    JsonRpcProtocol,
    McpClient,
    McpServerSummary,
    McpTimeouts,
    _format_content_block,
    _format_prompt_result,
    _format_read_resource_result,
    _format_tool_call_result,
    _interpolate_env,
    _is_declared_read_only,
    _list_paged,
    _normalize_input_schema,
    _positive_float,
    _sanitize_tool_segment,
    _timeouts,
    _wrapped_tool_name,
)
from .registry import _create_client, _McpProbe, _probe_mcp_server, create_mcp_backed_tools  # noqa: F401
from .security import ALLOWED_COMMANDS, DANGEROUS_SHELL_CHARS, _validate_mcp_args, _validate_mcp_command  # noqa: F401
from .stdio_client import StdioMcpClient

__all__ = [
    "ALLOWED_COMMANDS",
    "DANGEROUS_SHELL_CHARS",
    "DEFAULT_CALL_TIMEOUT",
    "DEFAULT_INIT_TIMEOUT",
    "DEFAULT_LIST_TIMEOUT",
    "MAX_TOOL_NAME_LENGTH",
    "MCP_PROTOCOL_VERSION",
    "VERSION",
    "Any",
    "Empty",
    "HttpMcpClient",
    "JsonRpcProtocol",
    "McpClient",
    "McpServerSummary",
    "McpTimeouts",
    "Path",
    "Protocol",
    "Queue",
    "StdioMcpClient",
    "ThreadPoolExecutor",
    "ToolCapability",
    "ToolDefinition",
    "ToolResult",
    "annotations",
    "asdict",
    "cancellable_response",
    "create_mcp_backed_tools",
    "current_scope",
    "dataclass",
    "field",
    "hashlib",
    "json",
    "os",
    "process_service",
    "raise_if_cancelled",
    "runtime_checkable",
    "subprocess",
    "threading",
    "time",
    "urllib",
]
