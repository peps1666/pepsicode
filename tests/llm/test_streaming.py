"""Test the SSE parser and StreamToken generator without hitting the network."""

import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from pepsicode.core.agent_loop import _accumulate_stream_tokens, run_agent_turn_stream
from pepsicode.llm.anthropic_adapter import (
    _consume_pending_usage,
    _parse_sse_event,
    _process_sse_event,
)
from pepsicode.tooling import ToolResult
from pepsicode.types import ChatMessage, StreamToken


def test_parse_sse_event():
    """Verify basic event parsing."""
    event_str = (
        "event: content_block_delta\n"
        'data: {"type":"content_block_delta","index":0,'
        '"delta":{"type":"text_delta","text":"Hello"}}\n\n'
    )
    parsed = _parse_sse_event(event_str)
    assert parsed is not None
    assert parsed["event"] == "content_block_delta"
    assert parsed["data"]["delta"]["text"] == "Hello"
    print("test_parse_sse_event: PASSED")


def test_parse_sse_event_done():
    """Verify [DONE] payloads are returned as strings (not actionable)."""
    event_str = "data: [DONE]\n\n"
    parsed = _parse_sse_event(event_str)
    # [DONE] has no event type, so this returns None - expected.
    assert parsed is None
    print("test_parse_sse_event_done: PASSED")


def test_process_text_delta():
    """Verify text deltas produce text tokens."""
    event = {
        "event": "content_block_delta",
        "data": {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": " world"},
        },
    }
    tokens = list(_process_sse_event(event))
    assert len(tokens) == 1
    assert tokens[0].type == "text"
    assert tokens[0].content == " world"
    print("test_process_text_delta: PASSED")


def test_process_tool_use_start():
    """Verify tool_use blocks produce a token with name and id."""
    event = {
        "event": "content_block_start",
        "data": {
            "type": "content_block_start",
            "index": 1,
            "content_block": {
                "type": "tool_use",
                "id": "toolu_123",
                "name": "read_file",
            },
        },
    }
    tokens = list(_process_sse_event(event))
    assert len(tokens) == 1
    assert tokens[0].type == "tool_use"
    assert tokens[0].tool_name == "read_file"
    assert tokens[0].tool_id == "toolu_123"
    print("test_process_tool_use_start: PASSED")


def test_process_tool_input_delta():
    """Verify tool input JSON deltas produce incremental tokens."""
    event = {
        "event": "content_block_delta",
        "data": {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"path":'},
        },
    }
    tokens = list(_process_sse_event(event))
    assert len(tokens) == 1
    assert tokens[0].type == "tool_use"
    assert tokens[0].tool_input_partial == '{"path":'
    print("test_process_tool_input_delta: PASSED")


def test_process_message_stop():
    """Verify message_stop yields a done token."""
    event = {
        "event": "message_stop",
        "data": {"type": "message_stop"},
    }
    tokens = list(_process_sse_event(event))
    assert len(tokens) == 1
    assert tokens[0].type == "done"
    print("test_process_message_stop: PASSED")


def test_process_message_delta_usage():
    """Verify message_delta stashes usage for later consumption."""
    _consume_pending_usage()

    event = {
        "event": "message_delta",
        "data": {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"input_tokens": 100, "output_tokens": 50},
        },
    }
    tokens = list(_process_sse_event(event))
    assert len(tokens) == 0
    usage = _consume_pending_usage()
    assert usage is not None
    assert usage == {"input_tokens": 100, "output_tokens": 50}
    print("test_process_message_delta_usage: PASSED")


def test_legacy_pending_usage_is_isolated_between_threads():
    both_streams_started = Barrier(2, timeout=5)

    def consume_for_stream(input_tokens):
        list(_process_sse_event({"event": "message_delta", "data": {"usage": {"input_tokens": input_tokens}}}))
        both_streams_started.wait()
        return _consume_pending_usage()

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert list(executor.map(consume_for_stream, [13, 29])) == [{"input_tokens": 13}, {"input_tokens": 29}]


