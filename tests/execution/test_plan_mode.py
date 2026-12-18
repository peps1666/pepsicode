from __future__ import annotations

from pathlib import Path

import pytest

from pepsicode.context.prompt import build_system_prompt
from pepsicode.core.agent_loop import _execute_calls_in_order
from pepsicode.permissions import PermissionManager, PermissionMode
from pepsicode.tooling import ToolCapability, ToolContext, ToolDefinition, ToolRegistry, ToolResult
from pepsicode.tools import create_default_tool_registry


def _tool(name: str, *, read_only: bool = False, ran: list[str] | None = None) -> ToolDefinition:
    capabilities = {ToolCapability.READ_ONLY} if read_only else set()

    def run(_input, _context):
        if ran is not None:
            ran.append(name)
        return ToolResult(ok=True, output=name)

    return ToolDefinition(
        name=name,
        description="test tool",
        input_schema={"type": "object"},
        validator=lambda value: value or {},
        run=run,
        capabilities=capabilities,
    )


def test_plan_mode_allows_read_only_and_denies_unknown_write(tmp_path: Path) -> None:
    permissions = PermissionManager(str(tmp_path))
    permissions.enter_plan_mode()
    registry = ToolRegistry([_tool("read_x", read_only=True), _tool("write_x")])
    context = ToolContext(cwd=str(tmp_path), permissions=permissions)

    assert registry.execute("read_x", {}, context).ok is True
    denied = registry.execute("write_x", {}, context)
    assert denied.ok is False
    assert "Plan mode denied" in denied.output


@pytest.mark.parametrize("agent_type", ["general", "verification", "custom"])
def test_plan_mode_only_allows_read_only_subagent_types(tmp_path: Path, agent_type: str) -> None:
    permissions = PermissionManager(str(tmp_path))
    permissions.enter_plan_mode()
    registry = ToolRegistry([_tool("task")])
    context = ToolContext(cwd=str(tmp_path), permissions=permissions)

    result = registry.execute("task", {"agent_type": agent_type}, context)
    assert result.ok is False
    assert "read-only sub-agents" in result.output


@pytest.mark.parametrize("agent_type", ["explore", "plan"])
def test_plan_mode_allows_explore_and_plan_subagents(tmp_path: Path, agent_type: str) -> None:
    permissions = PermissionManager(str(tmp_path))
    permissions.enter_plan_mode()
    task = _tool("task")
    task.affects_workspace = lambda args: args.get("agent_type") not in {"explore", "plan"}
    registry = ToolRegistry([task])

    result = registry.execute(
        "task",
        {"agent_type": agent_type},
        ToolContext(cwd=str(tmp_path), permissions=permissions),
    )
    assert result.ok is True


def test_only_exact_plan_file_can_be_written_without_edit_prompt(tmp_path: Path) -> None:
    permissions = PermissionManager(str(tmp_path))
    plan_path = permissions.enter_plan_mode()
    registry = create_default_tool_registry(str(tmp_path))
    context = ToolContext(cwd=str(tmp_path), permissions=permissions)

    written = registry.execute("write_file", {"path": plan_path, "content": "# Plan\n"}, context)
    assert written.ok is True
    assert Path(plan_path).read_text(encoding="utf-8") == "# Plan\n"

    same_name_elsewhere = tmp_path / "elsewhere" / Path(plan_path).name
    denied = registry.execute(
        "write_file",
        {"path": str(same_name_elsewhere), "content": "bad"},
        context,
    )
    assert denied.ok is False
    assert not same_name_elsewhere.exists()


def test_plan_approval_exits_mode_and_queues_execution(tmp_path: Path) -> None:
    permissions = PermissionManager(str(tmp_path), prompt=lambda _request: {"decision": "allow_once"})
    plan_path = Path(permissions.enter_plan_mode())
    plan_path.parent.mkdir(parents=True)
    plan_path.write_text("# Approved plan", encoding="utf-8")
    registry = create_default_tool_registry(str(tmp_path))

    result = registry.execute(
        "exit_plan_mode",
        {},
        ToolContext(cwd=str(tmp_path), permissions=permissions),
    )

    assert result.ok is True
    assert result.awaitUser is True
    assert permissions.mode == PermissionMode.DEFAULT
    assert "# Approved plan" in (permissions.consume_plan_followup() or "")
    assert permissions.consume_plan_followup() is None


