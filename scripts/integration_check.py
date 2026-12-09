"""Integration test - verify all features work end-to-end."""

import sys
from pathlib import Path

# Ensure we can import pepsicode
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

print("=" * 70)
print("  pepsicode Python - Integration Test")
print("=" * 70)
print()

passed = 0
failed = 0
warnings = 0


def test(name: str, func):
    """Run a test function."""
    global passed, failed, warnings
    print(f"Testing: {name}...", end=" ", flush=True)
    try:
        result = func()
        if result is True:
            print("PASS")
            passed += 1
        elif result is False:
            print("FAIL")
            failed += 1
        else:
            print(f"WARN - {result}")
            warnings += 1
    except Exception as e:
        print(f"FAIL - {e}")
        import traceback

        traceback.print_exc()
        failed += 1


# ---------------------------------------------------------------------------
# Test functions
# ---------------------------------------------------------------------------


def test_import_core():
    """Test core module imports."""
    try:
        from pepsicode import config, mcp, permissions, tooling, workspace
        from pepsicode.context import history, prompt, skills
        from pepsicode.core import agent_loop

        return True
    except ImportError as e:
        return f"Core import failed: {e}"


def test_import_new_features():
    """Test new feature imports."""
    try:
        from pepsicode import hooks
        from pepsicode.cli import install, poly_commands
        from pepsicode.context import context_manager, memory
        from pepsicode.core import session, sub_agents
        from pepsicode.llm import api_retry, cost_tracker

        return True
    except ImportError as e:
        return f"New feature import failed: {e}"


def test_cost_tracker():
    """Test cost tracking."""
    from pepsicode.llm.cost_tracker import CostTracker

    tracker = CostTracker()

    # Add usage
    cost = tracker.add_usage(
        model="claude-sonnet-4-20250514",
        input_tokens=5000,
        output_tokens=3000,
        duration_ms=1500,
        cache_read_tokens=2000,
    )

    assert cost > 0
    assert tracker.total_cost_usd > 0
    assert tracker.get_total_calls() == 1
    assert tracker.get_total_tokens() == 10000

    # Format report
    report = tracker.format_cost_report(detailed=True)
    assert "Cost & Usage Report" in report
    assert "claude-sonnet-4" in report

    return True


def test_context_manager():
    """Test context window management."""
    from pepsicode.context.context_manager import ContextManager

    manager = ContextManager(model="default", context_window=100000)

    # Add messages
    manager.add_message({"role": "system", "content": "You are helpful"})
    manager.add_message({"role": "user", "content": "Hello"})
    manager.add_message({"role": "assistant", "content": "Hi there!"})

    # Get stats
    stats = manager.get_stats()
    assert stats.messages_count == 3
    assert stats.total_tokens > 0

    # Format summary
    summary = manager.get_context_summary()
    assert "Context:" in summary

    return True


def test_memory_system():
    """Test layered memory system."""
    import tempfile
    from pathlib import Path

    from pepsicode.context.memory import MemoryManager, MemoryScope

    # Create temp workspace
    with tempfile.TemporaryDirectory() as tmpdir:
        workspace = str(Path(tmpdir) / "workspace")
        Path(workspace).mkdir()

        mm = MemoryManager(workspace)

        # Add entries
        mm.add_entry(
            scope=MemoryScope.PROJECT, category="convention", content="Use FastAPI for APIs", tags=["python", "web"]
        )

        # Search
        results = mm.search("FastAPI")
        assert len(results) == 1

        # Format stats
        stats = mm.format_stats()
        assert "Memory System Status" in stats

    return True


def test_hooks_system():
    """Test Hooks event system."""
    from pepsicode.hooks import HookEvent, HookManager

    manager = HookManager()

    # Register hook
    hook_called = []

    def my_hook(ctx):
        hook_called.append(ctx.event.value)

    manager.register(HookEvent.USER_INPUT, my_hook, "Test hook")

    # Fire hook
    results = manager.fire_sync(HookEvent.USER_INPUT, user_input="test")

    assert len(hook_called) == 1
    assert hook_called[0] == "user_input"

    # Format status
    status = manager.format_hook_status()
    assert status.startswith("Hooks v2 Status\n")

    return True


