import json

from pepsicode.llm.anthropic_adapter import (
    AnthropicModelAdapter,
    _extract_error_message,
    _get_retry_delay_ms,
    _parse_retry_after_ms,
)
from pepsicode.tooling import ToolDefinition, ToolRegistry


class DummyResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")

    def close(self) -> None:
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _tool_registry() -> ToolRegistry:
    return ToolRegistry(
        [
            ToolDefinition(
                name="read_file",
                description="Read file",
                input_schema={"type": "object"},
                validator=lambda value: value,
                run=lambda _input, _context: None,
            )
        ]
    )


def test_anthropic_adapter_parses_tool_use(monkeypatch) -> None:
    payload = {
        "stop_reason": "tool_use",
        "content": [
            {"type": "text", "text": "<progress>thinking</progress>"},
            {"type": "tool_use", "id": "tool-1", "name": "read_file", "input": {"path": "README.md"}},
        ],
    }
    monkeypatch.setattr("urllib.request.urlopen", lambda request, timeout=60: DummyResponse(payload))
    adapter = AnthropicModelAdapter(
        {"model": "claude", "baseUrl": "https://api.anthropic.com", "authToken": "x"},
        _tool_registry(),
    )

    step = adapter.next([{"role": "system", "content": "sys"}, {"role": "user", "content": "read me"}])

    assert step.type == "tool_calls"
    assert step.content == "thinking"
    assert step.contentKind == "progress"
    assert step.calls[0]["toolName"] == "read_file"


def test_anthropic_adapter_parses_final_text(monkeypatch) -> None:
    payload = {
        "stop_reason": "end_turn",
        "content": [{"type": "text", "text": "<final>done</final>"}],
    }
    monkeypatch.setattr("urllib.request.urlopen", lambda request, timeout=60: DummyResponse(payload))
    adapter = AnthropicModelAdapter(
        {"model": "claude", "baseUrl": "https://api.anthropic.com", "authToken": "x"},
        _tool_registry(),
    )

    step = adapter.next([{"role": "system", "content": "sys"}, {"role": "user", "content": "finish"}])

    assert step.type == "assistant"
    assert step.content == "done"
    assert step.kind == "final"


def test_extract_error_message_summarizes_html_provider_page() -> None:
    data = {
        "error": {
            "message": "<!doctype html><html><head><title>Access denied | Provider</title></head><body>large page</body></html>"
        }
    }

    message = _extract_error_message(data, 403)

    assert message == "Model provider request failed (HTTP 403): Access denied | Provider"
    assert "<!doctype" not in message


def test_stream_and_normal_request_builders_share_payload():
    runtime = {
        "model": "claude",
        "baseUrl": "https://api.anthropic.com",
        "authToken": "test",
        "maxOutputTokens": 2_048,
        "promptCaching": True,
    }
    adapter = AnthropicModelAdapter(runtime, _tool_registry())
    converted = [{"role": "user", "content": [{"type": "text", "text": "read me"}]}]

    request = adapter._build_request("claude", "sys", converted)
    stream_request = adapter._build_stream_request("claude", "sys", converted)

    body = json.loads(request.data)
    stream_body = json.loads(stream_request.data)
    assert stream_body.pop("stream") is True
    assert "stream" not in body
    assert stream_body == body
    assert body["cache_control"] == {"type": "ephemeral"}
    assert body["max_tokens"] == 2_048
    assert body["tools"][0]["name"] == "read_file"
    assert request.headers.get("Accept") is None
    assert stream_request.headers == {**request.headers, "Accept": "text/event-stream"}


def test_retry_after_and_anthropic_jitter_preserve_delay_policy(monkeypatch):
    monkeypatch.setattr("pepsicode.llm.anthropic_adapter.time.time", lambda: 0.0)
    monkeypatch.setattr("pepsicode.llm.anthropic_adapter.random.random", lambda: 0.5)

    assert _parse_retry_after_ms("0") == 0
    assert _parse_retry_after_ms("10.25") == 10_250
    assert _parse_retry_after_ms("Thu, 01 Jan 1970 00:00:12 GMT") == 12_000
    assert _parse_retry_after_ms("invalid") is None
    assert _get_retry_delay_ms(1, 0) == 0
    assert _get_retry_delay_ms(1, 10_250) == 10_250
    assert _get_retry_delay_ms(1, None) == 562
    assert _get_retry_delay_ms(6, None) == 9_000
