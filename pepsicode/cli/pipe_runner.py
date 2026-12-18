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


def _make_cli_permission_prompt():
    def _prompt(request: dict) -> dict:
        print(f"\n{request.get('summary', 'Permission Request')}")
        if choices := request.get("choices", []):
            for c in choices:
                print(f"  [{c.get('key', '')}] {c.get('label', '')}")
            answer = input("Choose: ").strip()
            for c in choices:
                if answer == c.get("key"):
                    return {"decision": c.get("decision", "allow_once")}
        return {"decision": "allow_once" if input("Allow (y/n): ").strip().lower() in ("y", "yes") else "deny_once"}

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

    runtime, model, tools, permissions = services.runtime, services.model, services.tools, services.permissions
    hook_engine, context_mgr, memory_mgr, cost_tracker = (
        services.hook_engine,
        services.context_manager,
        services.memory_manager,
        services.cost_tracker,
    )
    logger, pipe_session = get_logger("main"), create_new_session(cwd)
    for raw_input in sys.stdin:
        if not (user_input := raw_input.strip()):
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
                cmd, entry_id = parse_branch_command(user_input, include_retry=True)
                if cmd in {"/tree", "/fork"} and entry_id is None:
                    print(format_tree(pipe_session, users_only=cmd == "/fork"))
                    continue
                if cmd == "/retry":
                    regenerated_prompt, user_input = regenerate_session(pipe_session)
                else:
                    pipe_session, draft = select_session_branch(pipe_session, BRANCH_METHODS[cmd], entry_id)
                    print(
                        (f"Branch selected. Draft: {draft}" if draft else "Branch selected.")
                        if cmd == "/tree"
                        else f"Session: {pipe_session.session_id}. Draft: {draft}"
                    )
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
            print(f"Plan mode active. Plan file: {permissions.enter_plan_mode()}")
            if not (task := user_input[len("/plan") :].strip()):
                continue
            user_input = task
        if user_input.startswith("/"):
            try:
                permissions.ensure_local_command_allowed(user_input)
            except RuntimeError as error:
                print(str(error))
                continue
        if user_input.startswith("/transcript-save "):
            if not (out_path := user_input[len("/transcript-save ") :].strip()):
                print("Usage: /transcript-save <path>")
                continue
            try:
                print(f"Saved transcript to {save_transcript(cwd, permissions, transcript, out_path)}")
            except PermissionError as error:
                print(str(error))
            continue
        if (
            local_res := handle_local_command(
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
        ) is not None:
            append_transcript(transcript, kind="user", body=user_input)
            append_transcript(transcript, kind="assistant", body=local_res)
            print(local_res)
            print_notifications(hook_engine)
            continue
        if (shortcut := parse_local_tool_shortcut(user_input)) is not None:
            append_transcript(transcript, kind="user", body=user_input)
            res = tools.execute(
                shortcut["toolName"],
                shortcut["input"],
                context=ToolContext(cwd=cwd, permissions=permissions, hooks=hook_engine, memory=memory_mgr),
            )
            append_transcript(
                transcript,
                kind="tool",
                body=res.output,
                toolName=shortcut["toolName"],
                status="success" if res.ok else "error",
            )
            print(res.output)
            print_notifications(hook_engine)
            continue
        try:
            prompt_msg = regenerated_prompt or expand_prompt_command(user_input, cwd)
        except ValueError as error:
            print(str(error))
            continue
        append_transcript(transcript, kind="user", body=user_input)
        messages.append(prompt_msg or {"role": "user", "content": user_input})
        history.append(user_input)
        save_history(history)
        permissions.begin_turn()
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
        if context_mgr:
            context_mgr.messages = [dict(m) for m in messages]
            stats = context_mgr.get_stats()
            logger.debug("After turn: %d tokens (%.0f%%)", stats.total_tokens, stats.usage_percentage)
            save_context_state(context_mgr)
        if last := next((m for m in reversed(messages) if m.get("role") == "assistant"), None):
            append_transcript(transcript, kind="assistant", body=last.get("content", ""))
            print(last.get("content", ""))
        if (v := (runtime or {}).get("_lastVerification")) and v.get("reason_code") not in {
            "no_changes",
            "awaiting_user",
        }:
            print(f"Verification [{v['status']}]: {v['reason']}")
        print_notifications(hook_engine)
