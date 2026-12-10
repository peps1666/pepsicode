const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { createRequire } = require("node:module");
const ts = require("typescript");
const React = require("react");
const { create, act } = require("react-test-renderer");

const modules = new Map();
function load(file) {
  const filename = fs.existsSync(file + ".tsx") ? file + ".tsx" : file + ".ts";
  if (modules.has(filename)) return modules.get(filename);
  const localRequire = createRequire(filename);
  const exports = {};
  modules.set(filename, exports);
  const code = ts.transpileModule(fs.readFileSync(filename, "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  new Function("require", "exports", code)(id => {
    if (id.endsWith(".css")) return { default: new Proxy({}, { get: (_, key) => key }) };
    return id.startsWith(".") ? load(path.resolve(path.dirname(filename), id)) : localRequire(id);
  }, exports);
  return exports;
}

const src = file => load(path.resolve(__dirname, "../src", file));
const { findLinkedAgent, extractTraceIdFromToolResult, formatAgentStage, isAgentActive, summarizeAgentAssignment } =
  src("conversation/subagentPresentation");
const { useSessionStore } = src("stores/session");
const ToolActivityItem = src("conversation/ToolActivityItem").default;
const ThinkingGroup = src("conversation/ThinkingGroup").default;
const ExecutionTrace = src("conversation/ExecutionTrace").default;
const SubagentsPanel = src("panels/SubagentsPanel").default;
const DetailsPanel = src("panels/DetailsPanel").default;

const agent = {
  trace_id: "trace-alpha", parent_call_id: "call-alpha", parent_id: null, name: "Explore", agent_type: "explore",
  task: "检查侧边栏", stage: "running", status: "running", elapsed_seconds: 10, started_at: Date.now() / 1000 - 10,
  ended_at: null, historical: false, stale: false, can_stop: true, input_tokens: 1234, output_tokens: 56,
  activities: [{ id: "read", kind: "tool", tool: "read_file", summary: "Reading header" }],
  tool_call_count: 2, acceptance: { passed: 1, total: 2 }, report: null, questions: [], result_summary: "",
  end_reason: null, recent_tools: [{ id: "find", tool: "search_files", summary: "Found files", status: "completed",
    duration_ms: 40, input_preview: '{"pattern":"panel"}', output: "Found DetailsPanel.tsx" }],
};
const call = { id: "call", role: "tool_call", toolName: "task_dispatch", toolInput: { goal: "检查布局" }, content: "", callId: "call-alpha", timestamp: 0 };
const result = { id: "result", role: "tool_result", callId: "call-alpha", toolName: "task_dispatch", content: '{"trace_id":"trace-alpha"}', timestamp: 1 };
const snapshot = (sequence, records, session_id = "session-a") => ({
  version: 1, session_id, sequence, records, next_offset: null, persistence_error: null,
});
const renderText = renderer => JSON.stringify(renderer.toJSON());
const button = (renderer, label) => renderer.root.findAllByType("button").find(item => item.children.includes(label));

test("links only subagent calls, prioritizes call IDs, and reads old receipts", () => {
  const other = { ...agent, trace_id: "trace-beta", parent_call_id: null };
  const taskResult = { ...result, content: "Task finished\nTrace: trace-beta | parent task 1" };
  const retryResult = { ...result, content: '{"trace_id":"trace-beta","state":"queued"}' };
  assert.equal(findLinkedAgent([other, agent], call, retryResult), agent);
  assert.equal(findLinkedAgent([other, agent], { ...call, callId: "older", toolName: "task_retry" }, retryResult), other);
  assert.equal(findLinkedAgent([other, agent], { ...call, callId: undefined, toolName: "task" }, { ...taskResult, callId: undefined }), other);
  assert.equal(findLinkedAgent([agent], { ...call, toolName: "read_file" }, result), undefined);
  assert.equal(extractTraceIdFromToolResult("{malformed"), null);
  assert.equal(extractTraceIdFromToolResult('{"trace_id":123}'), null);
  assert.equal(formatAgentStage({ ...agent, stage: "waiting_approval" }), "等待审批");
  assert.equal(isAgentActive({ ...agent, stage: "recovery_pending" }), false);
  assert.equal(summarizeAgentAssignment("背景\n## 目标：检查布局\n限制"), "目标：检查布局");
});

