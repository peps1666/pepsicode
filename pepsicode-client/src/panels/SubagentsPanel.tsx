import { useEffect, useRef, useState, type FormEvent } from "react";
import { useSessionStore } from "../stores/session";
import type { AgentSnapshot, AgentStatus } from "../stores/sessionTypes";
import {
  formatAgentElapsed, formatAgentStage, isAgentActive, summarizeAgentAssignment,
} from "../conversation/subagentPresentation";
import { formatDuration, traceStatusLabels, type TraceStatus } from "../conversation/trajectory";
import { useAgentClock } from "../conversation/useAgentClock";
import styles from "./SubagentsPanel.module.css";

const NO_AGENTS: AgentStatus[] = [];
const tokenFormat = new Intl.NumberFormat("zh-CN");

const GROUPS = [
  { id: "waiting", label: "等你确认" },
  { id: "running", label: "正在跑" },
  { id: "attention", label: "异常与中断" },
  { id: "completed", label: "已完成" },
] as const;

type AgentGroup = (typeof GROUPS)[number]["id"];

function groupFor(agent: AgentStatus): AgentGroup {
  if (["failed", "reported_failed", "reported_blocked", "blocked", "timed_out", "cancelled",
    "reported_dropped", "budget_exhausted", "recovery_pending", "stale_result", "unknown"].includes(agent.stage)) {
    return "attention";
  }
  if (isAgentActive(agent) && (agent.stage === "waiting_approval" || agent.stage === "waiting_user"
    || agent.questions.some(question => question.actionable))) return "waiting";
  if (["completed", "verified", "pending_verification"].includes(agent.stage)) return "completed";
  return isAgentActive(agent) ? "running" : "attention";
}

function Status({ agent }: { agent: AgentStatus }) {
  return <span className={`${styles.status} ${styles[groupFor(agent)]}`}>
    <span className={styles.dot} aria-hidden="true" />{formatAgentStage(agent)}
  </span>;
}

function SubagentList({ live, pages, onLoadPage, onResetPages, onSelectTrace }: {
  live: AgentSnapshot | null;
  pages: AgentSnapshot[];
  onLoadPage: (page: AgentSnapshot) => void;
  onResetPages: () => void;
  onSelectTrace: (traceId: string) => void;
}) {
  const fetchAgents = useSessionStore(state => state.fetchAgents);
  const [paging, setPaging] = useState(false);
  const [error, setError] = useState("");
  const records = new Map((live?.records ?? NO_AGENTS).map(agent => [agent.trace_id, agent]));
  for (const page of pages) {
    for (const agent of page.records) if (!records.has(agent.trace_id)) records.set(agent.trace_id, agent);
  }
  const agents = [...records.values()];
  const groups: Record<AgentGroup, AgentStatus[]> = { waiting: [], running: [], attention: [], completed: [] };
  for (const agent of agents) groups[groupFor(agent)].push(agent);
  const activeCount = live?.active_count ?? groups.waiting.length + groups.running.length;
  const now = useAgentClock(activeCount > 0);
  const lastPage = pages.at(-1);
  const nextOffset = lastPage ? lastPage.next_offset : live?.next_offset ?? null;

  async function loadEarlier() {
    if (nextOffset === null || paging) return;
    setPaging(true);
    setError("");
    try {
      const page = await fetchAgents(nextOffset);
      if (page && page.session_id === live?.session_id) onLoadPage(page);
    } catch (error) {
      setError(String(error));
    } finally {
      setPaging(false);
    }
  }

  return <section className={styles.panel} aria-label="子 Agent 列表">
    <header className={styles.overview}>
      <strong>子 Agent</strong>
      <small>{activeCount} 执行中 · {live?.total ?? lastPage?.total ?? agents.length}{live?.total == null && lastPage?.total == null && nextOffset !== null ? "+" : ""} 条记录</small>
    </header>
    {live?.persistence_error && <p role="alert" className={styles.error}>追踪状态保存失败：{live.persistence_error}</p>}
    {error && <p role="alert" className={styles.error}>{error}</p>}
    {agents.length === 0 && <p className={styles.muted}>当前会话还没有子 Agent 执行记录。</p>}
    {GROUPS.map(({ id, label }) => groups[id].length > 0 && <section
      key={id} className={styles.group} aria-label={label}>
      <h3 className={styles.groupHeading}>{label}<span>{groups[id].length}</span></h3>
      {groups[id].map(agent => {
        const activity = agent.activities.at(-1);
        const question = agent.questions.find(item => item.actionable);
        const report = agent.report?.summary || agent.result_summary;
        const task = summarizeAgentAssignment(agent.task);
        const preview = id === "waiting"
          ? question?.question || activity?.summary || task
          : id === "attention" ? agent.end_reason || report || task
          : id === "completed" ? report || task
          : activity?.summary || task;
        return <button type="button" key={agent.trace_id}
          className={`${styles.card} ${id === "waiting" ? styles.waitingCard : ""}`}
          onClick={() => onSelectTrace(agent.trace_id)}>
          <span className={styles.cardHeading}><strong>{agent.name}</strong><Status agent={agent} /></span>
          <small className={styles.cardMeta}>
            {[agent.agent_type, formatAgentElapsed(agent, now), `${agent.tool_call_count ?? 0} 工具`,
              `${tokenFormat.format((agent.input_tokens ?? 0) + (agent.output_tokens ?? 0))} Token`].filter(Boolean).join(" · ")}
          </small>
          {preview && <span className={styles.clamp} title={preview}>{preview}</span>}
        </button>;
      })}
    </section>)}
    {(pages.length > 0 || nextOffset !== null) && <div className={styles.actions}>
      {nextOffset !== null && <button type="button" disabled={paging} onClick={() => void loadEarlier()}>加载更早的执行</button>}
      {pages.length > 0 && <button type="button" disabled={paging} onClick={onResetPages}>回到最新</button>}
    </div>}
  </section>;
}

