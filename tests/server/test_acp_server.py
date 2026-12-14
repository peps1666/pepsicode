"""Tests for the Agent Client Protocol (ACP) v1 stdio server."""

from __future__ import annotations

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

    def __init__(self, cwd: Path, model: Any) -> None:
        self.reader = _QueueTextReader()
        self.writer = _QueueTextWriter()
        factories = RuntimeFactories(
            load_config=lambda _cwd: None,
            refresh_catalog=lambda _runtime: None,
            make_mock_model=lambda: model,
        )
        self.server = AcpServer(
            self.reader,  # type: ignore[arg-type]
            self.writer,  # type: ignore[arg-type]
            default_cwd=str(cwd),
            factories=factories,
            approval_timeout_seconds=10.0,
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
