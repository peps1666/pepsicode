import { memo, useId, useState } from "react";
import type { ToolActivity } from "./toolActivity";
import { describeTool } from "./toolActivity";
import styles from "./ToolActivityItem.module.css";
import ModelThinking from "./ModelThinking";
import type { AgentStatus } from "../stores/sessionTypes";
import { extractTraceIdFromToolResult, formatAgentElapsed, formatAgentStage, isAgentActive, isSubagentToolName } from "./subagentPresentation";
import { useAgentClock } from "./useAgentClock";

function ToolIcon({ name }: { name: string }) {
  const path = name === "run_command"
    ? <><path d="m4 5 4 3-4 3" /><path d="M10 12h3" /></>
    : /search|grep|glob/.test(name)
      ? <><circle cx="7" cy="7" r="4" /><path d="m10 10 3 3" /></>
      : /file|tree/.test(name)
        ? <><path d="M9 2H4v12h8V5Z" /><path d="M9 2v4h3M6 9h4M6 11h3" /></>
        : <><path d="m6 4-4 4 4 4m4-8 4 4-4 4" /></>;
  return <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{path}</svg>;
}

export default memo(function ToolActivityItem({ activity, active, linkedAgent, onInspectSubagent }: {
  activity: ToolActivity;
  active: boolean;
  linkedAgent?: AgentStatus;
  onInspectSubagent?: (traceId?: string | null) => void;
}) {
  const detailsId = useId();
  const { message } = activity;
  const [expanded, setExpanded] = useState(Boolean(activity.result?.isError || message.isError));
  const agentActive = Boolean(linkedAgent && isAgentActive(linkedAgent));
  const now = useAgentClock(agentActive);
  if (message.role === "thinking") return <ModelThinking message={message} />;
  if (message.role === "progress") {
    return <p className={styles.progress}>{message.content}</p>;
  }

  const result = activity.result || (message.role === "tool_result" ? message : undefined);
  const failed = Boolean(result?.isError);
  const running = !result && active;
  const subagent = isSubagentToolName(message.toolName);
  const status = linkedAgent ? formatAgentStage(linkedAgent) : failed ? "失败" : result ? "完成" : running ? "运行中" : "已停止";
  const currentActivity = linkedAgent?.activities.at(-1)?.summary;
  const { label, target } = describeTool(message);
  const input = expanded && message.toolInput ? JSON.stringify(message.toolInput, null, 2) : "";
  const output = result ? result.content || "没有返回输出。" : running ? "等待结果…" : "没有收到结果。";

  return (
    <details className={`${styles.activity} ${subagent ? styles.subagent : ""} ${failed ? styles.failed : ""}`} open={failed || undefined} onToggle={event => setExpanded(event.currentTarget.open)}>
      <summary className={styles.activityHeader} aria-controls={detailsId}>
        <span className={styles.activityIcon}><ToolIcon name={message.toolName || ""} /></span>
        <span className={styles.label}>{label}</span>
        {currentActivity ? <span className={styles.agentActivity}>
          {target && <span className={styles.target} title={target}>{target}</span>}
          <span className={styles.target} title={currentActivity}>{currentActivity}</span>
        </span> : target && <span className={styles.target} title={target}>{target}</span>}
        <span className={`${styles.status} ${running || agentActive ? styles.running : ""}`}>
          {running || agentActive ? <span className={styles.spinner} aria-hidden="true" /> : result && !linkedAgent ? <span aria-hidden="true">{failed ? "!" : "✓"}</span> : null}
          {status}{linkedAgent && <small className={styles.agentMetrics}> · {linkedAgent.tool_call_count ?? 0} 工具 · {formatAgentElapsed(linkedAgent, now)}</small>}
        </span>
        {subagent && onInspectSubagent && <button type="button" className={styles.inspect} onClick={event => {
          event.stopPropagation();
          event.preventDefault();
          onInspectSubagent(linkedAgent?.trace_id ?? extractTraceIdFromToolResult(result?.content));
        }}>侧边查看</button>}
        <svg className={styles.chevron} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" aria-hidden="true"><path d="m6 4 4 4-4 4" /></svg>
      </summary>
      <div className={styles.detailsBlock} id={detailsId} hidden={!expanded}>
        {expanded && <>
          <div className={styles.detailsHeading}>{message.toolName || "tool"}</div>
          {input && <><div className={styles.detailsLabel}>参数</div><pre className={styles.detailsContent}>{input}</pre></>}
          <div className={styles.detailsLabel}>{failed ? "错误输出" : "输出"}</div>
          <pre className={`${styles.detailsContent} ${failed ? styles.errorOutput : ""}`}>{output}</pre>
        </>}
      </div>
    </details>
  );
}, (previous, next) =>
  previous.active === next.active &&
  previous.linkedAgent === next.linkedAgent &&
  previous.onInspectSubagent === next.onInspectSubagent &&
  previous.activity.message === next.activity.message &&
  previous.activity.result === next.activity.result,
);
