from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from typing import Any

from pepsicode.hooks.models import HookContext

MAX_REGEX_LENGTH, MAX_MATCH_VALUE_LENGTH = 256, 4_000
_VALID_OPERATORS = {"eq", "in", "contains", "glob", "regex"}


class HookConditionError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class FieldCondition:
    field: str
    operator: str
    expected: Any
    regex: re.Pattern[str] | None = None

    def evaluate(self, context: HookContext) -> bool:
        actual = context.get_field(self.field)
        if self.operator == "eq":
            return bool(actual == self.expected)
        if self.operator == "in":
            return actual in self.expected
        text = "" if actual is None else str(actual)[:MAX_MATCH_VALUE_LENGTH]
        if self.operator == "contains":
            return str(self.expected) in text
        if self.operator == "glob":
            return fnmatch.fnmatch(text, str(self.expected))
        return bool(self.regex.search(text)) if self.operator == "regex" and self.regex is not None else False


@dataclass(frozen=True, slots=True)
class ConditionGroup:
    conditions: tuple[FieldCondition, ...] = ()

    def evaluate(self, context: HookContext) -> bool:
        return all(c.evaluate(context) for c in self.conditions)


def parse_conditions(raw: Any) -> ConditionGroup:
    if raw is None:
        return ConditionGroup()
    if not isinstance(raw, dict):
        raise HookConditionError("'when' must be an object")
    conditions = []
    for field, spec in raw.items():
        if not isinstance(field, str) or not field.strip():
            raise HookConditionError("condition fields must be non-empty strings")
        if isinstance(spec, dict):
            if len(spec) != 1:
                raise HookConditionError(f"condition '{field}' must contain exactly one operator")
            op, expected = next(iter(spec.items()))
        else:
            op, expected = ("in", spec) if isinstance(spec, list) else ("eq", spec)
        if op not in _VALID_OPERATORS:
            raise HookConditionError(f"condition '{field}' has unsupported operator '{op}'")
        if op == "in" and not isinstance(expected, list):
            raise HookConditionError(f"condition '{field}.in' must be a list")
        compiled = None
        if op == "regex":
            pattern = str(expected)
            if len(pattern) > MAX_REGEX_LENGTH:
                raise HookConditionError(f"condition '{field}.regex' exceeds {MAX_REGEX_LENGTH} characters")
            try:
                compiled = re.compile(pattern)
            except re.error as error:
                raise HookConditionError(f"condition '{field}.regex' is invalid: {error}") from error
        conditions.append(FieldCondition(field=field, operator=op, expected=expected, regex=compiled))
    return ConditionGroup(tuple(conditions))
