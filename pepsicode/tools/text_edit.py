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
    if not column:
        return 0
    if column == len(folded):
        return len(line)

    def maps_to(index: int) -> bool:
        return _fold(line[:index]) == folded[:column] and _fuzzy_line(line[index:]) == folded[column:]

    if maps_to(column):
        return column
    idx = bisect_left(
        range(len(line)), len(normalize("NFKD", folded[:column])), key=lambda i: len(normalize("NFKD", line[:i]))
    )
    if maps_to(idx):
        return idx
    raise TextEditError("Fuzzy match splits a Unicode character. Include more surrounding text.")


class TextView:
    def __init__(self, text: str):
        newlines = list(_NEWLINE.finditer(text))
        self.starts = [0, *(m.end() for m in newlines)]
        self.endings = [m.group() for m in newlines]
        self.lines = _NEWLINE.split(text)
        self.exact = "\n".join(self.lines)
        self.exact_offsets = _line_offsets(self.lines)
        self.fuzzy_lines: list[str] | None = None
        self.fuzzy_offsets: list[int] = []
        self.fuzzy = ""

    def _match_error(self, path: str, search: str) -> TextNotFoundError:
        first = next((ln.strip() for ln in search.split("\n") if ln.strip()), "")[:250]
        msg = f"Text not found in {path}."
        if first and any(self.lines):
            needle = _fuzzy_line(first)

            def sim(i: int) -> float:
                cand = _fuzzy_line(self.lines[i].strip()[:500])
                return 1.0 if needle in cand else SequenceMatcher(None, needle, cand).ratio()

            closest = max(range(len(self.lines)), key=sim)
            msg += f" Closest candidate at line {closest + 1}: {self.lines[closest].strip()[:160]}"
        return TextNotFoundError(msg)

    def plan(self, path: str, edit: Edit) -> list[Replacement]:
        search, content, offsets = edit.search, self.exact, self.exact_offsets
        if fuzzy := (search not in content):
            if self.fuzzy_lines is None:
                self.fuzzy_lines = [_fuzzy_line(ln) for ln in self.lines]
                self.fuzzy_offsets = _line_offsets(self.fuzzy_lines)
                self.fuzzy = "\n".join(self.fuzzy_lines)
            search = "\n".join(_fuzzy_line(ln) for ln in search.split("\n"))
            content, offsets = self.fuzzy, self.fuzzy_offsets
        if not search or search not in content:
            raise self._match_error(path, edit.search)
        matches, pos = [], content.find(search)
        while pos >= 0:
            matches.append(pos)
            pos = content.find(search, pos + (len(search) if edit.replace_all else 1))
        if len(matches) > 1 and not edit.replace_all:
            locs = ", ".join(str(bisect_right(offsets, p)) for p in matches)
            raise TextEditError(
                f"Found {len(matches)} occurrences in {path} (lines {locs}). "
                "Include more surrounding context lines to make it unique, or set replace_all=true."
            )

        def orig_off(p: int, line: int) -> int:
            col = p - offsets[line]
            if fuzzy:
                assert self.fuzzy_lines is not None
                col = _original_column(self.lines[line], self.fuzzy_lines[line], col)
            return self.starts[line] + col

        out = []
        for pos in matches:
            end = pos + len(search)
            sl, el = bisect_right(offsets, pos) - 1, bisect_right(offsets, end) - 1
            ending = self.endings[min(sl, len(self.endings) - 1)] if self.endings else "\n"
            out.append(Replacement(orig_off(pos, sl), orig_off(end, el), edit.replacement.replace("\n", ending)))
        return out


def _check_disjoint(path: str, replacements: list[Replacement]) -> list[Replacement]:
    ordered = sorted(replacements)
    if any(a.end > b.start for a, b in zip(ordered, ordered[1:])):
        raise TextEditError(f"Overlapping edits in {path}. Combine them into a single replacement.")
    return ordered


def _apply(text: str, replacements: list[Replacement]) -> str:
    parts, end = [], 0
    for r in replacements:
        parts.extend((text[end : r.start], r.text))
        end = r.end
    return "".join([*parts, text[end:]])


def edit_snapshot(raw: bytes, path: str, edits: list[Edit], *, allow_dependencies: bool = False) -> str:
    decoded = raw.decode("utf-8")
    bom = "\ufeff" if decoded.startswith("\ufeff") else ""
    original = decoded.removeprefix(bom) if bom else decoded
    view, plans = TextView(original), []
    for edit in edits:
        try:
            plans.append(view.plan(path, edit))
        except TextNotFoundError:
            if not allow_dependencies:
                raise
            plans.append(None)
    independent = _check_disjoint(path, [r for p in plans if p for r in p])
    if all(p is not None for p in plans):
        changed = _apply(original, independent)
    else:
        changed = original
        for i, edit in enumerate(edits):
            cur, exp = TextView(changed).plan(path, edit), plans[i]
            if exp is not None and cur != exp:
                raise TextEditError(f"Earlier replacements changed the target of replacement {i + 1} in {path}.")
            for fut, plan in enumerate(plans[i + 1 :], i + 1):
                if plan is None:
                    continue
                _check_disjoint(path, cur + plan)
                plans[fut] = [
                    Replacement(
                        r.start + (d := sum(len(x.text) - (x.end - x.start) for x in cur if x.end <= r.start)),
                        r.end + d,
                        r.text,
                    )
                    for r in plan
                ]
            changed = _apply(changed, cur)
    if changed == original:
        raise TextEditError(f"No changes in {path}. Replacement produced identical text.")
    return bom + changed
