import json

import pytest

from pepsicode.context.context_manager import ContextManager
from pepsicode.llm.anthropic_adapter import AnthropicModelAdapter, ContextOverflowError
from pepsicode.llm.model_settings import model_capabilities, update_context_window
from pepsicode.tooling import ToolRegistry


def runtime():
    return {
        "model": "test",
        "baseUrl": "https://example.test",
        "apiKey": "test",
        "models": [{"id": "test", "contextWindow": 10000, "maxOutputTokens": 8000}],
    }


@pytest.mark.parametrize("stream", [False, True])
def test_request_output_fits_remaining_context(stream):
    model = AnthropicModelAdapter(runtime(), ToolRegistry([]))
    builder = model._build_stream_request if stream else model._build_request
    small = json.loads(builder("test", "sys", [{"role": "user", "content": "hi"}]).data)
    large = json.loads(builder("test", "sys", [{"role": "user", "content": "x" * 24000}]).data)
    assert small["max_tokens"] == 8000
    assert 256 <= large["max_tokens"] < small["max_tokens"]
    with pytest.raises(ContextOverflowError):
        builder("test", "sys", [{"role": "user", "content": "x" * 50000}])


def test_manual_model_limits_override_api_and_reserve_compaction_space():
    r = runtime()
    r["_discoveredModels"] = [{"id": "test", "contextWindow": 1000000, "maxOutputTokens": 300000}]
    c = model_capabilities(r, "test")
    assert c["contextWindow"] == 10000 and c["maxOutputTokens"] == 8000
    assert c["limitSources"] == {"contextWindow": "config", "maxOutputTokens": "config"}
    manager = ContextManager(model="test")
    update_context_window(r, manager)
    assert manager.output_reserve == 8000
    assert manager.compaction_ceiling() == 7400
    manager.messages = [{"role": "user", "content": "x" * 31000}]
    assert manager.should_auto_compact()


def test_thinking_budget_is_not_silently_cut_below_minimum():
    r = runtime()
    r["models"][0].update(reasoningMode="budget", reasoningLevels=["medium"])
    r["reasoningEffort"] = "medium"
    adapter = AnthropicModelAdapter(r, ToolRegistry([]))
    with pytest.raises(ContextOverflowError):
        adapter._build_request("test", "sys", [{"role": "user", "content": "x" * 24000}])


def test_automatic_compaction_rechecks_after_tool_result(tmp_path):
    from pepsicode.core.agent_loop import run_agent_turn
    from pepsicode.execution.runtime import ExecutionScope, bind_scope
    from pepsicode.tooling import ToolCapability, ToolDefinition, ToolResult
    from pepsicode.types import AgentStep

    seen = []

    class Model:
        def next(self, messages):
            seen.append(list(messages))
            if len(seen) == 1:
                return AgentStep(type="tool_calls", calls=[{"id": "t", "toolName": "read", "input": {}}])
            return AgentStep(type="assistant", content="done")

    tool = ToolDefinition(
        "read",
        "read",
        {},
        lambda x: x,
        lambda *_: ToolResult(True, "z" * 10000),
        capabilities={ToolCapability.READ_ONLY},
        max_result_size_chars=10000,
    )
    messages = [{"role": "system", "content": "sys"}]
    for _ in range(12):
        messages.extend([{"role": "user", "content": "u" * 1000}, {"role": "assistant", "content": "a" * 1000}])
    manager = ContextManager(model="test", context_window=10000, output_reserve=8000)
    with bind_scope(ExecutionScope(str(tmp_path))):
        run_agent_turn(
            model=Model(), tools=ToolRegistry([tool]), messages=messages, cwd=str(tmp_path), context_manager=manager
        )
    assert len(seen) == 2
    assert not any(m.get("_compaction_marker") for m in seen[0])
    assert any(m.get("_compaction_marker") for m in seen[1])


