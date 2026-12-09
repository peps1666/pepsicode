const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const ts = require("typescript");

async function session() {
  const handlers = [];
  const calls = [];
  const policies = [];
  let enqueueError;
  let failTurn;
  let branchError;
  let approval;
  let agentSnapshot;
  const connection = {
    useConnectionStore: { getState: () => ({ ws: {} }) },
    onMessage: (handler) => {
      handlers.push(handler);
      return () => handlers.splice(handlers.indexOf(handler), 1);
    },
    sendRequest: async (_ws, method, params, options) => {
      calls.push({ method, params });
      policies.push({ method, options });
      if (method === "session/create") {
        if (branchError) throw branchError;
        return { session_id: params.cwd === "/another-project" ? "other" : "test", cwd: params.cwd || "/project" };
      }
      if (method === "commands/list") return { commands: [
        { name: "/review", usage: "/review [focus]", description: "Review changes", source: "project" },
      ], diagnostics: ["invalid command file"] };
      if (["turn/run", "turn/regenerate"].includes(method)) return new Promise((_resolve, reject) => { failTurn = reject; });
      if (method.startsWith("session/") && branchError) throw branchError;
      if (method === "session/resume") return {
        session_id: params.session_id, workspace: params.workspace, history: [],
      };
      if (method === "session/list" && params.workspace === "/another-project") return {
        sessions: [{ session_id: "other-chat", workspace: params.workspace }],
      };
      if (method === "turn/enqueue" && enqueueError) throw enqueueError;
      if (method === "turn/cancel") return { cancelled: true };
      if (method === "turn/dequeue") return { removed: true };
      if (method === "tool/approve" && approval) return approval();
      if (method === "agent/snapshot" && agentSnapshot) return agentSnapshot();
      return {};
    },
  };
  const storesDir = join(__dirname, "../src/stores");
  const loadStoreModule = (id) => {
    if (id === "./connection") return connection;
    if (id.startsWith("./")) {
      const target = join(storesDir, `${id.slice(2)}.ts`);
      const mod = {};
      const code = ts.transpileModule(readFileSync(target, "utf8"), {
        compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
      }).outputText;
      new Function("require", "exports", code)(loadStoreModule, mod);
      return mod;
    }
    return require(id);
  };
  const source = readFileSync(join(storesDir, "session.ts"), "utf8");
  const compiled = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  const result = {};
  new Function("require", "exports", compiled)(loadStoreModule, result);
  const store = result.useSessionStore;
  await store.getState().initialize();
  return {
    store, calls, policies,
    listenerCount: () => handlers.length,
    emit: (data) => handlers.forEach((handler) => handler({ kind: "event", event: "input/queue", data })),
    event: (event, data) => handlers.forEach((handler) => handler({ kind: "event", event, data })),
    rejectEnqueue: () => { enqueueError = new Error("task is finishing"); },
    disconnect: () => failTurn(new Error("WebSocket connection closed")),
    rejectBranch: () => { branchError = new Error("invalid branch"); },
    onApproval: (handler) => { approval = handler; },
    onAgentSnapshot: (handler) => { agentSnapshot = handler; },
  };
}

test("usage update preserves cache token counts and clears them when unavailable", async () => {
  const api = await session();
  api.event("usage/update", {cache_hit_percentage: 80, input_total: 100, cache_read: 80, cache_write: 0, cost_usd: null, context: null});
  assert.deepEqual(api.store.getState().latestUsage, {input_total: 100, cache_read: 80, cache_write: 0, cost_usd: null});
  api.event("usage/update", {cache_hit_percentage: null, input_total: null, context: null});
  assert.equal(api.store.getState().latestUsage, null);
});

test("Agent snapshots ignore duplicates and old sessions and request a fresh page after a gap", async () => {
  const api = await session();
  const view = (session_id, sequence, trace_id) => ({ version: 1, session_id, sequence, records: [{ trace_id }] });
  api.event("session/view", { session_id: "test", history: [], agents: view("test", 4, "first") });
  api.event("agent/update", view("test", 6, "latest"));
  api.event("agent/update", view("test", 6, "duplicate"));
  api.event("agent/update", view("test", 5, "late"));
  api.event("agent/update", view("other", 100, "unrelated"));
  assert.equal(api.store.getState().agents.records[0].trace_id, "latest");
  assert.deepEqual(api.calls.find(call => call.method === "agent/snapshot").params, { session_id: "test", offset: 0 });
  api.event("session/view", { session_id: "other", history: [], agents: view("other", 1, "other") });
  api.event("agent/update", view("test", 7, "old session"));
  assert.equal(api.store.getState().agents.records[0].trace_id, "other");
  await api.store.getState().runTurn("answer text", "steer", ["question-id"]);
  assert.deepEqual(api.calls.at(-1).params, { input: "answer text", answer_to: ["question-id"] });
});

