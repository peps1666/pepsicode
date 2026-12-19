import type {
  AgentSnapshot,
  ChatMessage,
  QueuedInput,
  SessionHistoryItem,
  SessionState,
} from "./sessionTypes";

export function modelSettings(result: any) {
  return {
    model: result.model || "unknown",
    provider: result.provider || "",
    providers: result.providers || [],
    reasoningEffort: result.reasoningEffort || "default",
    models: result.models || [],
    catalogError: result.catalogError || "",
    isMock: Boolean(result.isMock),
  };
}

let messageIdCounter = 0;
export const nextMsgId = () => `msg-${++messageIdCounter}`;

export function errorMessage(content: unknown): ChatMessage {
  const text =
    typeof content === "string" && content.trim()
      ? content.trim()
      : "The request failed. Check the server log for details.";
  return {
    id: nextMsgId(),
    role: "assistant",
    content: text,
    isError: true,
    timestamp: Date.now(),
  };
}

export function appendError(messages: ChatMessage[], content: unknown): ChatMessage[] {
  const next = errorMessage(content);
  const last = messages[messages.length - 1];
  return last?.isError && last.content === next.content ? messages : [...messages, next];
}

export function settleStreaming(messages: ChatMessage[], status: "cancelled" | "interrupted"): ChatMessage[] {
  let next = messages;
  const now = Date.now();
  for (let index = messages.length - 1; index >= 0; index--) {
    const message = messages[index];
    if (!message.isStreaming) continue;
    if (next === messages) next = messages.slice();
    const durationMs =
      message.role === "thinking" && typeof message.durationMs !== "number" && message.startedAt
        ? Math.max(0, now - message.startedAt)
        : message.durationMs;
    next[index] = {
      ...message,
      isStreaming: false,
      ...(message.role === "thinking"
        ? { thinkingStatus: status, ...(typeof durationMs === "number" ? { durationMs } : {}) }
        : {}),
    };
  }
  return next;
}

export function hydrateSessionHistory(value: unknown): ChatMessage[] {
  if (!Array.isArray(value)) return [];
  const baseTime = Date.now();
  const supportedRoles = new Set<SessionHistoryItem["role"]>([
    "user",
    "assistant",
    "progress",
    "thinking",
    "tool_call",
    "tool_result",
  ]);

  return value.flatMap((raw, index) => {
    if (!raw || typeof raw !== "object") return [];
    const item = raw as Partial<SessionHistoryItem>;
    if (!item.role || !supportedRoles.has(item.role)) return [];
    const toolInput =
      item.tool_input && typeof item.tool_input === "object" && !Array.isArray(item.tool_input)
        ? (item.tool_input as Record<string, unknown>)
        : undefined;
    return [
      {
        id: nextMsgId(),
        role: item.role,
        content: typeof item.content === "string" ? item.content : "",
        toolName: typeof item.tool_name === "string" ? item.tool_name : undefined,
        toolInput,
        isError: Boolean(item.is_error),
        timestamp: baseTime + index,
        entryId: item.entry_id,
        callId: item.call_id,
        startedAt: item.started_at,
        durationMs: item.duration_ms,
        estimatedTokens: typeof item.estimated_tokens === "number" ? item.estimated_tokens : undefined,
        toolStatus: item.status,
        exitCode: item.exit_code,
        activityKind: item.activity_kind,
        retry: item.retry,
        verification: item.verification,
        task: item.task,
      } satisfies ChatMessage,
    ];
  });
}

export function restoreDraftWithPending(pendingInputs: QueuedInput[], draft: string): string {
  return [...pendingInputs.map((item) => item.display_content || item.content), ...(draft ? [draft] : [])].join(
    "\n\n",
  );
}

export function findLastIndex<T>(items: readonly T[], predicate: (item: T) => unknown): number {
  for (let index = items.length - 1; index >= 0; index--) {
    if (predicate(items[index])) return index;
  }
  return -1;
}

const isStreamingAssistant = (message: ChatMessage) => message.role === "assistant" && message.isStreaming;

function updateMessage(messages: ChatMessage[], index: number, patch: Partial<ChatMessage>): ChatMessage[] {
  if (index < 0) return messages;
  const next = messages.slice();
  next[index] = { ...messages[index], ...patch };
  return next;
}

export function applyMessageDelta(messages: ChatMessage[], text: string): ChatMessage[] {
  if (!text) return messages;
  const index = findLastIndex(messages, isStreamingAssistant);
  return index < 0 ? messages : updateMessage(messages, index, { content: messages[index].content + text });
}

export function applyMessageEnd(
  messages: ChatMessage[],
  data: { role?: string; is_error?: boolean; content?: string },
): ChatMessage[] {
  const index = findLastIndex(messages, isStreamingAssistant);
  if (index >= 0) {
    const streaming = messages[index];
    return updateMessage(messages, index, {
      role: data.role === "progress" ? "progress" : streaming.role,
      isStreaming: false,
      isError: Boolean(data.is_error),
      content: data.content || streaming.content,
    });
  }
  return data.content ? [...messages, {
    id: nextMsgId(),
    role: "assistant",
    content: data.content,
    isError: Boolean(data.is_error),
    timestamp: Date.now(),
  }] : messages;
}

function findStreamingThought(messages: ChatMessage[], id: string): number {
  return findLastIndex(messages, message => message.role === "thinking" && message.thinkingId === id && message.isStreaming);
}

export function applyThinkingDelta(messages: ChatMessage[], id: string, text: string): ChatMessage[] {
  if (!text) return messages;
  const index = findStreamingThought(messages, id);
  return index < 0 ? messages : updateMessage(messages, index, { content: messages[index].content + text });
}

export function applyThinkingEnd(
  messages: ChatMessage[],
  id: string,
  status: string,
  meta?: { durationMs?: number; estimatedTokens?: number },
): ChatMessage[] {
  const index = findStreamingThought(messages, id);
  if (index < 0) return messages;
  const current = messages[index];
  const durationMs = typeof meta?.durationMs === "number"
    ? meta.durationMs
    : current.startedAt ? Math.max(0, Date.now() - current.startedAt) : current.durationMs;
  return updateMessage(messages, index, {
    isStreaming: false,
    thinkingStatus: status === "cancelled" || status === "interrupted" ? status : "completed",
    ...(typeof durationMs === "number" ? { durationMs } : {}),
    ...(typeof meta?.estimatedTokens === "number" ? { estimatedTokens: meta.estimatedTokens } : {}),
  });
}

export function mergeQueuedInputs(
  state: Pick<SessionState, "messages" | "draft">,
  data: { delivered?: QueuedInput[]; returned?: QueuedInput[]; pending?: QueuedInput[] },
): Pick<SessionState, "pendingInputs" | "draft" | "messages"> {
  const delivered: QueuedInput[] = data.delivered || [];
  const returned: QueuedInput[] = data.returned || [];
  return {
    pendingInputs: data.pending || [],
    draft: returned.length ? restoreDraftWithPending(returned, state.draft) : state.draft,
    messages: delivered.length ? [
      ...state.messages,
      ...delivered.map((item) => ({
        id: item.id,
        role: "user" as const,
        content: item.display_content || item.content,
        timestamp: Date.now(),
      })),
    ] : state.messages,
  };
}

export function shouldApplyAgentSnapshot(
  previous: AgentSnapshot | null,
  snapshot: AgentSnapshot,
  activeSessionId: string | null,
): boolean {
  return !(
    snapshot.version !== 1 ||
    snapshot.session_id !== activeSessionId ||
    (previous && snapshot.sequence <= previous.sequence)
  );
}