def test_end_to_end_text_stream():
    """Simulate a full text-only response and verify the token stream."""
    sse = (
        "event: message_start\n"
        'data: {"type":"message_start","message":{"id":"msg_1"}}\n\n'
        "event: content_block_start\n"
        'data: {"type":"content_block_start","index":0,'
        '"content_block":{"type":"text","text":""}}\n\n'
        "event: content_block_delta\n"
        'data: {"type":"content_block_delta","index":0,'
        '"delta":{"type":"text_delta","text":"Hello"}}\n\n'
        "event: content_block_delta\n"
        'data: {"type":"content_block_delta","index":0,'
        '"delta":{"type":"text_delta","text":" world"}}\n\n'
        "event: content_block_stop\n"
        'data: {"type":"content_block_stop","index":0}\n\n'
        "event: message_delta\n"
        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
        '"usage":{"input_tokens":10,"output_tokens":2}}\n\n'
        "event: message_stop\n"
        'data: {"type":"message_stop"}\n\n'
    )

    # Drive the parser like next_stream would.
    buffer = ""
    tokens: list[StreamToken] = []
    raw_bytes = sse.encode("utf-8")
    # Simulate chunked reading: feed a few bytes at a time to also test the
    # cross-chunk event boundary.
    step = 17
    for i in range(0, len(raw_bytes), step):
        chunk = raw_bytes[i : i + step]
        buffer += chunk.decode("utf-8")
        while "\n\n" in buffer:
            event_str, buffer = buffer.split("\n\n", 1)
            event = _parse_sse_event(event_str)
            if event is None:
                continue
            for token in _process_sse_event(event):
                tokens.append(token)
                if token.type == "done":
                    break

    text_tokens = [t for t in tokens if t.type == "text"]
    done_tokens = [t for t in tokens if t.type == "done"]
    assert len(text_tokens) == 2
    assert "".join(t.content for t in text_tokens) == "Hello world"
    assert len(done_tokens) == 1
    print("test_end_to_end_text_stream: PASSED")


def test_accumulate_text_only():
    """Verify text-only stream accumulates correctly."""
    tokens = [
        StreamToken(type="text", content="Hello"),
        StreamToken(type="text", content=" world"),
        StreamToken(type="done"),
    ]

    def gen():
        yield from tokens

    text, calls = _accumulate_stream_tokens(gen())
    assert text == "Hello world"
    assert calls is None
    print("test_accumulate_text_only: PASSED")


def test_accumulate_single_tool_call():
    """Verify a single tool call is accumulated correctly."""
    tokens = [
        StreamToken(type="text", content="Let me read the file."),
        StreamToken(type="tool_use", tool_name="read_file", tool_id="toolu_123"),
        StreamToken(type="tool_use", tool_input_partial='{"path":'),
        StreamToken(type="tool_use", tool_input_partial='"test.py"}'),
        StreamToken(type="done"),
    ]

    def gen():
        yield from tokens

    text, calls = _accumulate_stream_tokens(gen())
    assert text == "Let me read the file."
    assert calls is not None
    assert len(calls) == 1
    assert calls[0]["id"] == "toolu_123"
    assert calls[0]["toolName"] == "read_file"
    assert calls[0]["input"] == {"path": "test.py"}
    print("test_accumulate_single_tool_call: PASSED")


def test_accumulate_multiple_tool_calls():
    """Verify multiple tool calls are accumulated correctly."""
    tokens = [
        StreamToken(type="tool_use", tool_name="read_file", tool_id="id1"),
        StreamToken(type="tool_use", tool_input_partial='{"path":"a.py"}'),
        StreamToken(type="tool_use", tool_name="list_files", tool_id="id2"),
        StreamToken(type="tool_use", tool_input_partial='{"dir":"."}'),
        StreamToken(type="done"),
    ]

    def gen():
        yield from tokens

    text, calls = _accumulate_stream_tokens(gen())
    assert text == ""
    assert calls is not None
    assert len(calls) == 2
    assert calls[0]["toolName"] == "read_file"
    assert calls[0]["input"] == {"path": "a.py"}
    assert calls[1]["toolName"] == "list_files"
    assert calls[1]["input"] == {"dir": "."}
    print("test_accumulate_multiple_tool_calls: PASSED")


