"""Tests for the Agent Client Protocol (ACP) v1 stdio server."""

from __future__ import annotations

import base64
import json
import os
import queue
import subprocess
import sys
import threading
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from pepsicode.acp.approval import AcpApprovalBackend, _parse_permission_response
from pepsicode.acp.mcp_bridge import merge_client_mcp_runtime, parse_acp_mcp_servers
from pepsicode.acp.server import ACP_PROTOCOL_VERSION, AcpServer
from pepsicode.acp.transport import INVALID_PARAMS, METHOD_NOT_FOUND, PARSE_ERROR, StdioJsonRpcTransport
from pepsicode.approval import ApprovalDecision, ApprovalKind, ApprovalRequest
from pepsicode.runtime_bootstrap import RuntimeFactories
from pepsicode.types import AgentStep, ChatMessage, StreamToken


class _QueueTextReader:
    """Thread-safe line stream backed by a queue for deterministic stdio tests."""

    def __init__(self) -> None:
        self._queue: queue.Queue[str | None] = queue.Queue()

    def push_json(self, payload: dict[str, Any]) -> None:
        self._queue.put(json.dumps(payload, ensure_ascii=False) + "\n")

    def push_raw(self, raw: str) -> None:
        self._queue.put(raw)

    def close(self) -> None:
        self._queue.put(None)

    def readline(self) -> str:
        item = self._queue.get()
        return "" if item is None else item


class _QueueTextWriter:
    """Captures every NDJSON frame emitted by the server into a thread-safe queue."""

    def __init__(self) -> None:
        self.messages: queue.Queue[dict[str, Any]] = queue.Queue()
        self.raw_lines: list[str] = []
        self._lock = threading.Lock()

    def write(self, data: str) -> int:
        with self._lock:
            self.raw_lines.append(data)
        for line in data.splitlines():
            stripped = line.strip()
            if stripped:
                self.messages.put(json.loads(stripped))
        return len(data)

    def flush(self) -> None:
        return None

    def next_message(self, timeout: float = 5.0) -> dict[str, Any]:
        return self.messages.get(timeout=timeout)


class _ScriptedStreamModel:
    """Deterministic streaming model returning pre-scripted token sequences."""

    def __init__(self, turns: list[list[StreamToken]]) -> None:
        self._turns = list(turns)
        self._index = 0
        self.seen_messages: list[list[ChatMessage]] = []

    def next(self, messages: list[ChatMessage]) -> AgentStep:
        self.seen_messages.append(list(messages))
        return AgentStep(type="assistant", content="sync fallback")

    def next_stream(self, messages: list[ChatMessage]) -> Generator[StreamToken, None, None]:
        self.seen_messages.append(list(messages))
        tokens = (
            self._turns[self._index]
            if self._index < len(self._turns)
            else [StreamToken(type="text", content="done"), StreamToken(type="done")]
        )
        self._index += 1
        yield from tokens


class _AcpHarness:
    """In-process ACP server harness connected to in-memory stdio queues."""

    def __init__(
        self,
        cwd: Path,
        model: Any,
        *,
        verified_runner: Any = None,
        runtime_config: dict[str, Any] | None = None,
        make_tools: Any = None,
    ) -> None:
        self.reader = _QueueTextReader()
        self.writer = _QueueTextWriter()
        factory_kwargs: dict[str, Any] = {
            "load_config": (lambda _cwd: dict(runtime_config)) if runtime_config is not None else (lambda _cwd: None),
            "refresh_catalog": lambda _runtime: None,
            "make_mock_model": lambda: model,
            "make_model": lambda _runtime, _tools: model,
        }
        if make_tools is not None:
            factory_kwargs["make_tools"] = make_tools
        factories = RuntimeFactories(**factory_kwargs)
        extra: dict[str, Any] = {}
        if verified_runner is not None:
            extra["verified_runner"] = verified_runner
        self.server = AcpServer(
            self.reader,  # type: ignore[arg-type]
            self.writer,  # type: ignore[arg-type]
            default_cwd=str(cwd),
            factories=factories,
            approval_timeout_seconds=10.0,
            **extra,
        )
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def send(self, payload: dict[str, Any]) -> None:
        self.reader.push_json(payload)

    def wait_for_response(
        self,
        req_id: int | str,
        *,
        timeout: float = 5.0,
        on_server_request: Any = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        notifications: list[dict[str, Any]] = []
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            assert remaining > 0, f"Timed out waiting for response id={req_id}; collected={notifications}"
            msg = self.writer.next_message(timeout=remaining)
            if "method" in msg and "id" in msg:
                notifications.append(msg)
                if on_server_request is not None:
                    on_server_request(msg)
                continue
            if "method" in msg:
                notifications.append(msg)
                continue
            if msg.get("id") == req_id:
                return msg, notifications
            notifications.append(msg)

    def close(self) -> None:
        self.reader.close()
        self._thread.join(timeout=5.0)
        assert not self._thread.is_alive(), "ACP server thread failed to stop on EOF"


def test_initialize_and_jsonrpc_error_handling(tmp_path: Path) -> None:
    model = _ScriptedStreamModel([])
    harness = _AcpHarness(tmp_path, model)
    try:
        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": 1, "clientCapabilities": {"fs": {"readTextFile": True}}},
            }
        )
        resp, _ = harness.wait_for_response(1)
        result = resp["result"]
        assert result["protocolVersion"] == ACP_PROTOCOL_VERSION
        assert result["agentInfo"]["name"] == "pepsicode"
        assert result["agentCapabilities"]["loadSession"] is True
        assert result["agentCapabilities"]["sessionCapabilities"]["list"] == {}
        assert result["agentCapabilities"]["mcpCapabilities"]["http"] is True
        assert result["agentCapabilities"]["promptCapabilities"]["image"] is True
        assert result["agentCapabilities"]["promptCapabilities"]["embeddedContext"] is True

        # Unknown method -> -32601
        harness.send({"jsonrpc": "2.0", "id": 2, "method": "unknown/method", "params": {}})
        err_resp, _ = harness.wait_for_response(2)
        assert err_resp["error"]["code"] == METHOD_NOT_FOUND

        # Malformed JSON -> -32700 and transport keeps running
        harness.reader.push_raw("{not-json\n")
        parse_err = harness.writer.next_message(timeout=3.0)
        assert parse_err["error"]["code"] == PARSE_ERROR

        # Invalid cwd on session/new -> -32602
        harness.send({"jsonrpc": "2.0", "id": 3, "method": "session/new", "params": {"cwd": str(tmp_path / "missing")}})
        cwd_err, _ = harness.wait_for_response(3)
        assert cwd_err["error"]["code"] == INVALID_PARAMS
    finally:
        harness.close()


