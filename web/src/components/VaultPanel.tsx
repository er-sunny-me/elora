import { useCallback, useEffect, useState } from "react";
import { Ban, ClipboardCopy, Eye, EyeOff, KeyRound, Lock, Plus, ShieldCheck, Trash2, X } from "lucide-react";
import { api } from "../api";
import type { VaultEntryMeta } from "../types";

interface VaultPanelProps {
  entries: VaultEntryMeta[];
  onRefresh: () => Promise<void>;
  onToast: (level: "info" | "warn" | "error", msg: string) => void;
}

export function VaultPanel({ entries, onRefresh, onToast }: VaultPanelProps) {
  const [label, setLabel] = useState("");
  const [siteUrl, setSiteUrl] = useState("");
  const [username, setUsername] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [notes, setNotes] = useState("");
  const [showPassInput, setShowPassInput] = useState(false);
  const [revealed, setRevealed] = useState<
    Record<number, { username: string; email: string; password: string; notes: string }>
  >({});
  const [neverSites, setNeverSites] = useState<string[]>([]);

  const loadNeverSites = useCallback(async () => {
    try {
      const res = await api.getVaultEntries();
      setNeverSites(res.neverSites || []);
    } catch {
      // ignore transient failures
    }
  }, []);

  useEffect(() => {
    void loadNeverSites();
  }, [loadNeverSites, entries.length]);

  const handleSave = async () => {
    if (!siteUrl.trim() && !label.trim()) {
      onToast("warn", "Enter website URL or label.");
      return;
    }
    try {
      await api.saveVaultEntry({
        label: label.trim() || siteUrl.trim(),
        siteUrl: siteUrl.trim(),
        username,
        email,
        password,
        notes: notes.trim(),
      });
      setLabel("");
      setSiteUrl("");
      setUsername("");
      setEmail("");
      setPassword("");
      setNotes("");
      await onRefresh();
      onToast("info", "Saved to Password Vault (encrypted).");
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleRevealToggle = async (id: number) => {
    if (revealed[id]) {
      const next = { ...revealed };
      delete next[id];
      setRevealed(next);
      return;
    }
    try {
      const res = await api.revealVaultEntry(id);
      if (res.ok) {
        setRevealed((prev) => ({
          ...prev,
          [id]: {
            username: res.username || "",
            email: res.email || "",
            password: res.password || "",
            notes: res.notes || "",
          },
        }));
      }
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <div
        className="panel"
        style={{
          padding: "10px 14px",
          borderColor: "rgba(16, 185, 129, 0.35)",
          background: "rgba(16, 185, 129, 0.06)",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
          <ShieldCheck size={16} color="#34d399" />
          <strong style={{ fontSize: 13, color: "#6ee7b7" }}>Password Vault</strong>
          <span className="pill-badge" style={{ fontSize: 11 }}>Windows DPAPI Encrypted</span>
          <span style={{ fontSize: 12, color: "var(--text-secondary)" }}>
            Sign in anywhere in Chrome and Rose will ask "Save password?" — nothing is saved
            until you click Save. Rose AI never sees your password, username, or email; on
            login, Python decrypts and fills directly, then clears the clipboard.
          </span>
        </div>
      </div>

      <div className="grid-2">
        {/* Add Account Card */}
        <div className="panel">
          <div className="panel-header">
            <div className="panel-title">
              <KeyRound size={14} /> Add Website Credential
            </div>
            <span className="pill-badge">Encrypted at Rest</span>
          </div>

          <div className="form-group">
            <label className="form-label">Account Label</label>
            <input
              className="field"
              value={label}
              onChange={(e) => setLabel(e.target.value)}
              placeholder="e.g. GitHub Personal / Google Main / Discord"
            />
          </div>

          <div className="form-group">
            <label className="form-label">Website URL or Domain</label>
            <input
              className="field"
              value={siteUrl}
              onChange={(e) => setSiteUrl(e.target.value)}
              placeholder="e.g. https://github.com/login or accounts.google.com"
            />
          </div>

          <div className="grid-2" style={{ gap: 10 }}>
            <div className="form-group">
              <label className="form-label">Username / ID</label>
              <input
                className="field"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                placeholder="Username or User ID"
                autoComplete="off"
              />
            </div>
            <div className="form-group">
              <label className="form-label">Gmail / Email</label>
              <input
                className="field"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="example@gmail.com"
                autoComplete="off"
              />
            </div>
          </div>

          <div className="form-group">
            <label className="form-label">Password</label>
            <div style={{ display: "flex", gap: 8 }}>
              <input
                type={showPassInput ? "text" : "password"}
                className="field"
                style={{ flex: 1 }}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="Stored with Windows DPAPI encryption"
                autoComplete="new-password"
              />
              <button
                type="button"
                className="btn btn-ghost"
                onClick={() => setShowPassInput((v) => !v)}
                title="Show/Hide password"
              >
                {showPassInput ? <EyeOff size={14} /> : <Eye size={14} />}
              </button>
            </div>
          </div>

          <div className="form-group">
            <label className="form-label">Notes (Optional)</label>
            <input
              className="field"
              value={notes}
              onChange={(e) => setNotes(e.target.value)}
              placeholder="e.g. 2FA app needed"
            />
          </div>

          <button type="button" className="btn btn-cyan" style={{ width: "100%" }} onClick={() => void handleSave()}>
            <Plus size={14} /> Save to Password Vault
          </button>
        </div>

        {/* Saved Sites List (Blind Metadata Until Human Reveal) */}
        <div className="panel">
          <div className="panel-header">
            <div className="panel-title">
              <Lock size={14} /> Saved Accounts ({entries.length})
            </div>
            <span className="pill-badge">LLM Blind</span>
          </div>

          <div className="list-stack">
            {entries.length === 0 ? (
              <div style={{ fontSize: 13, color: "var(--text-muted)" }}>
                No saved credentials yet. Add a website URL + username/email/password from the form on the left.
              </div>
            ) : (
              entries.map((entry) => {
                const rev = revealed[entry.id];
                return (
                  <div key={entry.id} className="list-card" style={{ alignItems: "flex-start" }}>
                    <div style={{ flex: 1 }}>
                      <div style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" }}>
                        <strong style={{ fontSize: 13 }}>{entry.label}</strong>
                        <span className="pill-badge" style={{ fontSize: 10 }}>{entry.domain || entry.siteUrl}</span>
                        {entry.hasUsername && <span className="pill-badge" style={{ fontSize: 10 }}>ID ✓</span>}
                        {entry.hasEmail && <span className="pill-badge" style={{ fontSize: 10 }}>Gmail ✓</span>}
                        {entry.hasPassword && <span className="pill-badge" style={{ fontSize: 10 }}>Pass ✓</span>}
                      </div>
                      {entry.siteUrl && (
                        <div style={{ fontSize: 11, color: "#38bdf8", fontFamily: "var(--font-mono)", marginTop: 2 }}>
                          {entry.siteUrl}
                        </div>
                      )}
                      {rev && (
                        <div
                          style={{
                            marginTop: 6,
                            padding: "6px 8px",
                            borderRadius: 6,
                            background: "rgba(15, 23, 42, 0.7)",
                            fontSize: 12,
                            fontFamily: "var(--font-mono)",
                          }}
                        >
                          {rev.username && <div>ID: {rev.username}</div>}
                          {rev.email && <div>Email: {rev.email}</div>}
                          {rev.password && <div>Pass: {rev.password}</div>}
                          {rev.notes && <div>Notes: {rev.notes}</div>}
                        </div>
                      )}
                    </div>

                    <div style={{ display: "flex", gap: 6 }}>
                      <button
                        type="button"
                        className="btn btn-primary"
                        style={{ padding: "5px 8px", fontSize: 11 }}
                        onClick={async () => {
                          const r = await api.vaultBlindAutofill({ id: entry.id, field: "both", method: "copy_paste" });
                          if (r.ok) {
                            onToast("info", `Blind copy-paste executed for ${entry.label} (clipboard wiped).`);
                          } else {
                            onToast("error", r.error || "Autofill failed");
                          }
                        }}
                        title="Focus target login box first, then blind copy-paste ID & password"
                      >
                        <ClipboardCopy size={12} /> Fill
                      </button>
                      <button
                        type="button"
                        className="btn btn-ghost"
                        style={{ padding: "5px 8px" }}
                        onClick={() => void handleRevealToggle(entry.id)}
                        title="Local human reveal only"
                      >
                        {rev ? <EyeOff size={13} /> : <Eye size={13} />}
                      </button>
                      <button
                        type="button"
                        className="btn btn-danger"
                        style={{ padding: "5px 8px" }}
                        onClick={async () => {
                          await api.deleteVaultEntry(entry.id);
                          await onRefresh();
                        }}
                        title="Delete credential"
                      >
                        <Trash2 size={13} />
                      </button>
                    </div>
                  </div>
                );
              })
            )}
          </div>
        </div>
      </div>

      {/* Sites where the user chose "Never for this site" */}
      <div className="panel">
        <div className="panel-header">
          <div className="panel-title">
            <Ban size={14} /> Never ask to save ({neverSites.length})
          </div>
        </div>
        {neverSites.length === 0 ? (
          <div style={{ fontSize: 13, color: "var(--text-muted)" }}>
            No sites blocked. When the "Save password?" popup appears, choose
            "Never for this site" and it will be listed here.
          </div>
        ) : (
          <div className="list-stack">
            {neverSites.map((domain) => (
              <div key={domain} className="list-card" style={{ alignItems: "center" }}>
                <div style={{ flex: 1, fontSize: 13 }}>{domain}</div>
                <button
                  type="button"
                  className="btn btn-ghost"
                  style={{ padding: "5px 8px", fontSize: 11 }}
                  onClick={async () => {
                    const res = await api.removeVaultNeverSite(domain);
                    setNeverSites(res.neverSites || []);
                    onToast("info", `Rose will ask to save logins for ${domain} again.`);
                  }}
                  title="Ask again for this site"
                >
                  <X size={12} /> Ask again
                </button>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