def test_plan_feedback_keeps_mode_and_queues_feedback(tmp_path: Path) -> None:
    permissions = PermissionManager(
        str(tmp_path),
        prompt=lambda _request: {"decision": "deny_with_feedback", "feedback": "Add rollback details"},
    )
    plan_path = Path(permissions.enter_plan_mode())
    plan_path.parent.mkdir(parents=True)
    plan_path.write_text("# Draft", encoding="utf-8")
    registry = create_default_tool_registry(str(tmp_path))

    result = registry.execute(
        "exit_plan_mode",
        {},
        ToolContext(cwd=str(tmp_path), permissions=permissions),
    )

    assert result.awaitUser is True
    assert permissions.mode == PermissionMode.PLAN
    followup = permissions.consume_plan_followup() or ""
    assert followup.startswith("Revise the plan")
    assert "Add rollback details" in followup


def test_exit_plan_mode_requires_nonempty_plan(tmp_path: Path) -> None:
    permissions = PermissionManager(str(tmp_path), prompt=lambda _request: {"decision": "allow_once"})
    permissions.enter_plan_mode()
    registry = create_default_tool_registry(str(tmp_path))

    result = registry.execute(
        "exit_plan_mode",
        {},
        ToolContext(cwd=str(tmp_path), permissions=permissions),
    )
    assert result.ok is False
    assert "does not exist" in result.output
    assert permissions.mode == PermissionMode.PLAN


def test_exit_plan_mode_must_be_the_only_tool_call(tmp_path: Path) -> None:
    ran: list[str] = []
    registry = ToolRegistry([_tool("exit_plan_mode", ran=ran), _tool("write_x", ran=ran)])
    calls = [
        {"toolName": "exit_plan_mode", "input": {}},
        {"toolName": "write_x", "input": {}},
    ]

    results = _execute_calls_in_order(
        calls,
        registry,
        ToolContext(cwd=str(tmp_path), permissions=None),
        None,
        None,
    )
    assert ran == []
    assert all(result.ok is False for result in results)
    assert all("only tool call" in result.output for result in results)


@pytest.mark.parametrize(
    "command",
    [
        "/transcript-save plan.txt",
        "/worktree create feature",
        "/worktree  create feature",
        "/worktree enter feature",
        "/worktree exit feature",
        "/worktree cleanup",
        "/hooks trust",
        "/hooks  trust",
        "/hooks\ttrust",
    ],
)
def test_plan_mode_blocks_mutating_local_command_bypasses(tmp_path: Path, command: str) -> None:
    permissions = PermissionManager(str(tmp_path))
    permissions.enter_plan_mode()
    with pytest.raises(RuntimeError, match="Plan mode denied"):
        permissions.ensure_local_command_allowed(command)


@pytest.mark.parametrize(
    "command",
    [
        "/model",
        "/model list",
        "/model refresh",
        "/model new-model",
        "/model new-model --save",
        "/effort",
        "/effort high",
        "/effort high --save",
        "/provider",
        "/provider list",
        "/provider add",
        "/provider kimi same-api-id",
        "/provider kimi same-api-id --save",
        "/resume",
        "/resume latest",
    ],
)
def test_plan_mode_allows_session_and_model_control_commands(tmp_path: Path, command: str) -> None:
    permissions = PermissionManager(str(tmp_path))
    permissions.enter_plan_mode()
    permissions.ensure_local_command_allowed(command)
    assert permissions.is_plan_mode is True


def test_plan_mode_allows_planning_helpers_and_readonly_execution_status_but_blocks_reconcile(tmp_path: Path) -> None:
    permissions = PermissionManager(str(tmp_path))
    permissions.enter_plan_mode()
    registry = ToolRegistry(
        [
            _tool("load_skill"),
            _tool("todo_write"),
            _tool("task_state"),
            _tool("execution_status"),
            _tool("save_memory"),
            _tool("forget_memory"),
        ]
    )
    context = ToolContext(cwd=str(tmp_path), permissions=permissions)

    assert registry.execute("load_skill", {"name": "demo"}, context).ok is True
    assert registry.execute("todo_write", {"todos": []}, context).ok is True
    assert registry.execute("task_state", {"action": "inspect"}, context).ok is True
    assert registry.execute("execution_status", {"action": "inspect"}, context).ok is True
    assert registry.execute("execution_status", {"action": "observe", "path": "a.py"}, context).ok is True

    reconcile = registry.execute("execution_status", {"action": "reconcile"}, context)
    assert reconcile.ok is False and "Plan mode denied" in reconcile.output
    assert registry.execute("save_memory", {"content": "note"}, context).ok is False
    assert registry.execute("forget_memory", {"id": "m1"}, context).ok is False
    assert permissions.is_plan_mode is True