@pytest.mark.parametrize("bad", [0, -1, True, "100"])
def test_manual_limits_reject_invalid_values(bad):
    r = runtime()
    r["models"][0]["contextWindow"] = bad
    with pytest.raises(ValueError, match="contextWindow"):
        model_capabilities(r, "test")


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("error_message", "expected_sequence"),
    [
        ("Invalid max_tokens value, the valid range of max_tokens is [1, 8192]", [32768, 8192]),
        ("max_tokens: 32768 > 16384, which is the maximum allowed", [32768, 16384]),
        ("max_tokens is too large for this model", [32768, 16384]),
    ],
)
def test_unknown_max_tokens_400_steps_down_and_remembers_ceiling(monkeypatch, stream, error_message, expected_sequence):
    import io
    import urllib.error

    r = {"model": "unknown-model", "baseUrl": "https://example.test", "apiKey": "test"}
    adapter = AnthropicModelAdapter(r, ToolRegistry([]))
    seen_max_tokens: list[int] = []

    def fake_urlopen(request, timeout=None):
        body = json.loads(request.data)
        seen_max_tokens.append(body["max_tokens"])
        if len(seen_max_tokens) == 1:
            payload = json.dumps({"error": {"type": "invalid_request_error", "message": error_message}}).encode()
            raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(payload))
        if stream:
            wire = (
                b'event: content_block_delta\ndata: {"delta":{"type":"text_delta","text":"ok"}}\n\n'
                b'event: message_delta\ndata: {"delta":{"stop_reason":"end_turn"}}\n\n'
                b"event: message_stop\ndata: {}\n\n"
            )
            return io.BytesIO(wire)
        return io.BytesIO(json.dumps({"stop_reason": "end_turn", "content": [{"type": "text", "text": "ok"}]}).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    if stream:
        tokens = list(adapter.next_stream([{"role": "user", "content": "hi"}]))
        assert any(token.type == "text" and token.content == "ok" for token in tokens)
        list(adapter.next_stream([{"role": "user", "content": "second"}]))
    else:
        step = adapter.next([{"role": "user", "content": "hi"}])
        assert step.content == "ok"
        adapter.next([{"role": "user", "content": "second"}])

    assert seen_max_tokens == [*expected_sequence, expected_sequence[-1]]
    assert adapter.last_request_max_tokens == expected_sequence[-1]
    assert adapter.last_request_max_tokens_source == "probed"


def test_max_tokens_400_does_not_step_down_for_budget_error_or_explicit_limit(monkeypatch):
    import io
    import urllib.error

    # Lower-bound thinking budget error must not trigger step-down.
    r = {"model": "unknown-model", "baseUrl": "https://example.test", "apiKey": "test"}
    adapter = AnthropicModelAdapter(r, ToolRegistry([]))
    calls = 0

    def budget_error(request, timeout=None):
        nonlocal calls
        calls += 1
        payload = json.dumps({"error": {"message": "max_tokens must be greater than thinking.budget_tokens"}}).encode()
        raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(payload))

    monkeypatch.setattr("urllib.request.urlopen", budget_error)
    with pytest.raises(RuntimeError, match="thinking.budget_tokens"):
        adapter.next([{"role": "user", "content": "hi"}])
    assert calls == 1

    # Explicitly configured maxOutputTokens must not silently step down.
    r_explicit = {
        "model": "explicit-model",
        "baseUrl": "https://example.test",
        "apiKey": "test",
        "maxOutputTokens": 32768,
    }
    adapter2 = AnthropicModelAdapter(r_explicit, ToolRegistry([]))
    calls2 = 0

    def explicit_limit_error(request, timeout=None):
        nonlocal calls2
        calls2 += 1
        payload = json.dumps({"error": {"message": "max_tokens: 32768 > 8192"}}).encode()
        raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(payload))

    monkeypatch.setattr("urllib.request.urlopen", explicit_limit_error)
    with pytest.raises(RuntimeError, match="8192"):
        adapter2.next([{"role": "user", "content": "hi"}])
    assert calls2 == 1
