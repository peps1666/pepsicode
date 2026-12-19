import { memo, useEffect, useId, useMemo, useRef, useState } from "react";
import type { ChatMessage } from "../stores/session";
import type { AgentStatus } from "../stores/sessionTypes";
import ToolActivityItem from "./ToolActivityItem";
import { buildToolActivities } from "./toolActivity";
import styles from "./ThinkingGroup.module.css";
import { findLinkedAgent, isSubagentToolName } from "./subagentPresentation";
import { useAgentClock } from "./useAgentClock";
import { estimateTokens, formatThinkingMetrics } from "./thinkingStats";

export function isThinkingMessage(message: ChatMessage): boolean {
  return message.role === "thinking" || message.role === "progress" || message.role === "tool_call" || message.role === "tool_result";
}

interface ThinkingGroupProps {
  messages: ChatMessage[];
  autoExpanded: boolean;
  onViewTrace?: () => void;
  agents?: readonly AgentStatus[];
  onInspectSubagent?: (traceId?: string | null) => void;
}

export default memo(function ThinkingGroup({ messages, autoExpanded, onViewTrace, agents = [], onInspectSubagent }: ThinkingGroupProps) {
  const failures = messages.filter((message) => message.role === "tool_result" && message.isError).length;
  const [expanded, setExpanded] = useState(autoExpanded);
  const wasAutoExpanded = useRef(autoExpanded);
  const userToggled = useRef(false);
  const contentId = useId();

  const thinkingMessages = useMemo(
    () => messages.filter((message) => message.role === "thinking"),
    [messages],
  );
  const hasStreamingThinking = thinkingMessages.some((message) => message.isStreaming);
  const showHeaderMetrics = thinkingMessages.length > 0 && (!expanded || thinkingMessages.length > 1);
  const now = useAgentClock(showHeaderMetrics && hasStreamingThinking, 500);
  const effectiveNow = hasStreamingThinking ? Math.max(now, Date.now()) : now;

  const thinkingMetrics = useMemo(() => {
    if (!showHeaderMetrics) return "";
    let totalTokens = 0;
    let totalSeconds = 0;
    let allTimed = true;
    for (const msg of thinkingMessages) {
      totalTokens += msg.estimatedTokens ?? estimateTokens(msg.content || "");
      if (typeof msg.durationMs === "number") {
        totalSeconds += msg.durationMs / 1000;
      } else if (msg.isStreaming && msg.startedAt) {
        totalSeconds += Math.max(0, (effectiveNow - msg.startedAt) / 1000);
      } else {
        allTimed = false;
      }
    }
    return formatThinkingMetrics({
      tokens: totalTokens,
      elapsedSeconds: allTimed && totalSeconds > 0 ? totalSeconds : null,
      estimated: true,
    });
  }, [showHeaderMetrics, thinkingMessages, effectiveNow]);

  const activities = useMemo(() => {
    if (expanded) return buildToolActivities(messages);
    if (!onInspectSubagent) return [];
    return buildToolActivities(messages.filter(message => isSubagentToolName(message.toolName)));
  }, [expanded, messages, onInspectSubagent]);

  useEffect(() => {
    if (userToggled.current) {
      wasAutoExpanded.current = autoExpanded;
      return;
    }
    if (autoExpanded) {
      setExpanded(true);
    } else if (wasAutoExpanded.current) {
      setExpanded(false);
    }
    wasAutoExpanded.current = autoExpanded;
  }, [autoExpanded, failures]);

  const toolCalls = messages.filter((message) => message.role === "tool_call").length;
  const summary = [
    thinkingMessages.length > 0 ? "含模型思考" : null,
    toolCalls > 0 ? `${toolCalls} 个工具` : null,
    failures > 0 ? `${failures} 个失败` : null,
  ].filter(Boolean).join(" · ");

  return (
    <section className={styles.container}>
      <div className={styles.headingRow}>
        <button
          type="button"
          className={styles.header}
          onClick={() => {
            userToggled.current = true;
            setExpanded((value) => !value);
          }}
          aria-expanded={expanded}
          aria-controls={contentId}
        >
          <span className={`${styles.indicator} ${autoExpanded ? styles.indicatorActive : ""}`} />
          <span className={styles.title}>{autoExpanded ? "执行中…" : "执行过程"}</span>
          {summary && <span className={`${styles.summary} ${failures ? styles.hasFailures : ""}`}>{summary}</span>}
          {thinkingMetrics && (
            <>
              {summary && <span className={styles.sep} aria-hidden="true">·</span>}
              <span className={styles.metrics}>{thinkingMetrics}</span>
            </>
          )}
          <svg className={`${styles.chevron} ${expanded ? styles.chevronOpen : ""}`} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" aria-hidden="true"><path d="m6 4 4 4-4 4" /></svg>
        </button>
        {onViewTrace && <button type="button" className={styles.traceLink} onClick={onViewTrace}>查看轨迹</button>}
      </div>
      {activities.length > 0 && (
        <div className={styles.content} id={contentId}>
          {activities.map((activity) => (
            <ToolActivityItem
              key={activity.message.id}
              activity={activity}
              active={autoExpanded}
              linkedAgent={findLinkedAgent(agents, activity.message, activity.result)}
              onInspectSubagent={onInspectSubagent}
            />
          ))}
        </div>
      )}
    </section>
  );
}, (previous, next) =>
  previous.autoExpanded === next.autoExpanded &&
  previous.onViewTrace === next.onViewTrace &&
  previous.onInspectSubagent === next.onInspectSubagent &&
  previous.agents === next.agents &&
  previous.messages.length === next.messages.length &&
  previous.messages.every((message, index) => message === next.messages[index]),
);
