"""Match edits against a file snapshot while preserving its original text outside the edits."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from difflib import SequenceMatcher
from unicodedata import normalize

_NEWLINE = re.compile(r"\r\n|[\r\n]")
_FUZZY_TRANSLATION = str.maketrans(
    {
        **dict.fromkeys("‘’‚‛", "'"),
        **dict.fromkeys("“”„‟", '"'),
        **dict.fromkeys("‐‑‒–—―−", "-"),
        **dict.fromkeys("\u00a0\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000", " "),
    }
)


def _fold(text: str) -> str:
    return normalize("NFKC", text).translate(_FUZZY_TRANSLATION)


def _fuzzy_line(text: str) -> str:
    return _fold(text).rstrip(" \t")


class TextEditError(ValueError):
    """The edit cannot be applied safely to this snapshot."""


class TextNotFoundError(TextEditError):
    """The original snapshot may lack a search string created by an earlier patch step."""


@dataclass(frozen=True)
class Edit:
    search: str
    replacement: str
    replace_all: bool

    @classmethod
    def from_input(cls, data: dict) -> Edit:
        search = data.get("search", data.get("old", data.get("oldText")))
        replacement = data.get("replace", data.get("new", data.get("newText")))
        if not isinstance(search, str) or not search:
            raise ValueError("search must be a non-empty string")
        if not isinstance(replacement, str):
            raise ValueError("replace must be a string")
        return cls(
            _NEWLINE.sub("\n", search),
            _NEWLINE.sub("\n", replacement),
            bool(data.get("replaceAll", data.get("replace_all", False))),
        )

    def to_input(self) -> dict:
        return {"search": self.search, "replace": self.replacement, "replace_all": self.replace_all}


@dataclass(frozen=True, order=True)
class Replacement:
    start: int
    end: int
    text: str


def _line_offsets(lines: list[str]) -> list[int]:
    offsets = [0]
    for line in lines[:-1]:
        offsets.append(offsets[-1] + len(line) + 1)
    return offsets


def _original_column(line: str, folded: str, column: int) -> int:
    """Find a boundary that doesn't split a Unicode composition or expansion."""
    if not column:
        return 0
    if column == len(folded):
        return len(line)

    def maps_to_column(index: int) -> bool:
        prefix = _fold(line[:index])
        return prefix == folded[:column] and _fuzzy_line(line[index:]) == folded[column:]

    if maps_to_column(column):
        return column
    # Decomposition gives an increasing length even if NFKC composes adjacent characters.
    # The punctuation translations each preserve decomposed length.
    decomposed_length = len(normalize("NFKD", folded[:column]))
    index = bisect_left(range(len(line)), decomposed_length, key=lambda i: len(normalize("NFKD", line[:i])))
    if maps_to_column(index):
        return index
    raise TextEditError("Fuzzy match splits a Unicode character. Include more surrounding text.")


