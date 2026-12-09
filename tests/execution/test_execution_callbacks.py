import pytest

from pepsicode import config
from pepsicode.execution.runtime import ExecutionScope, current_scope, scoped_turn


def test_child_checks_parent_revision_from_injected_snapshot(tmp_path):
    task = {"id": "task", "revision": 1, "evidence": ["private evidence"]}
    parent = ExecutionScope(str(tmp_path), parent_task_snapshot=lambda: ({"task": dict(task)}, lambda: {"task": task}))

    child = parent.child()
    assert child.control == {"task": {"id": "task", "revision": 1, "evidence": []}}
    child.check_cancelled()
    task["revision"] += 1
    with pytest.raises(PermissionError, match="Parent task revision changed"):
        child.check_cancelled()


def test_injected_session_checkpoints_run_before_dispatch(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PEPSI_CODE_DIR", tmp_path / "home")
    messages = [{"role": "user", "content": "test"}]
    events = []

    def previous(runtime):
        events.append(("previous", runtime))

    def checkpoint_execution(state):
        events.append(("execution", state["state"]))
        assert state["journal"]

    def turn(**kwargs):
        events.append(("dispatch", current_scope().state))
        return []

    runtime = {}
    wrapped = scoped_turn(
        turn,
        previous_execution=previous,
        checkpoint_messages=lambda value: events.append(("messages", value)),
        checkpoint_execution=checkpoint_execution,
    )
    assert wrapped(cwd=str(tmp_path), runtime=runtime, messages=messages) == []
    assert events == [
        ("previous", runtime),
        ("messages", messages),
        ("execution", "running"),
        ("dispatch", "running"),
        ("execution", "succeeded"),
    ]
