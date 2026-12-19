import { useEffect, useMemo, useRef, useState } from "react";
import type { ChatMessage } from "../stores/session";
import { useAgentClock } from "./useAgentClock";
import {
  estimateTokens,
  formatThinkingMetrics,
  formatTokenCount,
  splitThinkingStages,
} from "./thinkingStats";
import styles from "./ModelThinking.module.css";

export default function ModelThinking({ message }: { message: ChatMessage }) {
  const streaming = Boolean(message.isStreaming);
  const [expanded, setExpanded] = useState(streaming);
  const userToggledOuter = useRef(false);
  const wasStreaming = useRef(streaming);
  const [expandedStages, setExpandedStages] = useState<Set<number>>(() => new Set());
  const now = useAgentClock(streaming, 500);
  const effectiveNow = streaming ? Math.max(now, Date.now()) : now;

  useEffect(() => {
    if (userToggledOuter.current) {
      wasStreaming.current = streaming;
      return;
    }
    if (streaming) {
      setExpanded(true);
    } else if (wasStreaming.current) {
      setExpanded(false);
    }
    wasStreaming.current = streaming;
  }, [streaming]);

  const tokens = message.estimatedTokens ?? estimateTokens(message.content || "");
  const elapsedSeconds = typeof message.durationMs === "number"
    ? message.durationMs / 1000
    : streaming && message.startedAt
      ? Math.max(0, (effectiveNow - message.startedAt) / 1000)
      : null;

  const metrics = formatThinkingMetrics({ tokens, elapsedSeconds, estimated: true });
  const status = streaming ? "思考中…" : message.thinkingStatus === "cancelled" ? "已停止" : message.thinkingStatus === "interrupted" ? "已中断" : "已结束";

  const stages = useMemo(
    () => splitThinkingStages(message.content || "", { maxTitleChars: 72 }),
    [message.content],
  );

  const toggleStage = (index: number) => {
    setExpandedStages((prev) => {
      const next = new Set(prev);
      if (next.has(index)) next.delete(index);
      else next.add(index);
      return next;
    });
  };

  const stateAttr = !expanded ? "collapsed" : expandedStages.size > 0 ? "stage-open" : "stages";

  return (
    <div className={styles.wrapper} data-model-thinking-state={stateAttr}>
      <details
        className={styles.thinking}
        open={expanded}
        onToggle={event => setExpanded(event.currentTarget.open)}
        data-model-thinking
      >
        <summary onClick={() => { userToggledOuter.current = true; }}>
          <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.3" aria-hidden="true">
            <path d="m6 4 4 4-4 4" />
          </svg>
          <span className={styles.label}>模型思考</span>
          <span className={`${styles.status} ${streaming ? styles.statusRunning : ""}`}>
            {streaming && <span className={styles.spinner} aria-hidden="true" />}
            {status}
          </span>
          {stages.length > 1 && <span className={styles.stageCount}>{`${stages.length} 个阶段`}</span>}
          {metrics && <small className={styles.metrics}>{metrics}</small>}
        </summary>
        <div className={styles.stageContainer} data-thinking-stages>
          {stages.length === 0 ? (
            <div className={styles.empty}>{streaming ? "正在整理思路…" : "无思考内容"}</div>
          ) : (
            <ul className={styles.stageList}>
              {stages.map((stage) => {
                const hasBody = Boolean(stage.content);
                const isOpen = hasBody && expandedStages.has(stage.index);
                const isLiveCurrent = streaming && stage.index === stages.length - 1;
                return (
                  <li
                    key={stage.index}
                    className={styles.stageItem}
                    data-thinking-stage={stage.index}
                    data-stage-expanded={isOpen ? "true" : "false"}
                  >
                    {hasBody ? (
                      <>
                        <button
                          type="button"
                          className={`${styles.stageHeader} ${isOpen ? styles.stageHeaderOpen : ""}`}
                          aria-expanded={isOpen}
                          onClick={() => toggleStage(stage.index)}
                        >
                          <svg
                            className={`${styles.stageChevron} ${isOpen ? styles.stageChevronOpen : ""}`}
                            viewBox="0 0 16 16"
                            fill="none"
                            stroke="currentColor"
                            strokeWidth="1.4"
                            aria-hidden="true"
                          >
                            <path d="m6 4 4 4-4 4" />
                          </svg>
                          {isLiveCurrent && <span className={styles.liveDot} aria-hidden="true" />}
                          <span className={styles.stageTitle}>{stage.title}</span>
                          <span className={styles.stageMeta}>{formatTokenCount(stage.tokens, true)}</span>
                        </button>
                        {isOpen && (
                          <div className={styles.stageContent} data-stage-content>
                            {stage.content}
                          </div>
                        )}
                      </>
                    ) : (
                      <div className={styles.stageStatic}>
                        <span className={`${styles.stageBullet} ${isLiveCurrent ? styles.liveDot : ""}`} aria-hidden="true" />
                        <span className={styles.stageTitle}>{stage.title}</span>
                      </div>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      </details>
    </div>
  );
}