test("dispatch card follows live Agent status and keeps the raw tool disclosure", () => {
  let renderer;
  const actions = [];
  const props = { activity: { message: call, result }, active: false, linkedAgent: agent,
    onInspectSubagent: id => actions.push(id) };
  act(() => { renderer = create(React.createElement(ToolActivityItem, props)); });
  assert.match(renderText(renderer), /运行中/);
  assert.match(renderText(renderer), /Reading header/);
  assert.match(renderText(renderer), /检查布局/);
  assert.match(renderer.root.findByType("details").props.className, /\bsubagent\b/);
  assert.equal(button(renderer, "侧边查看").props.className, "inspect");
  act(() => button(renderer, "侧边查看").props.onClick({
    stopPropagation: () => actions.push("stop propagation"), preventDefault: () => actions.push("prevent"),
  }));
  assert.deepEqual(actions, ["stop propagation", "prevent", "trace-alpha"]);
  assert.equal(renderer.root.findAllByType("pre").length, 0);
  act(() => renderer.root.findByType("details").props.onToggle({ currentTarget: { open: true } }));
  assert.equal(renderer.root.findAllByType("pre").length, 2);
  act(() => renderer.update(React.createElement(ToolActivityItem, {
    ...props, linkedAgent: { ...agent, stage: "waiting_approval", activities: [] },
  })));
  assert.match(renderText(renderer), /等待审批/);
  act(() => renderer.unmount());
});

test("subagent call stays accessible when the completed turn activity group collapses", () => {
  let renderer;
  const props = { messages: [call, result], autoExpanded: false, agents: [agent], onInspectSubagent() {} };
  act(() => { renderer = create(React.createElement(ThinkingGroup, props)); });
  assert.ok(button(renderer, "侧边查看"));
  assert.match(renderText(renderer), /Reading header/);
  act(() => renderer.unmount());
});

test("inspector loads complete details and refreshes them after live changes", async () => {
  let renderer;
  const fetched = [];
  const stopped = [];
  const located = [];
  const report = { id: "progress", status: "progress", summary: "已找到入口", submitted_at: 1 };
  const stateBefore = useSessionStore.getState();
  const props = { selectedTraceId: null, onSelectTrace: select, onLocateCall: id => located.push(id) };
  function select(id) {
    renderer.update(React.createElement(SubagentsPanel, { ...props, selectedTraceId: id }));
  }
  useSessionStore.setState({
    sessionId: "session-a", agents: snapshot(1, [agent]),
    fetchAgents: async (offset, id) => {
      fetched.push([offset, id]);
      const live = useSessionStore.getState().agents;
      const detail = { ...live.records[0], reports: [report],
        activities: live.records[0].activities.map(activity => ({ ...activity, input_preview: "full preview" })) };
      return { ...live, records: [detail] };
    },
    stopWorker: async id => { stopped.push(id); },
  });
  try {
    act(() => { renderer = create(React.createElement(SubagentsPanel, props)); });
    assert.match(renderer.root.findAllByType("small")[0].children.join(""), /1 执行中/);
    assert.match(renderText(renderer), /explore · \d+\.\d s · 2 工具 · 1,290 Token/);
    await act(async () => renderer.root.findByType("button").props.onClick());
    assert.deepEqual(fetched, [[0, "trace-alpha"]]);
    assert.match(renderText(renderer), /当前实时活动/);
    assert.match(renderText(renderer), /1,234/);
    assert.match(renderText(renderer), /full preview/);
    assert.match(renderText(renderer), /最近工具调用/);
    assert.match(renderText(renderer), /Found DetailsPanel.tsx/);
    assert.match(renderText(renderer), /已找到入口/);
    await act(async () => button(renderer, "停止子 Agent").props.onClick());
    act(() => button(renderer, "定位发起步骤").props.onClick());
    assert.deepEqual(stopped, ["trace-alpha"]);
    assert.deepEqual(located, ["call-alpha"]);
    await act(async () => useSessionStore.setState({ agents: snapshot(2, [{ ...agent, stage: "waiting_approval" }]) }));
    assert.deepEqual(fetched, [[0, "trace-alpha"], [0, "trace-alpha"]]);
    assert.match(renderText(renderer), /等待审批/);
    act(() => button(renderer, "← 全部子 Agent").props.onClick());
    assert.match(renderText(renderer), /子 Agent 列表/);
  } finally {
    if (renderer) act(() => renderer.unmount());
    useSessionStore.setState(stateBefore);
  }
});

