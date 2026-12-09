const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { createRequire } = require("node:module");
const ts = require("typescript");
const React = require("react");
const { create, act } = require("react-test-renderer");

const transpile = (filename) => ts.transpileModule(fs.readFileSync(filename, "utf8"), { compilerOptions: {
  module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022, esModuleInterop: true } }).outputText;

const runtime = {};
new Function("exports", "require", transpile(path.join(__dirname, "../electron/server-runtime.ts")))(runtime, require);

// Count Markdown parses per message by replacing react-markdown with a probe.
const parses = new Map();
let markdownProps;
function FakeMarkdown(props) {
  markdownProps = props;
  parses.set(props.children, (parses.get(props.children) || 0) + 1);
  return React.createElement("div", null, props.children);
}
const cache = new Map();
function load(file) {
  const filename = fs.existsSync(file + ".tsx") ? file + ".tsx" : file + ".ts";
  if (cache.has(filename)) return cache.get(filename);
  const result = {}, external = createRequire(filename);
  cache.set(filename, result);
  new Function("require", "exports", transpile(filename))((id) => id.endsWith(".css") ? { default: {} }
    : id === "react-markdown" ? { __esModule: true, default: FakeMarkdown }
    : id === "remark-gfm" ? { __esModule: true, default: () => {} }
    : id.startsWith(".") ? load(path.resolve(path.dirname(filename), id)) : external(id), result);
  return result;
}
const MessageItem = load(path.resolve(__dirname, "../src/conversation/MessageItem")).default;
const { useSessionStore } = load(path.resolve(__dirname, "../src/stores/session"));
const { applyMessageDelta } = load(path.resolve(__dirname, "../src/stores/sessionTransforms"));

test("only web and mail links may leave the app; local and script schemes are dropped", () => {
  assert.equal(runtime.externalLink("https://example.com/docs?q=1"), "https://example.com/docs?q=1");
  assert.equal(runtime.externalLink("http://localhost:3000"), "http://localhost:3000/");
  assert.equal(runtime.externalLink("mailto:dev@example.com"), "mailto:dev@example.com");
  for (const url of ["file:///C:/Windows/System32/calc.exe", "javascript:alert(1)", "ms-settings:privacy", "vscode://file/x", "relative/path", ""]) {
    assert.equal(runtime.externalLink(url), null, url);
  }
});

test("assistant links open in a new window target so the app window never navigates", () => {
  let renderer;
  act(() => { renderer = create(React.createElement(MessageItem, { message: { id: "a", role: "assistant", content: "[docs](https://example.com)", timestamp: 0 } })); });
  const anchor = markdownProps.components.a({ node: {}, href: "https://example.com", children: "docs" });
  assert.equal(anchor.props.target, "_blank");
  assert.match(anchor.props.rel, /noopener/);
  assert.equal(anchor.props.node, undefined);
  act(() => renderer.unmount());
});

test("streaming deltas re-render only the streaming message, not earlier Markdown", () => {
  parses.clear();
  const initial = [
    { id: "u", role: "user", content: "问题", timestamp: 0 },
    { id: "old", role: "assistant", content: "earlier answer", timestamp: 0 },
    { id: "live", role: "assistant", content: "", isStreaming: true, timestamp: 0 },
  ];
  act(() => useSessionStore.setState({ messages: initial, isRunning: true, draft: "" }));
  function List() {
    const messages = useSessionStore((state) => state.messages);
    return React.createElement("div", null, messages.map((message) => React.createElement(MessageItem, { key: message.id, message })));
  }
  let renderer;
  act(() => { renderer = create(React.createElement(List)); });
  for (const text of ["流", "式", "输出"]) {
    act(() => useSessionStore.setState((state) => ({ messages: applyMessageDelta(state.messages, text) })));
  }
  act(() => useSessionStore.setState({ draft: "typing does not touch messages" }));
  assert.equal(parses.get("earlier answer"), 1);
  assert.equal(parses.get("流式输出"), 1);
  act(() => renderer.unmount());
});
