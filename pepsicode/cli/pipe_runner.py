"""Non-interactive REPL and transcript export for the terminal entrypoint."""

from __future__ import annotations

import sys
from collections.abc import Callable

from pepsicode.cli.cli_commands import expand_prompt_command
from pepsicode.cli.entrypoint import _print_hook_notifications
from pepsicode.cli.local_tool_shortcuts import parse_local_tool_shortcut
from pepsicode.context.history import save_history_entries
from pepsicode.core.agent_loop import run_agent_turn
from pepsicode.core.session import create_new_session, save_session
from pepsicode.core.session_tree import format_tree, recording_session
from pepsicode.core.verification import run_verified_turn
from pepsicode.execution.filesystem import FILES
from pepsicode.hooks import HookContext, HookEvent
from pepsicode.logging_config import get_logger
from pepsicode.runtime_bootstrap import (
    BRANCH_METHODS,
    RuntimeServices,
    capture_session_snapshot,
    parse_branch_command,
    regenerate_session,
    select_session_branch,
)
from pepsicode.tooling import ToolContext
from pepsicode.tui.transcript import format_transcript_text
from pepsicode.tui.types import TranscriptEntry
from pepsicode.types import ChatMessage


def _append_transcript(transcript: list[TranscriptEntry], **kwargs) -> None:
    transcript.append(TranscriptEntry(id=len(transcript) + 1, **kwargs))


# 创建一个简单的基于 CLI 的权限提示，用于非 TTY 回退场景，允许用户通过输入选择权限决策
def _make_cli_permission_prompt():
    """Create a simple CLI-based permission prompt for non-TTY fallback."""

    def _prompt(request: dict) -> dict:
        print(f"\n{request.get('summary', 'Permission Request')}")
        choices = request.get("choices", [])
        if choices:
            # 如果提供了选项，则列出选项并提示用户选择
            for choice in choices:
                print(f"  [{choice.get('key', '')}] {choice.get('label', '')}")
            answer = input("Choose: ").strip()
            for choice in choices:
                if answer == choice.get("key"):
                    return {"decision": choice.get("decision", "allow_once")}
        answer = input("Allow (y/n): ").strip().lower()
        return {"decision": "allow_once" if answer in ("y", "yes") else "deny_once"}

    return _prompt


def _save_transcript_file(cwd: str, permissions, transcript: list[TranscriptEntry], output_path: str) -> str:
    return str(
        FILES.write_text(ToolContext(cwd=cwd, permissions=permissions), output_path, format_transcript_text(transcript))
    )