test("Agent pages replace old records and share one gap request while a slow snapshot is pending", async () => {
  const api = await session();
  const view = (sequence, persistence_error = null) => ({
    version: 1, session_id: "test", sequence, persistence_error,
    records: Array.from({length: 20}, (_, i) => ({trace_id: `${sequence}-${i}`})),
  });
  let finish;
  api.onAgentSnapshot(() => new Promise(resolve => { finish = resolve; }));
  api.event("session/view", {session_id: "test", history: [], agents: view(1, "disk unavailable")});
  assert.equal(api.store.getState().agents.persistence_error, "disk unavailable");
  for (let i = 3; i < 1025; i += 2) api.event("agent/update", view(i));
  assert.equal(api.calls.filter(call => call.method === "agent/snapshot").length, 1);
  assert.equal(api.store.getState().agents.persistence_error, null);
  assert.deepEqual(api.store.getState().agents.records, view(1023).records);
  finish(view(3, "obsolete error"));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(api.store.getState().agents.sequence, 1023);
  assert.equal(api.store.getState().agents.persistence_error, null);
});

test("thinking streams independently, closes on cancellation, and survives history replacement", async () => {
  const api = await session();
  api.event("thinking/start", {id:"thought-1"});
  api.event("thinking/delta", {id:"thought-1",text:"先读取"});
  api.event("thinking/delta", {id:"stale",text:"must not appear"});
  api.event("thinking/delta", {id:"thought-1",text:"项目。"});
  api.event("thinking/end", {id:"thought-1",status:"completed"});
  api.event("message/start", {});
  api.event("message/delta", {text:"Answer"});
  api.event("message/end", {content:"Answer"});
  assert.deepEqual(api.store.getState().messages.map(m=>[m.role,m.content,m.isStreaming]), [["thinking","先读取项目。",false],["assistant","Answer",false]]);
  api.event("thinking/start", {id:"thought-2"});
  api.event("thinking/delta", {id:"thought-2",text:"Partial"});
  api.event("turn/end", {status:"cancelled"});
  assert.equal(api.store.getState().messages.at(-1).isStreaming,false);
  assert.equal(api.store.getState().messages.at(-1).thinkingStatus,"cancelled");
  api.event("session/view", {session_id:"test",history:[{role:"thinking",content:"先读取项目。"},{role:"assistant",content:"Answer"}]});
  assert.deepEqual(api.store.getState().messages.map(m=>[m.role,m.content]), [["thinking","先读取项目。"],["assistant","Answer"]]);
});

test("failed approval retains the request; late replies cannot erase a newer request", async () => {
  const api=await session(),request={prompt_id:"first",kind:"command",summary:"run",details:[],scope:"python",choices:[]};
  api.event("permission/request",request);
  api.onApproval(async()=>{throw new Error("offline");});
  await assert.rejects(api.store.getState().approvePermission("allow_once"),/offline/);
  assert.equal(api.store.getState().pendingPermission.prompt_id,"first");
  let finish;api.onApproval(()=>new Promise(resolve=>{finish=resolve;}));
  const pending=api.store.getState().approvePermission("allow_once");
  api.event("permission/request",{...request,prompt_id:"second"});
  finish({resolved:true});await pending;
  assert.equal(api.store.getState().pendingPermission.prompt_id,"second");
  api.onApproval(async()=>({resolved:true}));
  await api.store.getState().approvePermission("deny_once");
  assert.equal(api.store.getState().pendingPermission,null);
});

