"""Lightweight helpers for estimating thinking token metrics and extracting progress milestones."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

_MD_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+")
_BOLD_LINE_RE = re.compile(r"^\s{0,3}(?:\*\*([^*]{2,100})\*\*|__([^_]{2,100})__)[：:。]?\s*$")
_NUMBERED_STEP_RE = re.compile(r"^\s{0,3}\d+[.)、]\s+")
_TOP_NUMBERED_RE = re.compile(r"^\s{0,2}\d+[.)、]\s+")
_BULLET_STEP_RE = re.compile(r"^\s{0,3}[-*•]\s+")
_FENCE_RE = re.compile(r"^\s{0,3}(?:```|~~~)")
_LEADING_MARKER_RE = re.compile(r"^\s*(?:#{1,6}\s+|\d+[.)、]\s+|[-*•]\s+)")
_SENTENCE_END_RE = re.compile(r"(?:[。！？；!?]|(?<!\d)\.(?=\s|$))")
_CJK_RE = re.compile(r"[\u2e80-\u9fff\u3040-\u30ff\uac00-\ud7af]")


@dataclass(frozen=True, slots=True)
class ThinkingStage:
    index: int
    title: str
    content: str
    line_count: int
    tokens: int


def estimate_tokens(text: str) -> int:
    """Estimate token count from text (rough heuristic: ~1 token per 1.5 CJK chars, ~1 per 4 ASCII/other chars)."""
    if not text or not text.strip():
        return 0
    cjk = len(_CJK_RE.findall(text))
    other = len(text) - cjk
    return max(1, int(math.floor(cjk / 1.5 + other / 4.0 + 0.5)))


def format_token_count(tokens: int, *, estimated: bool = False) -> str:
    """Format a token count like '420 tok' or '1.3k tok', with '~' prefix when estimated."""
    value = max(0, int(tokens))
    prefix = "~" if estimated else ""
    if value >= 1000:
        tenths = math.floor(value / 100 + 0.5)
        return f"{prefix}{tenths / 10:.1f}k tok"
    return f"{prefix}{value} tok"


def format_duration(seconds: float) -> str:
    """Format elapsed seconds compactly like '0.8s', '12.3s', or '1m 05s'."""
    s = max(0.0, float(seconds))
    tenths = math.floor(s * 10 + 0.5)
    if tenths >= 600:
        total_secs = int(s) if s >= 60 else 60
        minutes, rem = divmod(total_secs, 60)
        return f"{minutes}m {rem:02d}s"
    return f"{tenths / 10:.1f}s"


def format_tok_per_sec(tokens: int, elapsed_seconds: float, *, estimated: bool = False) -> str | None:
    """Format generation speed in tok/s, returning None if elapsed time is too short."""
    if tokens <= 0 or elapsed_seconds < 0.25:
        return None
    rate = tokens / elapsed_seconds
    prefix = "~" if estimated else ""
    if rate >= 10:
        return f"{prefix}{math.floor(rate + 0.5)} tok/s"
    return f"{prefix}{math.floor(rate * 10 + 0.5) / 10:.1f} tok/s"


def format_thinking_metrics(
    *,
    tokens: int,
    elapsed_seconds: float | None = None,
    estimated: bool = False,
    show_arrow: bool = False,
    include_speed: bool = True,
) -> str:
    """Build a compact metrics string, e.g. '8.4s · ~1.2k tok · 48 tok/s'."""
    parts: list[str] = []
    if elapsed_seconds is not None and elapsed_seconds >= 0.05:
        parts.append(format_duration(elapsed_seconds))
    if tokens > 0:
        tok_label = format_token_count(tokens, estimated=estimated)
        parts.append(f"↓ {tok_label}" if show_arrow else tok_label)
        if include_speed and elapsed_seconds is not None:
            # Avoid duplicating '~' on speed when tokens already carry the estimated prefix.
            speed = format_tok_per_sec(tokens, elapsed_seconds, estimated=False)
            if speed:
                parts.append(speed)
    return " · ".join(parts)


def _clean_milestone(line: str, max_chars: int) -> str:
    text = line.strip()
    bold_match = _BOLD_LINE_RE.match(text)
    if bold_match:
        text = (bold_match.group(1) or bold_match.group(2) or "").strip()
    else:
        text = _LEADING_MARKER_RE.sub("", text).strip()
        text = text.replace("**", "").replace("__", "")
    text = " ".join(text.split())
    if len(text) > max_chars:
        text = text[: max(1, max_chars - 1)].rstrip() + "…"
    return text


def extract_thinking_milestones(
    text: str,
    *,
    max_items: int = 3,
    max_chars: int = 64,
    min_gap_chars: int = 120,
) -> list[str]:
    """Deterministically extract concise stage milestones from a thinking stream.

    Recognizes markdown headings, standalone bold headers, and numbered/bulleted
    step markers outside fenced code blocks, throttling by character gap to avoid
    noisy flicker during streaming.
    """
    if not text or max_items <= 0:
        return []
    milestones: list[str] = []
    last_pos = -min_gap_chars
    pos = 0
    in_fence = False
    for line in text.splitlines():
        stripped = line.strip()
        line_len = len(line) + 1
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            pos += line_len
            continue
        if in_fence or not stripped:
            pos += line_len
            continue
        is_strong_heading = bool(_MD_HEADING_RE.match(line) or _BOLD_LINE_RE.match(line))
        is_step = bool(_NUMBERED_STEP_RE.match(line) or _BULLET_STEP_RE.match(line))
        if is_strong_heading or is_step:
            required_gap = min(min_gap_chars, 40) if is_strong_heading else min_gap_chars
            if pos - last_pos >= required_gap or (not milestones and is_strong_heading):
                cleaned = _clean_milestone(stripped, max_chars)
                if len(cleaned) >= 4 and (not milestones or milestones[-1] != cleaned):
                    milestones.append(cleaned)
                    last_pos = pos
        pos += line_len
    return milestones[-max_items:]


def _summarize_stage_title(text: str, max_chars: int) -> str:
    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    if not first_line:
        return ""
    cleaned = _LEADING_MARKER_RE.sub("", first_line).replace("**", "").replace("__", "").strip()
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        cleaned = " ".join(first_line.split())
    match = _SENTENCE_END_RE.search(cleaned)
    if match and 6 <= match.end() <= max_chars:
        return cleaned[: match.end()].strip()
    if len(cleaned) > max_chars:
        return cleaned[: max(1, max_chars - 1)].rstrip() + "…"
    return cleaned


def _split_long_paragraph(paragraph: str, target_chars: int = 280) -> list[str]:
    text = paragraph.strip()
    if len(text) <= target_chars + 80:
        return [text] if text else []
    chunks: list[str] = []
    start = 0
    for match in _SENTENCE_END_RE.finditer(text):
        end = match.end()
        if end - start >= target_chars:
            piece = text[start:end].strip()
            if piece:
                chunks.append(piece)
            start = end
    tail = text[start:].strip()
    if tail:
        if chunks and len(tail) < 80:
            chunks[-1] = f"{chunks[-1]} {tail}" if chunks[-1][-1].isascii() and tail[0].isascii() else chunks[-1] + tail
        else:
            chunks.append(tail)
    return chunks or [text]


def _make_stage(index: int, title: str, content: str, raw_source: str) -> ThinkingStage:
    body = content.strip()
    line_count = len(body.splitlines()) if body else 0
    return ThinkingStage(
        index=index,
        title=title,
        content=body,
        line_count=line_count,
        tokens=estimate_tokens(raw_source),
    )


def split_thinking_stages(text: str, *, max_title_chars: int = 64) -> list[ThinkingStage]:
    """Split a thinking stream into collapsible stage summaries with per-stage detail bodies.

    Prefers explicit structural boundaries (markdown headings, standalone bold headers,
    and top-level numbered steps outside fenced code blocks). Falls back to paragraph /
    sentence-chunk grouping for plain prose thoughts so long streams never collapse into
    one giant wall of text.
    """
    if not text or not text.strip():
        return []

    lines = text.splitlines()
    has_strong = False
    in_fence = False
    for line in lines:
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if not in_fence and (_MD_HEADING_RE.match(line) or _BOLD_LINE_RE.match(line)):
            has_strong = True
            break

    sections: list[tuple[str | None, list[str]]] = []
    preamble: list[str] = []
    cur_heading: str | None = None
    cur_body: list[str] = []
    prev_blank = True
    in_fence = False

    def flush_current() -> None:
        nonlocal cur_heading, cur_body
        if cur_heading is not None:
            sections.append((cur_heading, cur_body))
            cur_heading = None
            cur_body = []

    for line in lines:
        stripped = line.strip()
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            (cur_body if cur_heading is not None else preamble).append(line)
            prev_blank = False
            continue
        if in_fence:
            (cur_body if cur_heading is not None else preamble).append(line)
            prev_blank = False
            continue
        if not stripped:
            (cur_body if cur_heading is not None else preamble).append(line)
            prev_blank = True
            continue

        is_strong = bool(_MD_HEADING_RE.match(line) or _BOLD_LINE_RE.match(line))
        is_numbered = bool(_TOP_NUMBERED_RE.match(line))
        body_chars = sum(len(x.strip()) for x in cur_body)
        body_nonempty = sum(1 for x in cur_body if x.strip())
        is_boundary = False
        if is_strong:
            is_boundary = len(_clean_milestone(stripped, max_title_chars)) >= 2
        elif is_numbered:
            if not has_strong:
                if cur_heading is None or prev_blank or body_nonempty >= 2 or body_chars >= 60:
                    is_boundary = len(_clean_milestone(stripped, max_title_chars)) >= 2
            elif prev_blank and body_chars >= 80:
                is_boundary = len(_clean_milestone(stripped, max_title_chars)) >= 2

        if is_boundary:
            flush_current()
            cur_heading = stripped
            cur_body = []
        else:
            (cur_body if cur_heading is not None else preamble).append(line)
        prev_blank = False

    flush_current()

    if sections:
        stages: list[ThinkingStage] = []
        preamble_text = "\n".join(preamble).strip()
        if preamble_text:
            pre_title = _summarize_stage_title(preamble_text, max_title_chars)
            pre_body = "" if " ".join(preamble_text.split()) == pre_title else preamble_text
            stages.append(_make_stage(len(stages), pre_title, pre_body, preamble_text))
        for heading, body_lines in sections:
            assert heading is not None
            title = _clean_milestone(heading, max_title_chars)
            raw_heading = _clean_milestone(heading, len(heading) + 16)
            body_text = "\n".join(body_lines).strip()
            if not body_text and len(raw_heading) > len(title):
                body_text = raw_heading
            raw_source = f"{heading}\n{body_text}" if body_text else heading
            stages.append(_make_stage(len(stages), title, body_text, raw_source))
        return stages

    # Fallback: group plain-prose thoughts by blank-line paragraphs (respecting code fences).
    paragraphs: list[str] = []
    buf: list[str] = []
    in_fence = False
    for line in lines:
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            buf.append(line)
            continue
        if not in_fence and not line.strip():
            if para := "\n".join(buf).strip():
                paragraphs.append(para)
            buf = []
        else:
            buf.append(line)
    if para := "\n".join(buf).strip():
        paragraphs.append(para)

    grouped: list[str] = []
    for para in paragraphs:
        pieces = _split_long_paragraph(para) if "```" not in para and "~~~" not in para else [para]
        for piece in pieces:
            if (
                grouped
                and estimate_tokens(grouped[-1]) < 28
                and estimate_tokens(grouped[-1]) + estimate_tokens(piece) <= 110
            ):
                grouped[-1] = f"{grouped[-1]}\n\n{piece}"
            else:
                grouped.append(piece)

    result: list[ThinkingStage] = []
    for chunk in grouped:
        title = _summarize_stage_title(chunk, max_title_chars)
        if not title:
            continue
        normalized_chunk = " ".join(chunk.split())
        body = "" if normalized_chunk == title else chunk
        result.append(_make_stage(len(result), title, body, chunk))
    return result
