from __future__ import annotations

import io
import json
import sys

import pytest

from pepsicode.context.context_manager import (
    MAX_ROLLING_SUMMARY_CHARS,
    ContextManager,
    RecoveryState,
    estimate_tokens,
    validate_tool_pairs,
)
from pepsicode.context.summarization import split_by_tokens
from pepsicode.core import task_control
from pepsicode.execution.runtime import ExecutionJournal, ExecutionScope, bind_scope
from pepsicode.llm.anthropic_adapter import AnthropicModelAdapter
from pepsicode.permissions import PermissionManager
from pepsicode.tooling import ToolContext, ToolRegistry
from pepsicode.tools.run_command import run_command_tool


@pytest.mark.parametrize(("window", "messages"), [(128_000, 365), (200_000, 460)])
def test_large_window_compaction_uses_a_few_budgeted_summary_calls(window, messages):
    received = []

    def summarize(transcript):
        received.append(transcript)
        return "Keep specified constraints and continue the task."

    manager = ContextManager(context_window=window, summarizer=summarize)
    manager.messages = [{"role": "user", "content": f"message {i}: " + "x" * 2_000} for i in range(messages)]
    assert manager.compaction_ceiling() <= window - min(16_384, int(window * 0.12))
    assert manager.should_auto_compact()
    manager.compact_messages()

    assert manager.last_compaction_changed, manager.last_compaction_error
    boundary = manager.compact_boundaries[-1]
    assert boundary.summary_calls == boundary.summary_chunks == len(received)
    assert 1 <= len(received) <= 3
    assert estimate_tokens(received[0]) > 3_000
    assert all(estimate_tokens(part) <= 48_000 for part in received)
    assert "message 0:" in received[0]
    assert f"message {boundary.compacted_message_count - 1}:" in received[-1]


def test_token_split_prefers_a_nearby_newline_and_preserves_all_input():
    text = "a" * 16 + "\n" + "identifiers_need_to_stay_together\n" + "tail" * 8
    chunks = split_by_tokens(text, 20, len)
    assert chunks[0] == "a" * 16 + "\n"
    assert "".join(chunks) == text
    assert all(0 < len(chunk) <= 20 for chunk in chunks)


def test_extractive_checkpoint_remains_bounded_over_twelve_real_compactions():
    manager = ContextManager(context_window=16_000)
    for cycle in range(12):
        # Each new round adds more unique path and error text than the checkpoint can retain.
        for index in range(24):
            filename = f"src/phase_{cycle}/file_{index}_" + "p" * 90 + ".py"
            error = f"error in phase {cycle} check {index}: " + "e" * 120
            manager.messages.append({"role": "user", "content": f"{filename}\n{error}\n" + "z" * 4_000})
        manager.compact_messages(force=True)
        assert manager.last_compaction_changed, manager.last_compaction_error
        current = manager.compact_boundaries[-1].summary
        assert len(current) <= MAX_ROLLING_SUMMARY_CHARS
        assert "src/phase_0/file_0_" in current
        assert f"error in phase {cycle}" in current
        assert current.count("- Files referenced:") == 1
        assert current.count("- Notable errors/warnings:") == 1


def test_modified_files_survive_reads_roundtrip_and_reset_on_new_route():
    manager = ContextManager()
    manager.observe_tool_result("write_file", {"path": "src/early.py"}, "written", True)
    manager.observe_tool_result("edit_file", {"path": "src/early.py"}, "updated", True)
    manager.observe_tool_result("multi_edit", {"changes": [{"file": "src/second.py"}]}, "updated", True)
    manager.observe_tool_result("multi_edit", {"changes": [{"file": "draft"}], "dry_run": True}, "preview", True)
    manager.observe_tool_result("delete_file", {"path": "blocked"}, "blocked", False)
    manager.observe_tool_result(
        "rename_symbol", {"file_path": "src/second.py"}, '{"changed_files": ["src/third.py"]}', True
    )
    for index in range(20):
        manager.observe_tool_result("read_file", {"path": f"reference-{index}"}, "read", True)
    state = manager.recovery_state
    paths = ["src/early.py", "src/second.py", "src/third.py"]
    assert state.modified_files == paths
    assert "src/early.py" not in [file.path for file in state.recent_files]
    assert "- Modified files:\n  - src/early.py" in state.render()
    assert RecoveryState.from_dict(state.to_dict()).modified_files == paths
    assert RecoveryState.from_dict({"workspace": "legacy"}).modified_files == []
    assert len(RecoveryState.from_dict({"modified_files": [str(i) for i in range(70)]}).modified_files) == 64
    manager.select_branch([], "new-branch")
    assert manager.recovery_state.modified_files == []