def test_accumulate_with_on_token_callback():
    """Verify on_token callback is invoked for each token."""
    received: list[str] = []
    tokens = [
        StreamToken(type="text", content="A"),
        StreamToken(type="text", content="B"),
        StreamToken(type="done"),
    ]

    def gen():
        yield from tokens

    def on_token(t: StreamToken):
        received.append(f"{t.type}:{t.content}")

    _accumulate_stream_tokens(gen(), on_token=on_token)
    assert received == ["text:A", "text:B", "done:"]
    print("test_accumulate_with_on_token_callback: PASSED")


def test_accumulate_tool_with_no_input():
    """Verify a tool call with no input tokens is still captured."""
    tokens = [
        StreamToken(type="tool_use", tool_name="ask_user", tool_id="id3"),
        StreamToken(type="done"),
    ]

    def gen():
        yield from tokens

    text, calls = _accumulate_stream_tokens(gen())
    assert text == ""
    assert calls is not None
    assert len(calls) == 1
    assert calls[0]["toolName"] == "ask_user"
    assert calls[0]["input"] is None  # no input fragments arrived
    print("test_accumulate_tool_with_no_input: PASSED")


def test_run_agent_turn_stream_end_to_end():
    """End-to-end test: verify run_agent_turn_stream invokes on_token correctly."""

    # Create a mock model that yields tokens via next_stream.
    class MockModel:
        last_usage = {"input_tokens": 10, "output_tokens": 5}

        def next_stream(self, messages):
            return iter(
                [
                    StreamToken(type="text", content="Hello"),
                    StreamToken(type="text", content=" world"),
                    StreamToken(type="done"),
                ]
            )

    class MockTools:
        def list(self):
            return []

        def get_skills(self):
            return []

        def get_mcp_servers(self):
            return {}

        def get_mcp_config(self):
            return {}

        def find(self, name):
            return None

    class MockPermissions:
        def begin_turn(self):
            pass

        def end_turn(self):
            pass

        def get_summary(self):
            return {}

    received_tokens: list[str] = []
    received_messages: list[str] = []

    def on_token(t: StreamToken):
        if t.type == "text":
            received_tokens.append(t.content)

    def on_assistant_message(content: str):
        received_messages.append(content)

    messages: list[ChatMessage] = [
        {"role": "system", "content": "You are a test assistant."},
        {"role": "user", "content": "Say hello"},
    ]

    result = run_agent_turn_stream(
        model=MockModel(),
        tools=MockTools(),
        messages=messages,
        cwd=".",
        permissions=MockPermissions(),
        on_token=on_token,
        on_assistant_message=on_assistant_message,
        max_steps=1,
    )

    # Verify tokens were received in order.
    assert received_tokens == ["Hello", " world"]
    # Verify final assistant message was emitted.
    assert "Hello world" in received_messages
    # Verify the returned message list contains the assistant response.
    assert any(m.get("content") == "Hello world" for m in result)
    print("test_run_agent_turn_stream_end_to_end: PASSED")


def test_run_agent_turn_stream_emits_structured_error():
    """Provider failures use the dedicated error callback and persisted flag."""

    class FailingModel:
        def next_stream(self, messages):
            raise RuntimeError("provider unavailable")

    class MockTools:
        def find(self, name):
            return None

    errors: list[str] = []
    assistants: list[str] = []
    result = run_agent_turn_stream(
        model=FailingModel(),
        tools=MockTools(),
        messages=[{"role": "user", "content": "hello"}],
        cwd=".",
        on_assistant_message=assistants.append,
        on_error_message=errors.append,
        max_steps=1,
    )

    assert errors == ["Model API error (RuntimeError): provider unavailable"]
    assert assistants == []
    assert result[-1]["isError"] is True


def _sse(event_type, **data):
    return {"event": event_type, "data": {"type": event_type, **data}}


