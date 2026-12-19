const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { createRequire } = require("node:module");
const ts = require("typescript");
const React = require("react");
const { create, act } = require("react-test-renderer");
function load(file) {
  const filename = fs.existsSync(file + ".tsx") ? file + ".tsx" : file + ".ts";
  const code = ts.transpileModule(fs.readFileSync(filename, "utf8"), {compilerOptions:{module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.ReactJSX,target:ts.ScriptTarget.ES2022,esModuleInterop:true}}).outputText;
  const result = {}, external = createRequire(filename);
  new Function("require","exports",code)(id => id.endsWith(".css") ? {default:{}} : id.startsWith(".") ? load(path.resolve(path.dirname(filename),id)) : external(id),result);
  return result;
}
const ThinkingGroup=load(path.resolve(__dirname,"../src/conversation/ThinkingGroup")).default;
const ExecutionTrace=load(path.resolve(__dirname,"../src/conversation/ExecutionTrace")).default;
const messages=[{id:"call",role:"tool_call",content:"",callId:"failed",toolName:"read_file",toolInput:{path:"missing"},timestamp:0},{id:"result",role:"tool_result",content:"File missing",callId:"failed",toolName:"read_file",isError:true,durationMs:2,timestamp:0}];

test("provider thinking is labeled and can be expanded independently from tool activity", () => {
  let renderer;
  act(()=>{renderer=create(React.createElement(ThinkingGroup,{messages:[{id:"thought",role:"thinking",content:"先检查目录，再读取说明。",timestamp:0}],autoExpanded:false}));});
  act(()=>renderer.root.findAllByType("button")[0].props.onClick());
  assert.ok(JSON.stringify(renderer.toJSON()).includes("模型思考"));
  assert.ok(JSON.stringify(renderer.toJSON()).includes("先检查目录，再读取说明。"));
  assert.equal(renderer.root.findAllByType("details").length,1);
  act(()=>renderer.unmount());
});

test("completed chat keeps an error summary and trace entry without expanding all error output", () => {
  let renderer, opened=0;
  act(()=>{renderer=create(React.createElement(ThinkingGroup,{messages,autoExpanded:false,onViewTrace:()=>opened++}));});
  assert.equal(renderer.root.findAllByType("details").length,0);
  assert.ok(JSON.stringify(renderer.toJSON()).includes("1 个失败"));
  act(()=>renderer.root.findAllByType("button").find(button=>button.children.includes("查看轨迹")).props.onClick());
  assert.equal(opened,1);
  act(()=>renderer.root.findAllByType("button")[0].props.onClick());
  assert.equal(renderer.root.findAllByType("details").length,1);
  act(()=>renderer.unmount());
});

test("trajectory inspector continues from the selected error and disables continuation while running", () => {
  let renderer, continued;
  const props={messages,running:false,verification:null,canContinue:true,onContinue:row=>{continued=row;}};
  act(()=>{renderer=create(React.createElement(ExecutionTrace,props));});
  const button=()=>renderer.root.findAllByType("button").find(item=>item.children.includes("继续处理"));
  act(()=>button().props.onClick());
  assert.equal(continued.callId,"failed");
  assert.equal(continued.output,"File missing");
  act(()=>renderer.update(React.createElement(ExecutionTrace,{...props,running:true,canContinue:false})));
  assert.equal(button().props.disabled,true);
  act(()=>renderer.unmount());
});


test("tool details serialize input and mount output only while open", () => {
  const ToolActivityItem = load(path.resolve(__dirname, "../src/conversation/ToolActivityItem")).default;
  let serializationCount = 0;
  const toolInput = { toJSON() { serializationCount++; return { path: "example.txt" }; } };
  const message = { id: "call", role: "tool_call", toolName: "read_file", toolInput, content: "", timestamp: 0 };
  const result = { id: "result", role: "tool_result", content: "file content", timestamp: 1 };
  let renderer;
  act(() => { renderer = create(React.createElement(ToolActivityItem, { activity: { message, result }, active: false })); });
  const toggle = open => act(() => renderer.root.findByType("details").props.onToggle({ currentTarget: { open } }));
  assert.equal(serializationCount, 0);
  assert.equal(renderer.root.findAllByType("pre").length, 0);
  toggle(true);
  assert.equal(serializationCount, 1);
  assert.equal(renderer.root.findAllByType("pre").length, 2);
  toggle(false);
  assert.equal(serializationCount, 1);
  assert.equal(renderer.root.findAllByType("pre").length, 0);
  act(() => renderer.unmount());
});