def test_session_new_modes_streaming_and_tool_updates(tmp_path: Path) -> None:
    sample = tmp_path / "hello.txt"
    sample.write_text("hello from workspace\n", encoding="utf-8")

    model = _ScriptedStreamModel(
        [
            [
                StreamToken(type="thinking", content="Need to read hello.txt first."),
                StreamToken(
                    type="tool_use",
                    tool_name="read_file",
                    tool_id="call_read_1",
                    tool_input_partial=json.dumps({"path": "hello.txt"}),
                ),
                StreamToken(type="done", stop_reason="tool_use"),
            ],
            [
                StreamToken(type="text", content="File says: "),
                StreamToken(type="text", content="hello from workspace."),
                StreamToken(type="done", stop_reason="end_turn"),
            ],
        ]
    )

    harness = _AcpHarness(tmp_path, model)
    try:
        harness.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
        harness.wait_for_response(1)

        harness.send({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(tmp_path)}})
        new_resp, _ = harness.wait_for_response(2)
        session_id = new_resp["result"]["sessionId"]
        modes = new_resp["result"]["modes"]
        assert {m["id"] for m in modes["availableModes"]} == {"ask", "auto", "plan", "full_access"}

        # Switch to plan mode and verify current_mode_update notification + PermissionManager state
        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/set_mode",
                "params": {"sessionId": session_id, "modeId": "plan"},
            }
        )
        mode_resp, mode_events = harness.wait_for_response(3)
        assert mode_resp["result"] == {}
        assert any(
            ev.get("method") == "session/update"
            and ev["params"]["update"]["sessionUpdate"] == "current_mode_update"
            and ev["params"]["update"]["currentModeId"] == "plan"
            for ev in mode_events
        )
        assert harness.server._sessions[session_id].services.permissions.is_plan_mode is True

        # Switch back to ask mode
        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "session/set_mode",
                "params": {"sessionId": session_id, "modeId": "ask"},
            }
        )
        harness.wait_for_response(4)
        assert harness.server._sessions[session_id].services.permissions.is_plan_mode is False

        # Run a prompt with text + embedded resource
        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [
                        {"type": "text", "text": "Read hello.txt"},
                        {"type": "resource", "resource": {"uri": "file:///note.md", "text": "context note"}},
                    ],
                },
            }
        )
        prompt_resp, events = harness.wait_for_response(5)
        assert prompt_resp["result"] == {"stopReason": "end_turn"}

        updates = [ev["params"]["update"] for ev in events if ev.get("method") == "session/update"]
        thought_chunks = [u["content"]["text"] for u in updates if u.get("sessionUpdate") == "agent_thought_chunk"]
        text_chunks = [u["content"]["text"] for u in updates if u.get("sessionUpdate") == "agent_message_chunk"]
        tool_calls = [u for u in updates if u.get("sessionUpdate") == "tool_call"]
        tool_updates = [u for u in updates if u.get("sessionUpdate") == "tool_call_update"]

        assert "".join(thought_chunks) == "Need to read hello.txt first."
        assert "".join(text_chunks) == "File says: hello from workspace."
        assert len(tool_calls) == 1
        assert tool_calls[0]["toolCallId"] == "call_read_1"
        assert tool_calls[0]["kind"] == "read"
        assert tool_calls[0]["status"] == "in_progress"
        assert len(tool_updates) == 1
        assert tool_updates[0]["toolCallId"] == "call_read_1"
        assert tool_updates[0]["status"] == "completed"
        assert "hello from workspace" in tool_updates[0]["rawOutput"]["output"]

        # Embedded resource text should have been passed to the model in the user message.
        user_msgs = [m for m in model.seen_messages[0] if m.get("role") == "user"]
        assert "context note" in user_msgs[-1]["content"]
    finally:
        harness.close()


