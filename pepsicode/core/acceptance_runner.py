"""Evaluate task criteria and execute verification commands through the tool registry."""

from __future__ import annotations

import hashlib
import re
import subprocess
from tempfile import TemporaryDirectory

from pepsicode.tooling import ToolContext, ToolRegistry


def execution_argv(argv: list[str], *, windows: bool) -> list[str]:
    if windows and argv[0].lower() in {"npm", "pnpm", "yarn", "bun"}:
        # Windows package manager shims require cmd. Reject its expansion and
        # control characters instead of silently changing argv semantics.
        if any(re.search(r'["&|<>^%!\r\n]', arg) for arg in argv):
            raise ValueError(
                "Windows package manager arguments contain shell control characters; use a direct executable or wrapper"
            )
        return ["cmd", "/d", "/s", "/c", subprocess.list2cmdline(argv)]
    return argv


def run_verification_command(tools, data, context, *, cache_prefix, fallback_tool, env=None):
    # Compiled Python files must not leak across acceptance runs, even when a
    # repair keeps its source file size and filesystem timestamp unchanged.
    with TemporaryDirectory(prefix=cache_prefix) as cache:
        context.environment = {"PYTHONPYCACHEPREFIX": cache, "PYTHONDONTWRITEBYTECODE": "1", **(env or {})}
        command_tools = tools if tools.find("run_command") is not None else ToolRegistry([fallback_tool])
        return command_tools.execute("run_command", data, context)


def evaluate_criterion(criterion, task, context, tools, *, hook_engine, files, fallback_tool, argv_builder):
    item = {"criterion_id": criterion["id"], "task_revision": task["revision"], "status": "unknown"}
    try:
        if criterion["kind"].startswith("file_"):
            file = files.snapshot(context, criterion["path"], observe=False)
            passed = file.content is not None
            if criterion["kind"] == "file_absent":
                passed = file.content is None
            if criterion["kind"] == "file_unchanged":
                baseline = task.get("file_baselines", {}).get(criterion["path"])
                if baseline is None:
                    raise ValueError("file_unchanged requires a host baseline captured before task execution")
                passed = file.version == baseline
            if passed and criterion["kind"] == "file_contains":
                passed = criterion["text"] in file.text
            item.update(status="satisfied" if passed else "unsatisfied", path=str(file.path), version=file.version)
        else:
            import os

            context.command_is_argv = True
            context.hooks = hook_engine
            argv = argv_builder(criterion["argv"], windows=os.name == "nt")
            result = run_verification_command(
                tools,
                {"command": argv[0], "args": argv[1:], "timeout": 30},
                context,
                cache_prefix="pepsi-accept-cache-",
                fallback_tool=fallback_tool,
            )
            item.update(
                status="satisfied" if result.ok else "unsatisfied",
                argv=criterion["argv"],
                exit_code=result.exit_code,
                output=result.output[:2000],
                output_sha256=hashlib.sha256(result.output.encode()).hexdigest(),
            )
            if result.status in {"blocked", "unknown", "cancelled", "timed_out"}:
                item["status"] = "unknown"
    except (OSError, ValueError) as error:
        item.update(status="unknown", error=str(error))
    return item


def recheck_file_versions(evidence, roots, *, permissions, scope, files):
    # Commands and human steering can change the world while acceptance
    # runs. No earlier file result or task revision may silently survive.
    for item in evidence:
        if "path" in item:
            try:
                context = ToolContext(roots[item["criterion_id"]], permissions=permissions, execution=scope)
                if files.snapshot(context, item["path"], observe=False).version != item["version"]:
                    item.update(status="unknown", error="File changed during acceptance")
            except (OSError, ValueError) as error:
                item.update(status="unknown", error=str(error))