test("execution IDs, timing, retries and verification survive authoritative history replacement", async () => {
  const api = await session();
  api.event("tool/call", {tool:"read_file",input:{path:"a"},call_id:"actual",started_at:1000});
  api.event("tool/result", {tool:"read_file",output:"Failed",is_error:true,call_id:"actual",started_at:1000,duration_ms:42,status:"failed",exit_code:1});
  api.event("request/retry", {content:"Retry",retry:{attempt:1,limit:2,delay_ms:500,reason:"HTTP 503"}});
  assert.equal(api.store.getState().messages[1].durationMs,42);
  assert.equal(api.store.getState().messages[2].activityKind,"retry");
  const verification={status:"not_run",reason_code:"no_checks",reason:"No checks",ok:false};
  const task={id:"task",revision:2,objective:"Implement feature",status:"incomplete",criteria:[],evidence:[]};
  api.event("session/view", {session_id:"test",history:[
    {role:"tool_call",tool_name:"read_file",call_id:"actual",tool_input:{path:"a"}},
    {role:"tool_result",tool_name:"read_file",call_id:"actual",started_at:1000,duration_ms:42,status:"failed",exit_code:1,content:"Failed",is_error:true},
    {role:"progress",content:"Retry",activity_kind:"retry",retry:{attempt:1,limit:2,delay_ms:500,reason:"HTTP 503"}},
    {role:"assistant",content:"Answer",verification,task},
  ],task,pending_inputs:[{id:"restored",content:"next",mode:"follow_up"}]});
  const messages=api.store.getState().messages;
  assert.equal(messages[0].callId,messages[1].callId);
  assert.equal(messages[1].durationMs,42);
  assert.equal(messages[2].retry.attempt,1);
  assert.deepEqual(messages[3].verification,verification);
  assert.deepEqual(messages[3].task,task);
  assert.deepEqual(api.store.getState().task,task);
  assert.equal(api.store.getState().pendingInputs[0].id,"restored");
});

test("task completion cannot survive a new failed turn or a branch without its authority", async () => {
  const api = await session();
  const task={id:"first",revision:2,objective:"Implement feature",status:"complete",criteria:[],evidence:[]};
  api.event("session/view", {session_id:"test",history:[],task});
  await api.store.getState().runTurn("Implement another feature");
  assert.equal(api.store.getState().task,null);
  const failed={...task,id:"second",status:"budget_exhausted"};
  api.event("turn/end", {status:"error",error:"Budget exhausted",task:failed});
  assert.deepEqual(api.store.getState().task,failed);
  assert.equal(api.store.getState().isRunning,false);
  api.event("session/view", {session_id:"test",history:[]});
  assert.equal(api.store.getState().task,null);
});

test("resuming a conversation in another project sends its workspace and refreshes that project's list", async () => {
  const api = await session();
  await api.store.getState().resumeSession("other-chat", "/another-project");
  assert.deepEqual(api.calls.find((call) => call.method === "session/resume"), {
    method: "session/resume", params: { session_id: "other-chat", workspace: "/another-project" },
  });
  assert.equal(api.store.getState().cwd, "/another-project");
  assert.equal(api.store.getState().sessionId, "other-chat");
  assert.equal(api.store.getState().sessions[0].workspace, "/another-project");
});

test("a running turn blocks project switching", async () => {
  const api = await session();
  await api.store.getState().runTurn("working");
  await api.store.getState().resumeSession("other-chat", "/another-project");
  assert.equal(api.calls.some((call) => call.method === "session/resume"), false);
  assert.equal(api.store.getState().cwd, "/project");
});

test("switching projects only replaces session state after the server accepts the change", async () => {
  const api = await session();
  const task = { id: "current", revision: 1 };
  const verification = { status: "passed" };
  api.store.setState({ task, verification, isRunning: true });
  await api.store.getState().switchCwd("/another-project");
  assert.equal(api.calls.filter(call => call.method === "session/create").length, 1);
  assert.equal(api.store.getState().task, task);
  assert.equal(api.store.getState().verification, verification);

  api.store.setState({ isRunning: false });
  api.rejectBranch();
  await assert.rejects(api.store.getState().switchCwd("/another-project"), /invalid branch/);
  assert.equal(api.store.getState().cwd, "/project");
  assert.equal(api.store.getState().task, task);
  assert.equal(api.store.getState().verification, verification);
});

test("a new project session drops the previous agent snapshot, queue and usage", async () => {
  const api = await session();
  api.store.setState({
    agents: { session_id: "test", sequence: 8, records: [] },
    pendingInputs: [{ id: "old", content: "previous task", mode: "follow_up" }],
    latestUsage: { input_total: 200 },
  });
  await api.store.getState().switchCwd("/another-project");
  const state = api.store.getState();
  assert.equal(state.sessionId, "other");
  assert.equal(state.agents, null);
  assert.deepEqual(state.pendingInputs, []);
  assert.equal(state.latestUsage, null);
});

test("busy Worker replies retain the exact question and withdrawing approval is scoped", async () => {
  const api = await session();
  await api.store.getState().runTurn("Inspect the project");
  await api.store.getState().runTurn("Use settings.py", "steer", ["worker-question"]);
  assert.deepEqual(api.calls.at(-1), {
    method: "turn/enqueue",
    params: { input: "Use settings.py", mode: "steer", answer_to: ["worker-question"] },
  });
  api.event("permission/request", { prompt_id: "new-prompt" });
  api.event("permission/withdrawn", { prompt_id: "old-prompt" });
  assert.equal(api.store.getState().pendingPermission.prompt_id, "new-prompt");
  api.event("permission/withdrawn", { prompt_id: "new-prompt" });
  assert.equal(api.store.getState().pendingPermission, null);
});