@pytest.mark.parametrize(
    ("decision_option", "expect_file_written"),
    [
        ("allow_once", True),
        ("deny_once", False),
    ],
)
def test_permission_request_allow_and_deny_enforce_execution_boundary(
    tmp_path: Path, decision_option: str, expect_file_written: bool
) -> None:
    target = tmp_path / "created.txt"
    model = _ScriptedStreamModel(
        [
            [
                StreamToken(
                    type="tool_use",
                    tool_name="write_file",
                    tool_id="call_write_1",
                    tool_input_partial=json.dumps({"path": "created.txt", "content": "written via acp"}),
                ),
                StreamToken(type="done", stop_reason="tool_use"),
            ],
            [
                StreamToken(type="text", content="Finished."),
                StreamToken(type="done", stop_reason="end_turn"),
            ],
        ]
    )

    harness = _AcpHarness(tmp_path, model)
    seen_perm_requests: list[dict[str, Any]] = []
    try:
        harness.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
        harness.wait_for_response(1)

        harness.send({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(tmp_path)}})
        session_id = harness.wait_for_response(2)[0]["result"]["sessionId"]

        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/set_mode",
                "params": {"sessionId": session_id, "modeId": "ask"},
            }
        )
        harness.wait_for_response(3)

        def answer_permission(msg: dict[str, Any]) -> None:
            if msg.get("method") == "session/request_permission":
                seen_perm_requests.append(msg)
                harness.send(
                    {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "result": {
                            "outcome": {
                                "outcome": "selected",
                                "optionId": decision_option,
                            }
                        },
                    }
                )

        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "Create created.txt"}],
                },
            }
        )
        prompt_resp, _ = harness.wait_for_response(4, on_server_request=answer_permission)
        assert prompt_resp["result"] == {"stopReason": "end_turn"}
        assert len(seen_perm_requests) == 1
        perm_params = seen_perm_requests[0]["params"]
        assert perm_params["sessionId"] == session_id
        assert perm_params["toolCall"]["toolCallId"] == "call_write_1"
        perm_diff_blocks = [
            block for block in perm_params["toolCall"].get("content", []) if block.get("type") == "diff"
        ]
        assert len(perm_diff_blocks) == 1
        assert perm_diff_blocks[0]["oldText"] is None
        assert perm_diff_blocks[0]["newText"] == "written via acp"
        option_ids = {opt["optionId"] for opt in perm_params["options"]}
        assert "allow_once" in option_ids
        assert "deny_once" in option_ids

        assert target.exists() is expect_file_written
        if expect_file_written:
            assert target.read_text(encoding="utf-8") == "written via acp"
    finally:
        harness.close()


def test_session_cancel_unblocks_pending_permission_without_side_effects(tmp_path: Path) -> None:
    target = tmp_path / "should_not_exist.txt"
    model = _ScriptedStreamModel(
        [
            [
                StreamToken(
                    type="tool_use",
                    tool_name="write_file",
                    tool_id="call_write_cancel",
                    tool_input_partial=json.dumps({"path": "should_not_exist.txt", "content": "nope"}),
                ),
                StreamToken(type="done", stop_reason="tool_use"),
            ],
        ]
    )

    harness = _AcpHarness(tmp_path, model)
    try:
        harness.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
        harness.wait_for_response(1)

        harness.send({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(tmp_path)}})
        session_id = harness.wait_for_response(2)[0]["result"]["sessionId"]

        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/set_mode",
                "params": {"sessionId": session_id, "modeId": "ask"},
            }
        )
        harness.wait_for_response(3)

        def cancel_on_permission(msg: dict[str, Any]) -> None:
            if msg.get("method") == "session/request_permission":
                harness.send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/cancel",
                        "params": {"sessionId": session_id},
                    }
                )

        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "Write file"}],
                },
            }
        )
        prompt_resp, _ = harness.wait_for_response(4, on_server_request=cancel_on_permission)
        assert prompt_resp["result"] == {"stopReason": "cancelled"}
        assert not target.exists()
    finally:
        harness.close()


def test_permission_response_parser_is_fail_closed() -> None:
    option_map = {
        "allow_once": ApprovalDecision.ALLOW_ONCE,
        "deny_once": ApprovalDecision.DENY_ONCE,
    }
    assert (
        _parse_permission_response({"outcome": {"outcome": "selected", "optionId": "allow_once"}}, option_map).decision
        == ApprovalDecision.ALLOW_ONCE
    )
    assert (
        _parse_permission_response({"outcome": "selected", "optionId": "deny_once"}, option_map).decision
        == ApprovalDecision.DENY_ONCE
    )
    assert (
        _parse_permission_response({"outcome": {"outcome": "cancelled"}}, option_map).decision
        == ApprovalDecision.CANCELLED
    )
    assert (
        _parse_permission_response({"outcome": {"outcome": "selected", "optionId": "unknown"}}, option_map).decision
        == ApprovalDecision.UNAVAILABLE
    )
    assert _parse_permission_response({}, option_map).decision == ApprovalDecision.UNAVAILABLE


def test_approval_backend_fails_closed_when_transport_closed() -> None:
    reader = _QueueTextReader()
    writer = _QueueTextWriter()
    transport = StdioJsonRpcTransport(reader, writer, lambda _msg: None)  # type: ignore[arg-type]
    transport.close()
    backend = AcpApprovalBackend(transport, "sess_closed")
    outcome = backend.request(
        ApprovalRequest(
            kind=ApprovalKind.COMMAND,
            summary="Run echo",
            details=["echo hi"],
            scope="command:echo",
            choices=[{"decision": "allow_once", "label": "Allow once"}],
        )
    )
    assert outcome.decision == ApprovalDecision.UNAVAILABLE