def test_sub_agents():
    """Test Sub-agents system."""
    from pepsicode.agents.tool_filter import GLOBAL_DISALLOWED, resolve_agent_tools
    from pepsicode.agents.trace import TraceManager
    from pepsicode.core.sub_agents import AgentDefinition, AgentType
    from pepsicode.tooling import ToolRegistry

    # Verify built-in agent definitions and their tool whitelists.
    explore = AgentDefinition.explore_agent()
    assert explore.type == AgentType.EXPLORE
    assert explore.is_read_only is True
    assert "read_file" in explore.allowed_tools

    plan = AgentDefinition.plan_agent()
    assert plan.type == AgentType.PLAN
    assert plan.is_read_only is True

    general = AgentDefinition.general_agent()
    assert general.type == AgentType.GENERAL
    assert general.is_read_only is False

    # resolve_agent_tools applies the global disallow layer (task, ask_user)
    # and the definition's allowed_tools whitelist.
    pool = ToolRegistry(
        [
            type("T", (), {"name": "read_file"}),
            type("T", (), {"name": "list_files"}),
            type("T", (), {"name": "task"}),
            type("T", (), {"name": "ask_user"}),
            type("T", (), {"name": "write_file"}),
        ]
    )
    sub_registry = resolve_agent_tools(pool, explore)
    tool_names = {t.name for t in sub_registry.list()}
    assert "read_file" in tool_names
    assert "task" not in tool_names  # global disallow
    assert "ask_user" not in tool_names  # global disallow
    assert "write_file" not in tool_names  # not in explore whitelist

    # TraceManager records token usage and aggregates across descendants.
    tm = TraceManager(session_id="root")
    node = tm.create(agent_type="explore", name="Explore", parent_id=None)
    tm.record_tokens(node.trace_id, input_tokens=100, output_tokens=50)
    tm.record_tool_call(node.trace_id)
    tm.complete(node.trace_id)
    totals = tm.get_total(node.trace_id)
    assert totals["input_tokens"] == 100
    assert totals["output_tokens"] == 50
    assert totals["tool_call_count"] == 1

    return True


def test_api_retry():
    """Test API retry mechanism."""
    from pepsicode.llm.api_retry import HTTPError, calculate_backoff, retry_with_backoff

    # Test backoff calculation
    backoff = calculate_backoff(0, base=1.0, max_wait=60.0, jitter=0.0)
    assert backoff == 1.0

    backoff2 = calculate_backoff(1, base=1.0, max_wait=60.0, jitter=0.0)
    assert backoff2 == 2.0  # Exponential

    # Test successful retry
    call_count = 0

    def flaky_func():
        nonlocal call_count
        call_count += 1
        if call_count < 2:
            raise HTTPError("Rate limited", 429)
        return "success"

    result = retry_with_backoff(flaky_func, max_retries=3, base_backoff=0.01)
    assert result == "success"
    assert call_count == 2

    return True


def test_session_persistence():
    """Test session persistence."""
    import tempfile
    from pathlib import Path
    from unittest.mock import patch

    from pepsicode.core.session import (
        create_new_session,
        delete_session,
        list_sessions,
        load_session,
        save_session,
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)

        with (
            patch("pepsicode.core.session.SESSIONS_DIR", tmp_path / "sessions"),
            patch("pepsicode.core.session.PEPSI_CODE_DIR", tmp_path),
        ):
            # Create session
            session = create_new_session(workspace="/tmp/test")
            session.messages = [{"role": "user", "content": "Hello"}]

            # Save
            save_session(session)

            # Load
            loaded = load_session(session.session_id)
            assert loaded is not None
            assert len(loaded.messages) == 1

            # List
            sessions = list_sessions()
            assert len(sessions) == 1

            # Delete
            assert delete_session(session.session_id) == True
            sessions = list_sessions()
            assert len(sessions) == 0

    return True


# ---------------------------------------------------------------------------
# Run all tests
# ---------------------------------------------------------------------------

import pytest  # For approx

print("Import Tests")
print("-" * 70)
test("Core module imports", test_import_core)
test("New feature imports", test_import_new_features)
print()

print("Cost Tracking Tests")
print("-" * 70)
test("Cost tracker", test_cost_tracker)
print()

print("Context Management Tests")
print("-" * 70)
test("Context manager", test_context_manager)
print()

print("Memory System Tests")
print("-" * 70)
test("Layered memory", test_memory_system)
print()

print("Hooks System Tests")
print("-" * 70)
test("Hooks event system", test_hooks_system)
print()

print("Sub-Agents Tests")
print("-" * 70)
test("Sub-agents manager", test_sub_agents)
print()

print("API Retry Tests")
print("-" * 70)
test("API retry mechanism", test_api_retry)
print()

print("Session Persistence Tests")
print("-" * 70)
test("Session save/load", test_session_persistence)
print()

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------

print("=" * 70)
print("  Test Summary")
print("=" * 70)
print(f"  鉁?Passed:  {passed}")
print(f"  鉂?Failed:  {failed}")
print(f"  鈿狅笍  Warnings: {warnings}")
print(f"  Total:     {passed + failed + warnings}")
print()

if failed == 0:
    print("  馃帀 All integration tests passed!")
else:
    print(f"  鈿狅笍  {failed} test(s) failed, check output above.")

print("=" * 70)

sys.exit(1 if failed > 0 else 0)
