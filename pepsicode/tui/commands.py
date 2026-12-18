"""Route submitted input to local commands, queued input or a streaming turn."""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any

from pepsicode.agents.status import format_trace_view
from pepsicode.cli.cli_commands import (
    expand_prompt_command,
    find_matching_slash_commands,
    get_slash_commands,
    try_handle_local_command,
)
from pepsicode.cli.local_tool_shortcuts import parse_local_tool_shortcut
from pepsicode.core.input_queue import InputMode
from pepsicode.core.session import create_new_session
from pepsicode.core.session_tree import (
    checkout_entry,
    copy_session,
    prepare_regeneration,
    rebuild_transcript,
    recording_session,
    tree_view,
)
from pepsicode.hooks import HookEvent
from pepsicode.llm.mock_model import MockModelAdapter
from pepsicode.llm.model_settings import image_input_error, model_selection_error
from pepsicode.llm.providers import PROVIDERS, provider_runtime
from pepsicode.permissions import PermissionManager
from pepsicode.runtime_bootstrap import BRANCH_METHODS, parse_branch_command, regenerate_session, select_session_branch
from pepsicode.tooling import ToolContext
from pepsicode.tui.command_picker import CommandOption, CommandPicker
from pepsicode.tui.image_input import image_message, pasted_image_path
from pepsicode.tui.provider_wizard import create_provider_wizard
from pepsicode.tui.settings_picker import PERMISSION_OPTIONS
from pepsicode.workspace import resolve_tool_path

from .state import (
    ScreenState,
    TtyAppArgs,
    _complete_input_write,
    _drain_tty_hook_notifications,
    _emit_tty_hook,
    _finalize_dangling_running_tools,
    _queue_ui_write,
    _sync_model_settings_state,
    _sync_transcript_index,
)
from .turn_runner import _collect_agent_result, _start_agent_turn


def _get_visible_commands(input_text: str, cwd: str | None = None) -> list[Any]:
    if not input_text.startswith("/"):
        return []
    commands = get_slash_commands(cwd)
    if input_text == "/":
        return commands
    has_space = any(char.isspace() for char in input_text)
    matches = {cmd.usage for cmd in commands if cmd.usage.startswith(input_text) and not (cmd.is_prompt and has_space)}
    return [cmd for cmd in commands if cmd.usage in matches]


def _execute_tool_shortcut(
    args: TtyAppArgs,
    state: ScreenState,
    tool_name: str,
    tool_input: Any,
    rerender: Callable[[], None],
    *,
    refresh_skills: bool = False,
) -> None:
    from . import app

    state.is_busy = True
    state._spinner_last_tick_at = 0.0
    state.cancellation_event.clear()
    state.status = f"Running {tool_name}..."
    state.active_tool = tool_name
    state.active_tool_count = 1
    entry_id = app._push_transcript_entry(
        state,
        kind="tool",
        toolName=tool_name,
        status="running",
        body=app._summarize_tool_input(tool_name, tool_input),
    )
    rerender()

    state.agent_lock = threading.Lock()
    state.agent_result = {"messages": None, "done": False}

    def run_shortcut():
        try:
            result = args.tools.execute(
                tool_name,
                tool_input,
                context=ToolContext(
                    cwd=args.cwd,
                    permissions=args.permissions,
                    hooks=args.hook_engine,
                    memory=args.memory,
                    cancellation_event=state.cancellation_event,
                ),
            )
            state.recent_tools.append({"name": tool_name, "status": "success" if result.ok else "error"})
            output = result.output if result.ok else f"ERROR: {result.output}"
            if result.ok and refresh_skills:
                args.tools.refresh_skills(args.cwd)
                output += "\nSkills refreshed. Use /skills to view them."
            app._finish_tool_entry(state, entry_id, "success" if result.ok else "error", output)
            state.transcript_scroll_offset = 0
            state.user_scrolled_away = False
            _drain_tty_hook_notifications(args, state)
        finally:
            state.active_tool = None
            state.active_tool_count = 0
            _finalize_dangling_running_tools(state)
            state.status = None
            with state.agent_lock:
                state.agent_result["done"] = True
            state.is_busy = False
            state._spinner_last_tick_at = 0.0
            rerender()

    state.agent_thread = threading.Thread(target=run_shortcut, daemon=True)
    state.agent_thread.start()


