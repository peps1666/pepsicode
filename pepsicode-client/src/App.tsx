import { useEffect, useCallback, useState } from "react";
import AppFrame from "./layout/AppFrame";
import ChatView from "./conversation/ChatView";
import SessionList from "./sidebar/SessionList";
import DetailsPanel, { type DetailsTab } from "./panels/DetailsPanel";
import ServiceBanner from "./components/ServiceBanner";
import { useConnectionStore } from "./stores/connection";
import { useSessionStore, type InputMode } from "./stores/session";

export default function App() {
  const connect = useConnectionStore(state => state.connect);
  const status = useConnectionStore(state => state.status);
  const error = useConnectionStore(state => state.error);
  const initialize = useSessionStore(state => state.initialize);
  const sessionId = useSessionStore(state => state.sessionId);
  const [activeTab, setActiveTab] = useState<DetailsTab>("cost");
  const [agentSelection, setAgentSelection] = useState<{ sessionId: string | null; traceId: string } | null>(null);
  const [callSelection, setCallSelection] = useState<{ sessionId: string | null; callId: string } | null>(null);
  const selectAgent = (traceId: string | null) => setAgentSelection(traceId ? { sessionId, traceId } : null);

  useEffect(() => {
    setAgentSelection(null);
    setCallSelection(null);
  }, [sessionId]);

  useEffect(() => {
    let active = true;
    async function init() {
      try {
        const { port, token } = await window.pepsiAPI.getServerConnection();
        if (!active) return;
        await connect(port, token);
        if (active) await initialize();
      } catch (e) {
        console.error("Initialization failed:", e);
      }
    }
    void init();
    return () => { active = false; };
  }, [connect, initialize]);

  const handleSend = useCallback((input: string, mode?: InputMode) => {
    return useSessionStore.getState().runTurn(input, mode);
  }, []);

  if (status === "error" || error) {
    return (
      <div style={{ display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", gap: 8, height: "100%" }}>
        <strong style={{ color: "var(--dsw-alias-state-error-primary)", fontSize: 14 }}>无法连接本地服务</strong>
        <span style={{ color: "var(--dsw-alias-label-secondary)", fontSize: 12 }}>{error || "未知错误"}</span>
      </div>
    );
  }

  if (status !== "connected") {
    return (
      <div style={{ display: "flex", alignItems: "center", justifyContent: "center", height: "100%", color: "var(--dsw-alias-label-secondary)", fontSize: 13 }}>
        正在连接本地服务…
      </div>
    );
  }

  return (
    <>
      <ServiceBanner />
      <AppFrame
        sidebar={<SessionList />}
        center={(controls) => <ChatView onSend={handleSend} frameControls={controls}
          focusedCall={callSelection?.sessionId === sessionId ? callSelection : null}
          onInspectSubagent={(traceId = null) => {
            controls.openDetails();
            setActiveTab("agents");
            selectAgent(traceId);
          }} />}
        details={(open, closeOverlay, closeDetails) => <DetailsPanel visible={open} activeTab={activeTab} onTabChange={setActiveTab} onClose={closeDetails}
          selectedTraceId={agentSelection?.sessionId === sessionId ? agentSelection?.traceId ?? null : null}
          onSelectTrace={selectAgent} onLocateCall={callId => {
            setCallSelection({ sessionId, callId });
            closeOverlay();
          }} />}
      />
    </>
  );
}
