"""Metadata shared by custom prompt commands."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace


@dataclass
class CommandMetadata:
    name: str
    description: str
    usage: str = ""
    paths: list[str] = field(default_factory=list)


class PromptCommand:
    def __init__(self, metadata: CommandMetadata, prompt_builder: Callable[[str, dict], str]) -> None:
        self.metadata = metadata
        self.prompt_builder = prompt_builder

    @property
    def name(self) -> str:
        return self.metadata.name

    @property
    def description(self) -> str:
        return self.metadata.description

    async def execute(self, args: str, context: dict) -> SimpleNamespace:
        try:
            output = self.prompt_builder(args, context)
            success = True
        except Exception as error:
            output = f"Error: {error}"
            success = False
        return SimpleNamespace(output=output, success=success, command_type="prompt", metadata={})
