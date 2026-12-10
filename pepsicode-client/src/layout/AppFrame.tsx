import { useState, useRef, useCallback, useEffect, type ReactNode } from "react";
import styles from "./AppFrame.module.css";

interface AppFrameProps {
  sidebar: ReactNode;
  center: (controls: FrameControls) => ReactNode;
  details: (open: boolean, closeOverlay: () => void, closeDetails: () => void) => ReactNode;
}

export interface FrameControls {
  sidebarCollapsed: boolean;
  detailsCollapsed: boolean;
  toggleSidebar: () => void;
  toggleDetails: () => void;
  openDetails: () => void;
  closeDetails: () => void;
}

const MIN_SIDEBAR = 180;
const MAX_SIDEBAR = 400;
const MIN_DETAILS = 240;
const MAX_DETAILS = 520;
const DEFAULT_SIDEBAR = 248;
const DEFAULT_DETAILS = 340;
const COLLAPSE_THRESHOLD = 900;

export default function AppFrame({ sidebar, center, details }: AppFrameProps) {
  const [sidebarWidth, setSidebarWidth] = useState(DEFAULT_SIDEBAR);
  const [detailsWidth, setDetailsWidth] = useState(DEFAULT_DETAILS);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(() => window.innerWidth < COLLAPSE_THRESHOLD);
  const [detailsCollapsed, setDetailsCollapsed] = useState(true);
  const [narrow, setNarrow] = useState(() => window.innerWidth < COLLAPSE_THRESHOLD);
  const sidebarWidthRef = useRef(DEFAULT_SIDEBAR);
  const [dragging, setDragging] = useState<"sidebar" | "details" | null>(null);

  const handleMouseDown = useCallback((which: "sidebar" | "details") => (e: React.MouseEvent) => {
    e.preventDefault();
    setDragging(which);
  }, []);

  // Auto-collapse on narrow windows
  useEffect(() => {
    const media = window.matchMedia(`(max-width: ${COLLAPSE_THRESHOLD - 1}px)`);
    const detailsMedia = window.matchMedia("(max-width: 1149px)");
    const handleDetailsResize = () => { if (detailsMedia.matches) setDetailsCollapsed(true); };
    const handler = () => {
      setNarrow(media.matches);
      setSidebarCollapsed(media.matches);
      if (media.matches) setDetailsCollapsed(true);
    };
    media.addEventListener("change", handler);
    detailsMedia.addEventListener("change", handleDetailsResize);
    return () => {
      media.removeEventListener("change", handler);
      detailsMedia.removeEventListener("change", handleDetailsResize);
    };
  }, []);

  useEffect(() => {
    if (!dragging) return;
    function handleMouseMove(event: MouseEvent) {
      if (dragging === "sidebar") {
        const width = Math.min(MAX_SIDEBAR, Math.max(MIN_SIDEBAR, event.clientX));
        sidebarWidthRef.current = width;
        setSidebarWidth(width);
      } else {
        const fromRight = window.innerWidth - event.clientX;
        const available = window.innerWidth - (sidebarCollapsed ? 0 : sidebarWidthRef.current) - 400;
        setDetailsWidth(Math.min(MAX_DETAILS, Math.max(MIN_DETAILS, Math.min(available, fromRight))));
      }
    }
    const handleMouseUp = () => setDragging(null);
    const { cursor, userSelect } = document.body.style;
    document.body.style.cursor = "col-resize";
    document.body.style.userSelect = "none";
    window.addEventListener("mousemove", handleMouseMove);
    window.addEventListener("mouseup", handleMouseUp);
    window.addEventListener("blur", handleMouseUp);
    return () => {
      window.removeEventListener("mousemove", handleMouseMove);
      window.removeEventListener("mouseup", handleMouseUp);
      window.removeEventListener("blur", handleMouseUp);
      document.body.style.cursor = cursor;
      document.body.style.userSelect = userSelect;
    };
  }, [dragging, sidebarCollapsed]);

  const sidebarStyle = sidebarCollapsed
    ? { width: 0, borderRight: "none" as const, overflow: "hidden" as const }
    : { width: sidebarWidth };

  const detailsStyle = detailsCollapsed
    ? { width: 0, borderLeft: "none" as const, overflow: "hidden" as const }
    : { width: detailsWidth };
  const openDetails = () => {
    setDetailsCollapsed(false);
    if (window.innerWidth < 1150) setSidebarCollapsed(true);
  };
  const closeDetails = () => setDetailsCollapsed(true);

  return (
    <div className={styles.frame}>
      {narrow && (!sidebarCollapsed || !detailsCollapsed) && <button className={styles.backdrop} aria-label="关闭侧面板" onClick={() => { setSidebarCollapsed(true); setDetailsCollapsed(true); }} />}
      <aside id="session-sidebar" aria-label="项目与会话" aria-hidden={sidebarCollapsed} {...(sidebarCollapsed ? { inert: "" } : {})} className={`${styles.sidebar} ${narrow ? styles.overlaySidebar : ""}`} style={sidebarStyle}>
        {sidebar}
      </aside>
      {!sidebarCollapsed && !narrow && (
        <div className={styles.dragHandle} onMouseDown={handleMouseDown("sidebar")} />
      )}
      <main className={styles.center}>{center({ sidebarCollapsed, detailsCollapsed,
        toggleSidebar: () => { setSidebarCollapsed((value) => !value); if (window.innerWidth < 1150) setDetailsCollapsed(true); },
        toggleDetails: detailsCollapsed ? openDetails : closeDetails,
        openDetails,
        closeDetails,
      })}</main>
      {!detailsCollapsed && !narrow && (
        <div className={styles.dragHandle} onMouseDown={handleMouseDown("details")} />
      )}
      <aside id="session-details" aria-label="会话详情" aria-hidden={detailsCollapsed} {...(detailsCollapsed ? { inert: "" } : {})} className={`${styles.details} ${narrow ? styles.overlayDetails : ""}`} style={detailsStyle}>
        {details(!detailsCollapsed, () => { if (narrow) closeDetails(); }, closeDetails)}
      </aside>
    </div>
  );
}