def test_run_command_records_finished_pytest_but_ignores_unrelated_and_blocked_calls(tmp_path):
    (tmp_path / "test_example.py").write_text("def test_example():\n    assert True\n", encoding="utf-8")
    manager = ContextManager()
    permissions = PermissionManager(str(tmp_path), prompt=lambda request: {"decision": "allow_once"})
    arguments = {"command": sys.executable, "args": ["-B", "-m", "pytest", "-q", "test_example.py"]}
    result = ToolRegistry([run_command_tool]).execute(
        "run_command", arguments, ToolContext(str(tmp_path), permissions=permissions)
    )
    assert result.ok and "1 passed" in result.output
    manager.observe_tool_result("run_command", arguments, result.output, result.ok, status=result.status)
    remembered = manager.recovery_state.last_verification
    assert remembered and "pytest" in remembered and "passed" in remembered
    manager.observe_tool_result("run_command", {"command": "python -W ignore -X utf8 -B -m ruff check ."}, "ok", True)
    assert "ruff" in (manager.recovery_state.last_verification or "")
    manager.recovery_state.last_verification = remembered
    manager.observe_tool_result("run_command", {"command": "echo pytest"}, "pytest", True)
    manager.observe_tool_result("run_command", {"command": "ruff check"}, "denied", False, status="blocked")
    assert manager.recovery_state.last_verification == remembered
    manager.observe_tool_result("run_command", {"command": "npm", "args": ["test"]}, "x" * 2_000, False)
    failed = manager.recovery_state.last_verification
    assert failed and failed.startswith("run_command failed (npm test)") and len(failed) == 500


@pytest.mark.parametrize("with_transcript", [False, True])
def test_compaction_keeps_only_the_latest_internal_projection_of_each_kind(with_transcript):
    received = []

    def summarize(transcript):
        received.append(transcript)
        return "Checkpoint."

    manager = ContextManager(context_window=2_000, summarizer=summarize)
    kinds = ["agent-instructions-projection", "session-context-projection", "task-policy-projection"]
    for kind in kinds:
        for age in ("expired", "latest"):
            manager.messages.append(
                {
                    "role": "user",
                    "internal": True,
                    "source": {"kind": kind},
                    "content": f"<system-reminder>{age}-{kind}</system-reminder>",
                }
            )
    if with_transcript:
        manager.messages.extend({"role": "user", "content": f"work-{i} " + "z" * 500} for i in range(40))
    ordinary = {"role": "user", "content": "ordinary user message", "source": {"kind": kinds[0]}}
    manager.messages.extend(
        [
            ordinary,
            {"role": "assistant_tool_call", "toolName": "read_file", "toolUseId": "kept"},
            {"role": "tool_result", "toolName": "read_file", "toolUseId": "kept", "content": "result"},
        ]
    )

    manager.compact_messages(force=True)

    assert manager.last_compaction_changed, manager.last_compaction_error
    assert ordinary in manager.messages
    assert validate_tool_pairs(manager.messages) == []
    assert all("expired-" not in part for part in received)
    assert bool(received) == with_transcript
    assert manager.compaction_history[-1]["messages_removed"] >= 3
    projections = [m for m in manager.messages if m.get("internal")]
    assert [m["source"]["kind"] for m in projections] == kinds
    assert all("latest-" in m["content"] for m in projections)


def test_task_context_excludes_history_and_uses_lightweight_answer_guidance(monkeypatch):
    task = {
        "id": "task",
        "revision": 7,
        "kind": "answer",
        "criteria": [],
        "required_artifacts": [],
        "request_sources": [{"text": "FULL-PROMPT"}],
        "classification_history": ["PAST-KIND"],
        "acceptance_history": ["PAST-ACCEPTANCE"],
        "acceptance_changes": ["PAST-CHANGES"],
        "evidence": [{"status": "passed", "output": "BIG-OUTPUT", "argv": ["OLD-COMMAND"]}],
    }
    monkeypatch.setattr(task_control, "snapshot", lambda: {"task": task})
    content = task_control.task_context()["content"]
    view = json.loads(content.splitlines()[0].removeprefix("Current task contract: "))
    assert view["id"] == "task" and view["revision"] == 7
    assert view["evidence"] == [{"status": "passed"}]
    assert all(
        key not in view
        for key in ("request_sources", "classification_history", "acceptance_history", "acceptance_changes")
    )
    assert task["request_sources"][0]["text"] == "FULL-PROMPT"
    assert "read-only" in content and "task_state classify" in content and "file_contains" not in content
    task["required_artifacts"] = ["report.md"]
    assert "file_contains" in task_control.task_context()["content"]


def test_checkpoint_request_is_recorded_without_prompt_cache_even_if_enabled(tmp_path, monkeypatch):
    adapter = AnthropicModelAdapter(
        {"model": "test", "baseUrl": "https://example.test", "apiKey": "secret", "promptCaching": True},
        ToolRegistry([]),
    )
    payload = json.dumps({"stop_reason": "end_turn", "content": [{"type": "text", "text": "checkpoint"}]}).encode()
    sent = []

    def send(request, *, timeout):
        sent.append(json.loads(request.data))
        return io.BytesIO(payload)

    monkeypatch.setattr("urllib.request.urlopen", send)
    journal = ExecutionJournal(tmp_path / "requests.jsonl")
    with bind_scope(ExecutionScope(str(tmp_path), journal=journal)):
        assert adapter.summarize("transcript") == "checkpoint"
    assert "cache_control" in json.loads(adapter._build_request("test", "system", []).data)
    assert "cache_control" not in json.dumps(sent[0])
    prepared = [row for row in ExecutionJournal.read(journal.path) if row["event"] == "model/prepared"]
    assert len(prepared) == 1
    assert "transcript" in json.dumps(prepared[0])
    assert "secret" not in json.dumps(prepared[0])