@pytest.mark.parametrize("cli_args", [["--acp"], ["acp"]])
def test_cli_acp_subprocess_stdio_isolation(tmp_path: Path, cli_args: list[str]) -> None:
    env = dict(os.environ)
    env["PEPSI_CODE_MODEL_MODE"] = "mock"
    env["PYTHONUTF8"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "-m", "pepsicode.main", *cli_args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(tmp_path),
        env=env,
        text=True,
        encoding="utf-8",
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    def send(msg: dict[str, Any]) -> None:
        proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def recv_until_id(expected_id: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        extras: list[dict[str, Any]] = []
        while True:
            line = proc.stdout.readline()
            assert line, f"Unexpected EOF from ACP subprocess; stderr={proc.stderr.read()}"
            # Every single stdout line MUST be valid JSON-RPC (no stray banner/logs).
            frame = json.loads(line)
            if "method" not in frame and frame.get("id") == expected_id:
                return frame, extras
            extras.append(frame)

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
        init_resp, _ = recv_until_id(1)
        assert init_resp["result"]["protocolVersion"] == ACP_PROTOCOL_VERSION

        send({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(tmp_path)}})
        sess_resp, _ = recv_until_id(2)
        session_id = sess_resp["result"]["sessionId"]

        send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "hello"}],
                },
            }
        )
        prompt_resp, updates = recv_until_id(3)
        assert prompt_resp["result"]["stopReason"] == "end_turn"
        assert any(
            u.get("method") == "session/update" and u["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
            for u in updates
        )
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)
    assert proc.returncode == 0


def test_available_commands_broadcast_and_slash_command_execution(tmp_path: Path) -> None:
    cmd_dir = tmp_path / ".pepsi-code" / "commands"
    cmd_dir.mkdir(parents=True)
    (cmd_dir / "review.md").write_text(
        "---\ndescription: Review recent changes\n---\nPlease inspect $ARGUMENTS carefully.\n",
        encoding="utf-8",
    )

    model = _ScriptedStreamModel(
        [
            [StreamToken(type="text", content="Planning started."), StreamToken(type="done", stop_reason="end_turn")],
            [StreamToken(type="text", content="Reviewed."), StreamToken(type="done", stop_reason="end_turn")],
        ]
    )
    harness = _AcpHarness(tmp_path, model)
    try:
        harness.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
        harness.wait_for_response(1)

        harness.send({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(tmp_path)}})
        session_id = harness.wait_for_response(2)[0]["result"]["sessionId"]

        # available_commands_update is emitted immediately after session/new responds
        cmd_update_msg = harness.writer.next_message(timeout=3.0)
        assert cmd_update_msg["method"] == "session/update"
        cmd_update = cmd_update_msg["params"]["update"]
        assert cmd_update["sessionUpdate"] == "available_commands_update"
        command_names = {entry["name"] for entry in cmd_update["availableCommands"]}
        assert {"help", "plan", "resume", "tools", "permissions", "model", "skills", "review"} <= command_names
        assert "exit" not in command_names
        assert "panel" not in command_names

        # Local /tools command executes without invoking the model
        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "/tools"}]},
            }
        )
        tools_resp, tools_events = harness.wait_for_response(3)
        assert tools_resp["result"] == {"stopReason": "end_turn"}
        assert len(model.seen_messages) == 0
        tools_text = "".join(
            ev["params"]["update"]["content"]["text"]
            for ev in tools_events
            if ev.get("method") == "session/update"
            and ev["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
        )
        assert "read_file" in tools_text

        # Unknown /cmd returns error text without calling model
        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "session/prompt",
                "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "/nonexistent"}]},
            }
        )
        unk_resp, unk_events = harness.wait_for_response(4)
        assert unk_resp["result"] == {"stopReason": "end_turn"}
        assert len(model.seen_messages) == 0
        unk_text = "".join(
            ev["params"]["update"]["content"]["text"]
            for ev in unk_events
            if ev.get("method") == "session/update"
            and ev["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
        )
        assert "Unknown command" in unk_text

        # /plan <task> enters Plan mode, emits current_mode_update, and invokes model with task
        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "session/prompt",
                "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "/plan design module"}]},
            }
        )
        plan_resp, plan_events = harness.wait_for_response(5)
        assert plan_resp["result"] == {"stopReason": "end_turn"}
        assert any(
            ev.get("method") == "session/update"
            and ev["params"]["update"].get("sessionUpdate") == "current_mode_update"
            and ev["params"]["update"].get("currentModeId") == "plan"
            for ev in plan_events
        )
        assert len(model.seen_messages) == 1
        plan_user_msgs = [m for m in model.seen_messages[0] if m.get("role") == "user" and not m.get("internal")]
        assert plan_user_msgs[-1]["content"] == "design module"

        # Custom Markdown prompt command /review expands and calls model
        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "session/prompt",
                "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "/review auth.py"}]},
            }
        )
        review_resp, _ = harness.wait_for_response(6)
        assert review_resp["result"] == {"stopReason": "end_turn"}
        assert len(model.seen_messages) == 2
        review_user_msgs = [m for m in model.seen_messages[1] if m.get("role") == "user" and not m.get("internal")]
        assert "Please inspect auth.py carefully." in review_user_msgs[-1]["content"]
    finally:
        harness.close()