def _enqueue_tty_input(args: TtyAppArgs, state: ScreenState, input_text: str, input_mode: InputMode) -> None:
    input_text = input_text.strip()
    if not input_text:
        return
    if input_text.startswith("/queue "):
        input_text, input_mode = input_text[len("/queue ") :].strip(), "follow_up"
    command, _, value = input_text.partition(" ")
    remember = False
    if command == "/agent-stop":
        trace_id = value.strip()
        if not trace_id:
            state.status = "用法：/agent-stop Worker追踪编号"
            return

        def write() -> str:
            stopped = state.input_queue.stop_worker(trace_id)
            return "已取消排队任务" if stopped == "cancelled" else "已请求停止 Worker"

    elif command == "/answer":
        trace_question, _, reply = value.strip().partition(" ")
        if not trace_question or not reply.strip():
            state.status = "用法：/answer 问题编号 回复内容"
            return

        def write() -> str:
            state.input_queue.enqueue(reply, "steer", answer_to=(trace_question,))
            return "已提交 Worker 回复"

    else:
        remember = True

        def write() -> str:
            if state.cancellation_event.is_set():
                raise ValueError("The task is stopping; draft kept for the next task")
            expanded = expand_prompt_command(input_text, args.cwd)
            state.input_queue.enqueue(
                expanded["content"] if expanded else input_text,
                input_mode,
                display_content=input_text if expanded else None,
                command_path=expanded["commandPath"] if expanded else None,
            )
            return "Follow-up queued" if input_mode == "follow_up" else "Instruction queued for the next response"

    draft, cursor = state.input, state.cursor_offset
    state.input, state.cursor_offset = "", 0

    def complete(result: Future) -> None:
        try:
            state.status = result.result()
        except (ValueError, OSError) as error:
            state.status = str(error)
            if not state.input:
                state.input, state.cursor_offset = draft, cursor
            elif draft:
                prefix = draft + "\n\n"
                state.input = prefix + state.input
                state.cursor_offset += len(prefix)
            return
        if remember:
            _remember_history(state, input_text)

    _complete_input_write(state, write, complete)


def _remember_history(state: ScreenState, input_text: str) -> None:
    from . import app

    if not state.history or state.history[-1] != input_text:
        state.history.append(input_text)
        state.session_changed.set()
        _queue_ui_write(state, app.save_history_entries, list(state.history))
    state.history_index = len(state.history)
    state.history_draft = ""


