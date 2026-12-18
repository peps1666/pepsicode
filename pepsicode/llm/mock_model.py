from __future__ import annotations

import time
from collections.abc import Generator

from pepsicode.types import AgentStep, StreamToken


def _last_user_message(messages):
    return next((m["content"] for m in reversed(messages) if m["role"] == "user" and not m.get("internal")), "")


def _last_tool_message(messages):
    return next((m for m in reversed(messages) if m["role"] == "tool_result"), None)


def _latest_assistant_call(messages):
    call = next((m for m in reversed(messages) if m["role"] == "assistant_tool_call"), None)
    return call["toolName"] if call else None


class MockModelAdapter:
    def next(self, messages):
        if (tool_msg := _last_tool_message(messages)) and tool_msg["role"] == "tool_result":
            last_call = _latest_assistant_call(messages)
            if last_call == "list_files":
                return AgentStep(type="assistant", content=f"Directory contents:\n\n{tool_msg['content']}")
            if last_call == "read_file":
                return AgentStep(type="assistant", content=f"File contents:\n\n{tool_msg['content']}")
            if last_call in {"write_file", "edit_file", "modify_file", "patch_file"}:
                return AgentStep(type="assistant", content=tool_msg["content"])
            return AgentStep(type="assistant", content=f"I received the tool result:\n\n{tool_msg['content']}")
        user_text, tool_id = _last_user_message(messages).strip(), f"mock-{int(time.time() * 1000)}"

        def call(name: str, inp: dict):
            return AgentStep(type="tool_calls", calls=[{"id": tool_id, "toolName": name, "input": inp}])

        if user_text == "/tools":
            return AgentStep(
                type="assistant",
                content="Available tools: ask_user, list_files, grep_files, read_file, write_file, edit_file, patch_file, run_command",
            )
        if user_text.startswith("/ls"):
            directory = user_text[3:].strip()
            return call("list_files", {"path": directory} if directory else {})
        if user_text.startswith("/grep "):
            pattern, _, search_path = user_text[6:].strip().partition("::")
            return call("grep_files", {"pattern": pattern.strip(), "path": search_path.strip() or None})
        if user_text.startswith("/read "):
            return call("read_file", {"path": user_text[6:].strip()})
        if user_text.startswith("/cmd "):
            return call("run_command", {"command": user_text[5:].strip()})
        if user_text.startswith("/write "):
            target, sep, content = user_text[7:].partition("::")
            return (
                call("write_file", {"path": target.strip(), "content": content})
                if sep
                else AgentStep(type="assistant", content="Usage: /write <path>::<content>")
            )
        if user_text.startswith("/edit "):
            parts = user_text[6:].split("::")
            if len(parts) != 3:
                return AgentStep(type="assistant", content="Usage: /edit <path>::<search>::<replace>")
            return call("edit_file", {"path": parts[0].strip(), "search": parts[1], "replace": parts[2]})
        if user_text.startswith("/patch "):
            parts = user_text[7:].split("::")
            if len(parts) < 3 or len(parts) % 2 == 0:
                return AgentStep(
                    type="assistant", content="Usage: /patch <path>::<search1>::<replace1>::<search2>::<replace2> ..."
                )
            target, *ops = parts
            return call(
                "patch_file",
                {
                    "path": target.strip(),
                    "replacements": [{"search": ops[i], "replace": ops[i + 1]} for i in range(0, len(ops), 2)],
                },
            )
        return AgentStep(
            type="assistant",
            content="This is a minimal pepsicode shell.\nYou can try:\n/tools\n/ls\n/grep pattern::src\n/read README.md\n/cmd pwd\n/write notes.txt::hello\n/edit notes.txt::hello::hello world",
        )

    def next_stream(self, messages: list) -> Generator[StreamToken, None, None]:
        step = self.next(messages)
        if step.type == "assistant" and step.content:
            yield StreamToken(type="text", content=step.content)
        yield StreamToken(type="done")

    def summarize(self, messages: list | str) -> str:
        if isinstance(messages, str):
            return "Mock checkpoint (offline only); no semantic retention claim."
        return "\n".join(str(m.get("content", "")) for m in messages[-6:] if m.get("content"))
