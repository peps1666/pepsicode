from __future__ import annotations

from typing import Any

from pepsicode.config import (
    get_mcp_config_path,
    load_scoped_mcp_servers,
    read_mcp_tokens,
    save_mcp_tokens,
    save_scoped_mcp_servers,
)
from pepsicode.context.skills import discover_skills, install_skill, remove_managed_skill


def _print_usage() -> None:
    print(
        "pepsicode management commands\n\n"
        "pepsicode mcp list [--project]\n"
        "pepsicode mcp add <name> [--project] [--url <url>] [--header KEY=VALUE ...]\n"
        "    [--protocol <auto|content-length|newline-json|streamable-http>]\n"
        "    [--env KEY=VALUE ...] -- <command> [args...]\n"
        "pepsicode mcp remove <name> [--project]\n"
        "pepsicode mcp login <name> --token <bearer-token>\n"
        "pepsicode mcp logout <name>\n\n"
        "pepsicode skills list\n"
        "pepsicode skills add <path-to-skill-or-dir> [--name <name>] [--project]\n"
        "pepsicode skills remove <name> [--project]"
    )


def _parse_scope(args: list[str]) -> tuple[str, list[str]]:
    rest = list(args)
    if "--project" in rest:
        rest.remove("--project")
        return "project", rest
    return "user", rest


def _take_option(args: list[str], name: str) -> str | None:
    if name not in args:
        return None
    i = args.index(name)
    if i + 1 >= len(args):
        raise RuntimeError(f"Missing value for {name}")
    val = args[i + 1]
    del args[i : i + 2]
    return val


def _take_repeat_option(args: list[str], name: str) -> list[str]:
    values: list[str] = []
    while (val := _take_option(args, name)) is not None:
        values.append(val)
    return values


def _parse_env_pairs(values: list[str]) -> dict[str, str]:
    env: dict[str, str] = {}
    for entry in values:
        if "=" not in entry or not (key := entry.split("=", 1)[0].strip()):
            raise RuntimeError(f"Invalid --env value: {entry}")
        env[key] = entry.split("=", 1)[1]
    return env


def _handle_mcp_command(cwd: str, args: list[str]) -> bool:
    if not args:
        _print_usage()
        return True
    sub, *rest_args = args
    scope, rest = _parse_scope(rest_args)
    if sub == "list":
        if not (servers := load_scoped_mcp_servers(scope, cwd)):
            print(f"No MCP servers configured in {get_mcp_config_path(scope, cwd)}.")
            return True
        for name, s in servers.items():
            if s.get("url"):
                print(f"{name}: url={s['url']} type=http")
            else:
                proto = f" protocol={s['protocol']}" if s.get("protocol") else ""
                print(f"{name}: {s['command']} {' '.join(s.get('args', []))}{proto}".strip())
        return True
    if sub == "add":
        if "--" not in rest:
            raise RuntimeError("Use `--` before the MCP command.")
        idx = rest.index("--")
        head, cmd_parts = rest[:idx], rest[idx + 1 :]
        if not head or not cmd_parts:
            raise RuntimeError("Missing MCP server name or command.")
        name = head.pop(0)
        url, proto = _take_option(head, "--url"), _take_option(head, "--protocol")
        env, headers = (
            _parse_env_pairs(_take_repeat_option(head, "--env")),
            _parse_env_pairs(_take_repeat_option(head, "--header")),
        )
        if head:
            raise RuntimeError(f"Unknown arguments: {' '.join(head)}")
        existing = load_scoped_mcp_servers(scope, cwd)
        cfg: dict[str, Any] = {"command": cmd_parts[0], "args": cmd_parts[1:], "env": env or None, "protocol": proto}
        if url:
            cfg["url"] = url
        if headers:
            cfg["headers"] = headers
        existing[name] = cfg
        save_scoped_mcp_servers(scope, existing, cwd)
        print(f"Added MCP server {name} to {get_mcp_config_path(scope, cwd)}")
        return True
    if sub in {"remove", "login", "logout"} and not rest:
        raise RuntimeError("Missing MCP server name.")
    if sub == "remove":
        name, existing = rest[0], load_scoped_mcp_servers(scope, cwd)
        if name not in existing:
            print(f"MCP server {name} not found in {get_mcp_config_path(scope, cwd)}")
        else:
            del existing[name]
            save_scoped_mcp_servers(scope, existing, cwd)
            print(f"Removed MCP server {name} from {get_mcp_config_path(scope, cwd)}")
        return True
    if sub == "login":
        name, token = rest[0], _take_option(rest, "--token")
        if not token:
            raise RuntimeError("Missing --token <bearer-token>.")
        if rest:
            raise RuntimeError(f"Unknown arguments: {' '.join(rest)}")
        tokens = read_mcp_tokens()
        tokens[name] = token
        save_mcp_tokens(tokens)
        print(f"Saved token for MCP server {name}")
        return True
    if sub == "logout":
        name, tokens = rest[0], read_mcp_tokens()
        if name not in tokens:
            print(f"No token found for MCP server {name}")
        else:
            del tokens[name]
            save_mcp_tokens(tokens)
            print(f"Removed token for MCP server {name}")
        return True
    _print_usage()
    return True


def _handle_skills_command(cwd: str, args: list[str]) -> bool:
    if not args:
        _print_usage()
        return True
    sub, *rest_args = args
    scope, rest = _parse_scope(rest_args)
    if sub == "list":
        if not (skills := discover_skills(cwd)):
            print("No skills discovered.")
        for s in skills:
            print(f"{s.name}: {s.description} ({s.path})")
        return True
    if sub == "add":
        if not rest:
            raise RuntimeError("Missing skill source path.")
        res = install_skill(cwd, rest[0], name=_take_option(rest, "--name"), scope=scope)
        print(f"Installed skill {res['name']} at {res['targetPath']}")
        return True
    if sub == "remove":
        if not rest:
            raise RuntimeError("Missing skill name.")
        rem = remove_managed_skill(cwd, rest[0], scope=scope)
        print(
            f"Removed skill {rest[0]} from {rem['targetPath']}"
            if rem["removed"]
            else f"Skill {rest[0]} not found at {rem['targetPath']}"
        )
        return True
    _print_usage()
    return True


def maybe_handle_management_command(cwd: str, argv: list[str]) -> bool:
    if not argv:
        return False
    cat, *rest = argv
    if cat == "mcp":
        return _handle_mcp_command(cwd, rest)
    if cat == "skills":
        return _handle_skills_command(cwd, rest)
    if cat == "service":
        from pepsicode.service.cli import main as service_main

        service_main(rest)
        return True
    if cat in {"help", "--help", "-h"}:
        _print_usage()
        return True
    return False