def _open_command_picker(args: TtyAppArgs, state: ScreenState, command: str) -> bool:
    from . import app

    parts = command.split()
    if parts == ["/permissions", "default"]:
        from pepsicode.workspace_permissions import get_workspace_default

        current = get_workspace_default(args.permissions.workspace_root)
        options = [
            CommandOption(
                f"{label}{' √ 当前默认' if mode == current else ''}", f"/permissions default {mode}", description
            )
            for mode, label, description in PERMISSION_OPTIONS
        ]
        state.command_picker = CommandPicker("工作区新会话默认权限", options, note="不改变当前会话权限。")
        return True
    if parts == ["/hooks"]:
        state.command_picker = CommandPicker(
            "Hooks",
            [
                CommandOption("查看状态", "/hooks list"),
                CommandOption("查看错误", "/hooks errors"),
                CommandOption("重新加载", "/hooks reload"),
                CommandOption("启用 Hook", "/hooks enable"),
                CommandOption("停用 Hook", "/hooks disable"),
                CommandOption("信任项目 Hooks", "/hooks trust", "按现有信任和审批规则执行"),
            ],
        )
        return True
    if len(parts) == 2 and parts[0] == "/hooks" and parts[1] in {"enable", "disable"}:
        hooks = list(args.hook_engine.hooks) if args.hook_engine is not None else []
        options = [
            CommandOption(
                h.id,
                f"/hooks {parts[1]} {h.id}",
                f"{'已启用' if h.enabled else '已停用'} · {'已信任' if h.trusted else '未信任'}",
            )
            for h in hooks
            if h.id and not any(c.isspace() for c in h.id)
        ]
        state.command_picker = CommandPicker(
            "选择要启用的 Hook" if parts[1] == "enable" else "选择要停用的 Hook", options
        )
        return True
    if parts == ["/worktree"]:
        state.command_picker = CommandPicker(
            "Worktree",
            [
                CommandOption("查看工作区列表", "/worktree list"),
                CommandOption("查看状态", "/worktree status"),
                CommandOption("进入工作区", "/worktree enter"),
                CommandOption("退出工作区", "/worktree exit"),
                CommandOption("创建工作区", "/worktree create ", "输入新名称", draft=True),
                CommandOption("清理过期工作区", "/worktree cleanup ", "输入时限后执行", draft=True),
            ],
        )
        return True
    if len(parts) == 2 and parts[0] == "/worktree" and parts[1] in {"enter", "exit"}:
        try:
            from pepsicode.worktree import WorktreeManager

            manager = WorktreeManager(repo_root=args.cwd)
            worktrees = manager.list_worktrees()
            options = [CommandOption(wt.name, f"/worktree {parts[1]} {wt.name}", wt.path) for wt in worktrees]
            state.command_picker = CommandPicker(
                "选择要进入的工作区" if parts[1] == "enter" else "选择要退出的工作区", options
            )
        except Exception as error:  # noqa: BLE001 - show a recoverable picker error
            app._push_transcript_entry(state, kind="assistant", body=f"无法读取 worktree：{error}", status="error")
        return True
    if len(parts) == 3 and parts[:2] == ["/worktree", "exit"]:
        name = parts[2]
        state.command_picker = CommandPicker(
            "退出后的处理方式",
            [
                CommandOption("保留工作区", f"/worktree exit {name} keep"),
                CommandOption("删除工作区", f"/worktree exit {name} remove", "删除磁盘上的 worktree"),
            ],
            note=f"工作区：{name}",
        )
        return True
    return False


def _toggle_sidebar(state: ScreenState, mode: str | None = None) -> str:
    if mode is not None:
        normalized = mode.strip().lower()
        mapping = {"on": "open", "open": "open", "off": "closed", "closed": "closed", "auto": "auto"}
        target = mapping.get(normalized)
        if target is None:
            return "Usage: /panel [on|off|auto]"
        state.sidebar_mode = target
    elif state.sidebar_mode == "open":
        state.sidebar_mode = "closed"
    elif state.sidebar_mode == "closed":
        state.sidebar_mode = "open"
    else:
        has_data = bool(
            state.agent_panel_start_col is not None
            or (
                state.session
                and (
                    state.session.agent_traces.has_records()
                    or state.session.agent_traces.persistence_error
                    or bool(state.session.task_control.get("todos"))
                )
            )
        )
        state.sidebar_mode = "closed" if has_data else "open"
    labels = {"open": "右侧面板：已展开", "closed": "右侧面板：已收起", "auto": "右侧面板：自动显示"}
    return labels[state.sidebar_mode]