def test_plan_prompt_contains_hard_boundary_and_plan_path(tmp_path: Path) -> None:
    permissions = PermissionManager(str(tmp_path))
    plan_path = permissions.enter_plan_mode()
    prompt = build_system_prompt(
        str(tmp_path),
        permissions.get_summary(),
        {"planMode": True, "planFilePath": plan_path},
    )
    assert "PLAN MODE IS ACTIVE" in prompt
    assert plan_path in prompt
    assert "exit_plan_mode" in prompt


def test_restore_plan_state_rejects_path_outside_workspace(tmp_path: Path) -> None:
    permissions = PermissionManager(str(tmp_path))
    permissions.restore_plan_state("plan", str(tmp_path.parent / "outside.md"))
    assert permissions.mode == PermissionMode.DEFAULT

    valid = tmp_path / ".pepsi-code" / "plans" / "saved.md"
    permissions.restore_plan_state("plan", str(valid))
    assert permissions.mode == PermissionMode.PLAN
    assert permissions.plan_file_path == str(valid.resolve())


def test_plan_and_build_prompts_enforce_tdd_while_plan_stays_read_only(tmp_path: Path) -> None:
    permissions = PermissionManager(str(tmp_path))
    plan_path = permissions.enter_plan_mode()
    plan_prompt = build_system_prompt(
        str(tmp_path),
        permissions.get_summary(),
        {"planMode": True, "planFilePath": plan_path},
    )
    assert "PLAN MODE IS ACTIVE" in plan_prompt
    assert "TDD 测试方案" in plan_prompt
    assert "10-25 lines" in plan_prompt
    assert "stay in Plan mode" in plan_prompt
    assert "exit_plan_mode" in plan_prompt

    # Plan mode still strictly blocks writing test files or running commands
    registry = create_default_tool_registry(str(tmp_path))
    context = ToolContext(cwd=str(tmp_path), permissions=permissions)
    test_file = tmp_path / "tests" / "test_feature.py"
    denied_write = registry.execute("write_file", {"path": str(test_file), "content": "def test_x(): pass\n"}, context)
    assert denied_write.ok is False
    assert not test_file.exists()
    denied_cmd = registry.execute("run_command", {"command": "pytest"}, context)
    assert denied_cmd.ok is False

    build_prompt = build_system_prompt(
        str(tmp_path),
        permissions.get_summary(),
        {"planMode": False},
    )
    assert "BUILD MODE IS ACTIVE" in build_prompt
    assert "TDD" in build_prompt and "Red -> Green -> Refactor" in build_prompt


def test_plan_tdd_iterative_feedback_then_approve_to_build(tmp_path: Path) -> None:
    decisions = iter(
        [
            {"decision": "deny_with_feedback", "feedback": "补充边界条件和失败测试用例"},
            {"decision": "allow_once"},
        ]
    )
    permissions = PermissionManager(str(tmp_path), prompt=lambda _req: next(decisions))
    plan_path = Path(permissions.enter_plan_mode())
    plan_path.parent.mkdir(parents=True)
    plan_path.write_text("# Plan\n## TDD 测试方案\n- test_happy_path", encoding="utf-8")
    registry = create_default_tool_registry(str(tmp_path))
    ctx = ToolContext(cwd=str(tmp_path), permissions=permissions)

    first = registry.execute("exit_plan_mode", {}, ctx)
    assert first.ok is True
    assert permissions.is_plan_mode is True
    revise = permissions.consume_plan_followup() or ""
    assert revise.startswith("Revise the plan") and "补充边界条件" in revise

    plan_path.write_text("# Plan\n## TDD 测试方案\n- test_happy_path\n- test_edge_case", encoding="utf-8")
    second = registry.execute("exit_plan_mode", {}, ctx)
    assert second.ok is True
    assert permissions.is_plan_mode is False
    approved = permissions.consume_plan_followup() or ""
    assert "test_edge_case" in approved and "failing tests first" in approved