def test_thinking_deltas_stream_and_reassemble_the_signed_block():
    state: dict = {}
    events = [
        _sse("content_block_start", index=0, content_block={"type": "thinking", "thinking": "", "signature": ""}),
        _sse("content_block_delta", index=0, delta={"type": "thinking_delta", "thinking": "Check the "}),
        _sse("content_block_delta", index=0, delta={"type": "thinking_delta", "thinking": "test output."}),
        _sse("content_block_delta", index=0, delta={"type": "signature_delta", "signature": "sig=="}),
        _sse("content_block_stop", index=0),
        _sse("content_block_start", index=1, content_block={"type": "redacted_thinking", "data": "opaque"}),
        _sse("content_block_stop", index=1),
        _sse("content_block_start", index=2, content_block={"type": "text", "text": ""}),
        _sse("content_block_stop", index=2),
    ]
    tokens = [token for event in events for token in _process_sse_event(event, thinking_state=state)]
    assert "".join(t.content for t in tokens if t.type == "thinking") == "Check the test output."
    assert [t.thinking_block for t in tokens if t.thinking_block] == [
        {"type": "thinking", "thinking": "Check the test output.", "signature": "sig=="},
        {"type": "redacted_thinking", "data": "opaque"},
    ]
    assert state == {}


class _ToolTurnModel:
    """First reply thinks then calls a tool; the second answers."""

    def __init__(self):
        self.requests: list[list] = []

    def next_stream(self, messages):
        self.requests.append(list(messages))
        if len(self.requests) == 1:
            block = {"type": "thinking", "thinking": "Need the file.", "signature": "s1"}
            return iter(
                [
                    StreamToken(type="thinking", content="Need the file."),
                    StreamToken(type="thinking", thinking_block=block),
                    StreamToken(type="tool_use", tool_name="missing_tool", tool_id="toolu_1"),
                    StreamToken(type="tool_use", tool_input_partial="{}"),
                    StreamToken(type="done"),
                ]
            )
        return iter(
            [
                StreamToken(type="thinking", content="The tool failed; answer anyway."),
                StreamToken(type="text", content="Done."),
                StreamToken(type="done"),
            ]
        )


def test_streaming_turn_replays_thinking_before_its_tool_call_and_forwards_it():
    class MockTools:
        def find(self, name):
            return None

        def execute(self, name, tool_input, context):
            return ToolResult(ok=False, output=f"Unknown tool: {name}")

    model = _ToolTurnModel()
    seen: list[str] = []
    result = run_agent_turn_stream(
        model=model,
        tools=MockTools(),
        messages=[{"role": "user", "content": "read it"}],
        cwd=".",
        on_token=lambda t: seen.append(t.content) if t.type == "thinking" and t.content else None,
        max_steps=3,
    )
    # Project guidance precedes the turn; it is independent of the contiguous
    # thinking/tool-result sequence this test exercises.
    request = [
        message
        for message in model.requests[1]
        if message.get("source", {}).get("kind") != "agent-instructions-projection"
    ]
    roles = [message["role"] for message in request]
    assert roles == ["user", "assistant_thinking", "assistant_tool_call", "tool_result", "user"]
    assert model.requests[1][-1].get("internal") is True
    assert "tool failed" in model.requests[1][-1]["content"].lower()
    assert request[1]["blocks"] == [{"type": "thinking", "thinking": "Need the file.", "signature": "s1"}]
    assert seen == ["Need the file.", "The tool failed; answer anyway."]
    assert result[-1] == {"role": "assistant", "content": "Done."}


def main() -> int:
    tests = [
        test_parse_sse_event,
        test_parse_sse_event_done,
        test_process_text_delta,
        test_process_tool_use_start,
        test_process_tool_input_delta,
        test_process_message_stop,
        test_process_message_delta_usage,
        test_end_to_end_text_stream,
        test_accumulate_text_only,
        test_accumulate_single_tool_call,
        test_accumulate_multiple_tool_calls,
        test_accumulate_with_on_token_callback,
        test_accumulate_tool_with_no_input,
        test_run_agent_turn_stream_end_to_end,
        test_run_agent_turn_stream_emits_structured_error,
    ]
    failed = 0
    for test in tests:
        try:
            test()
        except AssertionError as e:
            print(f"{test.__name__}: FAILED - {e}")
            failed += 1
        except Exception as e:  # noqa: BLE001
            print(f"{test.__name__}: ERROR - {type(e).__name__}: {e}")
            failed += 1
    print(f"\n{len(tests) - failed}/{len(tests)} tests passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
