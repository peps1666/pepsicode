from __future__ import annotations

import os
import re
import shlex
import subprocess
from collections.abc import Sequence
from pathlib import Path

from pepsicode.cancellation import TurnCancelledError
from pepsicode.core.background_tasks import register_background_shell_task
from pepsicode.execution import process as process_service
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import obj_schema, prop
from pepsicode.workspace import resolve_tool_path


def _words(s: str) -> set[str]:
    return set(s.split())


COMMAND_TIMEOUT = 300
READONLY_COMMANDS = _words(
    "pwd ls find rg grep cat head tail wc sed echo df du whoami dir type where findstr more hostname"
)
DEVELOPMENT_COMMANDS = _words(
    "git npm node python python3 pytest bash sh pip pip3 cargo go make cmake dotnet powershell pwsh cmd"
)
_WIN_BUILTINS = _words(
    "cd chdir cls copy date del dir echo erase md mkdir mklink move rd ren rename rmdir time type ver vol"
)
_NODE_BINS = {"npx", "npx.cmd", "npm", "npm.cmd", "node", "node.exe"}


def split_command_line(command_line: str) -> list[str]:
    if os.name == "nt":
        try:
            return shlex.split(command_line, posix=False)
        except ValueError:
            return command_line.split()
    return shlex.split(command_line, posix=True)


def _is_windows_shell_builtin(command: str) -> bool:
    return os.name == "nt" and command.lower() in _WIN_BUILTINS


def _build_execution_command(
    raw_command: str,
    normalized_command: str,
    normalized_args: Sequence[str],
    *,
    use_shell: bool,
    background_shell: bool,
) -> tuple[str, list[str]]:
    if use_shell:
        shell_cmd = raw_command.strip().removesuffix("&").strip() if background_shell else raw_command
        return (
            ("cmd", ["/d", "/s", "/c", shell_cmd])
            if os.name == "nt"
            else (os.environ.get("SHELL", "/bin/sh"), ["-lc", shell_cmd])
        )
    if _is_windows_shell_builtin(normalized_command):
        quoted = subprocess.list2cmdline(list(normalized_args))
        return "cmd", ["/d", "/s", "/c", f"{normalized_command} {quoted}" if quoted else normalized_command]
    return normalized_command, list(normalized_args)


def _validate(input_data: dict) -> dict:
    command = input_data.get("command")
    if not isinstance(command, str):
        raise ValueError("command is required")
    args = input_data.get("args") or []
    if not isinstance(args, list):
        raise ValueError("args must be a list")
    cwd = input_data.get("cwd")
    if cwd is not None and not isinstance(cwd, str):
        raise ValueError("cwd must be a string")
    timeout = input_data.get("timeout", COMMAND_TIMEOUT)
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= COMMAND_TIMEOUT:
        raise ValueError(f"timeout must be an integer between 1 and {COMMAND_TIMEOUT}")
    return {"command": command, "args": [str(arg) for arg in args], "cwd": cwd, "timeout": timeout}


def _same_executable_token(command: str, token: str) -> bool:
    cmd_name = Path(command).name.lower() if os.name == "nt" else Path(command).name
    tok_name = Path(token).name.lower() if os.name == "nt" else Path(token).name
    if os.name == "nt":
        cmd_name, tok_name = cmd_name.removesuffix(".exe"), tok_name.removesuffix(".exe")
    return cmd_name == tok_name


def _normalize_command_and_args(
    raw_cmd: str, raw_args: Sequence[object], effective_cwd: str, *, preserve_argv: bool
) -> tuple[str, list[str]]:
    if preserve_argv:
        return raw_cmd, [str(a) for a in raw_args]
    trimmed = raw_cmd.strip()
    if raw_args:
        norm_cmd, norm_args = trimmed, [str(a) for a in raw_args]
        if (
            any(ch.isspace() for ch in norm_cmd)
            and not Path(norm_cmd).exists()
            and not (Path(effective_cwd) / norm_cmd).exists()
        ):
            parsed = split_command_line(norm_cmd)
            if parsed:
                first_lookup = parsed[0].lower() if os.name == "nt" else parsed[0]
                if first_lookup in READONLY_COMMANDS or first_lookup in DEVELOPMENT_COMMANDS:
                    norm_cmd, norm_args = parsed[0], [*parsed[1:], *norm_args]
    else:
        parsed = split_command_line(trimmed) if trimmed else []
        norm_cmd, norm_args = (parsed[0], parsed[1:]) if parsed else ("", [])
    lookup = Path(norm_cmd).stem.lower() if os.name == "nt" else Path(norm_cmd).name
    if (
        norm_cmd
        and len(norm_args) >= 2
        and lookup in DEVELOPMENT_COMMANDS
        and _same_executable_token(norm_cmd, norm_args[0])
        and not (Path(effective_cwd) / norm_args[0]).exists()
    ):
        norm_args = norm_args[1:]
    return norm_cmd, norm_args


