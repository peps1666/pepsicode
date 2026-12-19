"""Public provider thinking is separate from answers and signed replay data."""

from copy import deepcopy

from pepsicode.server.protocol import serialize_session_history
from pepsicode.server.thinking import ThinkingStream
from pepsicode.types import StreamToken


def test_public_thinking_stream_keeps_blocks_and_answers_separate():
    events = []
    stream = ThinkingStream(lambda name, data: events.append((name, data)))
    stream.consume(StreamToken(type="thinking", content="先读取"))
    stream.consume(StreamToken(type="usage"))
    stream.consume(StreamToken(type="thinking", content="项目说明。"))
    block = {"type": "thinking", "thinking": "先读取项目说明。", "signature": "PRIVATE_SIGNATURE"}
    stream.consume(StreamToken(type="thinking", thinking_block=block))
    stream.consume(StreamToken(type="text", content="答案"))
    stream.consume(StreamToken(type="thinking", content="再检查结果。"))
    stream.consume(StreamToken(type="tool_use"))
    stream.finish()
    assert [name for name, _ in events] == [
        "thinking/start",
        "thinking/delta",
        "thinking/delta",
        "thinking/end",
        "thinking/start",
        "thinking/delta",
        "thinking/end",
    ]
    assert events[1][1]["text"] + events[2][1]["text"] == "先读取项目说明。"
    assert events[0][1]["id"] != events[4][1]["id"]
    assert "PRIVATE_SIGNATURE" not in str(events) and "答案" not in str(events)
    assert block["signature"] == "PRIVATE_SIGNATURE"


def test_redacted_empty_and_unsupported_thinking_create_no_placeholder():
    events = []
    stream = ThinkingStream(lambda name, data: events.append((name, data)))
    stream.consume(StreamToken(type="thinking", content=""))
    stream.consume(StreamToken(type="thinking", thinking_block={"type": "redacted_thinking", "data": "SECRET"}))
    stream.consume(StreamToken(type="text", content="Answer"))
    stream.finish("cancelled")
    assert events == []


def test_interrupted_thinking_closes_once():
    events = []
    stream = ThinkingStream(lambda name, data: events.append((name, data)))
    stream.consume(StreamToken(type="thinking", content="Partial"))
    stream.finish("cancelled")
    stream.finish("interrupted")
    assert events[-1][1]["status"] == "cancelled"
    assert sum(name == "thinking/end" for name, _ in events) == 1


def test_history_only_projects_public_thinking_without_mutating_replay_blocks():
    messages = [
        {"role": "user", "content": "Question"},
        {
            "role": "assistant_thinking",
            "blocks": [
                {"type": "thinking", "thinking": "First", "signature": "SIGNATURE"},
                {"type": "redacted_thinking", "data": "REDACTED"},
                {"type": "thinking", "thinking": "Second"},
            ],
        },
        {"role": "assistant_thinking", "internal": True, "blocks": [{"type": "thinking", "thinking": "INTERNAL"}]},
        {"role": "assistant", "content": "Answer"},
    ]
    original = deepcopy(messages)
    history = serialize_session_history(messages)
    assert [item["role"] for item in history] == ["user", "thinking", "thinking", "assistant"]
    assert [item["content"] for item in history] == ["Question", "First", "Second", "Answer"]
    assert all(secret not in str(history) for secret in ["SIGNATURE", "REDACTED", "INTERNAL"])
    assert messages == original


def test_stream_thinking_metadata_survives_history_projection_without_mutating_signed_blocks():
    from pepsicode.core.stream_accumulator import _accumulate_stream_tokens
    from pepsicode.core.turn_response import _append_thinking_blocks
    from pepsicode.types import AgentStep

    signed_block = {"type": "thinking", "thinking": "先排查协议链路。", "signature": "SIGNED_SECRET"}
    redacted_block = {"type": "redacted_thinking", "data": "REDACTED_SECRET"}

    def tokens():
        yield StreamToken(type="thinking", content="先排查")
        yield StreamToken(type="thinking", content="协议链路。")
        yield StreamToken(type="thinking", thinking_block=signed_block)
        yield StreamToken(type="thinking", thinking_block=redacted_block)
        yield StreamToken(type="text", content="完成。")
        yield StreamToken(type="done")

    blocks: list[dict] = []
    meta: list[dict] = []
    text, calls = _accumulate_stream_tokens(tokens(), thinking_blocks=blocks, thinking_meta=meta)
    assert text == "完成。" and calls is None
    assert blocks == [signed_block, redacted_block]
    assert set(signed_block.keys()) == {"type", "thinking", "signature"}
    assert len(meta) == 2 and meta[1] == {}

    messages: list[dict] = []
    _append_thinking_blocks(
        messages, AgentStep(type="assistant", content=text, thinkingBlocks=blocks, thinkingMeta=meta)
    )
    messages.append({"role": "assistant", "content": text})

    history = serialize_session_history(messages)
    assert [item["role"] for item in history] == ["thinking", "assistant"]
    thought = history[0]
    assert thought["content"] == "先排查协议链路。"
    assert isinstance(thought["started_at"], int)
    assert isinstance(thought["duration_ms"], int)
    assert thought["estimated_tokens"] > 0
    assert "SIGNED_SECRET" not in str(history) and "REDACTED_SECRET" not in str(history)