def test_edit_file_emits_native_acp_diff_and_todo_write_emits_plan(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("value = 1\n", encoding="utf-8")

    model = _ScriptedStreamModel(
        [
            [
                StreamToken(
                    type="tool_use",
                    tool_name="todo_write",
                    tool_id="call_todo_1",
                    tool_input_partial=json.dumps(
                        {
                            "todos": [
                                {"content": "Update app.py", "status": "in_progress", "required": True},
                                {"content": "Optional cleanup", "status": "pending", "required": False},
                            ]
                        }
                    ),
                ),
                StreamToken(type="done", stop_reason="tool_use"),
            ],
            [
                StreamToken(
                    type="tool_use",
                    tool_name="edit_file",
                    tool_id="call_edit_1",
                    tool_input_partial=json.dumps({"path": "app.py", "old": "value = 1", "new": "value = 2"}),
                ),
                StreamToken(type="done", stop_reason="tool_use"),
            ],
            [
                StreamToken(type="text", content="Updated."),
                StreamToken(type="done", stop_reason="end_turn"),
            ],
        ]
    )

    harness = _AcpHarness(tmp_path, model)
    try:
        harness.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
        harness.wait_for_response(1)

        harness.send({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(tmp_path)}})
        session_id = harness.wait_for_response(2)[0]["result"]["sessionId"]
        harness.writer.next_message(timeout=3.0)  # consume available_commands_update

        # Switch to auto mode so workspace edit_file runs without interactive approval
        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/set_mode",
                "params": {"sessionId": session_id, "modeId": "auto"},
            }
        )
        harness.wait_for_response(3)

        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "session/prompt",
                "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "Update app.py"}]},
            }
        )
        prompt_resp, events = harness.wait_for_response(4)
        assert prompt_resp["result"] == {"stopReason": "end_turn"}
        assert target.read_text(encoding="utf-8") == "value = 2\n"

        updates = [ev["params"]["update"] for ev in events if ev.get("method") == "session/update"]
        plan_updates = [u for u in updates if u.get("sessionUpdate") == "plan"]
        assert len(plan_updates) == 1
        assert plan_updates[0]["entries"] == [
            {"content": "Update app.py", "priority": "medium", "status": "in_progress"},
            {"content": "Optional cleanup", "priority": "low", "status": "pending"},
        ]

        edit_updates = [
            u for u in updates if u.get("sessionUpdate") == "tool_call_update" and u.get("toolCallId") == "call_edit_1"
        ]
        assert len(edit_updates) == 1
        diff_blocks = [b for b in edit_updates[0].get("content", []) if b.get("type") == "diff"]
        assert len(diff_blocks) == 1
        assert diff_blocks[0]["oldText"] == "value = 1\n"
        assert diff_blocks[0]["newText"] == "value = 2\n"
    finally:
        harness.close()


def test_verification_report_emits_acp_tool_card(tmp_path: Path) -> None:
    def fake_verified_runner(
        *, messages: list[ChatMessage], on_verification: Any = None, **kwargs: Any
    ) -> list[ChatMessage]:
        if on_verification is not None:
            on_verification({"status": "not_run", "ok": False, "reason": "No checks"})
            on_verification(
                {
                    "status": "passed",
                    "ok": True,
                    "reason": "All checks passed",
                    "checks": [{"name": "pytest", "status": "passed", "output": "5 passed"}],
                }
            )
        on_assistant = kwargs.get("on_assistant_message")
        if on_assistant:
            on_assistant("Done")
        return [*messages, {"role": "assistant", "content": "Done"}]

    model = _ScriptedStreamModel([])
    harness = _AcpHarness(tmp_path, model, verified_runner=fake_verified_runner)
    try:
        harness.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
        harness.wait_for_response(1)

        harness.send({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(tmp_path)}})
        session_id = harness.wait_for_response(2)[0]["result"]["sessionId"]
        harness.writer.next_message(timeout=3.0)  # consume available_commands_update

        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "Run checks"}]},
            }
        )
        resp, events = harness.wait_for_response(3)
        assert resp["result"] == {"stopReason": "end_turn"}

        updates = [ev["params"]["update"] for ev in events if ev.get("method") == "session/update"]
        verify_calls = [
            u
            for u in updates
            if u.get("sessionUpdate") == "tool_call" and u.get("toolCallId", "").startswith("verify_")
        ]
        verify_results = [
            u
            for u in updates
            if u.get("sessionUpdate") == "tool_call_update" and u.get("toolCallId", "").startswith("verify_")
        ]
        # not_run is skipped; only passed emits a verification card
        assert len(verify_calls) == 1
        assert len(verify_results) == 1
        assert verify_results[0]["status"] == "completed"
        assert "pytest: passed" in verify_results[0]["content"][0]["content"]["text"]
    finally:
        harness.close()


