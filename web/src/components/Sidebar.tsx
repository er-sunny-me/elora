import { useState } from "react";
import { Moon, Plus, Settings, SlidersHorizontal, Sun, Trash2, Zap } from "lucide-react";
import { RoseAvatar } from "./RoseAvatar";
import type { AgentState, SessionInfo } from "../types";
import type { ThemeId } from "../theme";

export type ShellView = "home" | "chat" | "settings";

interface SidebarProps {
  view: ShellView;
  state: AgentState;
  speakerAmp: number;
  activeWorkers: number;
  wsConnected: boolean;
  theme: ThemeId;
  updateAvailable: boolean;
  sessions: SessionInfo[];
  activeSessionId: string;
  onNewChat: () => void;
  onOpenSession: (session: SessionInfo) => void;
  onDeleteSession: (session: SessionInfo) => Promise<void>;
  onCustomize: () => void;
  onAutomate: () => void;
  onSettings: () => void;
  onToggleDark: () => void;
}

export function sessionTitle(session: SessionInfo): string {
  if (session.label && session.label.trim()) return session.label.trim();
  if (session.sessionId === "main") return "Main chat";
  if (session.createdAt) {
    const d = new Date(session.createdAt * 1000);
    return `Chat · ${d.toLocaleDateString(undefined, { day: "numeric", month: "short" })} ${d.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" })}`;
  }
  return "Chat";
}

export function relativeTime(epochSeconds: number | null): string {
  if (!epochSeconds) return "";
  const diff = Date.now() / 1000 - epochSeconds;
  if (diff < 90) return "just now";
  if (diff < 3600) return `${Math.max(1, Math.round(diff / 60))}m ago`;
  if (diff < 86400) return `${Math.round(diff / 3600)}h ago`;
  if (diff < 86400 * 30) return `${Math.round(diff / 86400)}d ago`;
  return new Date(epochSeconds * 1000).toLocaleDateString(undefined, {
    day: "numeric",
    month: "short",
  });
}

export function Sidebar({
  view,
  state,
  speakerAmp,
  activeWorkers,
  wsConnected,
  theme,
  updateAvailable,
  sessions,
  activeSessionId,
  onNewChat,
  onOpenSession,
  onDeleteSession,
  onCustomize,
  onAutomate,
  onSettings,
  onToggleDark,
}: SidebarProps) {
  const [pendingDelete, setPendingDelete] = useState<SessionInfo | null>(null);
  const [deleting, setDeleting] = useState(false);

  const confirmDelete = async () => {
    if (!pendingDelete) return;
    setDeleting(true);
    try {
      await onDeleteSession(pendingDelete);
      setPendingDelete(null);
    } finally {
      setDeleting(false);
    }
  };

  return (
    <aside className="shell-sidebar" aria-label="Main navigation">
      <div className="sidebar-brand">
        <RoseAvatar state={state} speakerAmp={speakerAmp} activeWorkers={activeWorkers} size={42} />
        <div className="sidebar-brand-text">
          <div className="sidebar-brand-name">Rose</div>
          {/* The ONE status line in the whole UI. */}
          <div className="sidebar-brand-status">
            <span className={`status-dot ${wsConnected ? "online" : "offline"}`} />
            {wsConnected ? "Online · Ready" : "Reconnecting…"}
          </div>
        </div>
        <button
          type="button"
          className="icon-btn"
          onClick={onToggleDark}
          title={theme === "dark" ? "Dark Mode is on — tap to go back" : "Turn on Dark Mode"}
          aria-label="Toggle Dark Mode"
        >
          {theme === "dark" ? <Sun size={16} /> : <Moon size={16} />}
        </button>
      </div>

      <button type="button" className="sidebar-new-chat" onClick={onNewChat}>
        <Plus size={16} />
        New Chat
      </button>

      <nav className="sidebar-nav">
        <button type="button" className="sidebar-nav-item" onClick={onCustomize}>
          <SlidersHorizontal size={15} />
          Customize
        </button>
        <button type="button" className="sidebar-nav-item" onClick={onAutomate}>
          <Zap size={15} />
          Automate
        </button>
        <button
          type="button"
          className={`sidebar-nav-item ${view === "settings" ? "active" : ""}`}
          onClick={onSettings}
        >
          <Settings size={15} />
          Settings
          {updateAvailable && <span className="update-dot" title="An update is available" />}
        </button>
      </nav>

      <div className="sidebar-section-label">Conversations</div>
      <div className="sidebar-conversations">
        {sessions.length === 0 ? (
          <div className="sidebar-empty">No saved chats yet. Start one above.</div>
        ) : (
          sessions.map((session) => (
            <div
              key={session.sessionId}
              className={`conversation-row ${
                session.sessionId === activeSessionId && view === "chat" ? "active" : ""
              }`}
            >
              <button
                type="button"
                className="conversation-main"
                onClick={() => onOpenSession(session)}
                title={sessionTitle(session)}
              >
                <span className="conversation-title">{sessionTitle(session)}</span>
                <span className="conversation-time">{relativeTime(session.updatedAt)}</span>
              </button>
              <button
                type="button"
                className="conversation-delete"
                onClick={() => setPendingDelete(session)}
                title={`Delete "${sessionTitle(session)}"`}
                aria-label={`Delete chat ${sessionTitle(session)}`}
              >
                <Trash2 size={14} />
              </button>
            </div>
          ))
        )}
      </div>

      <div className="sidebar-footer">
        <span className={`status-dot ${wsConnected ? "online" : "offline"}`} />
        Local
      </div>

      {pendingDelete && (
        <div className="modal-backdrop" role="dialog" aria-modal="true" aria-label="Delete this chat?">
          <div className="modal-card glass">
            <h3>Delete this chat?</h3>
            <p>
              “{sessionTitle(pendingDelete)}” and its messages will be removed. This cannot be
              undone.
            </p>
            <div className="modal-actions">
              <button
                type="button"
                className="btn btn-ghost"
                onClick={() => setPendingDelete(null)}
                disabled={deleting}
              >
                Cancel
              </button>
              <button
                type="button"
                className="btn btn-danger"
                onClick={() => void confirmDelete()}
                disabled={deleting}
              >
                {deleting ? "Deleting…" : "Delete"}
              </button>
            </div>
          </div>
        </div>
      )}
    </aside>
  );
}