test("busy sends use the input queue and enter the transcript only when delivered", async () => {
  const api = await session();
  await api.store.getState().runTurn("initial");
  assert.deepEqual(api.policies.at(-1), { method: "turn/run", options: { timeoutMs: null } });
  await api.store.getState().runTurn("next", "follow_up");
  assert.deepEqual(api.calls.at(-1), { method: "turn/enqueue", params: { input: "next", mode: "follow_up" } });
  assert.deepEqual(api.store.getState().messages.map((item) => item.content), ["initial"]);
  const item = { id: "queued", content: "next", mode: "follow_up" };
  api.emit({ pending: [item] });
  assert.equal(api.store.getState().pendingInputs.length, 1);
  api.emit({ pending: [], delivered: [item] });
  assert.deepEqual(api.store.getState().messages.map((item) => item.content), ["initial", "next"]);
});

test("cancelled or retrieved inputs return to the draft without erasing current edits", async () => {
  const api = await session();
  api.store.getState().setDraft("still editing");
  api.emit({ pending: [], returned: [
    { id: "1", content: "first", mode: "steer" },
    { id: "2", content: "second", mode: "follow_up" },
  ] });
  assert.equal(api.store.getState().draft, "first\n\nsecond\n\nstill editing");
  assert.equal(api.store.getState().messages.length, 0);
});

test("queue rejection preserves running state and does not invent a user message", async () => {
  const api = await session();
  await api.store.getState().runTurn("initial");
  api.rejectEnqueue();
  await assert.rejects(api.store.getState().runTurn("late"), /finishing/);
  assert.equal(api.store.getState().isRunning, true);
  assert.deepEqual(api.store.getState().messages.map((item) => item.content), ["initial"]);
});

test("stop waits for turn settlement and blocks further queue submissions", async () => {
  const api = await session();
  await api.store.getState().runTurn("initial");
  await api.store.getState().cancelTurn();
  assert.equal(api.store.getState().isRunning, true);
  assert.equal(api.store.getState().isStopping, true);
  await assert.rejects(api.store.getState().runTurn("too late"), /停止/);
  api.event("turn/end", { status: "cancelled" });
  assert.equal(api.store.getState().isRunning, false);
  assert.equal(api.store.getState().isStopping, false);
});

test("a dropped connection retains queued input and the current draft", async () => {
  const api = await session();
  await api.store.getState().runTurn("initial");
  api.event("thinking/start", {id:"disconnect-thought"});
  api.event("thinking/delta", {id:"disconnect-thought",text:"Partial"});
  api.emit({ pending: [{ id: "pending", content: "queued work", mode: "follow_up" }] });
  api.store.getState().setDraft("still editing");
  api.disconnect();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(api.store.getState().draft, "queued work\n\nstill editing");
  assert.deepEqual(api.store.getState().pendingInputs, []);
  assert.equal(api.store.getState().isRunning, false);
  assert.equal(api.store.getState().messages.find(m=>m.role==="thinking").thinkingStatus,"interrupted");
});

test("command discovery is available before typing and supports explicit refresh", async () => {
  const api = await session();
  assert.equal(api.store.getState().commands[0].name, "/review");
  assert.deepEqual(api.store.getState().commandDiagnostics, ["invalid command file"]);
  await api.store.getState().refreshCommands(true);
  assert.deepEqual(api.calls.at(-1), { method: "commands/list", params: { refresh: true } });
});

test("queued Markdown commands display and restore the original invocation", async () => {
  const api = await session();
  const command = { id: "cmd", content: "Review correctness and security.", mode: "follow_up", display_content: "/review security" };
  api.emit({ pending: [command] });
  api.emit({ pending: [], delivered: [command] });
  assert.equal(api.store.getState().messages.at(-1).content, "/review security");
  api.emit({ pending: [], returned: [command] });
  assert.equal(api.store.getState().draft, "/review security");
});

