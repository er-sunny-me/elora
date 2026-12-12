import { useState } from "react";
import { RefreshCw, SlidersHorizontal, Sparkles } from "lucide-react";
import { api } from "../api";
import type { PcSettings, ProviderModelsStatus } from "../types";

interface ProviderSelectorProps {
  settings: PcSettings;
  providerStatus?: ProviderModelsStatus | null;
  discoveredModels?: string[];
  discoveredInceptionModels?: string[];
  onSettingsSaved: (s: PcSettings) => void;
  onProviderStatus?: (ps: ProviderModelsStatus) => void;
  onToast?: (level: "info" | "warn" | "error", msg: string) => void;
  compact?: boolean;
}

export function ProviderSelector({
  settings,
  providerStatus,
  discoveredModels = [],
  discoveredInceptionModels = [],
  onSettingsSaved,
  onProviderStatus,
  onToast,
  compact = false,
}: ProviderSelectorProps) {
  const [busy, setBusy] = useState(false);
  const [refreshing, setRefreshing] = useState(false);

  const ocReady = Boolean(providerStatus?.opencode_cli?.installed);
  const cxReady = Boolean(providerStatus?.codex_cli?.installed && providerStatus?.codex_cli?.authFound);
  const orReady = Boolean(providerStatus?.openrouter?.hasKey);
  const ocApiReady = Boolean(providerStatus?.opencode?.hasKey);
  const oaReady = Boolean(providerStatus?.openai?.hasKey);

  const savePatch = async (patch: Partial<PcSettings>, note?: string) => {
    setBusy(true);
    try {
      const next = { ...settings, ...patch };
      const res = await api.saveSettings(next);
      onSettingsSaved(res.settings);
      if (note) onToast?.("info", note);
    } catch (e) {
      onToast?.("error", e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const applyPreset = (preset: "auto" | "codex_cli" | "opencode_cli" | "openrouter" | "mercury") => {
    if (preset === "auto") {
      void savePatch(
        {
          non_voice_provider: "mercury",
          research_model: "auto",
          coding_model: "auto",
          review_model: "auto",
          judge_model: "auto",
        },
        "Reset all roles to Smart Auto."
      );
      return;
    }
    const label =
      preset === "codex_cli"
        ? "ChatGPT Codex Auth"
        : preset === "opencode_cli"
        ? "OpenCode CLI"
        : preset === "openrouter"
        ? "OpenRouter"
        : "Mercury";
    void savePatch(
      {
        non_voice_provider: preset,
        research_model: preset,
        coding_model: preset,
        review_model: preset,
        judge_model: preset,
      },
      `Switched Chat, Research, Coding, Review & Judge to ${label}.`
    );
  };

  const handleRefresh = async () => {
    setRefreshing(true);
    try {
      const latest = await api.fetchProviderModels(true);
      onProviderStatus?.(latest);
      onToast?.("info", "Scanned CLI & model lists.");
    } catch (e) {
      onToast?.("error", e instanceof Error ? e.message : String(e));
    } finally {
      setRefreshing(false);
    }
  };

  const ocModels = Array.from(
    new Set([settings.opencode_cli_model || "", ...(providerStatus?.opencode_cli?.models || [])])
  ).filter(Boolean);
  const cxModels = Array.from(
    new Set([
      settings.codex_cli_model || "",
      providerStatus?.codex_cli?.defaultModel || "",
      ...(providerStatus?.codex_cli?.models || []),
    ])
  ).filter(Boolean);
  const orModels = Array.from(
    new Set([
      settings.openrouter_model || "openai/gpt-5-mini",
      ...(providerStatus?.openrouter?.models || [
        "openai/gpt-5-mini",
        "openai/gpt-5",
        "openai/gpt-5-codex",
        "anthropic/claude-sonnet-4.5",
        "deepseek/deepseek-chat-v3-0324:free",
        "qwen/qwen3-coder:free",
      ]),
    ])
  ).filter(Boolean);
  const mercuryModels = Array.from(
    new Set([settings.inception_model_id || "mercury-3", ...discoveredInceptionModels, "mercury-3", "mercury-2.5", "mercury-2"])
  ).filter(Boolean);
  const liveModels = Array.from(
    new Set([settings.model_id || "gemini-4-live", ...discoveredModels, "gemini-4-live"])
  ).filter(Boolean);

  const renderRoleOptions = (extra: Array<{ value: string; label: string }> = []) => (
    <>
      {extra.map((o) => (
        <option key={o.value} value={o.value}>
          {o.label}
        </option>
      ))}
      <option value="opencode_cli">OpenCode CLI ({ocReady ? "Ready" : "Off"})</option>
      <option value="codex_cli">Codex ChatGPT Auth ({cxReady ? "Ready" : "Off"})</option>
      <option value="openrouter">OpenRouter ({orReady ? settings.openrouter_model || "Ready" : "No Key"})</option>
      <option value="mercury">Mercury ({settings.inception_model_id || "mercury-3"})</option>
      <option value="opencode">OpenCode API ({ocApiReady ? settings.opencode_model || "Ready" : "No Key"})</option>
      <option value="openai">OpenAI API ({oaReady ? settings.openai_model || "Ready" : "No Key"})</option>
      <option value="gemini_flash">Gemini 2.5 Flash</option>
      <option value="local_heuristic">Local Heuristic</option>
    </>
  );

  return (
    <div className={`provider-selector-card ${compact ? "is-compact" : ""}`}>
      <div className="provider-selector-head">
        <div className="provider-selector-title">
          <SlidersHorizontal size={14} />
          <span>Provider &amp; Model Selector</span>
          <span className="provider-status-chips">
            <span className={`prov-chip ${ocReady ? "ok" : ""}`}>OpenCode CLI</span>
            <span className={`prov-chip ${cxReady ? "ok" : ""}`}>Codex Auth</span>
            <span className={`prov-chip ${orReady ? "ok" : ""}`}>OpenRouter</span>
          </span>
        </div>
        <button
          type="button"
          className="btn btn-ghost"
          style={{ padding: "4px 8px", fontSize: 11 }}
          disabled={refreshing}
          onClick={() => void handleRefresh()}
          title="Rescan OpenCode CLI & Codex models"
        >
          <RefreshCw size={12} />
          {refreshing ? "Scanning..." : "Scan"}
        </button>
      </div>

      <div className="preset-row">
        <span className="preset-label">
          <Sparkles size={11} /> 1-Click All Roles:
        </span>
        <button type="button" className="chip" disabled={busy} onClick={() => applyPreset("auto")}>
          Smart Auto
        </button>
        <button type="button" className="chip chip-accent" disabled={busy} onClick={() => applyPreset("codex_cli")}>
          Codex Auth
        </button>
        <button type="button" className="chip chip-accent" disabled={busy} onClick={() => applyPreset("opencode_cli")}>
          OpenCode CLI
        </button>
        <button type="button" className="chip chip-accent" disabled={busy} onClick={() => applyPreset("openrouter")}>
          OpenRouter
        </button>
        <button type="button" className="chip" disabled={busy} onClick={() => applyPreset("mercury")}>
          Mercury
        </button>
      </div>

      {/* Role -> Provider selectors */}
      <div className="provider-roles-grid">
        <label className="role-select-box">
          <span>Judge / Verifier</span>
          <select
            className="select-field"
            disabled={busy}
            value={settings.judge_model || "auto"}
            onChange={(e) => void savePatch({ judge_model: e.target.value }, `Judge -> ${e.target.value}`)}
          >
            {renderRoleOptions([{ value: "auto", label: "Auto (Best Authed)" }])}
          </select>
        </label>

        <label className="role-select-box">
          <span>Coding Agent</span>
          <select
            className="select-field"
            disabled={busy}
            value={settings.coding_model || "auto"}
            onChange={(e) => void savePatch({ coding_model: e.target.value }, `Coding -> ${e.target.value}`)}
          >
            {renderRoleOptions([
              { value: "auto", label: "Auto (Best Free/CLI)" },
              { value: "hermes", label: "Hermes Agent" },
            ])}
          </select>
        </label>

        <label className="role-select-box">
          <span>Research Agent</span>
          <select
            className="select-field"
            disabled={busy}
            value={settings.research_model || "auto"}
            onChange={(e) => void savePatch({ research_model: e.target.value }, `Research -> ${e.target.value}`)}
          >
            {renderRoleOptions([
              { value: "auto", label: "Auto (Hermes / Web)" },
              { value: "hermes", label: "Hermes Agent" },
            ])}
          </select>
        </label>

        <label className="role-select-box">
          <span>Review / Audit</span>
          <select
            className="select-field"
            disabled={busy}
            value={settings.review_model || "auto"}
            onChange={(e) => void savePatch({ review_model: e.target.value }, `Review -> ${e.target.value}`)}
          >
            {renderRoleOptions([{ value: "auto", label: "Auto (Mercury / Free)" }])}
          </select>
        </label>

        <label className="role-select-box">
          <span>Non-Voice Chat</span>
          <select
            className="select-field"
            disabled={busy}
            value={
              settings.non_voice_provider === "gemini_flash"
                ? "gemini"
                : settings.non_voice_provider === "openai"
                ? "mercury"
                : settings.non_voice_provider || "mercury"
            }
            onChange={(e) =>
              void savePatch({ non_voice_provider: e.target.value }, `Non-Voice Chat -> ${e.target.value}`)
            }
          >
            <option value="mercury">Mercury ({settings.inception_model_id || "mercury-3"})</option>
            <option value="opencode_cli">OpenCode CLI ({ocReady ? "Ready" : "Off"})</option>
            <option value="codex_cli">Codex ChatGPT Auth ({cxReady ? "Ready" : "Off"})</option>
            <option value="openrouter">OpenRouter ({orReady ? settings.openrouter_model || "Ready" : "No Key"})</option>
            <option value="opencode">OpenCode API ({ocApiReady ? settings.opencode_model || "Ready" : "No Key"})</option>
            <option value="gemini">Google Gemini ({settings.gemini_text_model || "gemini-2.5-flash"})</option>
            <option value="nvidia">NVIDIA NIM ({settings.nvidia_model || "z-ai/glm-5.3-flash"})</option>
            <option value="cloudflare">Cloudflare Workers AI ({settings.cloudflare_model || "@cf/meta/llama-3.1-8b-instruct"})</option>
            <option value="zai">Z.ai ({settings.zai_model || "glm-4.7-flash"})</option>
            <option value="custom">
              Custom ({settings.custom_provider_model || "set base URL + model in Settings"})
            </option>
          </select>
        </label>
      </div>

      {/* Exact Model pickers */}
      <div className="provider-roles-grid" style={{ marginTop: 4 }}>
        <label className="role-select-box">
          <span>Codex Auth Model</span>
          <select
            className="select-field"
            disabled={busy}
            value={settings.codex_cli_model || ""}
            onChange={(e) => void savePatch({ codex_cli_model: e.target.value }, `Codex model -> ${e.target.value || "default"}`)}
          >
            <option value="">Default ({providerStatus?.codex_cli?.defaultModel || "Auto"})</option>
            {cxModels.map((m) => (
              <option key={m} value={m}>{m}</option>
            ))}
          </select>
        </label>

        <label className="role-select-box">
          <span>OpenCode CLI Model</span>
          <select
            className="select-field"
            disabled={busy}
            value={settings.opencode_cli_model || ""}
            onChange={(e) => void savePatch({ opencode_cli_model: e.target.value }, `OpenCode CLI model -> ${e.target.value || "default"}`)}
          >
            <option value="">CLI Default</option>
            {ocModels.map((m) => (
              <option key={m} value={m}>{m}</option>
            ))}
          </select>
        </label>

        <label className="role-select-box">
          <span>OpenRouter Model</span>
          <select
            className="select-field"
            disabled={busy}
            value={settings.openrouter_model || "openai/gpt-5-mini"}
            onChange={(e) => void savePatch({ openrouter_model: e.target.value }, `OpenRouter model -> ${e.target.value}`)}
          >
            {orModels.map((m) => (
              <option key={m} value={m}>{m}</option>
            ))}
          </select>
        </label>

        <label className="role-select-box">
          <span>Mercury Model</span>
          <select
            className="select-field"
            disabled={busy}
            value={settings.inception_model_id || "mercury-3"}
            onChange={(e) => void savePatch({ inception_model_id: e.target.value }, `Mercury model -> ${e.target.value}`)}
          >
            {mercuryModels.map((m) => (
              <option key={m} value={m}>{m}</option>
            ))}
          </select>
        </label>

        <label className="role-select-box">
          <span>Live Voice Model</span>
          <select
            className="select-field"
            disabled={busy}
            value={settings.model_id || "gemini-4-live"}
            onChange={(e) => void savePatch({ model_id: e.target.value }, `Live Voice model -> ${e.target.value}`)}
          >
            {liveModels.map((m) => (
              <option key={m} value={m}>{m}</option>
            ))}
          </select>
        </label>
      </div>
    </div>
  );
}