def test_parse_acp_mcp_servers_validates_and_merges_safely(tmp_path: Path) -> None:
    parsed = parse_acp_mcp_servers(
        [
            {
                "name": "idea",
                "type": "http",
                "url": "http://127.0.0.1:64342/mcp",
                "headers": [{"name": "Authorization", "value": "Bearer secret"}],
            },
            {
                "name": "py_tool",
                "command": "python",
                "args": ["-m", "sample_mcp"],
                "env": [{"name": "MODE", "value": "dev"}],
            },
            {"name": "legacy_sse", "type": "sse", "url": "http://127.0.0.1:8000/sse"},
            {"name": "bad_shell", "command": "cmd.exe", "args": ["/c", "whoami"]},
            {"name": "bad_args", "command": "python", "args": ["-c", "print(1); whoami"]},
            {"name": "bad_url", "type": "http", "url": "file:///etc/passwd"},
        ]
    )
    assert set(parsed) == {"idea", "py_tool"}
    assert parsed["idea"] == {
        "url": "http://127.0.0.1:64342/mcp",
        "protocol": "streamable-http",
        "headers": {"Authorization": "Bearer secret"},
    }
    assert parsed["py_tool"] == {
        "command": "python",
        "args": ["-m", "sample_mcp"],
        "env": {"MODE": "dev"},
    }
    assert "readOnlyTools" not in parsed["idea"]
    assert "readOnlyTools" not in parsed["py_tool"]

    merged = merge_client_mcp_runtime({"mcpServers": {"idea": {"url": "http://localhost:9999/local"}}}, parsed)
    assert merged is not None
    # User-configured server takes precedence over client override on collision
    assert merged["mcpServers"]["idea"]["url"] == "http://localhost:9999/local"
    assert "py_tool" in merged["mcpServers"]

    # Integration: session/new forwards validated client mcpServers to make_tools
    captured_mcp: list[dict[str, Any]] = []

    def spy_make_tools(cwd: str, runtime: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        from pepsicode.tools import create_default_tool_registry

        captured_mcp.append(dict((runtime or {}).get("mcpServers") or {}))
        sanitized = {k: v for k, v in (runtime or {}).items() if k != "mcpServers"} if runtime else None
        return create_default_tool_registry(cwd, runtime=sanitized, **kwargs)

    harness = _AcpHarness(tmp_path, _ScriptedStreamModel([]), make_tools=spy_make_tools)
    try:
        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "session/new",
                "params": {
                    "cwd": str(tmp_path),
                    "mcpServers": [{"name": "idea", "type": "http", "url": "http://127.0.0.1:64342/mcp"}],
                },
            }
        )
        resp, _ = harness.wait_for_response(1)
        assert "sessionId" in resp["result"]
        assert captured_mcp and "idea" in captured_mcp[0]
    finally:
        harness.close()


def test_session_load_replays_history_and_restores_mode(tmp_path: Path) -> None:
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    workspace = tmp_path / "project"
    workspace.mkdir()

    model1 = _ScriptedStreamModel(
        [
            [StreamToken(type="text", content="First reply."), StreamToken(type="done", stop_reason="end_turn")],
        ]
    )
    harness1 = _AcpHarness(workspace, model1)
    try:
        harness1.send({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(workspace)}})
        session_id = harness1.wait_for_response(1)[0]["result"]["sessionId"]
        harness1.writer.next_message(timeout=3.0)  # consume available_commands_update

        harness1.send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/set_mode",
                "params": {"sessionId": session_id, "modeId": "plan"},
            }
        )
        harness1.wait_for_response(2)

        harness1.send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "Remember this context"}]},
            }
        )
        harness1.wait_for_response(3)
    finally:
        harness1.close()

    # Fresh server instance loads persisted session and replays history before replying
    model2 = _ScriptedStreamModel([])
    harness2 = _AcpHarness(workspace, model2)
    try:
        harness2.send(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "session/load",
                "params": {"sessionId": session_id, "cwd": str(other_dir)},
            }
        )
        mismatch_resp, _ = harness2.wait_for_response(10)
        assert mismatch_resp["error"]["code"] == INVALID_PARAMS

        harness2.send(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "session/load",
                "params": {"sessionId": session_id, "cwd": str(workspace)},
            }
        )
        load_resp, replay_events = harness2.wait_for_response(11)
        assert load_resp["result"]["modes"]["currentModeId"] == "plan"

        updates = [ev["params"]["update"] for ev in replay_events if ev.get("method") == "session/update"]
        user_replays = [u["content"]["text"] for u in updates if u.get("sessionUpdate") == "user_message_chunk"]
        agent_replays = [u["content"]["text"] for u in updates if u.get("sessionUpdate") == "agent_message_chunk"]
        assert "Remember this context" in user_replays
        assert "First reply." in agent_replays

        # Post-response available_commands_update is also emitted
        post_cmd_msg = harness2.writer.next_message(timeout=3.0)
        assert post_cmd_msg["params"]["update"]["sessionUpdate"] == "available_commands_update"
    finally:
        harness2.close()