def _dedupe_shell_command_prefix(raw_command: str, effective_cwd: str) -> str:
    trimmed = raw_command.strip()
    parsed = split_command_line(trimmed) if trimmed else []
    if len(parsed) < 3:
        return raw_command
    lookup = Path(parsed[0]).stem.lower() if os.name == "nt" else Path(parsed[0]).name
    if (
        lookup in DEVELOPMENT_COMMANDS
        and _same_executable_token(parsed[0], parsed[1])
        and not (Path(effective_cwd) / parsed[1]).exists()
    ):
        return re.sub(r"^\s*\S+\s+", "", trimmed, count=1)
    return raw_command


def _run(input_data: dict, context) -> ToolResult:
    environment = {**os.environ, **(getattr(context, "environment", None) or {})}
    effective_cwd = (
        str(resolve_tool_path(context, input_data["cwd"], "command_cwd")) if input_data.get("cwd") else context.cwd
    )
    timeout, preserve_argv = int(input_data.get("timeout", COMMAND_TIMEOUT)), getattr(context, "command_is_argv", False)
    raw_cmd, raw_args = str(input_data.get("command", "")), input_data.get("args") or []
    norm_cmd, norm_args = _normalize_command_and_args(raw_cmd, raw_args, effective_cwd, preserve_argv=preserve_argv)
    if not norm_cmd:
        return ToolResult(ok=False, output="Command not allowed: empty command")
    use_shell = not preserve_argv and not raw_args and any(ch in input_data["command"] for ch in "|&;<>()$`")
    shell_input = (
        _dedupe_shell_command_prefix(input_data["command"], effective_cwd) if use_shell else input_data["command"]
    )
    trimmed = shell_input.strip()
    background_shell = not preserve_argv and not raw_args and trimmed.endswith("&") and not trimmed.endswith("&&")
    if (
        preserve_argv
        and _is_windows_shell_builtin(norm_cmd)
        and any(re.search(r'["&|<>^%!\r\n]', a) for a in norm_args)
    ):
        return ToolResult(
            False,
            "Shell control characters cannot be represented as literal argv for Windows builtins; use a direct executable or wrapper",
            status="blocked",
        )
    lookup = norm_cmd.lower() if os.name == "nt" else norm_cmd
    known = lookup in READONLY_COMMANDS or lookup in DEVELOPMENT_COMMANDS
    command, args = _build_execution_command(
        shell_input, norm_cmd, norm_args, use_shell=use_shell, background_shell=background_shell
    )
    force_reason = (
        None if use_shell or known else f"Unknown command '{norm_cmd}' is not in the built-in read-only/development set"
    )
    if use_shell and background_shell:
        popen_kwargs: dict = (
            {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
            if os.name == "nt"
            else {"start_new_session": True}
        )
        child = process_service.Popen(  # noqa: S603
            [command, *args],
            context=context,
            reason=force_reason,
            persistent=True,
            cwd=effective_cwd,
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            **popen_kwargs,
        )
        if child.pid is None:
            return ToolResult(
                ok=False, output="Failed to get PID for background command. Process may have exited immediately."
            )
        bg = register_background_shell_task(command=trimmed.removesuffix("&").strip(), pid=child.pid, cwd=effective_cwd)
        return ToolResult(
            ok=True,
            output=f"Background command started.\nTASK: {bg.taskId}\nPID: {bg.pid}",
            backgroundTask=bg,
            status="running",
        )
    try:
        completed = process_service.run(
            [command, *args],
            context=context,
            reason=force_reason,
            cwd=effective_cwd,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        output = "\n".join(p for p in (completed.stdout.strip(), completed.stderr.strip()) if p).strip()
        return ToolResult(ok=completed.returncode == 0, output=output, exit_code=completed.returncode)
    except PermissionError as error:
        return ToolResult(False, str(error), status="blocked")
    except FileNotFoundError:
        hint = (
            "Install Node.js (including npm), then restart PepsiCode so it picks up PATH."
            if norm_cmd.lower() in _NODE_BINS
            else "Check that the program is installed and on PATH, and that the working directory exists."
        )
        return ToolResult(False, f"Cannot start '{norm_cmd}'. {hint}")
    except TurnCancelledError as error:
        return ToolResult(False, str(error), status="cancelled")
    except subprocess.TimeoutExpired:
        return ToolResult(
            False,
            f"Command timed out after {timeout} seconds; partial side effects may have occurred.",
            status="timed_out",
        )


run_command_tool = ToolDefinition(
    name="run_command",
    description=(
        "Run a common development command from an allowlist with a literal argv array. For complex multiline "
        "scripts, use a temporary script file or dedicated file tools instead of a long nested python -c string."
    ),
    input_schema=obj_schema(
        {
            "command": prop(
                "string",
                "Executable name only (e.g. 'python', 'git', 'pytest') when 'args' is provided, or a full command string when 'args' is omitted.",
            ),
            "args": prop(
                "array",
                "Literal argv elements AFTER command (do not repeat the executable name in args[0]). One string per argument; omit outer shell quotes.",
                items=prop("string"),
            ),
            "cwd": prop("string"),
            "timeout": prop("integer", minimum=1, maximum=COMMAND_TIMEOUT),
        },
        ["command"],
    ),
    validator=_validate,
    run=_run,
)
