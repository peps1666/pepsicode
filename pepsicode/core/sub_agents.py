"""Lightweight sub-agent definitions."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class AgentType(str, Enum):
    EXPLORE = "explore"
    PLAN = "plan"
    GENERAL = "general"


_RO_TOOLS = ["read_file", "list_files", "grep_files", "agent_report"]


@dataclass
class AgentDefinition:
    type: AgentType
    name: str
    description: str
    system_prompt_template: str
    allowed_tools: list[str] = field(default_factory=list)
    disallowed_tools: list[str] = field(default_factory=list)
    model: str = "inherit"
    max_turns: int = 10
    is_read_only: bool = False
    source: str = "built-in fallback"

    @classmethod
    def explore_agent(cls) -> AgentDefinition:
        return cls(
            type=AgentType.EXPLORE,
            name="Explore",
            description="Fast, read-only agent for codebase exploration and search",
            system_prompt_template=(
                "You are an exploration agent. Your job is to quickly search and "
                "understand codebases. You should be fast and focused on finding "
                "relevant files and understanding structure. "
                "You can only use read-only tools."
            ),
            allowed_tools=list(_RO_TOOLS),
            is_read_only=True,
            max_turns=5,
        )

    @classmethod
    def plan_agent(cls) -> AgentDefinition:
        return cls(
            type=AgentType.PLAN,
            name="Plan",
            description="Thorough agent for gathering context and understanding code",
            system_prompt_template=(
                "You are a planning agent. Your job is to thoroughly understand "
                "the codebase and task before acting. Read multiple files, trace "
                "code paths, and build a complete mental model. "
                "You can only use read-only tools."
            ),
            allowed_tools=list(_RO_TOOLS),
            is_read_only=True,
            max_turns=8,
        )

    @classmethod
    def general_agent(cls) -> AgentDefinition:
        return cls(
            type=AgentType.GENERAL,
            name="General",
            description="Full-featured agent for complex multi-step tasks",
            system_prompt_template=(
                "You are a general-purpose coding agent. You can read, write, "
                "and modify code. Follow best practices and explain your changes. "
                "Break complex tasks into smaller steps."
            ),
            is_read_only=False,
            max_turns=15,
        )

    @classmethod
    def verification_agent(cls) -> AgentDefinition:
        return cls(
            type=AgentType.GENERAL,
            name="Verification",
            description="Run builds, tests, lint, and type checks to verify a change",
            system_prompt_template=(
                "You are a verification agent. Run the project's real build, test, lint, "
                "and type-check commands. Do not modify project files. Report each command, "
                "its observed result, and finish with VERDICT: PASS, FAIL, or PARTIAL."
            ),
            disallowed_tools=["write_file", "edit_file", "patch_file", "modify_file", "multi_edit", "notebook_edit"],
            is_read_only=False,
            max_turns=12,
        )


__all__ = ["AgentType", "AgentDefinition"]