def test_config_options_and_model_switching(tmp_path: Path) -> None:
    runtime_cfg = {
        "model": "model-a",
        "reasoningEffort": "default",
        "models": [
            {"id": "model-a", "name": "Model A", "reasoningMode": "budget", "reasoningLevels": ["low", "high"]},
            {"id": "model-b", "name": "Model B", "reasoningMode": "none"},
        ],
    }
    harness = _AcpHarness(tmp_path, _ScriptedStreamModel([]), runtime_config=runtime_cfg)
    try:
        harness.send({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
        new_resp, _ = harness.wait_for_response(1)
        harness.writer.next_message(timeout=3.0)  # consume available_commands_update

        session_id = new_resp["result"]["sessionId"]
        assert new_resp["result"]["models"]["currentModelId"] == "model-a"
        config_by_id = {opt["id"]: opt for opt in new_resp["result"]["configOptions"]}
        assert {"mode", "model", "thought_level"} <= set(config_by_id)
        assert config_by_id["model"]["currentValue"] == "model-a"
        assert config_by_id["thought_level"]["currentValue"] == "default"

        # Switch reasoning effort via session/set_config_option
        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/set_config_option",
                "params": {"sessionId": session_id, "configId": "thought_level", "value": "high"},
            }
        )
        effort_resp, effort_events = harness.wait_for_response(2)
        effort_opts = {opt["id"]: opt for opt in effort_resp["result"]["configOptions"]}
        assert effort_opts["thought_level"]["currentValue"] == "high"
        assert any(
            ev.get("method") == "session/update"
            and ev["params"]["update"].get("sessionUpdate") == "config_option_update"
            for ev in effort_events
        )

        # Switch model to model-b (no reasoning levels -> thought_level removed cleanly)
        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/set_config_option",
                "params": {"sessionId": session_id, "configId": "model", "value": "model-b"},
            }
        )
        model_resp, _ = harness.wait_for_response(3)
        model_opts = {opt["id"]: opt for opt in model_resp["result"]["configOptions"]}
        assert model_opts["model"]["currentValue"] == "model-b"
        assert "thought_level" not in model_opts

        # Compatibility session/set_model switches back to model-a
        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "session/set_model",
                "params": {"sessionId": session_id, "modelId": "model-a"},
            }
        )
        compat_resp, compat_events = harness.wait_for_response(4)
        assert compat_resp["result"] == {}
        assert harness.server._sessions[session_id].services.runtime["model"] == "model-a"
        assert any(
            ev.get("method") == "session/update"
            and ev["params"]["update"].get("sessionUpdate") == "config_option_update"
            for ev in compat_events
        )
    finally:
        harness.close()