def run_pipe(
    cwd: str,
    services: RuntimeServices,
    messages: list[ChatMessage],
    history: list[str],
    transcript: list[TranscriptEntry],
    *,
    handle_local_command: Callable[..., str | None],
    runner: Callable = run_agent_turn,
    verified_runner: Callable = run_verified_turn,
    save_history: Callable = save_history_entries,
    save_transcript: Callable = _save_transcript_file,
    append_transcript: Callable = _append_transcript,
    print_notifications: Callable = _print_hook_notifications,
) -> None:
    from pepsicode.context.context_manager import save_context_state

    runtime = services.runtime
    model = services.model
    tools = services.tools
    permissions = services.permissions
    hook_engine = services.hook_engine
    context_mgr = services.context_manager
    memory_mgr = services.memory_manager
    cost_tracker = services.cost_tracker
    logger = get_logger("main")
    pipe_session = create_new_session(cwd)
    for raw_input in sys.stdin:
        user_input = raw_input.strip()
        if not user_input:
            continue
        if user_input == "/exit":
            break
        regenerated_prompt = None
        if user_input.split()[0] in {*BRANCH_METHODS, "/retry"}:
            capture_session_snapshot(
                pipe_session, messages, tools=tools, runtime=runtime, permissions=permissions, capture_model=False
            )
            save_session(pipe_session)
            try:
                command, entry_id = parse_branch_command(user_input, include_retry=True)
                if command in {"/tree", "/fork"} and entry_id is None:
                    print(format_tree(pipe_session, users_only=command == "/fork"))
                    continue
                if command == "/retry":
                    regenerated_prompt, user_input = regenerate_session(pipe_session)
                else:
                    pipe_session, draft = select_session_branch(pipe_session, BRANCH_METHODS[command], entry_id)
                    if command == "/tree":
                        print(f"Branch selected. Draft: {draft}" if draft else "Branch selected.")
                    else:
                        print(f"Session: {pipe_session.session_id}. Draft: {draft}")
                messages = list(pipe_session.messages)
                tools.restore_loaded_tools(pipe_session.loaded_tools)
                if context_mgr:
                    context_mgr.select_branch(messages, cwd, permissions)
                if runtime:
                    runtime.pop("_lastVerification", None)
                save_session(pipe_session)
                if not regenerated_prompt:
                    continue
            except ValueError as error:
                print(str(error))
                continue
        hook_engine.emit(
            HookEvent.USER_INPUT,
            HookContext(
                event=HookEvent.USER_INPUT,
                cwd=cwd,
                data={"user_input": user_input},
                metadata={"permission_mode": permissions.mode.value, "agent_scope": "main"},
            ),
        )
        if user_input == "/plan" or user_input.startswith("/plan "):
            plan_path = permissions.enter_plan_mode()
            task = user_input[len("/plan") :].strip()
            print(f"Plan mode active. Plan file: {plan_path}")
            if not task:
                continue
            user_input = task
        if user_input.startswith("/"):
            try:
                permissions.ensure_local_command_allowed(user_input)
            except RuntimeError as error:
                print(str(error))
                continue
        if user_input.startswith("/transcript-save "):
            output_path = user_input[len("/transcript-save ") :].strip()
            if not output_path:
                print("Usage: /transcript-save <path>")
                continue
            try:
                saved_path = save_transcript(cwd, permissions, transcript, output_path)
            except PermissionError as error:
                print(str(error))
                continue
            print(f"Saved transcript to {saved_path}")
            continue
        local_result = handle_local_command(
            user_input,
            tools,
            permissions,
            hook_engine,
            runtime=runtime,
            model_adapter=model,
            messages=messages,
            context_manager=context_mgr,
            cwd=cwd,
        )
        if local_result is not None:
            append_transcript(transcript, kind="user", body=user_input)
            append_transcript(transcript, kind="assistant", body=local_result)
            print(local_result)
            print_notifications(hook_engine)
            continue
        shortcut = parse_local_tool_shortcut(user_input)
        if shortcut is not None:
            append_transcript(transcript, kind="user", body=user_input)
            result = tools.execute(
                shortcut["toolName"],
                shortcut["input"],
                context=ToolContext(cwd=cwd, permissions=permissions, hooks=hook_engine, memory=memory_mgr),
            )
            append_transcript(
                transcript,
                kind="tool",
                body=result.output,
                toolName=shortcut["toolName"],
                status="success" if result.ok else "error",
            )
            print(result.output)
            print_notifications(hook_engine)
            continue
        try:
            prompt_message = regenerated_prompt or expand_prompt_command(user_input, cwd)
        except ValueError as error:
            print(str(error))
            continue
        append_transcript(transcript, kind="user", body=user_input)
        messages.append(prompt_message or {"role": "user", "content": user_input})
        history.append(user_input)
        save_history(history)
        permissions.begin_turn()
        # 执行一个代理回合，传入当前消息、工具、权限和上下文管理器，获取新的消息列表
        with recording_session(pipe_session):
            messages = verified_runner(
                runtime=runtime,
                runner=runner,
                model=model,
                tools=tools,
                messages=messages,
                cwd=cwd,
                permissions=permissions,
                context_manager=context_mgr,
                cost_tracker=cost_tracker,
                hook_engine=hook_engine,
                memory=memory_mgr,
            )
        permissions.end_turn()
        capture_session_snapshot(pipe_session, messages, tools=tools, runtime=runtime, permissions=permissions)
        save_session(pipe_session)

        # Log context usage after turn
        if context_mgr:
            context_mgr.messages = [dict(message) for message in messages]
            stats = context_mgr.get_stats()
            logger.debug("After turn: %d tokens (%.0f%%)", stats.total_tokens, stats.usage_percentage)
            save_context_state(context_mgr)
        last_assistant = next((message for message in reversed(messages) if message.get("role") == "assistant"), None)
        if last_assistant:
            content = last_assistant.get("content", "")
            append_transcript(transcript, kind="assistant", body=content)
            print(content)
        verification = (runtime or {}).get("_lastVerification")
        if verification and verification.get("reason_code") not in {"no_changes", "awaiting_user"}:
            print(f"Verification [{verification['status']}]: {verification['reason']}")
        print_notifications(hook_engine)
