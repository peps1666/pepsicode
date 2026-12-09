import { memo } from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { useShallow } from "zustand/react/shallow";
import { useSessionStore, type ChatMessage } from "../stores/session";
import styles from "./MessageItem.module.css";
import { taskOutcome } from "./taskOutcome";

// Links leave through the Electron window-open handler, which only forwards
// web and mail URLs to the system browser and never navigates the app window.
const REMARK_PLUGINS = [remarkGfm];
const markdownComponents: Components = {
  a: ({ node: _node, ...props }) => <a {...props} target="_blank" rel="noopener noreferrer" />,
};

function BranchActions({ entryId }: { entryId: string }) {
  const { isRunning, branchUpdating, forkSession, regenerate } = useSessionStore(useShallow(state => ({
    isRunning: state.isRunning, branchUpdating: state.branchUpdating, forkSession: state.forkSession, regenerate: state.regenerate,
  })));
  return (
    <div className={styles.branchActions}>
      <button disabled={isRunning || branchUpdating} onClick={() => { void forkSession(entryId).catch(() => {}); }}>从此分叉</button>
      <button disabled={isRunning || branchUpdating} title="再次调用模型，可能重新执行工具；文件不会回滚"
        onClick={() => { void regenerate(entryId).catch(() => {}); }}>重新生成</button>
    </div>
  );
}

// Memoized with isolated store selectors: a streaming delta replaces only the
// last message object, so earlier messages skip re-parsing their Markdown.
function MessageItem({ message }: { message: ChatMessage }) {
  if (message.isError) {
    return (
      <div className={styles.errorMessage} role="alert">
        <div className={styles.errorHeader}>请求失败</div>
        <div className={styles.errorContent}>{message.content}</div>
      </div>
    );
  }

  const isUser = message.role === "user";

  if (isUser) {
    return (
      <div className={styles.userRow}>
        <div className={styles.bubble}>
          <p className={styles.userText}>{message.content}</p>
        </div>
        {message.entryId && <BranchActions entryId={message.entryId} />}
      </div>
    );
  }

  return (
    <div className={styles.assistantMessage}>
      <div className={styles.markdown}>
        <ReactMarkdown remarkPlugins={REMARK_PLUGINS} components={markdownComponents}>{message.content || (message.isStreaming ? "▋" : "")}</ReactMarkdown>
      </div>
      {message.task && message.task.status !== "answered" && <p className={styles.taskOutcome} role="status">检查记录：{taskOutcome(message.task)}</p>}
    </div>
  );
}

export default memo(MessageItem);