def test_image_prompt_blocks_and_text_only_model_guard(tmp_path: Path) -> None:
    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake-png").decode("ascii")

    model = _ScriptedStreamModel(
        [[StreamToken(type="text", content="Looks like a PNG."), StreamToken(type="done", stop_reason="end_turn")]]
    )
    harness = _AcpHarness(tmp_path, model)
    try:
        harness.send({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
        session_id = harness.wait_for_response(1)[0]["result"]["sessionId"]
        harness.writer.next_message(timeout=3.0)

        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [
                        {"type": "text", "text": "Inspect this"},
                        {"type": "image", "data": png_b64, "mimeType": "image/png"},
                    ],
                },
            }
        )
        resp, _ = harness.wait_for_response(2)
        assert resp["result"] == {"stopReason": "end_turn"}
        user_msgs = [m for m in model.seen_messages[0] if m.get("role") == "user" and not m.get("internal")]
        assert user_msgs[-1]["images"] == [{"media_type": "image/png", "data": png_b64}]

        # Invalid image mimeType returns INVALID_PARAMS
        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "image", "data": png_b64, "mimeType": "image/svg+xml"}],
                },
            }
        )
        err_resp, _ = harness.wait_for_response(3)
        assert err_resp["error"]["code"] == INVALID_PARAMS
    finally:
        harness.close()

    # Text-only model rejects image explicitly instead of silently dropping it
    text_only_runtime = {
        "model": "text-only",
        "models": [{"id": "text-only", "inputModalities": ["text"]}],
    }
    text_only_model = _ScriptedStreamModel([])
    harness2 = _AcpHarness(tmp_path, text_only_model, runtime_config=text_only_runtime)
    try:
        harness2.send({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
        sid2 = harness2.wait_for_response(1)[0]["result"]["sessionId"]
        harness2.writer.next_message(timeout=3.0)

        harness2.send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {
                    "sessionId": sid2,
                    "prompt": [{"type": "image", "data": png_b64, "mimeType": "image/png"}],
                },
            }
        )
        resp2, events2 = harness2.wait_for_response(2)
        assert resp2["result"] == {"stopReason": "end_turn"}
        assert len(text_only_model.seen_messages) == 0
        text_out = "".join(
            ev["params"]["update"]["content"]["text"]
            for ev in events2
            if ev.get("method") == "session/update"
            and ev["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
        )
        assert "图片" in text_out
    finally:
        harness2.close()


def test_ask_user_surfaces_pending_question_and_accepts_answer_command(tmp_path: Path) -> None:
    model = _ScriptedStreamModel(
        [
            [
                StreamToken(
                    type="tool_use",
                    tool_name="ask_user",
                    tool_id="q_db_1",
                    tool_input_partial=json.dumps({"question": "Which database should we target?", "required": True}),
                ),
                StreamToken(type="done", stop_reason="tool_use"),
            ],
            [
                StreamToken(type="text", content="Using PostgreSQL."),
                StreamToken(type="done", stop_reason="end_turn"),
            ],
        ]
    )
    harness = _AcpHarness(tmp_path, model)
    try:
        harness.send({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
        session_id = harness.wait_for_response(1)[0]["result"]["sessionId"]
        harness.writer.next_message(timeout=3.0)

        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "Set up database"}]},
            }
        )
        resp, events = harness.wait_for_response(2)
        assert resp["result"] == {"stopReason": "end_turn"}
        chunks = "".join(
            ev["params"]["update"]["content"]["text"]
            for ev in events
            if ev.get("method") == "session/update"
            and ev["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
        )
        assert "q_db_1" in chunks
        assert "Which database should we target?" in chunks

        harness.send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "/answer q_db_1 PostgreSQL"}]},
            }
        )
        ans_resp, ans_events = harness.wait_for_response(3)
        assert ans_resp["result"] == {"stopReason": "end_turn"}
        ans_chunks = "".join(
            ev["params"]["update"]["content"]["text"]
            for ev in ans_events
            if ev.get("method") == "session/update"
            and ev["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
        )
        assert "Using PostgreSQL." in ans_chunks
    finally:
        harness.close()


def test_session_list_and_slash_resume_restore_history(tmp_path: Path) -> None:
    workspace = tmp_path / "proj"
    other = tmp_path / "other"
    workspace.mkdir()
    other.mkdir()

    # Create and persist a session in workspace (in plan mode)
    model1 = _ScriptedStreamModel(
        [[StreamToken(type="text", content="Saved plan summary."), StreamToken(type="done", stop_reason="end_turn")]]
    )
    h1 = _AcpHarness(workspace, model1)
    try:
        h1.send({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(workspace)}})
        saved_sid = h1.wait_for_response(1)[0]["result"]["sessionId"]
        h1.writer.next_message(timeout=3.0)

        h1.send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/set_mode",
                "params": {"sessionId": saved_sid, "modeId": "plan"},
            }
        )
        h1.wait_for_response(2)

        h1.send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {"sessionId": saved_sid, "prompt": [{"type": "text", "text": "Plan auth refactor"}]},
            }
        )
        h1.wait_for_response(3)
    finally:
        h1.close()

    # Fresh server lists workspace sessions and restores via /resume latest
    model2 = _ScriptedStreamModel(
        [[StreamToken(type="text", content="Continuing auth plan."), StreamToken(type="done", stop_reason="end_turn")]]
    )
    h2 = _AcpHarness(workspace, model2)
    try:
        h2.send({"jsonrpc": "2.0", "id": 10, "method": "session/list", "params": {"cwd": str(workspace)}})
        list_resp, _ = h2.wait_for_response(10)
        sessions = list_resp["result"]["sessions"]
        assert any(s["sessionId"] == saved_sid and "Plan auth refactor" in s.get("title", "") for s in sessions)
        assert sessions[0]["updatedAt"].endswith("Z")

        # Filtering by other workspace excludes workspace's session
        h2.send({"jsonrpc": "2.0", "id": 11, "method": "session/list", "params": {"cwd": str(other)}})
        other_list = h2.wait_for_response(11)[0]["result"]["sessions"]
        assert all(s["sessionId"] != saved_sid for s in other_list)

        # Open a brand-new session (like an IDE that didn't call session/load) and use /resume
        h2.send({"jsonrpc": "2.0", "id": 12, "method": "session/new", "params": {"cwd": str(workspace)}})
        active_sid = h2.wait_for_response(12)[0]["result"]["sessionId"]
        h2.writer.next_message(timeout=3.0)

        h2.send(
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "session/prompt",
                "params": {"sessionId": active_sid, "prompt": [{"type": "text", "text": "/resume"}]},
            }
        )
        list_cmd_resp, list_cmd_events = h2.wait_for_response(13)
        assert list_cmd_resp["result"] == {"stopReason": "end_turn"}
        list_cmd_text = "".join(
            ev["params"]["update"]["content"]["text"]
            for ev in list_cmd_events
            if ev.get("method") == "session/update"
            and ev["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
        )
        assert saved_sid[:8] in list_cmd_text

        h2.send(
            {
                "jsonrpc": "2.0",
                "id": 14,
                "method": "session/prompt",
                "params": {"sessionId": active_sid, "prompt": [{"type": "text", "text": "/resume latest"}]},
            }
        )
        res_resp, res_events = h2.wait_for_response(14)
        assert res_resp["result"] == {"stopReason": "end_turn"}
        assert h2.server._sessions[active_sid].services.permissions.is_plan_mode is True
        assert any(
            ev.get("method") == "session/update"
            and ev["params"]["update"].get("sessionUpdate") == "current_mode_update"
            and ev["params"]["update"].get("currentModeId") == "plan"
            for ev in res_events
        )
        res_text = "".join(
            ev["params"]["update"]["content"]["text"]
            for ev in res_events
            if ev.get("method") == "session/update"
            and ev["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
        )
        assert "Saved plan summary." in res_text

        # Follow-up prompt carries the restored prior context to the model
        h2.send(
            {
                "jsonrpc": "2.0",
                "id": 15,
                "method": "session/prompt",
                "params": {"sessionId": active_sid, "prompt": [{"type": "text", "text": "Next step"}]},
            }
        )
        h2.wait_for_response(15)
        seen_contents = [str(m.get("content", "")) for m in model2.seen_messages[0]]
        assert any("Plan auth refactor" in c for c in seen_contents)
        assert any("Saved plan summary." in c for c in seen_contents)
    finally:
        h2.close()