test("inspector groups attention first, keeps failures distinct, and moves live records", () => {
  const before = useSessionStore.getState();
  let renderer;
  const selected = [];
  const record = (name, stage, patch = {}) => ({ ...agent, trace_id: name, name, stage, ...patch });
  const done = record("Done", "completed", { ended_at: 10, historical: true });
  const failed = record("Failed", "failed", { ended_at: 10, end_reason: "工具失败" });
  const waiting = record("Waiting", "waiting_approval");
  const running = record("Running", "running");
  const question = record("Question", "running", {
    questions: [{ id: "q", actionable: true, question: "是否继续？" }],
  });
  const old = record("Stale", "recovery_pending", {
    questions: [{ id: "old", actionable: true, question: "历史问题" }],
  });
  useSessionStore.setState({ sessionId: "session-a", agents: snapshot(1, [done, failed, running, waiting, question, old]) });
  try {
    act(() => { renderer = create(React.createElement(SubagentsPanel, {
      selectedTraceId: null, onSelectTrace: id => selected.push(id),
    })); });
    const groups = () => renderer.root.findAllByType("section").slice(1);
    assert.deepEqual(groups().map(section => section.props["aria-label"]),
      ["等你确认", "正在跑", "异常与中断", "已完成"]);
    assert.deepEqual(groups().map(section => section.findAllByType("span")
      .find(item => item.props.className?.startsWith("status ")).props.className),
      ["status waiting", "status running", "status attention", "status completed"]);
    assert.equal(groups()[0].findAllByType("button").length, 2);
    assert.equal(groups()[2].findAllByType("button").length, 2);
    assert.match(renderText(renderer), /是否继续？/);
    assert.match(renderText(renderer), /工具失败/);
    assert.doesNotMatch(renderText(renderer), /历史问题/);
    act(() => groups()[0].findAllByType("button")[0].props.onClick());
    assert.deepEqual(selected, ["Waiting"]);
    act(() => useSessionStore.setState({ agents: snapshot(2, [done, failed, running,
      { ...waiting, stage: "running" }, { ...question, questions: [] }]) }));
    assert.deepEqual(groups().map(section => section.props["aria-label"]), ["正在跑", "异常与中断", "已完成"]);
    assert.equal(groups()[0].findAllByType("button").length, 3);
  } finally {
    if (renderer) act(() => renderer.unmount());
    useSessionStore.setState(before);
  }
});

test("active card elapsed time ticks without a new snapshot", t => {
  const before = useSessionStore.getState();
  const now = Date.now();
  t.mock.timers.enable({ apis: ["Date", "setInterval"], now });
  let renderer;
  const frozen = { ...agent, trace_id: "completed", name: "Done", stage: "completed", ended_at: now / 1000 };
  useSessionStore.setState({
    sessionId: "session-a", agents: snapshot(1, [{ ...agent, started_at: now / 1000 - 10 }, frozen]),
  });
  try {
    act(() => { renderer = create(React.createElement(SubagentsPanel, {
      selectedTraceId: null, onSelectTrace() {},
    })); });
    const metadata = () => renderer.root.findAllByType("small").filter(item => item.props.className === "cardMeta")
      .map(item => item.children.join(""));
    assert.deepEqual(metadata(), ["explore · 10.0 s · 2 工具 · 1,290 Token", "explore · 10.0 s · 2 工具 · 1,290 Token"]);
    act(() => t.mock.timers.tick(1_000));
    assert.deepEqual(metadata(), ["explore · 11.0 s · 2 工具 · 1,290 Token", "explore · 10.0 s · 2 工具 · 1,290 Token"]);
  } finally {
    if (renderer) act(() => renderer.unmount());
    useSessionStore.setState(before);
  }
});

