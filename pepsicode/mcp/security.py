"""Validate configured MCP stdio commands and arguments."""

from __future__ import annotations

import os
from pathlib import Path


def _words(s: str) -> set[str]:
    return set(s.split())


DANGEROUS_SHELL_CHARS = set("|&;`$(){}<>\n\r")
ALLOWED_COMMANDS = _words(
    "node npm npx python python3 pip pip3 uv deno bun cargo go java javac ruby gem dotnet curl wget"
)
_DANGEROUS_SHELLS = ("cmd.exe", "command.com", "powershell.exe", "pwsh.exe")
_STD_UNIX_DIRS = (
    "/usr/bin",
    "/usr/local/bin",
    "/usr/local/sbin",
    "/usr/sbin",
    "/opt",
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/Cellar",
    "/snap/bin",
    "/home/linuxbrew/.linuxbrew/bin",
)


def _validate_mcp_command(command: str) -> None:
    if ".." in command.replace("\\", "/").split("/"):
        raise RuntimeError("Invalid MCP command: contains path traversal characters")
    normalized = Path(command).resolve().as_posix()
    if "~" in command or "~" in normalized:
        raise RuntimeError("Invalid MCP command: contains path traversal characters")
    base = Path(command).name.lower().removesuffix(".exe")
    if Path(command).is_absolute():
        home = str(Path.home().as_posix())
        allowed_dirs = [
            *_STD_UNIX_DIRS,
            f"{home}/.local/bin",
            f"{home}/.cargo/bin",
            f"{home}/.nvm",
            *(["C:/Program Files", "C:/Program Files (x86)", "C:/Windows/System32"] if os.name == "nt" else []),
        ]
        norm_low = normalized.lower()
        if not any(norm_low.startswith(d.lower()) for d in allowed_dirs) and base not in ALLOWED_COMMANDS:
            raise RuntimeError(
                f'MCP command "{command}" is not in the allowed list. '
                "Use a whitelisted command or place the executable in a standard system directory."
            )
        if any(norm_low.endswith(d) for d in _DANGEROUS_SHELLS):
            raise RuntimeError(
                f'MCP command "{command}" is a dangerous system shell. '
                "Direct execution of shells is not allowed for security reasons."
            )
        return
    if base not in ALLOWED_COMMANDS:
        raise RuntimeError(
            f'MCP command "{command}" is not in the allowed list. '
            f"Allowed commands: {', '.join(sorted(ALLOWED_COMMANDS))}. Use absolute paths for custom commands."
        )


def _validate_mcp_args(args: list[str]) -> None:
    for arg in args:
        for char in arg:
            if char in DANGEROUS_SHELL_CHARS:
                raise RuntimeError(
                    f"Invalid MCP argument: contains dangerous shell character '{char}'. "
                    "MCP server arguments cannot contain shell metacharacters for security reasons."
                )