def _handle_input(
    args: TtyAppArgs,
    state: ScreenState,
    rerender: Callable[[], None],
    submitted_raw_input: str | None = None,
    input_mode: InputMode = "steer",
) -> bool:
    """Returns True if /exit was typed."""
    from . import app
    from .events import _open_resume_picker, _resume_session_by_id

    _collect_agent_result(args, state)
    input_text = (submitted_raw_input if submitted_raw_input is not None else state.input).strip()
    command, _, command_args = input_text.partition(" ")
    if command == "/panel":
        parts = command_args.split()
        if len(parts) > 1:
            state.status = "Usage: /panel [on|off|auto]"
        else:
            state.status = _toggle_sidebar(state, parts[0] if parts else None)
        state.input, state.cursor_offset, state.composer_scroll_row = "", 0, 0
        rerender()
        return False
    if command == "/agents":
        parts = command_args.split()
        if len(parts) > 1:
            status = "Usage: /agents [trace-id or offset]"
        elif state.session is None:
            status = "No Agent executions recorded."
        else:
            token = parts[0] if parts else ""
            paged = token.isdecimal() and len(token) < 9
            view = app.session_trace_view(
                state.session,
                trace_id=token if token and not paged else None,
                offset=int(token) if paged else 0,
                limit=5,
            )
            status = format_trace_view(view)
            if view["next_offset"] is not None:
                status += f"\nMore: /agents {view['next_offset']}"
        state.input, state.cursor_offset = "", 0
        app._push_transcript_entry(state, kind="assistant", body=status)
        rerender()
        return False
    answer_to, answer_text = None, ""
    if command == "/answer":
        from pepsicode.core.task_control import pending_questions

        answer_to, _, answer_text = command_args.strip().partition(" ")
        if state.is_busy or not state.session or not answer_text.strip():
            state.status = "When the turn ends, use /answer <question-id> <reply>."
            rerender()
            return False
        with recording_session(state.session):
            control = state.session.task_control
            task = control.get("task") or {}
            if answer_to not in {q["id"] for q in pending_questions(control, task.get("id"))}:
                state.status = "Question is no longer pending in the current task."
                rerender()
                return False
    if state.is_busy:
        if input_text == "/paste-image" or input_text == "/image" or input_text.startswith("/image "):
            state.status = "Wait for the current response before sending an image"
            return False
        _enqueue_tty_input(args, state, input_text, input_mode)
        return False

    if not input_text and state.pending_images:
        input_text = "请描述这张图片。"
    if not input_text:
        return False
    if input_text == "/paste-image":
        _paste_clipboard_image(state, rerender)
        return False
    if input_text == "/exit":
        return True

    regenerated_prompt = None
    if input_text.split()[0] in (*BRANCH_METHODS, "/retry"):
        if state.session is None:
            state.session = create_new_session(args.cwd)
        app._snapshot_session(args, state)
        _queue_ui_write(state, app.save_session, state.session)
        try:
            command, entry_id = parse_branch_command(
                input_text, usage="Usage: /tree [entry-id], /fork [user-entry-id], /clone, /retry"
            )
            if command in {"/tree", "/fork"} and entry_id is None:
                view = tree_view(state.session)
                options = []
                for node in view["nodes"]:
                    if command == "/fork" and node["role"] != "user":
                        continue
                    preview = " ".join("".join(c if c.isprintable() else " " for c in node["preview"]).split())
                    label = f"{'●' if node['active'] else '○'} {'你' if node['role'] == 'user' else '助手'}：{preview or '（空消息）'}"
                    options.append(CommandOption(label, f"{command} {node['id']}"))
                state.command_picker = CommandPicker(
                    "选择分叉起点" if command == "/fork" else "选择对话位置",
                    options,
                    note="选择后文件保持现状；选择用户消息会取回草稿。",
                )
                rerender()
                return False
            if command == "/retry":
                regenerated_prompt, input_text = regenerate_session(state.session, prepare=prepare_regeneration)
                args.messages = list(state.session.messages)
                if args.context_manager:
                    args.context_manager.select_branch(args.messages, args.cwd, args.permissions)
                rebuild_transcript(state.session)
                state.transcript = [app._restore_transcript_entry(entry) for entry in state.session.transcript_entries]
                _sync_transcript_index(state)
                state.next_entry_id = max(state.entry_by_id, default=0) + 1
                if args.runtime is not None:
                    args.runtime.pop("_lastVerification", None)
            else:
                selected, draft = select_session_branch(
                    state.session, BRANCH_METHODS[command], entry_id, checkout=checkout_entry, copy=copy_session
                )
                _queue_ui_write(state, app.save_session, selected)
                app._restore_session_into_state(args, state, selected)
                state.input, state.cursor_offset = draft, len(draft)
                state.status = "Conversation branch selected; working-directory files are unchanged."
                rerender()
                return False
        except ValueError as error:
            app._push_transcript_entry(state, kind="assistant", body=str(error), status="error")
            return False

    _emit_tty_hook(args, HookEvent.USER_INPUT, data={"user_input": answer_text if answer_to else input_text})
    _drain_tty_hook_notifications(args, state)

    _remember_history(state, input_text)

    # Autosave trigger
    if state.autosave:
        state.autosave.mark_dirty()

    if input_text == "/plan" or input_text.startswith("/plan "):
        plan_path = args.permissions.enter_plan_mode()
        if state.session:
            state.session.access_mode = args.permissions.access_mode.value
            state.session.permission_mode = args.permissions.mode.value
            state.session.plan_file_path = args.permissions.plan_file_path
        task = input_text[len("/plan") :].strip()
        app._push_transcript_entry(
            state,
            kind="assistant",
            body=f"Plan mode active — read-only except for:\n{plan_path}",
        )
        if not task:
            state.status = "PLAN mode"
            rerender()
            return False
        input_text = task

    try:
        if answer_to:
            import uuid

            prompt_message = {
                "role": "user",
                "content": answer_text,
                "source": {"kind": "human", "id": uuid.uuid4().hex, "answerTo": [answer_to]},
            }
        elif regenerated_prompt:
            prompt_message = regenerated_prompt
        elif input_text == "/image" or input_text.startswith("/image "):
            prompt_message = image_message(input_text, args.cwd)
        else:
            pasted_image = pasted_image_path(input_text, args.cwd)
            prompt_message = (
                {"role": "user", "content": "请描述这张图片。", "displayContent": input_text, "images": [pasted_image]}
                if pasted_image
                else expand_prompt_command(input_text, args.cwd)
            )
    except ValueError as error:
        app._push_transcript_entry(state, kind="assistant", body=str(error), status="error")
        return False

    if state.pending_images and input_text.startswith("/"):
        app._push_transcript_entry(
            state, kind="assistant", body="Send the pasted image with a regular message.", status="error"
        )
        return False

    if (state.pending_images or (prompt_message and prompt_message.get("images"))) and args.runtime:
        problem = image_input_error(args.runtime)
        if problem:
            app._push_transcript_entry(state, kind="assistant", body=problem, status="error")
            return False

    if input_text.startswith("/"):
        try:
            args.permissions.ensure_local_command_allowed(input_text)
        except RuntimeError as error:
            app._push_transcript_entry(state, kind="assistant", body=str(error))
            return False

    if input_text == "/provider add":
        state.settings_picker = None
        state.provider_wizard = create_provider_wizard("custom", create_new=True)
        state.input, state.cursor_offset = "", 0
        rerender()
        return False

    if input_text.startswith("/provider ") and len(input_text.split()) == 2 and input_text.split()[1] != "list":
        identifier = input_text.split()[1]
        try:
            provider_runtime(args.runtime or {"model": "mock"}, identifier)
        except ValueError:
            profiles = (args.runtime or {}).get("_providerRuntimes", {})
            existing_profile = profiles.get(identifier)
            if identifier in PROVIDERS or existing_profile is not None:
                # A preset or configured custom entry without a Key goes straight to its setup instead of an error.
                state.provider_wizard = create_provider_wizard(
                    identifier,
                    create_new=identifier == "custom" and existing_profile is None,
                    existing_profile=existing_profile,
                )
                state.input, state.cursor_offset = "", 0
                rerender()
                return False
        app._open_settings_picker(args, state, "model", provider=identifier)
        rerender()
        return False

    if input_text in {"/model", "/effort", "/provider", "/permissions"}:
        app._open_settings_picker(args, state, input_text[1:])
        rerender()
        return False

    if _open_command_picker(args, state, input_text):
        rerender()
        return False

    if (
        (not input_text.startswith("/") or prompt_message is not None)
        and args.runtime
        and not isinstance(args.model, MockModelAdapter)
    ):
        problem = model_selection_error(args.runtime)
        if problem:
            app._open_settings_picker(args, state, "model", notice=problem, return_input=input_text)
            rerender()
            return False

    # /tools
    if input_text == "/tools":
        app._push_transcript_entry(
            state,
            kind="assistant",
            body="\n".join(f"{t.name}: {t.description}" for t in args.tools.list()),
        )
        return False

    if input_text == "/hooks" or input_text.startswith("/hooks "):
        output = (
            args.hook_engine.handle_command(input_text) if args.hook_engine is not None else "Hooks are unavailable."
        )
        app._push_transcript_entry(state, kind="assistant", body=output)
        _drain_tty_hook_notifications(args, state)
        return False

    if input_text == "/resume" or input_text.startswith("/resume "):
        session_id = input_text[len("/resume") :].strip()
        if session_id:
            _resume_session_by_id(args, state, session_id)
        else:
            _open_resume_picker(args, state)
        return False

    # Local commands
    local_result = try_handle_local_command(
        input_text,
        tools=args.tools,
        permissions=args.permissions,
        runtime=args.runtime,
        model_adapter=args.model,
        messages=args.messages,
        context_manager=args.context_manager,
        cwd=args.cwd,
    )
    if local_result is not None:
        if input_text.split()[0] in {"/model", "/effort", "/provider"}:
            state.latest_usage = None
        _sync_model_settings_state(args, state)
        app._push_transcript_entry(state, kind="assistant", body=local_result)
        return False

    # Tool shortcuts
    shortcut = parse_local_tool_shortcut(input_text)
    if shortcut:
        _execute_tool_shortcut(
            args,
            state,
            shortcut["toolName"],
            shortcut["input"],
            rerender,
            refresh_skills=input_text.split()[:2] == ["/skills", "install"],
        )
        return False

    # Unknown slash commands
    if input_text.startswith("/") and prompt_message is None:
        matches = find_matching_slash_commands(input_text, args.cwd)
        app._push_transcript_entry(
            state,
            kind="assistant",
            body=(
                f"Unknown command. Did you mean:\n{chr(10).join(matches)}"
                if matches
                else "Unknown command. Type /help to see available commands."
            ),
        )
        return False

    _start_agent_turn(args, state, rerender, answer_text if answer_to else input_text, prompt_message)
    return False


def _format_history(entries: list[str], limit: int = 20) -> str:
    """Format recent history entries with 1-based numbers."""
    start = max(0, len(entries) - limit)
    return "\n".join(f"{start + i + 1}. {entry}" for i, entry in enumerate(entries[start:]))


def _save_transcript(state_obj: Any, cwd: str, permissions: PermissionManager, output_path: str) -> str:
    """Save transcript entries to file. Returns the resolved path string."""
    from pepsicode.tui.transcript import format_transcript_text

    target = resolve_tool_path(ToolContext(cwd=cwd, permissions=permissions), output_path, "write")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(format_transcript_text(state_obj.transcript), encoding="utf-8")
    return str(target)


def _paste_clipboard_image(state: ScreenState, rerender: Callable[[], None]) -> None:
    from . import app

    if state.is_busy:
        state.status = "Wait for the current response before pasting an image"
    else:
        try:
            image = app.read_clipboard_image()
            if image is None:
                state.status = "No image in the clipboard"
            else:
                state.pending_images.append(image)
                state.status = f"Image attached ({len(state.pending_images)}); type a message and press Enter"
        except ValueError as error:
            state.status = str(error)
    rerender()