test("list pagination disables controls, deduplicates live records, and resets on session change", async () => {
  const before = useSessionStore.getState();
  const offsets = [];
  const live = { ...snapshot(1, [agent]), next_offset: 1 };
  const archived = { ...agent, name: "Older execution", trace_id: "older", stage: "completed", ended_at: 20 };
  let renderer;
  let finish;
  useSessionStore.setState({
    sessionId: "session-a", agents: live,
    fetchAgents: offset => {
      offsets.push(offset);
      return new Promise(resolve => { finish = resolve; });
    },
  });
  try {
    act(() => { renderer = create(React.createElement(SubagentsPanel, {
      selectedTraceId: null, onSelectTrace() {},
    })); });
    act(() => button(renderer, "加载更早的执行").props.onClick());
    assert.equal(button(renderer, "加载更早的执行").props.disabled, true);
    await act(async () => finish({ ...snapshot(1, [{ ...agent, name: "Stale duplicate" }, archived]), next_offset: 3 }));
    assert.match(renderText(renderer), /Older execution/);
    assert.doesNotMatch(renderText(renderer), /Stale duplicate/);
    act(() => button(renderer, "加载更早的执行").props.onClick());
    assert.equal(button(renderer, "回到最新").props.disabled, true);
    act(() => useSessionStore.setState({ sessionId: "session-b", agents: null }));
    await act(async () => finish(snapshot(2, [archived])));
    assert.match(renderText(renderer), /当前会话还没有子 Agent 执行记录/);
    assert.equal(button(renderer, "回到最新"), undefined);
    assert.deepEqual(offsets, [1, 3]);
  } finally {
    if (renderer) act(() => renderer.unmount());
    useSessionStore.setState(before);
  }
});

test("details tabs accept external navigation and agent badge uses the latest snapshot", () => {
  const stateBefore = useSessionStore.getState();
  const switched = [];
  let closed = 0;
  let renderer;
  useSessionStore.setState({ sessionId: "session-a", agents: snapshot(1, [agent]) });
  try {
    const props = { activeTab: "agents", selectedTraceId: null, onTabChange: tab => switched.push(tab) };
    act(() => { renderer = create(React.createElement(DetailsPanel, props)); });
    assert.equal(button(renderer, "子 Agent").props["aria-pressed"], true);
    assert.match(renderText(renderer), /1 个执行中/);
    assert.equal(button(renderer, "×"), undefined);
    act(() => button(renderer, "用量").props.onClick());
    assert.deepEqual(switched, ["cost"]);
    act(() => renderer.update(React.createElement(DetailsPanel, { ...props, activeTab: "cost", onClose: () => closed++ })));
    assert.equal(button(renderer, "用量").props["aria-pressed"], true);
    assert.doesNotMatch(renderText(renderer), /子 Agent 列表/);
    const close = button(renderer, "×");
    assert.equal(close.props["aria-label"], "收起详情侧边栏");
    act(() => close.props.onClick());
    assert.equal(closed, 1);
  } finally {
    if (renderer) act(() => renderer.unmount());
    useSessionStore.setState(stateBefore);
  }
});

test("a delayed detail response cannot enter a different session", async () => {
  const stateBefore = useSessionStore.getState();
  let renderer, finishFirst;
  const first = new Promise(resolve => { finishFirst = resolve; });
  const updated = { ...agent, name: "Current Agent", task: "Current assignment" };
  useSessionStore.setState({
    sessionId: "session-a", agents: snapshot(1, [agent]),
    fetchAgents: async () => useSessionStore.getState().sessionId === "session-a"
      ? first
      : snapshot(1, [updated], "session-b"),
  });
  try {
    act(() => {
      renderer = create(React.createElement(SubagentsPanel, { selectedTraceId: agent.trace_id, onSelectTrace() {} }));
    });
    await act(async () => useSessionStore.setState({ sessionId: "session-b", agents: snapshot(1, [updated], "session-b") }));
    await act(async () => finishFirst(snapshot(2, [{ ...agent, task: "Previous assignment" }])));
    assert.match(renderText(renderer), /Current assignment/);
    assert.doesNotMatch(renderText(renderer), /Previous assignment/);
  } finally {
    if (renderer) act(() => renderer.unmount());
    useSessionStore.setState(stateBefore);
  }
});

test("locating a dispatch selects the corresponding execution row", () => {
  let renderer;
  const other = { ...call, id: "unrelated", callId: "different", toolName: "read_file" };
  act(() => {
    renderer = create(React.createElement(ExecutionTrace, {
      messages: [call, result, other], running: false, verification: null, canContinue: true,
      onContinue() {}, focusedCall: { callId: "call-alpha" },
    }));
  });
  const selected = renderer.root.findAllByType("tr").filter(row => row.props["data-selected"]);
  assert.deepEqual(selected.map(row => row.props["data-call-id"]), ["call-alpha"]);
  act(() => renderer.unmount());
});
