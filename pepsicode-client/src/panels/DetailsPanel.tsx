import { useEffect, useState } from "react";
import styles from "./DetailsPanel.module.css";
import PlanPanel from "./PlanPanel";
import HooksPanel from "./HooksPanel";
import CostPanel from "./CostPanel";
import SubagentsPanel from "./SubagentsPanel";
import { useSessionStore } from "../stores/session";
import { isAgentActive } from "../conversation/subagentPresentation";

export type DetailsTab = "agents" | "cost" | "plan" | "hooks";

const TABS: Array<{ id: DetailsTab; label: string }> = [
  { id: "agents", label: "子 Agent" },
  { id: "cost", label: "用量" },
  { id: "plan", label: "计划" },
  { id: "hooks", label: "Hooks" },
];

export default function DetailsPanel({ activeTab, onTabChange, selectedTraceId, onSelectTrace, onLocateCall, onClose, visible = true }: {
  activeTab?: DetailsTab;
  onTabChange?: (tab: DetailsTab) => void;
  selectedTraceId?: string | null;
  onSelectTrace?: (traceId: string | null) => void;
  onLocateCall?: (callId: string) => void;
  onClose?: () => void;
  visible?: boolean;
}) {
  const [tab, setTab] = useState<DetailsTab>("cost");
  const [traceId, setTraceId] = useState<string | null>(null);
  const currentTab = activeTab ?? tab;
  const agents = useSessionStore(state => state.agents);
  const sessionId = useSessionStore(state => state.sessionId);
  const activeCount = agents?.session_id === sessionId ? agents.active_count ?? agents.records.filter(isAgentActive).length : 0;
  useEffect(() => setTraceId(null), [sessionId]);

  return (
    <div className={styles.container}>
      <div className={styles.tabBar}>
        <div className={styles.tabs} role="group" aria-label="会话详情">
          {TABS.map((tab) => (
            <button
              key={tab.id}
              type="button"
              aria-pressed={currentTab === tab.id}
              className={`${styles.tab} ${currentTab === tab.id ? styles.active : ""}`}
              onClick={() => (onTabChange ?? setTab)(tab.id)}
            >
              {tab.label}
              {tab.id === "agents" && activeCount > 0 && <span className={styles.count} aria-label={`${activeCount} 个执行中`}>{activeCount}</span>}
            </button>
          ))}
        </div>
        {onClose && <button type="button" className={styles.close} aria-label="收起详情侧边栏"
          title="收起详情侧边栏" onClick={onClose}>×</button>}
      </div>
      <div className={styles.content}>
        {currentTab === "agents" && visible && <SubagentsPanel key={sessionId} selectedTraceId={selectedTraceId === undefined ? traceId : selectedTraceId}
          onSelectTrace={onSelectTrace ?? setTraceId} onLocateCall={onLocateCall} />}
        {currentTab === "cost" && <CostPanel />}
        {currentTab === "plan" && <PlanPanel />}
        {currentTab === "hooks" && <HooksPanel />}
      </div>
    </div>
  );
}