class TextView:
    def __init__(self, text: str):
        newlines = list(_NEWLINE.finditer(text))
        self.starts = [0, *(match.end() for match in newlines)]
        self.endings = [match.group() for match in newlines]
        self.lines = _NEWLINE.split(text)
        self.exact = "\n".join(self.lines)
        self.exact_offsets = _line_offsets(self.lines)
        self.fuzzy_lines: list[str] | None = None
        self.fuzzy_offsets: list[int] = []
        self.fuzzy = ""

    def _match_error(self, path: str, search: str) -> TextNotFoundError:
        first = next((line.strip() for line in search.split("\n") if line.strip()), "")[:250]
        message = f"Text not found in {path}."
        if first and any(self.lines):
            needle = _fuzzy_line(first)

            def similarity(index: int) -> float:
                candidate = _fuzzy_line(self.lines[index].strip()[:500])
                return 1.0 if needle in candidate else SequenceMatcher(None, needle, candidate).ratio()

            closest = max(range(len(self.lines)), key=similarity)
            message += f" Closest candidate at line {closest + 1}: {self.lines[closest].strip()[:160]}"
        return TextNotFoundError(message)

    def plan(self, path: str, edit: Edit) -> list[Replacement]:
        search, content, offsets = edit.search, self.exact, self.exact_offsets
        fuzzy = search not in content
        if fuzzy:
            if self.fuzzy_lines is None:
                self.fuzzy_lines = [_fuzzy_line(line) for line in self.lines]
                self.fuzzy_offsets = _line_offsets(self.fuzzy_lines)
                self.fuzzy = "\n".join(self.fuzzy_lines)
            search = "\n".join(_fuzzy_line(line) for line in search.split("\n"))
            content, offsets = self.fuzzy, self.fuzzy_offsets
        if not search or search not in content:
            raise self._match_error(path, edit.search)

        matches = []
        position = content.find(search)
        while position >= 0:
            matches.append(position)
            step = len(search) if edit.replace_all else 1
            position = content.find(search, position + step)
        if len(matches) > 1 and not edit.replace_all:
            locations = ", ".join(str(bisect_right(offsets, position)) for position in matches)
            raise TextEditError(
                f"Found {len(matches)} occurrences in {path} (lines {locations}). "
                "Include more surrounding context lines to make it unique, or set replace_all=true."
            )

        def original_offset(position: int, line: int) -> int:
            column = position - offsets[line]
            if fuzzy:
                assert self.fuzzy_lines is not None
                column = _original_column(self.lines[line], self.fuzzy_lines[line], column)
            return self.starts[line] + column

        replacements = []
        for position in matches:
            end = position + len(search)
            start_line = bisect_right(offsets, position) - 1
            end_line = bisect_right(offsets, end) - 1
            ending = self.endings[min(start_line, len(self.endings) - 1)] if self.endings else "\n"
            replacements.append(
                Replacement(
                    original_offset(position, start_line),
                    original_offset(end, end_line),
                    edit.replacement.replace("\n", ending),
                )
            )
        return replacements


def _check_disjoint(path: str, replacements: list[Replacement]) -> list[Replacement]:
    ordered = sorted(replacements)
    if any(first.end > second.start for first, second in zip(ordered, ordered[1:])):
        raise TextEditError(f"Overlapping edits in {path}. Combine them into a single replacement.")
    return ordered


def _apply(text: str, replacements: list[Replacement]) -> str:
    parts = []
    end = 0
    for replacement in replacements:
        parts.extend((text[end : replacement.start], replacement.text))
        end = replacement.end
    return "".join([*parts, text[end:]])


def edit_snapshot(raw: bytes, path: str, edits: list[Edit], *, allow_dependencies: bool = False) -> str:
    decoded = raw.decode("utf-8")
    bom = "\ufeff" if decoded.startswith("\ufeff") else ""
    original = decoded.removeprefix(bom) if bom else decoded
    view = TextView(original)
    plans: list[list[Replacement] | None] = []
    for edit in edits:
        try:
            plans.append(view.plan(path, edit))
        except TextNotFoundError:
            if not allow_dependencies:
                raise
            plans.append(None)
    independent = _check_disjoint(path, [replacement for plan in plans if plan for replacement in plan])
    if all(plan is not None for plan in plans):
        changed = _apply(original, independent)
    else:
        changed = original
        for index, edit in enumerate(edits):
            current = TextView(changed).plan(path, edit)
            expected = plans[index]
            if expected is not None and current != expected:
                raise TextEditError(f"Earlier replacements changed the target of replacement {index + 1} in {path}.")
            for future, plan in enumerate(plans[index + 1 :], index + 1):
                if plan is None:
                    continue
                _check_disjoint(path, current + plan)
                shifted = []
                for replacement in plan:
                    delta = sum(
                        len(item.text) - (item.end - item.start) for item in current if item.end <= replacement.start
                    )
                    shifted.append(Replacement(replacement.start + delta, replacement.end + delta, replacement.text))
                plans[future] = shifted
            changed = _apply(changed, current)
    if changed == original:
        raise TextEditError(f"No changes in {path}. Replacement produced identical text.")
    return bom + changed
