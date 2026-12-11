import { useEffect, useState } from "react";
import { KeyRound } from "lucide-react";
import { api } from "../api";
import type { VaultSavePrompt } from "../types";

interface VaultSavePromptPopupProps {
  prompts: VaultSavePrompt[];
  onClose: (promptId: string) => void;
  onToast: (level: "info" | "warn" | "error", msg: string) => void;
}

/**
 * Browser-style "Save password?" popup for sign-ins detected by the
 * Rose extension. Blind by design: it only ever receives the domain
 * and a masked login id — the password stays in the local backend
 * until Save is clicked, and expires unanswered after ~2 minutes.
 */
export function VaultSavePromptPopup({ prompts, onClose, onToast }: VaultSavePromptPopupProps) {
  const [busyId, setBusyId] = useState<string | null>(null);
  const [, setTick] = useState(0);

  // Re-render once a second so the countdown bar moves and expired
  // prompts disappear even if the backend close event was missed.
  useEffect(() => {
    if (prompts.length === 0) return;
    const timer = window.setInterval(() => setTick((t) => t + 1), 1000);
    return () => window.clearInterval(timer);
  }, [prompts.length]);

  const now = Date.now();
  const visible = prompts.filter(
    (p) => now - p.receivedAt < p.expiresInSec * 1000
  );
  if (visible.length === 0) return null;

  const act = async (prompt: VaultSavePrompt, action: "save" | "not-now" | "never") => {
    setBusyId(prompt.promptId);
    try {
      if (action === "save") {
        const res = await api.acceptVaultSavePrompt(prompt.promptId);
        if (res.ok) {
          onToast("info", "Saved to Password Vault");
        } else {
          onToast("warn", res.error || "This save prompt has expired.");
        }
      } else {
        await api.dismissVaultSavePrompt(prompt.promptId, action === "never");
        if (action === "never") {
          onToast("info", `Rose will not ask to save logins for ${prompt.domain} again.`);
        }
      }
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setBusyId(null);
      onClose(prompt.promptId);
    }
  };

  return (
    <div className="vault-prompt-stack" aria-live="polite">
      {visible.map((prompt) => {
        const remaining = Math.max(
          0,
          1 - (now - prompt.receivedAt) / (prompt.expiresInSec * 1000)
        );
        const busy = busyId === prompt.promptId;
        return (
          <div key={prompt.promptId} className="vault-prompt glass" role="dialog">
            <div className="vault-prompt-head">
              <span className="vault-prompt-icon">
                <KeyRound size={16} />
              </span>
              <div>
                <div className="vault-prompt-title">
                  {prompt.isUpdate ? "Update password" : "Save password"} for {prompt.domain}?
                </div>
                <div className="vault-prompt-sub">
                  {prompt.usernameMasked
                    ? `Login: ${prompt.usernameMasked}`
                    : "Login detected in your browser"}
                  {" · "}Rose never sees your password.
                </div>
              </div>
            </div>
            <div className="vault-prompt-actions">
              <button
                type="button"
                className="btn btn-cyan"
                disabled={busy}
                onClick={() => void act(prompt, "save")}
              >
                {prompt.isUpdate ? "Update" : "Save"}
              </button>
              <button
                type="button"
                className="btn btn-ghost"
                disabled={busy}
                onClick={() => void act(prompt, "not-now")}
              >
                Not now
              </button>
              <button
                type="button"
                className="btn btn-ghost vault-prompt-never"
                disabled={busy}
                onClick={() => void act(prompt, "never")}
              >
                Never for this site
              </button>
            </div>
            <div className="vault-prompt-countdown">
              <div style={{ width: `${Math.round(remaining * 100)}%` }} />
            </div>
          </div>
        );
      })}
    </div>
  );
}
