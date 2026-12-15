"""Assemble streamed provider tokens and deliver progress events."""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import closing, nullcontext
from dataclasses import dataclass, replace
from typing import Any, cast

from pepsicode.cancellation import raise_if_cancelled
from pepsicode.context.context_manager import ContextManager
from pepsicode.llm.assistant_text import AssistantTextStream, parse_assistant_text
from pepsicode.types import (
    AgentStep,
    ChatMessage,
    ModelAdapter,
    ProviderThinkingBlock,
    StepDiagnostics,
    StreamToken,
    ToolCall,
)
from pepsicode.usage import prompt_tokens


@dataclass(slots=True)
class _FetchedStep:
    step: AgentStep
    raw_content: str
    stream_mode: bool = False


_StepFetcher = Callable[[list[ChatMessage], list[ChatMessage]], _FetchedStep]


def _accumulate_stream_tokens(
    token_stream: Generator[StreamToken, None, None],
    *,
    on_token: Callable[[StreamToken], None] | None = None,
    thinking_blocks: list[dict[str, Any]] | None = None,
) -> tuple[str, list[dict[str, Any]] | None]:
    """Consume the token stream and accumulate text + tool-call blocks.

    Returns ``(text_content, tool_calls | None)``.  When the response contains
    only plain text, ``tool_calls`` is ``None``.  When a tool-use block is
    present, the list contains dicts with keys ``id``, ``toolName``, and
    ``input`` (the fully-assembled JSON string, parsed to a dict).
    Completed thinking blocks are appended to ``thinking_blocks`` when given.

    The function keeps the tool-calling state-machine minimal:
    1. ``content_block_start(type=tool_use)``  -> enter tool mode
    2. ``input_json_delta``                    -> accumulate JSON fragments
    3. ``content_block_start(type=...)``       -> close current tool, start next block
    4. ``done``                                -> finalise
    """
    text_parts: list[str] = []
    tool_calls: list[dict] = []
    # Current tool being accumulated (None until a tool_use block starts).
    current_tool: dict | None = None
    current_input_json: str = ""
    visible_text = AssistantTextStream()

    def flush_visible_text() -> None:
        tail = visible_text.finish()
        if tail and on_token is not None:
            on_token(StreamToken(type="text", content=tail))

    for token in token_stream:
        if token.type == "done":
            flush_visible_text()
        if token.type == "text":
            delta = visible_text.feed(token.content)
            if delta and on_token is not None:
                on_token(replace(token, content=delta))
        elif on_token is not None:
            on_token(token)

        if token.type == "text":
            text_parts.append(token.content)

        elif token.type == "thinking":
            if token.thinking_block is not None and thinking_blocks is not None:
                thinking_blocks.append(token.thinking_block)

        elif token.type == "tool_use":
            # A tool_use token with tool_name set marks the *start* of a new block.
            if token.tool_name is not None:
                # Finalise the previous tool if one was being accumulated.
                if current_tool is not None and current_input_json:
                    try:
                        import json as _json

                        current_tool["input"] = _json.loads(current_input_json)
                    except Exception:  # noqa: BLE001
                        current_tool["input"] = current_input_json
                    tool_calls.append(current_tool)
                current_tool = {
                    "id": token.tool_id or "",
                    "toolName": token.tool_name,
                    "input": None,
                }
                current_input_json = ""
            # Incremental input JSON fragment.
            if token.tool_input_partial:
                current_input_json += token.tool_input_partial

        elif token.type == "done":
            break

    flush_visible_text()

    # Flush the last accumulated tool call.
    if current_tool is not None:
        if current_input_json:
            try:
                import json as _json

                current_tool["input"] = _json.loads(current_input_json)
            except Exception:  # noqa: BLE001
                current_tool["input"] = current_input_json
        tool_calls.append(current_tool)

    text = "".join(text_parts)
    return text, tool_calls if tool_calls else None


def _fetch_stream_step(
    prepared_messages: list[ChatMessage],
    current_messages: list[ChatMessage],
    *,
    model: ModelAdapter,
    on_token: Callable[[StreamToken], None] | None,
    on_tool_event: Callable[[str, dict[str, Any]], None] | None,
    on_progress_message: Callable[[str], None] | None,
    context_manager: ContextManager | None,
    accumulate: Callable = _accumulate_stream_tokens,
) -> _FetchedStep:
    thinking_blocks: list[dict[str, Any]] = []
    block_types: list[str] = []
    stream_stop_reason: str | None = None

    def record_block_type(kind: str) -> None:
        if kind not in block_types:
            block_types.append(kind)

    def on_stream_token(token: StreamToken) -> None:
        nonlocal stream_stop_reason
        raise_if_cancelled()
        if token.type == "thinking":
            record_block_type("thinking")
        elif token.type == "text" and token.content:
            record_block_type("text")
        elif token.type == "tool_use":
            record_block_type("tool_use")
        if token.type == "done":
            stream_stop_reason = token.stop_reason
        if token.type == "retry":
            record = cast(
                ChatMessage,
                {
                    "role": "assistant_progress",
                    "content": token.content,
                    "activityKind": "retry",
                    "retry": token.retry,
                },
            )
            current_messages.append(record)
            if on_tool_event:
                on_tool_event("request/retry", {"content": token.content, "retry": token.retry})
            elif on_progress_message:
                on_progress_message(token.content)
            return
        if token.type == "usage" and token.usage is not None and context_manager is not None:
            context_manager.update_usage(prompt_tokens(token.usage), token.usage.get("output_tokens", 0))
        if on_token is not None:
            on_token(token)

    token_stream = model.next_stream(prepared_messages)
    with closing(token_stream) if hasattr(token_stream, "close") else nullcontext(token_stream):
        raw_text, parsed_calls = accumulate(
            token_stream,
            on_token=on_stream_token,
            thinking_blocks=thinking_blocks,
        )
    if thinking_blocks:
        record_block_type("thinking")
    if raw_text:
        record_block_type("text")
    if parsed_calls:
        record_block_type("tool_use")
    parsed_text, text_kind = parse_assistant_text(raw_text)
    diagnostics = (
        StepDiagnostics(stopReason=stream_stop_reason, blockTypes=block_types)
        if stream_stop_reason is not None or block_types
        else None
    )
    if parsed_calls:
        step = AgentStep(
            type="tool_calls",
            calls=cast(list[ToolCall], parsed_calls),
            content=parsed_text,
            contentKind="progress" if parsed_text.strip() else None,
            thinkingBlocks=cast(list[ProviderThinkingBlock], thinking_blocks),
            diagnostics=diagnostics,
        )
    else:
        step = AgentStep(
            type="assistant",
            content=parsed_text,
            kind=text_kind,
            thinkingBlocks=cast(list[ProviderThinkingBlock], thinking_blocks),
            diagnostics=diagnostics,
        )
    return _FetchedStep(step=step, raw_content=raw_text, stream_mode=True)
