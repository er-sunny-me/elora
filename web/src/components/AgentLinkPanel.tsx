import { useCallback, useEffect, useRef, useState } from "react";
import { Check, ClipboardCopy, KeyRound, Network, RefreshCw, ShieldCheck } from "lucide-react";
import { api } from "../api";
import type { AgentLinkStatus, PcSettings } from "../types";

interface AgentLinkPanelProps {
  settings: PcSettings;
  onSettingsSaved: (settings: PcSettings) => void;
  onToast: (level: "info" | "warn" | "error", msg: string) => void;
}

function lastSeenLabel(epochSeconds: number): string {
  const diff = Math.max(0, Date.now() / 1000 - epochSeconds);
  if (diff < 60) return "just now";
  if (diff < 3600) return `${Math.floor(diff / 60)} min ago`;
  if (diff < 86400) return `${Math.floor(diff / 3600)} h ago`;
  return `${Math.floor(diff / 86400)} d ago`;
}

/**
 * Settings → Agent Link: let X's other agents (VPS, mobile, ...)
 * talk to Rose over the Tailscale network. Off by default; when on,
 * only the small /agent/* API is exposed on this PC's tailnet
 * address and every request needs the pairing token.
 */
export function AgentLinkPanel({ settings, onSettingsSaved, onToast }: AgentLinkPanelProps) {
  const [status, setStatus] = useState<AgentLinkStatus | null>(null);
  const [busy, setBusy] = useState(false);
  // Shown exactly once after generate/regenerate, then gone for good.
  const [freshToken, setFreshToken] = useState("");
  const [copied, setCopied] = useState("");
  const pollRef = useRef<number | null>(null);

  const load = useCallback(async (refresh = false) => {
    try {
      const res = await api.getAgentLink(refresh);
      setStatus(res.agentLink);
    } catch {
      // transient; next poll retries
    }
  }, []);

  useEffect(() => {
    void load(true);
    pollRef.current = window.setInterval(() => void load(false), 5000);
    return () => {
      if (pollRef.current) window.clearInterval(pollRef.current);
    };
  }, [load]);

  const enabled = Boolean(settings.agent_link_enabled);

  const handleToggle = async (next: boolean) => {
    setBusy(true);
    try {
      const res = await api.saveSettings({ ...settings, agent_link_enabled: next });
      onSettingsSaved(res.settings);
      onToast(
        "info",
        next
          ? "Agent Link on — other agents can connect with the pairing token."
          : "Agent Link off — no agent can connect."
      );
      window.setTimeout(() => void load(true), 800);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const handleRegenerate = async () => {
    setBusy(true);
    try {
      const res = await api.regenerateAgentLinkToken();
      setFreshToken(res.token);
      setStatus(res.agentLink);
      onToast("info", "New pairing token created. The old token no longer works.");
      window.setTimeout(() => void load(false), 800);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const copyText = async (label: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(label);
      window.setTimeout(() => setCopied(""), 2000);
    } catch {
      onToast("warn", "Copy failed — select the text and copy it manually.");
    }
  };

  const tailscale = status?.tailscale;
  const running = Boolean(status?.running);

  return (
    <div className="settings-section-body">
      <div className="settings-group glass">
        <div className="settings-row">
          <span className="settings-row-icon">
            <Network size={16} />
          </span>
          <span className="settings-row-text">
            <span className="settings-row-label">Allow other agents to connect (Tailscale)</span>
            <span className="settings-row-sub">
              Your agents on VPS, mobile and other devices can talk to Rose over your
              private Tailscale network. The dashboard itself stays on this PC only.
            </span>
          </span>
          <label className="toggle-row" style={{ margin: 0 }}>
            <input
              type="checkbox"
              checked={enabled}
              disabled={busy}
              onChange={(e) => void handleToggle(e.target.checked)}
            />
          </label>
        </div>

        <div className="settings-row">
          <span className="settings-row-text">
            <span className="settings-row-label">This PC on Tailscale</span>
            <span className="settings-row-sub">
              {tailscale?.available
                ? `${tailscale.name || "This PC"} · ${tailscale.ip}${tailscale.dnsName ? ` · ${tailscale.dnsName}` : ""}`
                : tailscale?.error || "Checking Tailscale…"}
            </span>
          </span>
          <button type="button" className="btn btn-ghost" onClick={() => void load(true)}>
            <RefreshCw size={14} /> Refresh
          </button>
        </div>

        <div className="settings-row">
          <span className="settings-row-text">
            <span className="settings-row-label">Status</span>
            <span className="settings-row-sub">
              {!enabled
                ? "Off — nothing is exposed."
                : running
                  ? `Listening for agents at ${status?.url}`
                  : status?.error || "Starting…"}
            </span>
          </span>
          {running && status?.url && (
            <button
              type="button"
              className="btn btn-ghost"
              onClick={() => void copyText("url", status.url)}
            >
              {copied === "url" ? <Check size={14} /> : <ClipboardCopy size={14} />} Copy address
            </button>
          )}
        </div>
      </div>

      <div className="settings-group-label">Pairing token</div>
      <div className="settings-group glass">
        <div className="settings-row">
          <span className="settings-row-icon">
            <KeyRound size={16} />
          </span>
          <span className="settings-row-text">
            <span className="settings-row-label">
              {status?.hasToken ? "Token is set" : "No token yet"}
            </span>
            <span className="settings-row-sub">
              Give this token only to your own agents. Anyone with it can ask Rose to
              work — dangerous actions still need your approval popup.
            </span>
          </span>
          <button
            type="button"
            className="btn btn-primary"
            disabled={busy}
            onClick={() => void handleRegenerate()}
          >
            {status?.hasToken ? "Regenerate" : "Generate token"}
          </button>
        </div>

        {freshToken && (
          <div className="settings-row">
            <span className="settings-row-text">
              <span className="settings-row-label">Your new token — copy it now</span>
              <span
                className="settings-row-sub"
                style={{ fontFamily: "var(--font-mono)", wordBreak: "break-all" }}
              >
                {freshToken}
              </span>
              <span className="settings-row-sub">
                It is shown only once. Regenerating creates a new one and kills this one.
              </span>
            </span>
            <button
              type="button"
              className="btn btn-ghost"
              onClick={() => void copyText("token", freshToken)}
            >
              {copied === "token" ? <Check size={14} /> : <ClipboardCopy size={14} />} Copy
            </button>
          </div>
        )}
      </div>

      <div className="settings-group-label">Connected agents</div>
      <div className="settings-group glass">
        {!status || status.peers.length === 0 ? (
          <div className="settings-row">
            <span className="settings-row-sub">
              No agent has connected yet. When one does, it shows here and in the chat log.
            </span>
          </div>
        ) : (
          status.peers.map((peer) => (
            <div key={peer.name} className="settings-row">
              <span className="settings-row-icon">
                <ShieldCheck size={16} />
              </span>
              <span className="settings-row-text">
                <span className="settings-row-label">{peer.name}</span>
                <span className="settings-row-sub">
                  {peer.ip} · last: {peer.lastAction} · {peer.requests} request
                  {peer.requests === 1 ? "" : "s"}
                </span>
              </span>
              <span className="settings-row-value">{lastSeenLabel(peer.lastSeenAt)}</span>
            </div>
          ))
        )}
      </div>
    </div>
  );
}