test("branch views replace the timeline and preserve the current draft", async () => {
  const api = await session();
  api.store.getState().setDraft("current edit");
  await api.store.getState().forkSession("user-entry");
  assert.deepEqual(api.calls.at(-1), { method: "session/fork", params: { entry_id: "user-entry" } });
  api.event("session/view", { session_id: "child", draft: "original question", history: [
    { role: "user", content: "/review", entry_id: "entry-one" },
    { role: "assistant", content: "earlier answer", entry_id: "entry-two" },
  ], tree: { nodes: [], leaf_id: "entry-two", parent_session_id: "test" } });
  assert.equal(api.store.getState().sessionId, "child");
  assert.deepEqual(api.store.getState().messages.map(item => item.entryId), ["entry-one", "entry-two"]);
  assert.equal(api.store.getState().draft, "original question\n\ncurrent edit");
  assert.equal(api.store.getState().tree.parent_session_id, "test");
  assert.equal(api.store.getState().branchUpdating, false);
});

test("invalid or busy branch requests leave the active timeline intact", async () => {
  const api = await session();
  api.rejectBranch();
  await assert.rejects(api.store.getState().checkoutEntry("missing"), /invalid branch/);
  assert.equal(api.store.getState().branchUpdating, false);
  assert.match(api.store.getState().branchError, /invalid branch/);
  await api.store.getState().runTurn("active task");
  const before = api.calls.length;
  await assert.rejects(api.store.getState().cloneSession(), /等待/);
  await assert.rejects(api.store.getState().regenerate("one"), /等待/);
  assert.equal(api.calls.length, before);
  assert.deepEqual(api.store.getState().messages.map(item => item.content), ["active task"]);
});

test("regeneration waits for authoritative history and restores queued drafts on disconnect", async () => {
  const api = await session();
  api.event("session/view", { session_id: "test", history: [{ role: "user", content: "original", entry_id: "one" }] });
  await api.store.getState().regenerate("one");
  assert.deepEqual(api.policies.at(-1), { method: "turn/regenerate", options: { timeoutMs: null } });
  assert.deepEqual(api.calls.at(-1), { method: "turn/regenerate", params: { entry_id: "one" } });
  assert.equal(api.store.getState().isRunning, true);
  assert.equal(api.store.getState().messages.length, 1);
  api.event("thinking/start", {id:"regeneration-thought"});
  api.event("thinking/delta", {id:"regeneration-thought",text:"Regenerated thought"});
  api.emit({ pending: [{ id: "pending", content: "next task", mode: "follow_up" }] });
  api.store.getState().setDraft("editing");
  api.disconnect();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(api.store.getState().draft, "next task\n\nediting");
  assert.equal(api.store.getState().isRunning, false);
  assert.deepEqual(api.store.getState().pendingInputs, []);
  assert.match(api.store.getState().branchError, /closed/);
  assert.equal(api.store.getState().messages.at(-1).isStreaming,false);
  assert.equal(api.store.getState().messages.at(-1).thinkingStatus,"interrupted");
});

test("reinitializing leaves one event subscriber", async () => {
  const api = await session();
  await Promise.all([api.store.getState().initialize(), api.store.getState().initialize()]);
  assert.equal(api.listenerCount(), 1);
  api.event("message/start", {});
  assert.equal(api.store.getState().messages.length, 1);
});

test("streaming deltas publish together and flush before message boundaries", async (t) => {
  const frames = new Map();
  let nextFrame = 0;
  globalThis.requestAnimationFrame = callback => { frames.set(++nextFrame, callback); return nextFrame; };
  globalThis.cancelAnimationFrame = id => frames.delete(id);
  t.after(() => {
    delete globalThis.requestAnimationFrame;
    delete globalThis.cancelAnimationFrame;
  });
  const api = await session();
  const contents = () => api.store.getState().messages.map(message => message.content);
  api.event("thinking/start", { id: "t" });
  api.event("thinking/delta", { id: "t", text: "A" });
  api.event("usage/update", { cache_hit_percentage: 25 });
  api.event("thinking/delta", { id: "t", text: "B" });
  assert.deepEqual(contents(), [""]);
  assert.equal(frames.size, 1);
  for (const [id, callback] of frames) { frames.delete(id); callback(); }
  assert.deepEqual(contents(), ["AB"]);
  api.event("thinking/delta", { id: "t", text: "C" });
  api.event("thinking/end", { id: "t" });
  api.event("message/start", {});
  api.event("message/delta", { text: "answer" });
  api.event("tool/call", { tool: "read" });
  api.event("message/delta", { text: " continued" });
  api.event("message/end", {});
  assert.deepEqual(contents(), ["ABC", "answer continued", ""]);
  assert.equal(frames.size, 0);
  const messages = api.store.getState().messages;
  api.event("thinking/end", { id: "missing" });
  api.event("message/end", {});
  api.emit({ pending: [] });
  api.event("turn/end", { status: "completed" });
  assert.equal(api.store.getState().messages, messages);
});