test("model thinking shows only stage summaries by default while streaming and expands individual stages on click", () => {
  const ModelThinking = load(path.resolve(__dirname, "../src/conversation/ModelThinking")).default;
  const content = [
    "### 1. 检查布局",
    "stage 1 raw detail line",
    "",
    "**2. 优化分段交互**",
    "stage 2 raw detail line",
  ].join("\n");
  let renderer;
  try {
    act(() => {
      renderer = create(React.createElement(ModelThinking, {
        message: { id: "t1", role: "thinking", content, isStreaming: true, startedAt: Date.now() - 4000, timestamp: 0 },
      }));
    });
    const liveJson = JSON.stringify(renderer.toJSON());
    assert.ok(liveJson.includes("data-thinking-stages"), liveJson);
    assert.ok(liveJson.includes("1. 检查布局"), liveJson);
    assert.ok(liveJson.includes("2. 优化分段交互"), liveJson);
    assert.ok(!liveJson.includes("stage 1 raw detail line"), liveJson);
    assert.ok(!liveJson.includes("stage 2 raw detail line"), liveJson);
    assert.ok(!liveJson.includes("data-stage-content"), liveJson);

    // Click stage 2: only stage 2 expands while stage 1 remains collapsed.
    const stageButtons = renderer.root.findAllByType("button");
    assert.equal(stageButtons.length, 2);
    act(() => stageButtons[1].props.onClick());
    const stage2OpenJson = JSON.stringify(renderer.toJSON());
    assert.ok(stage2OpenJson.includes("stage 2 raw detail line"), stage2OpenJson);
    assert.ok(!stage2OpenJson.includes("stage 1 raw detail line"), stage2OpenJson);

    // Click stage 2 again to collapse it.
    act(() => stageButtons[1].props.onClick());
    assert.ok(!JSON.stringify(renderer.toJSON()).includes("stage 2 raw detail line"));

    // When streaming completes, outer details folds automatically and displays final metrics.
    act(() => renderer.update(React.createElement(ModelThinking, {
      message: { id: "t1", role: "thinking", content, isStreaming: false, durationMs: 4000, estimatedTokens: 200, timestamp: 0 },
    })));
    const doneJson = JSON.stringify(renderer.toJSON());
    assert.ok(doneJson.includes('"data-model-thinking-state":"collapsed"'), doneJson);
    assert.ok(doneJson.includes("4.0s"), doneJson);
    assert.ok(doneJson.includes("~200 tok"), doneJson);
    assert.ok(doneJson.includes("50 tok/s"), doneJson);

    // Re-opening ModelThinking after completion shows stage summaries only (not all stage contents).
    act(() => renderer.root.findByType("details").props.onToggle({ currentTarget: { open: true } }));
    const reopenedJson = JSON.stringify(renderer.toJSON());
    assert.ok(reopenedJson.includes("1. 检查布局"), reopenedJson);
    assert.ok(reopenedJson.includes("2. 优化分段交互"), reopenedJson);
    assert.ok(!reopenedJson.includes("stage 1 raw detail line"), reopenedJson);
    assert.ok(!reopenedJson.includes("stage 2 raw detail line"), reopenedJson);

    // Clicking stage 1 reveals only stage 1.
    act(() => renderer.root.findAllByType("button")[0].props.onClick());
    const stage1OpenJson = JSON.stringify(renderer.toJSON());
    assert.ok(stage1OpenJson.includes("stage 1 raw detail line"), stage1OpenJson);
    assert.ok(!stage1OpenJson.includes("stage 2 raw detail line"), stage1OpenJson);
  } finally {
    if (renderer) act(() => renderer.unmount());
  }
});