function mergeAgent(live: AgentStatus | undefined, detail: AgentStatus | undefined, liveIsNewer: boolean): AgentStatus | undefined {
  if (!live || !detail || !liveIsNewer) return detail ?? live;
  const reportHistory = [...(detail.reports ?? (detail.report ? [detail.report] : []))];
  if (live.report && !reportHistory.some(report => report.id === live.report?.id)) reportHistory.push(live.report);
  return {
    ...detail,
    ...live,
    task: detail.task,
    report: live.report?.id === detail.report?.id ? detail.report : live.report,
    reports: reportHistory,
    activities: live.activities.map(activity => ({
      input_preview: detail.activities.find(item => item.id === activity.id)?.input_preview,
      ...activity,
    })),
  };
}

function SubagentDetails({ traceId, live, onBack, onLocateCall }: {
  traceId: string;
  live: AgentSnapshot | null;
  onBack: () => void;
  onLocateCall?: (callId: string) => void;
}) {
  const fetchAgents = useSessionStore(state => state.fetchAgents);
  const stopWorker = useSessionStore(state => state.stopWorker);
  const runTurn = useSessionStore(state => state.runTurn);
  const running = useSessionStore(state => state.isRunning);
  const canRun = useSessionStore(state => !state.modelUpdating && !state.permissionUpdating && !state.branchUpdating);
  const sessionId = useSessionStore(state => state.sessionId);
  const [detail, setDetail] = useState<AgentSnapshot | null>(null);
  const [requestedSequence, setRequestedSequence] = useState<number | null>(null);
  const [requesting, setRequesting] = useState(false);
  const pendingRequest = useRef(false);
  const [loadError, setLoadError] = useState("");
  const [actionError, setActionError] = useState("");
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const sequence = live?.sequence ?? -1;

  useEffect(() => {
    if (pendingRequest.current || requestedSequence === sequence || (detail && detail.sequence >= sequence)) return;
    pendingRequest.current = true;
    setRequestedSequence(sequence);
    setRequesting(true);
    setLoadError("");
    void fetchAgents(0, traceId).then(snapshot => {
      if (snapshot?.session_id === sessionId) setDetail(snapshot);
    }).catch(error => setLoadError(String(error))).finally(() => {
      pendingRequest.current = false;
      setRequesting(false);
    });
  }, [detail, fetchAgents, requestedSequence, requesting, sequence, sessionId, traceId]);

  const current = live?.records.find(agent => agent.trace_id === traceId);
  const record = detail?.records.find(agent => agent.trace_id === traceId);
  const agent = mergeAgent(current, record, sequence > (detail?.sequence ?? -1));
  const active = Boolean(agent && isAgentActive(agent));
  const now = useAgentClock(active);

  async function perform(key: string, operation: () => Promise<unknown>) {
    setActionError("");
    setBusyAction(key);
    try {
      await operation();
    } catch (error) {
      setActionError(String(error));
    } finally {
      setBusyAction(null);
    }
  }

  function reply(event: FormEvent<HTMLFormElement>, id: string) {
    event.preventDefault();
    const form = event.currentTarget;
    const answer = String(new FormData(form).get("reply") ?? "").trim();
    if (answer) void perform(id, async () => {
      await runTurn(answer, "steer", [id]);
      form.reset();
    });
  }

  const reports = agent?.reports ?? (agent?.report ? [agent.report] : []);
  return <section className={styles.panel} aria-label="子 Agent 实时详情">
    <button className={styles.back} type="button" onClick={onBack}>← 全部子 Agent</button>
    {loadError && <div className={styles.actions}><p role="alert" className={styles.error}>{loadError}</p>
      <button type="button" onClick={() => setRequestedSequence(null)}>重试加载</button></div>}
    {actionError && <p role="alert" className={styles.error}>{actionError}</p>}
    {!agent && !loadError && <p className={styles.muted}>{requesting || requestedSequence === null ? "正在加载执行详情…" : "当前会话中找不到这条执行记录。"}</p>}
    {agent && <>
      <header className={styles.detailHeading}>
        <div className={styles.cardHeading}><h2>{agent.name}</h2><Status agent={agent} /></div>
        <small className={styles.muted} title={agent.trace_id}>{agent.agent_type && `${agent.agent_type} · `}{agent.trace_id.slice(0, 8)}</small>
      </header>
      {groupFor(agent) === "waiting" && agent.stage === "waiting_approval" && <p className={styles.question}>
        此执行正在等待审批，请在主对话中处理。
      </p>}
      {agent.questions.some(question => question.actionable) && <section className={styles.section}>
        <h3>待回复问题</h3>
        {agent.questions.filter(question => question.actionable).map(question => <div key={question.id} className={styles.question}>
          <p>{question.question}</p>
          {canRun && (!running || agent.can_reply_running) && <form className={styles.reply} onSubmit={event => reply(event, question.id)}>
            <input name="reply" aria-label="回复子 Agent" required disabled={busyAction !== null} />
            <button type="submit" disabled={busyAction !== null}>回复</button>
          </form>}
        </div>)}
      </section>}
      <dl className={styles.metrics}>
        <div><dt>耗时</dt><dd>{formatAgentElapsed(agent, now)}</dd></div>
        <div><dt>工具调用</dt><dd>{agent.tool_call_count ?? 0}</dd></div>
        <div><dt>输入 / 输出 Token</dt><dd>{tokenFormat.format(agent.input_tokens ?? 0)} / {tokenFormat.format(agent.output_tokens ?? 0)}</dd></div>
        {agent.acceptance.total > 0 && <div><dt>父任务验收</dt><dd>{agent.acceptance.passed} / {agent.acceptance.total}</dd></div>}
      </dl>
      {((active && agent.can_stop) || (agent.parent_call_id && onLocateCall)) && <div className={styles.actions}>
        {active && agent.can_stop && <button type="button" disabled={busyAction !== null}
          onClick={() => void perform("stop", () => stopWorker(traceId))}>停止子 Agent</button>}
        {agent.parent_call_id && onLocateCall && <button type="button" onClick={() => onLocateCall(agent.parent_call_id!)}>定位发起步骤</button>}
      </div>}
      {agent.activities.length > 0 && <section className={styles.section}>
        <h3>当前实时活动</h3>
        {agent.activities.map(activity => <div className={styles.liveActivity} key={activity.id}>
          <small>{activity.kind === "approval" ? "审批" : activity.kind === "model" ? "模型" : activity.tool ?? activity.kind}</small>
          <p>{activity.summary}</p>
          {activity.input_preview && <pre>{activity.input_preview}</pre>}
        </div>)}
      </section>}
      {agent.task && <section className={styles.section}>
        {agent.task.length > 600 ? <details><summary>任务目标</summary><p className={styles.body}>{agent.task}</p></details>
          : <><h3>任务目标</h3><p className={styles.body}>{agent.task}</p></>}
      </section>}
      {agent.recent_tools.length > 0 && <section className={styles.section}>
        <h3>最近工具调用</h3>
        {agent.recent_tools.map(tool => <details className={styles.tool} key={tool.id}>
          <summary>{tool.summary}<small>{traceStatusLabels[tool.status as TraceStatus] ?? tool.status} · {formatDuration(tool.duration_ms)}</small></summary>
          {tool.input_preview && <pre aria-label="参数预览">{tool.input_preview}</pre>}
          {tool.output && <pre aria-label="工具输出">{tool.output}</pre>}
        </details>)}
      </section>}
      {(reports.length > 0 || agent.result_summary || agent.end_reason) && <section className={styles.section}>
        <h3>进度报告与结果</h3>
        {reports.map(report => <div className={styles.report} key={report.id}>
          <small>{report.status}{report.stale || agent.stale ? " · 旧版本" : ""}{report.revision != null ? ` · 修订 ${report.revision}` : ""}</small>
          <p className={styles.body}>{report.summary}</p>
        </div>)}
        {agent.result_summary && !reports.some(report => report.summary === agent.result_summary) && <p className={styles.body}>{agent.result_summary}</p>}
        {agent.end_reason && <p className={styles.muted}>结束原因 · {agent.end_reason}</p>}
      </section>}
    </>}
  </section>;
}

interface SubagentsPanelProps {
  selectedTraceId: string | null;
  onSelectTrace: (traceId: string | null) => void;
  onLocateCall?: (callId: string) => void;
}

export default function SubagentsPanel(props: SubagentsPanelProps) {
  const sessionId = useSessionStore(state => state.sessionId);
  return <SessionSubagents key={sessionId} {...props} sessionId={sessionId} />;
}

function SessionSubagents({ selectedTraceId, onSelectTrace, onLocateCall, sessionId }: SubagentsPanelProps & { sessionId: string | null }) {
  const snapshot = useSessionStore(state => state.agents);
  const [pages, setPages] = useState<AgentSnapshot[]>([]);
  const live = snapshot?.session_id === sessionId ? snapshot : null;
  return selectedTraceId
    ? <SubagentDetails key={selectedTraceId} traceId={selectedTraceId} live={live}
      onBack={() => onSelectTrace(null)} onLocateCall={onLocateCall} />
    : <SubagentList live={live} pages={pages}
      onSelectTrace={onSelectTrace} onResetPages={() => setPages([])}
      onLoadPage={page => setPages(current => [...current, page])} />;
}
