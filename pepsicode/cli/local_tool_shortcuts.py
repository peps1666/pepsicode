from __future__ import annotations

import re

SKILL_INSTALL_USAGE = (
    "Usage: /skills install find-skills [--global] or /skills install <owner/repo|GitHub URL> <skill> [--global]"
)


def skill_install_shortcut(user_input: str) -> dict | None:
    parts = user_input.split()
    if len(parts) < 3 or parts[:2] != ["/skills", "install"]:
        return None
    source, options = parts[2], parts[3:]
    source, skill = ("vercel-labs/skills", "find-skills") if source == "find-skills" else (source, None)
    source = source.removeprefix("https://github.com/").removesuffix("/").removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*", source):
        return None
    if options and options[0] not in {"--global", "-g"}:
        skill = options.pop(0)
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", skill):
            return None
    if options not in ([], ["--global"], ["-g"]) or not skill:
        return None
    args = [
        "--yes",
        "skills",
        "add",
        source,
        "-a",
        "claude-code",
        "-y",
        "--copy",
        "--skill",
        skill,
        *(["--global"] if options else []),
    ]
    return {"toolName": "run_command", "input": {"command": "npx", "args": args}}


def parse_local_tool_shortcut(user_input: str) -> dict | None:
    if shortcut := skill_install_shortcut(user_input):
        return shortcut
    if user_input.startswith("/ls"):
        d = user_input.replace("/ls", "", 1).strip()
        return {"toolName": "list_files", "input": {"path": d} if d else {}}
    if user_input.startswith("/grep "):
        pat, _, path = user_input[6:].strip().partition("::")
        if not pat.strip():
            return None
        return {
            "toolName": "grep_files",
            "input": {"pattern": pat.strip(), **({"path": path.strip()} if path.strip() else {})},
        }
    if user_input.startswith("/read "):
        return {"toolName": "read_file", "input": {"path": p}} if (p := user_input[6:].strip()) else None
    for prefix, tool in (("/write ", "write_file"), ("/modify ", "modify_file")):
        if user_input.startswith(prefix):
            path, sep, content = user_input[len(prefix) :].partition("::")
            return {"toolName": tool, "input": {"path": path.strip(), "content": content}} if sep else None
    if user_input.startswith("/edit "):
        parts = user_input[6:].split("::")
        return (
            {"toolName": "edit_file", "input": {"path": parts[0].strip(), "search": parts[1], "replace": parts[2]}}
            if len(parts) == 3
            else None
        )
    if user_input.startswith("/patch "):
        parts = user_input[7:].split("::")
        if len(parts) < 3 or len(parts) % 2 == 0:
            return None
        return {
            "toolName": "patch_file",
            "input": {
                "path": parts[0].strip(),
                "replacements": [{"search": parts[i], "replace": parts[i + 1]} for i in range(1, len(parts), 2)],
            },
        }
    if user_input.startswith("/cmd "):
        payload = user_input[5:].strip()
        cwd, sep, cmd_text = payload.partition("::")
        text = cmd_text.strip() if sep else payload
        return (
            {"toolName": "run_command", "input": {"command": text, "cwd": (cwd.strip() if sep else None) or None}}
            if text
            else None
        )
    return None
