"""Validate configured MCP stdio commands and arguments."""

from __future__ import annotations

import os
from pathlib import Path

# Shell metacharacters forbidden in MCP server arguments to prevent injection
DANGEROUS_SHELL_CHARS = set("|&;`$(){}<>\n\r")

# Allowlist of permitted commands (common MCP server commands)
ALLOWED_COMMANDS = {
    "node",
    "npm",
    "npx",
    "python",
    "python3",
    "pip",
    "pip3",
    "uv",
    "deno",
    "bun",
    "cargo",
    "go",
    "java",
    "javac",
    "ruby",
    "gem",
    "dotnet",
    "curl",
    "wget",
}


def _validate_mcp_command(command: str) -> None:
    """Validate that an MCP command is safe to execute."""
    raw_parts = command.replace("\\", "/").split("/")
    if ".." in raw_parts:
        raise RuntimeError("Invalid MCP command: contains path traversal characters")

    normalized = Path(command).resolve().as_posix()

    if "~" in command or "~" in normalized:
        raise RuntimeError("Invalid MCP command: contains path traversal characters")

    base_command = Path(command).name.lower()
    # Strip the .exe suffix
    if base_command.endswith(".exe"):
        base_command = base_command[:-4]

    if Path(command).is_absolute():
        # Check whether the command lives in a common system directory.
        # Compare posix paths: Path.resolve().as_posix() uses forward slashes
        # even on Windows, so the allowlist has to as well.
        home_posix = str(Path.home().as_posix())
        allowed_system_dirs = [
            "/usr/bin",
            "/usr/local/bin",
            "/usr/local/sbin",
            "/usr/sbin",
            "/opt",
            # macOS Homebrew
            "/opt/homebrew/bin",
            "/opt/homebrew/sbin",  # Apple Silicon
            "/usr/local/Cellar",  # Intel
            # Linux extras
            "/snap/bin",  # Ubuntu Snap
            "/home/linuxbrew/.linuxbrew/bin",  # Homebrew on Linux
            # User-level tool directories (pip --user, pipx, cargo, nvm, etc.)
            f"{home_posix}/.local/bin",
            f"{home_posix}/.cargo/bin",
            f"{home_posix}/.nvm",
        ]
        if os.name == "nt":
            allowed_system_dirs.extend(
                [
                    "C:/Program Files",
                    "C:/Program Files (x86)",
                    "C:/Windows/System32",
                ]
            )

        is_in_allowed_dir = any(normalized.lower().startswith(d.lower()) for d in allowed_system_dirs)

        # Not in an allowed system directory and not in the allowlist
        if not is_in_allowed_dir and base_command not in ALLOWED_COMMANDS:
            raise RuntimeError(
                f'MCP command "{command}" is not in the allowed list. '
                f"Use a whitelisted command or place the executable in a standard system directory."
            )

        # use shell
        dangerous_shells = ["cmd.exe", "command.com", "powershell.exe", "pwsh.exe"]
        if any(normalized.lower().endswith(d) for d in dangerous_shells):
            raise RuntimeError(
                f'MCP command "{command}" is a dangerous system shell. '
                f"Direct execution of shells is not allowed for security reasons."
            )
        return

    if base_command not in ALLOWED_COMMANDS:
        raise RuntimeError(
            f'MCP command "{command}" is not in the allowed list. '
            f"Allowed commands: {', '.join(sorted(ALLOWED_COMMANDS))}. "
            f"Use absolute paths for custom commands."
        )


def _validate_mcp_args(args: list[str]) -> None:
    """Validate that MCP arguments contain no dangerous shell metacharacters."""
    for arg in args:
        for char in arg:
            if char in DANGEROUS_SHELL_CHARS:
                raise RuntimeError(
                    f"Invalid MCP argument: contains dangerous shell character '{char}'. "
                    f"MCP server arguments cannot contain shell metacharacters for security reasons."
                )
