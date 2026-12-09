import type { AgentStatus, ChatMessage } from "../stores/sessionTypes";
import { formatDuration } from "./trajectory";

export const AGENT_STAGE_LABELS: Record<string, string> = {
  queued: "排队中", stop_requested: "正在停止", starting: "正在启动",
  idle: "等待下一步", running: "运行中", completed: "已返回",
  waiting_user: "等待回复", awaiting_continuation: "等待继续", waiting_approval: "等待审批",
  pending_verification: "结果待核验", verified: "父任务验收通过",
  reported_blocked: "报告受阻", reported_failed: "报告失败", reported_dropped: "报告放弃",
  stale_result: "旧版本结果", recovery_pending: "中断待核对", unknown: "结果未知",
  cancelled: "已停止", timed_out: "超时", failed: "执行失败", blocked: "执行受阻",
  budget_exhausted: "达到执行限制",
};

export function isAgentActive(agent: AgentStatus): boolean {
  return !agent.historical && agent.ended_at == null && agent.stage !== "recovery_pending";
}

export function isSubagentToolName(name?: string): boolean {
  return name === "task" || name === "task_dispatch" || name === "task_retry";
}

export function extractTraceIdFromToolResult(output?: string): string | null {
  if (!output) return null;
  if (output.trimStart().startsWith("{")) {
    try {
      const traceId: unknown = JSON.parse(output)?.trace_id;
      return typeof traceId === "string" && traceId.trim() && traceId.length <= 64 ? traceId : null;
    } catch {
      return null;
    }
  }
  return /^Trace: ([\w-]{1,64})(?:[ \t]|$)/m.exec(output)?.[1] ?? null;
}

export function findLinkedAgent(agents: readonly AgentStatus[], message: ChatMessage, result?: ChatMessage): AgentStatus | undefined {
  if (!isSubagentToolName(message.toolName)) return undefined;
  const callId = message.callId || result?.callId;
  const byCall = callId && agents.find(agent => agent.parent_call_id === callId);
  if (byCall) return byCall;
  const traceId = extractTraceIdFromToolResult(result?.content ?? (message.role === "tool_result" ? message.content : undefined));
  return agents.find(agent => agent.trace_id === traceId);
}

export function formatAgentStage(agent: AgentStatus): string {
  if (["failed", "budget_exhausted"].includes(agent.stage) && agent.end_reason === "Reached the maximum tool step limit for this turn.") {
    return "达到轮数上限";
  }
  return AGENT_STAGE_LABELS[agent.stage] || agent.stage;
}

export function summarizeAgentAssignment(task: string): string {
  const lines = task.split(/\r?\n/).map(line => line.trim().replace(/^#+\s*/, ""));
  const goal = lines.find(line => /^(调查主题|调查目标|负责事项|目标[：:]|任务[：:])/.test(line));
  const text = (goal || task).replace(/\s+/g, " ").trim();
  return text.length <= 160 ? text : text.slice(0, 159) + "…";
}

export function formatAgentElapsed(agent: AgentStatus, now: number): string {
  const elapsed = isAgentActive(agent) && agent.started_at > 0
    ? Math.max(agent.elapsed_seconds, now / 1000 - agent.started_at)
    : agent.elapsed_seconds;
  return formatDuration(Math.floor(elapsed) * 1000);
}