test("thinking group header shows aggregated token metrics, hides duplicate single-thought header metrics when expanded, and respects manual toggle", () => {
  let renderer;
  const thinkingMessages = [{
    id: "thought",
    role: "thinking",
    content: "分析原因并设计修复方案。",
    durationMs: 5000,
    estimatedTokens: 250,
    timestamp: 0,
  }];
  act(() => {
    renderer = create(React.createElement(ThinkingGroup, { messages: thinkingMessages, autoExpanded: false }));
  });
  const headerJson = JSON.stringify(renderer.toJSON());
  assert.ok(headerJson.includes("5.0s"));
  assert.ok(headerJson.includes("~250 tok"));
  assert.ok(headerJson.includes("50 tok/s"));

  // User manually expands while collapsed; single-thought metrics appear once (on ModelThinking, not duplicated on header).
  act(() => renderer.root.findAllByType("button")[0].props.onClick());
  assert.equal(renderer.root.findAllByType("details").length, 1);
  const expandedTree = renderer.toJSON();
  const expandedHeaderJson = JSON.stringify(expandedTree.children[0]);
  assert.ok(!expandedHeaderJson.includes("~250 tok"), expandedHeaderJson);
  assert.ok(JSON.stringify(expandedTree).includes("~250 tok"));

  // Subsequent autoExpanded updates should not overwrite manual toggle.
  act(() => renderer.update(React.createElement(ThinkingGroup, { messages: thinkingMessages, autoExpanded: true })));
  act(() => renderer.update(React.createElement(ThinkingGroup, { messages: thinkingMessages, autoExpanded: false })));
  assert.equal(renderer.root.findAllByType("details").length, 1);
  act(() => renderer.unmount());
});

test("thinking group omits speed when some thoughts lack duration and splitThinkingStages groups plain prose", () => {
  const sessionTransforms = load(path.resolve(__dirname, "../src/stores/sessionTransforms"));
  const thinkingStats = load(path.resolve(__dirname, "../src/conversation/thinkingStats"));
  const trajectory = load(path.resolve(__dirname, "../src/conversation/trajectory"));
  let renderer;
  try {
    act(() => {
      renderer = create(React.createElement(ThinkingGroup, {
        messages: [
          { id: "t1", role: "thinking", content: "a".repeat(400), durationMs: 4000, estimatedTokens: 100, timestamp: 0 },
          { id: "t2", role: "thinking", content: "b".repeat(1200), estimatedTokens: 300, timestamp: 1 },
        ],
        autoExpanded: false,
      }));
    });
    const groupJson = JSON.stringify(renderer.toJSON());
    assert.ok(groupJson.includes("~400 tok"), groupJson);
    assert.ok(!groupJson.includes("tok/s"), groupJson);
    assert.ok(!groupJson.includes("4.0s"), groupJson);
  } finally {
    if (renderer) act(() => renderer.unmount());
  }

  const settled = sessionTransforms.settleStreaming(
    [{ id: "s1", role: "thinking", content: "partial", isStreaming: true, startedAt: Date.now() - 1500, timestamp: 0 }],
    "cancelled",
  );
  assert.equal(settled[0].isStreaming, false);
  assert.equal(settled[0].thinkingStatus, "cancelled");
  assert.ok(typeof settled[0].durationMs === "number" && settled[0].durationMs >= 1000);

  const hydrated = sessionTransforms.hydrateSessionHistory([
    { role: "thinking", content: "复盘实现细节。", started_at: 1700000000000, duration_ms: 3200, estimated_tokens: 180 },
  ]);
  assert.equal(hydrated[0].startedAt, 1700000000000);
  assert.equal(hydrated[0].durationMs, 3200);
  assert.equal(hydrated[0].estimatedTokens, 180);

  const rows = trajectory.buildTrajectory(hydrated, false);
  assert.equal(rows[0].kind, "thinking");
  assert.equal(rows[0].startedAt, 1700000000000);
  assert.equal(rows[0].durationMs, 3200);

  assert.equal(thinkingStats.formatTokenCount(1250, false), "1.3k tok");
  assert.equal(thinkingStats.formatDuration(59.96), "1m 00s");
  assert.deepEqual(
    thinkingStats.tailPreviewLines("a\nb\nc\nd\ne\n\n", 4),
    { lines: ["b", "c", "d", "e"], hiddenText: "a", hiddenCount: 1 },
  );
  assert.deepEqual(
    thinkingStats.extractThinkingMilestones("### 1. 排查\n```py\n# comment\n```\n\n普通正文\n\n**但是**不是标题\n\n**收尾阶段**"),
    ["1. 排查", "收尾阶段"],
  );

  const proseStages = thinkingStats.splitThinkingStages(
    `第一阶段分析组件渲染。${"补充说明。".repeat(25)}\n\n第二阶段修改点击展开逻辑。${"补充说明。".repeat(25)}`,
  );
  assert.equal(proseStages.length, 2);
  assert.equal(proseStages[0].title, "第一阶段分析组件渲染。");
  assert.equal(proseStages[1].title, "第二阶段修改点击展开逻辑。");
  assert.ok(proseStages[0].content.length > 0 && proseStages[1].content.length > 0);
});
