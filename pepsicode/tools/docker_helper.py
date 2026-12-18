from __future__ import annotations

import os
import shlex
import subprocess
from typing import Any

from pepsicode.execution import process as process_service
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._output import truncate_output
from pepsicode.tools._schema import enum_opt, int_range, obj_schema, prop

_ACTIONS = ("ps", "logs", "exec", "compose_ps", "compose_logs", "compose_up", "compose_down", "info")
_COMPOSE_ACTIONS = ("compose_ps", "compose_logs", "compose_up", "compose_down")


def _run_docker(argv: list[str], *, timeout: int, missing: str, cwd: str | None = None) -> tuple[bool, str, str]:
    try:
        result = process_service.run(argv, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        return result.returncode == 0, result.stdout.strip(), result.stderr.strip()
    except subprocess.TimeoutExpired:
        return False, "", f"Command timed out after {timeout} seconds"
    except FileNotFoundError:
        return False, "", missing
    except Exception as error:
        return False, "", str(error)


def _run_docker_command(args: list[str], timeout: int = 30) -> tuple[bool, str, str]:
    return _run_docker(["docker", *args], timeout=timeout, missing="Docker is not installed or not in PATH")


def _run_compose_command(args: list[str], timeout: int = 30, project_dir: str = ".") -> tuple[bool, str, str]:
    return _run_docker(
        ["docker", "compose", *args], timeout=timeout, cwd=project_dir, missing="Docker Compose is not available"
    )


def _format_container_list(containers: list[dict[str, Any]]) -> str:
    if not containers:
        return "No containers found."
    widths = [
        max(base, max((len(c.get(key, "")[:cap]) for c in containers), default=base))
        for key, base, cap in (("id", 12, 12), ("name", 20, None), ("status", 20, None), ("ports", 15, None))
    ]
    w_id, w_name, w_status, w_ports = widths
    header = f"{'ID':<{w_id}} {'NAME':<{w_name}} {'STATUS':<{w_status}} {'PORTS':<{w_ports}} IMAGE"
    rows = [
        f"{c.get('id', '')[:12]:<{w_id}} {c.get('name', ''):<{w_name}} "
        f"{c.get('status', ''):<{w_status}} {c.get('ports', ''):<{w_ports}} {c.get('image', '')}"
        for c in containers
    ]
    return "\n".join(
        [
            "🐳 Docker Containers",
            "=" * 60,
            "",
            header,
            "-" * len(header),
            *rows,
            "",
            f"Total: {len(containers)} container(s)",
        ]
    )


def _parse_container_ps(output: str) -> list[dict[str, Any]]:
    lines = output.strip().split("\n")
    return [
        {
            "id": p[0],
            "image": p[1],
            "command": " ".join(p[2:4]).strip('"'),
            "created": p[4],
            "status": " ".join(p[5:7]),
            "name": p[-1] if len(p) > 7 else "",
            "ports": "",
        }
        for line in lines[1:]
        if len(p := line.split()) >= 7
    ]


def _validate(input_data: dict) -> dict:
    action = enum_opt(input_data, "action", _ACTIONS)
    container, command, service = input_data.get("container"), input_data.get("command"), input_data.get("service")
    tail = int_range(input_data, "tail", 10, 1000, 100)
    timeout = int_range(input_data, "timeout", 10, 300, 30, suffix=" seconds")
    if action in ("logs", "exec") and not container:
        raise ValueError(f"'container' is required when action is '{action}'")
    if action == "exec" and not command:
        raise ValueError("'command' is required when action is 'exec'")
    if action in _COMPOSE_ACTIONS and not service:
        raise ValueError(f"'service' is required when action is '{action}'")
    return {
        "action": action,
        "container": container,
        "command": command,
        "service": service,
        "tail": tail,
        "timeout": timeout,
        "project_dir": input_data.get("project_dir", "."),
        "follow": input_data.get("follow", False),
    }


def _run(input_data: dict, context) -> ToolResult:
    action, container, command = input_data["action"], input_data["container"], input_data["command"]
    service, tail, timeout = input_data["service"], input_data["tail"], input_data["timeout"]
    project_dir = input_data.get("project_dir", ".")
    lines = ["🐳 Docker Helper", "=" * 60, ""]
    try:
        if action == "exec":
            try:
                cmd_parts = shlex.split(command, posix=(os.name != "nt"))
            except ValueError:
                cmd_parts = command.split()
            argv, label, is_compose = ["exec", container, *cmd_parts], "exec", False
        else:
            spec = {
                "ps": (
                    [
                        "ps",
                        "--format",
                        "{{.ID}}\t{{.Image}}\t{{.Command}}\t{{.CreatedAt}}\t{{.Status}}\t{{.Ports}}\t{{.Names}}",
                    ],
                    "ps",
                    False,
                ),
                "logs": (["logs", "--tail", str(tail), container], "logs", False),
                "compose_ps": (["ps", "--format", "json"], "compose ps", True),
                "compose_logs": (["logs", "--tail", str(tail), service], "compose logs", True),
                "compose_up": (["up", "-d", service], "compose up", True),
                "compose_down": (["down", service], "compose down", True),
                "info": (
                    ["info", "--format", "{{.ServerVersion}}\t{{.OperatingSystem}}\t{{.NCPU}} CPUs\t{{.MemTotal}}"],
                    "info",
                    False,
                ),
            }[action]
            argv, label, is_compose = spec
        success, stdout, stderr = (
            _run_compose_command(argv, timeout, project_dir) if is_compose else _run_docker_command(argv, timeout)
        )
        if not success:
            return ToolResult(ok=False, output=f"鉂?Docker {label} failed: {stderr}")
        if action == "ps":
            containers = _parse_container_ps(stdout)
            lines.append(_format_container_list(containers) if containers else "No containers running.")
        elif action in ("logs", "compose_logs"):
            target = f"container: {container}" if action == "logs" else f"service: {service}"
            lines.extend([f"📋 Logs for {target}", f"Last {tail} lines:", "", "-" * 60, stdout])
        elif action == "exec":
            lines.extend([f"✓ Command executed in container: {container}", f"Command: {command}", ""])
            if stdout:
                lines.extend(["Output:", truncate_output(stdout, 3000)])
        elif action == "compose_ps":
            lines.extend([f"📦 Compose Services in {project_dir}", "", truncate_output(stdout, 3000)])
        elif action in ("compose_up", "compose_down"):
            verb = "started" if action == "compose_up" else "stopped"
            lines.extend([f"✓ Service {verb}: {service}", "", *([stdout] if stdout else [])])
        elif action == "info":
            lines.extend(["🐳 Docker System Info", "", stdout])
    except Exception as e:
        return ToolResult(ok=False, output=f"鉂?Error: {e}")
    return ToolResult(ok=True, output="\n".join(lines))


docker_helper_tool = ToolDefinition(
    name="docker_helper",
    description="Manage Docker containers and Compose services. View container logs, execute commands, start/stop services, and inspect Docker system info.",
    input_schema=obj_schema(
        {
            "action": prop("string", "Action to perform", enum=list(_ACTIONS)),
            "container": prop("string", "Container name or ID (required for ps/logs/exec)"),
            "command": prop("string", "Command to execute in container (required for exec)"),
            "service": prop("string", "Service name (required for compose actions)"),
            "tail": prop("number", "Number of log lines to show (default: 100)"),
            "timeout": prop("number", "Timeout in seconds (default: 30)"),
            "project_dir": prop("string", "Docker Compose project directory (default: current directory)"),
        },
        ["action"],
    ),
    validator=_validate,
    run=_run,
)
