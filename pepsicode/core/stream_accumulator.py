"""Assemble streamed provider tokens and deliver progress events."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Generator
from contextlib import closing, nullcontext
from dataclasses import dataclass, replace
from typing import Any, cast

from pepsicode.cancellation import raise_if_cancelled
from pepsicode.context.context_manager import ContextManager
from pepsicode.core.thinking_stats import estimate_tokens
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


def _parse_tool_json(raw: str) -> Any:
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        return raw


def _accumulate_stream_tokens(
    token_stream: Generator[StreamToken, None, None],
    *,
    on_token: Callable[[StreamToken], None] | None = None,
    thinking_blocks: list[dict[str, Any]] | None = None,
    thinking_meta: list[dict[str, Any]] | None = None,
) -> tuple[str, list[dict[str, Any]] | None]:
    text_parts: list[str] = []
    tool_calls: list[dict] = []
    current_tool: dict | None = None
    current_json = ""
    thinking_start_mono: float | None = None
    thinking_start_wall: int | None = None
    thinking_chunks: list[str] = []
    visible = AssistantTextStream()

    def flush_visible() -> None:
        if (tail := visible.finish()) and on_token is not None:
            on_token(StreamToken(type="text", content=tail))

    for token in token_stream:
        if token.type == "done":
            flush_visible()
        if token.type == "text":
            if (delta := visible.feed(token.content)) and on_token is not None:
                on_token(replace(token, content=delta))
            text_parts.append(token.content)
        else:
            if on_token is not None:
                on_token(token)
            if token.type == "thinking":
                if token.content:
                    if thinking_start_mono is None:
                        thinking_start_mono = time.monotonic()
                        thinking_start_wall = int(time.time() * 1000)
                    thinking_chunks.append(token.content)
                if token.thinking_block is not None and thinking_blocks is not None:
                    thinking_blocks.append(token.thinking_block)
                    if thinking_meta is not None:
                        meta: dict[str, Any] = {}
                        if token.thinking_block.get("type") == "thinking":
                            if thinking_start_mono is not None and thinking_start_wall is not None:
                                meta["startedAt"] = thinking_start_wall
                                meta["durationMs"] = max(0, int(round((time.monotonic() - thinking_start_mono) * 1000)))
                            block_text = token.thinking_block.get("thinking")
                            text_for_est = "".join(thinking_chunks) or (
                                block_text if isinstance(block_text, str) else ""
                            )
                            est = estimate_tokens(text_for_est)
                            if est > 0:
                                meta["estimatedTokens"] = est
                        thinking_meta.append(meta)
                    thinking_start_mono = None
                    thinking_start_wall = None
                    thinking_chunks = []
            elif token.type == "tool_use":
                if token.tool_name is not None:
                    if current_tool is not None and current_json:
                        current_tool["input"] = _parse_tool_json(current_json)
                        tool_calls.append(current_tool)
                    current_tool, current_json = (
                        {"id": token.tool_id or "", "toolName": token.tool_name, "input": None},
                        "",
                    )
                if token.tool_input_partial:
                    current_json += token.tool_input_partial
            elif token.type == "done":
                break

    flush_visible()
    if current_tool is not None:
        if current_json:
            current_tool["input"] = _parse_tool_json(current_json)
        tool_calls.append(current_tool)
    return "".join(text_parts), tool_calls or None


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
    thinking_meta: list[dict[str, Any]] = []
    block_types: list[str] = []
    stop_reason: str | None = None

    def mark(kind: str) -> None:
        if kind not in block_types:
            block_types.append(kind)

    def on_stream_token(token: StreamToken) -> None:
        nonlocal stop_reason
        raise_if_cancelled()
        if token.type in ("thinking", "tool_use") or (token.type == "text" and token.content):
            mark(token.type)
        if token.type == "done":
            stop_reason = token.stop_reason
        if token.type == "retry":
            current_messages.append(
                cast(
                    ChatMessage,
                    {
                        "role": "assistant_progress",
                        "content": token.content,
                        "activityKind": "retry",
                        "retry": token.retry,
                    },
                )
            )
            if on_tool_event:
                on_tool_event("request/retry", {"content": token.content, "retry": token.retry})
            elif on_progress_message:
                on_progress_message(token.content)
            return
        if token.type == "usage" and token.usage is not None and context_manager is not None:
            context_manager.update_usage(prompt_tokens(token.usage), token.usage.get("output_tokens", 0))
        if on_token is not None:
            on_token(token)

    stream = model.next_stream(prepared_messages)
    with closing(stream) if hasattr(stream, "close") else nullcontext(stream):
        if accumulate is _accumulate_stream_tokens:
            raw_text, parsed_calls = accumulate(
                stream,
                on_token=on_stream_token,
                thinking_blocks=thinking_blocks,
                thinking_meta=thinking_meta,
            )
        else:
            raw_text, parsed_calls = accumulate(stream, on_token=on_stream_token, thinking_blocks=thinking_blocks)
    for flag, kind in ((thinking_blocks, "thinking"), (raw_text, "text"), (parsed_calls, "tool_use")):
        if flag:
            mark(kind)
    parsed_text, text_kind = parse_assistant_text(raw_text)
    diag = (
        StepDiagnostics(stopReason=stop_reason, blockTypes=block_types)
        if stop_reason is not None or block_types
        else None
    )
    step = (
        AgentStep(
            type="tool_calls",
            calls=cast(list[ToolCall], parsed_calls),
            content=parsed_text,
            contentKind="progress" if parsed_text.strip() else None,
            thinkingBlocks=cast(list[ProviderThinkingBlock], thinking_blocks),
            thinkingMeta=thinking_meta,
            diagnostics=diag,
        )
        if parsed_calls
        else AgentStep(
            type="assistant",
            content=parsed_text,
            kind=text_kind,
            thinkingBlocks=cast(list[ProviderThinkingBlock], thinking_blocks),
            thinkingMeta=thinking_meta,
            diagnostics=diag,
        )
    )
    return _FetchedStep(step=step, raw_content=raw_text, stream_mode=True)
