const MD_HEADING_RE = /^\s{0,3}#{1,6}\s+/;
const BOLD_LINE_RE = /^\s{0,3}(?:\*\*([^*]{2,100})\*\*|__([^_]{2,100})__)[：:。]?\s*$/;
const NUMBERED_STEP_RE = /^\s{0,3}\d+[.)、]\s+/;
const TOP_NUMBERED_RE = /^\s{0,2}\d+[.)、]\s+/;
const BULLET_STEP_RE = /^\s{0,3}[-*•]\s+/;
const FENCE_RE = /^\s{0,3}(?:```|~~~)/;
const LEADING_MARKER_RE = /^\s*(?:#{1,6}\s+|\d+[.)、]\s+|[-*•]\s+)/;
const SENTENCE_END_RE = /(?:[。！？；!?]|(?<!\d)\.(?=\s|$))/g;
const CJK_RE = /[\u2e80-\u9fff\u3040-\u30ff\uac00-\ud7af]/g;

export interface ThinkingStage {
  index: number;
  title: string;
  content: string;
  lineCount: number;
  tokens: number;
}

export function estimateTokens(text: string): number {
  if (!text || !text.trim()) return 0;
  const cjk = text.match(CJK_RE)?.length ?? 0;
  const other = text.length - cjk;
  return Math.max(1, Math.floor(cjk / 1.5 + other / 4 + 0.5));
}

export function formatTokenCount(tokens: number, estimated = false): string {
  const value = Math.max(0, Math.round(tokens));
  const prefix = estimated ? "~" : "";
  if (value >= 1000) {
    const tenths = Math.floor(value / 100 + 0.5);
    return `${prefix}${(tenths / 10).toFixed(1)}k tok`;
  }
  return `${prefix}${value} tok`;
}

export function formatDuration(seconds: number): string {
  const s = Math.max(0, seconds);
  const tenths = Math.floor(s * 10 + 0.5);
  if (tenths >= 600) {
    const totalSecs = s >= 60 ? Math.floor(s) : 60;
    const minutes = Math.floor(totalSecs / 60);
    const rem = totalSecs % 60;
    return `${minutes}m ${String(rem).padStart(2, "0")}s`;
  }
  return `${(tenths / 10).toFixed(1)}s`;
}

export function formatTokPerSec(tokens: number, elapsedSeconds: number, estimated = false): string | null {
  if (tokens <= 0 || elapsedSeconds < 0.25) return null;
  const rate = tokens / elapsedSeconds;
  const prefix = estimated ? "~" : "";
  if (rate >= 10) return `${prefix}${Math.floor(rate + 0.5)} tok/s`;
  return `${prefix}${(Math.floor(rate * 10 + 0.5) / 10).toFixed(1)} tok/s`;
}

export function formatThinkingMetrics(options: {
  tokens: number;
  elapsedSeconds?: number | null;
  estimated?: boolean;
  showArrow?: boolean;
  includeSpeed?: boolean;
}): string {
  const { tokens, elapsedSeconds = null, estimated = false, showArrow = false, includeSpeed = true } = options;
  const parts: string[] = [];
  if (elapsedSeconds !== null && elapsedSeconds >= 0.05) {
    parts.push(formatDuration(elapsedSeconds));
  }
  if (tokens > 0) {
    const tokLabel = formatTokenCount(tokens, estimated);
    parts.push(showArrow ? `↓ ${tokLabel}` : tokLabel);
    if (includeSpeed && elapsedSeconds !== null) {
      // Avoid duplicating '~' on speed when tokens already carry the estimated prefix.
      const speed = formatTokPerSec(tokens, elapsedSeconds, false);
      if (speed) parts.push(speed);
    }
  }
  return parts.join(" · ");
}

function cleanMilestone(line: string, maxChars: number): string {
  let text = line.trim();
  const boldMatch = text.match(BOLD_LINE_RE);
  if (boldMatch) {
    text = (boldMatch[1] || boldMatch[2] || "").trim();
  } else {
    text = text.replace(LEADING_MARKER_RE, "").replace(/\*\*/g, "").replace(/__/g, "").trim();
  }
  text = text.replace(/\s+/g, " ");
  if (text.length > maxChars) {
    text = `${text.slice(0, Math.max(1, maxChars - 1)).trimEnd()}…`;
  }
  return text;
}

export function extractThinkingMilestones(
  text: string,
  options: { maxItems?: number; maxChars?: number; minGapChars?: number } = {},
): string[] {
  const { maxItems = 3, maxChars = 64, minGapChars = 120 } = options;
  if (!text || maxItems <= 0) return [];
  const milestones: string[] = [];
  let lastPos = -minGapChars;
  let pos = 0;
  let inFence = false;
  for (const line of text.split(/\r?\n/)) {
    const stripped = line.trim();
    const lineLen = line.length + 1;
    if (FENCE_RE.test(line)) {
      inFence = !inFence;
      pos += lineLen;
      continue;
    }
    if (inFence || !stripped) {
      pos += lineLen;
      continue;
    }
    const isStrongHeading = MD_HEADING_RE.test(line) || BOLD_LINE_RE.test(line);
    const isStep = NUMBERED_STEP_RE.test(line) || BULLET_STEP_RE.test(line);
    if (isStrongHeading || isStep) {
      const requiredGap = isStrongHeading ? Math.min(minGapChars, 40) : minGapChars;
      if (pos - lastPos >= requiredGap || (milestones.length === 0 && isStrongHeading)) {
        const cleaned = cleanMilestone(stripped, maxChars);
        if (cleaned.length >= 4 && milestones[milestones.length - 1] !== cleaned) {
          milestones.push(cleaned);
          lastPos = pos;
        }
      }
    }
    pos += lineLen;
  }
  return milestones.slice(-maxItems);
}

export function tailPreviewLines(
  text: string,
  maxLines = 4,
): { lines: string[]; hiddenText: string; hiddenCount: number } {
  if (!text) return { lines: [], hiddenText: "", hiddenCount: 0 };
  const all = text.split(/\r?\n/);
  while (all.length > 1 && !all[all.length - 1].trim()) {
    all.pop();
  }
  if (all.length <= maxLines) return { lines: all, hiddenText: "", hiddenCount: 0 };
  const hiddenCount = all.length - maxLines;
  return {
    lines: all.slice(-maxLines),
    hiddenText: all.slice(0, hiddenCount).join("\n"),
    hiddenCount,
  };
}

function summarizeStageTitle(text: string, maxChars: number): string {
  const firstLine = text.split(/\r?\n/).find((ln) => ln.trim())?.trim() ?? "";
  if (!firstLine) return "";
  let cleaned = firstLine.replace(LEADING_MARKER_RE, "").replace(/\*\*/g, "").replace(/__/g, "").trim();
  cleaned = cleaned.replace(/\s+/g, " ") || firstLine.replace(/\s+/g, " ");
  SENTENCE_END_RE.lastIndex = 0;
  const match = SENTENCE_END_RE.exec(cleaned);
  if (match) {
    const end = match.index + match[0].length;
    if (end >= 6 && end <= maxChars) return cleaned.slice(0, end).trim();
  }
  if (cleaned.length > maxChars) {
    return `${cleaned.slice(0, Math.max(1, maxChars - 1)).trimEnd()}…`;
  }
  return cleaned;
}

function splitLongParagraph(paragraph: string, targetChars = 280): string[] {
  const text = paragraph.trim();
  if (!text) return [];
  if (text.length <= targetChars + 80) return [text];
  const chunks: string[] = [];
  let start = 0;
  SENTENCE_END_RE.lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = SENTENCE_END_RE.exec(text)) !== null) {
    const end = match.index + match[0].length;
    if (end - start >= targetChars) {
      const piece = text.slice(start, end).trim();
      if (piece) chunks.push(piece);
      start = end;
    }
  }
  const tail = text.slice(start).trim();
  if (tail) {
    if (chunks.length > 0 && tail.length < 80) {
      const prev = chunks[chunks.length - 1];
      const asciiJoin = prev.charCodeAt(prev.length - 1) < 128 && tail.charCodeAt(0) < 128;
      chunks[chunks.length - 1] = asciiJoin ? `${prev} ${tail}` : `${prev}${tail}`;
    } else {
      chunks.push(tail);
    }
  }
  return chunks.length > 0 ? chunks : [text];
}

function makeStage(index: number, title: string, content: string, rawSource: string): ThinkingStage {
  const body = content.trim();
  const lineCount = body ? body.split(/\r?\n/).length : 0;
  return {
    index,
    title,
    content: body,
    lineCount,
    tokens: estimateTokens(rawSource),
  };
}

export function splitThinkingStages(
  text: string,
  options: { maxTitleChars?: number } = {},
): ThinkingStage[] {
  const { maxTitleChars = 64 } = options;
  if (!text || !text.trim()) return [];

  const lines = text.split(/\r?\n/);
  let hasStrong = false;
  let inFence = false;
  for (const line of lines) {
    if (FENCE_RE.test(line)) {
      inFence = !inFence;
      continue;
    }
    if (!inFence && (MD_HEADING_RE.test(line) || BOLD_LINE_RE.test(line))) {
      hasStrong = true;
      break;
    }
  }

  const sections: Array<{ heading: string; bodyLines: string[] }> = [];
  const preamble: string[] = [];
  let curHeading: string | null = null;
  let curBody: string[] = [];
  let prevBlank = true;
  inFence = false;

  const flushCurrent = () => {
    if (curHeading !== null) {
      sections.push({ heading: curHeading, bodyLines: curBody });
      curHeading = null;
      curBody = [];
    }
  };

  for (const line of lines) {
    const stripped = line.trim();
    if (FENCE_RE.test(line)) {
      inFence = !inFence;
      (curHeading !== null ? curBody : preamble).push(line);
      prevBlank = false;
      continue;
    }
    if (inFence) {
      (curHeading !== null ? curBody : preamble).push(line);
      prevBlank = false;
      continue;
    }
    if (!stripped) {
      (curHeading !== null ? curBody : preamble).push(line);
      prevBlank = true;
      continue;
    }

    const isStrong = MD_HEADING_RE.test(line) || BOLD_LINE_RE.test(line);
    const isNumbered = TOP_NUMBERED_RE.test(line);
    let bodyChars = 0;
    let bodyNonEmpty = 0;
    for (const item of curBody) {
      const s = item.trim();
      if (s) {
        bodyChars += s.length;
        bodyNonEmpty += 1;
      }
    }
    let isBoundary = false;
    if (isStrong) {
      isBoundary = cleanMilestone(stripped, maxTitleChars).length >= 2;
    } else if (isNumbered) {
      if (!hasStrong) {
        if (curHeading === null || prevBlank || bodyNonEmpty >= 2 || bodyChars >= 60) {
          isBoundary = cleanMilestone(stripped, maxTitleChars).length >= 2;
        }
      } else if (prevBlank && bodyChars >= 80) {
        isBoundary = cleanMilestone(stripped, maxTitleChars).length >= 2;
      }
    }

    if (isBoundary) {
      flushCurrent();
      curHeading = stripped;
      curBody = [];
    } else {
      (curHeading !== null ? curBody : preamble).push(line);
    }
    prevBlank = false;
  }

  flushCurrent();

  if (sections.length > 0) {
    const stages: ThinkingStage[] = [];
    const preambleText = preamble.join("\n").trim();
    if (preambleText) {
      const preTitle = summarizeStageTitle(preambleText, maxTitleChars);
      const preBody = preambleText.replace(/\s+/g, " ") === preTitle ? "" : preambleText;
      stages.push(makeStage(stages.length, preTitle, preBody, preambleText));
    }
    for (const { heading, bodyLines } of sections) {
      const title = cleanMilestone(heading, maxTitleChars);
      const rawHeading = cleanMilestone(heading, heading.length + 16);
      let bodyText = bodyLines.join("\n").trim();
      if (!bodyText && rawHeading.length > title.length) {
        bodyText = rawHeading;
      }
      const rawSource = bodyText ? `${heading}\n${bodyText}` : heading;
      stages.push(makeStage(stages.length, title, bodyText, rawSource));
    }
    return stages;
  }

  const paragraphs: string[] = [];
  let buf: string[] = [];
  inFence = false;
  for (const line of lines) {
    if (FENCE_RE.test(line)) {
      inFence = !inFence;
      buf.push(line);
      continue;
    }
    if (!inFence && !line.trim()) {
      const para = buf.join("\n").trim();
      if (para) paragraphs.push(para);
      buf = [];
    } else {
      buf.push(line);
    }
  }
  const trailing = buf.join("\n").trim();
  if (trailing) paragraphs.push(trailing);

  const grouped: string[] = [];
  for (const para of paragraphs) {
    const pieces = !para.includes("```") && !para.includes("~~~") ? splitLongParagraph(para) : [para];
    for (const piece of pieces) {
      if (
        grouped.length > 0 &&
        estimateTokens(grouped[grouped.length - 1]) < 28 &&
        estimateTokens(grouped[grouped.length - 1]) + estimateTokens(piece) <= 110
      ) {
        grouped[grouped.length - 1] = `${grouped[grouped.length - 1]}\n\n${piece}`;
      } else {
        grouped.push(piece);
      }
    }
  }

  const result: ThinkingStage[] = [];
  for (const chunk of grouped) {
    const title = summarizeStageTitle(chunk, maxTitleChars);
    if (!title) continue;
    const body = chunk.replace(/\s+/g, " ") === title ? "" : chunk;
    result.push(makeStage(result.length, title, body, chunk));
  }
  return result;
}
