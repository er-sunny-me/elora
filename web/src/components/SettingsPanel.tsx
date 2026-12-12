import { useEffect, useState } from "react";
import { Mic, RefreshCw, Save, Shield, Sliders } from "lucide-react";
import { api } from "../api";
import { McpPanel } from "./McpPanel";
import type { BrowserMicDevice } from "../audio/webAudioEngine";
import type {
  ChromeProfileInfo,
  EnvSources,
  McpServersOverview,
  PcAgentInfo,
  PcSettings,
  ProviderModelsStatus,
  ProviderTestResult,
  TelegramStatus,
  } from "../types";

interface SettingsPanelProps {
  /** Which half to show: the redesigned Settings page routes Voice
   * and Model & API to separate sections of this same form. */
  part?: "all" | "voice" | "model";
  /** MCP lives in Settings → Tools & MCP now; hide the embedded copy. */
  hideMcp?: boolean;
  settings: PcSettings;
  envSources: EnvSources;
  providerStatus?: ProviderModelsStatus | null;
  onProviderStatus?: (ps: ProviderModelsStatus) => void;
  mcpServers?: McpServersOverview | null;
  onMcpUpdated?: (ov: McpServersOverview) => void;
  telegramStatus?: TelegramStatus | null;
  browserMics: BrowserMicDevice[];
  chromeProfiles: ChromeProfileInfo[];
  pcAgents: PcAgentInfo[];
  onTestMic: (deviceId: string) => Promise<{ label: string; sampleRate: number; peakLevel: number }>;
  availableVoices: string[];
  languageModes: string[];
  discoveredModels: string[];
  discoveredInceptionModels: string[];
  onSettingsSaved: (s: PcSettings) => void;
  onDiscoveredModels: (models: string[]) => void;
  onDiscoveredInceptionModels: (models: string[]) => void;
  onToast: (level: "info" | "warn" | "error", msg: string) => void;
}

export function SettingsPanel({
  part = "all",
  hideMcp = false,
  settings,
  envSources,
  providerStatus,
  onProviderStatus,
  mcpServers,
  onMcpUpdated,
  telegramStatus,
  browserMics,
  chromeProfiles,
  pcAgents,
  onTestMic,
  availableVoices,
  languageModes,
  discoveredModels,
  discoveredInceptionModels,
  onSettingsSaved,
  onDiscoveredModels,
  onDiscoveredInceptionModels,
  onToast,
}: SettingsPanelProps) {
  const [draft, setDraft] = useState<PcSettings>(settings);
  const [saving, setSaving] = useState(false);
  const [fetchingLive, setFetchingLive] = useState(false);
  const [fetchingMercury, setFetchingMercury] = useState(false);
  const [fetchingOpenRouter, setFetchingOpenRouter] = useState(false);
  const [refreshingCli, setRefreshingCli] = useState(false);
  const [testingMic, setTestingMic] = useState(false);
  const [providerTests, setProviderTests] = useState<
    Record<string, { testing: boolean; result?: ProviderTestResult }>
  >({});
  const [micTestResult, setMicTestResult] = useState<string>("");

  useEffect(() => {
    setDraft(settings);
  }, [settings]);

  const handleSave = async () => {
    setSaving(true);
    try {
      const res = await api.saveSettings(draft);
      onSettingsSaved(res.settings);
      onToast("info", "Settings saved!");
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  };

  const handleFetchLive = async () => {
    if (!draft.api_key.trim()) {
      onToast("warn", "Enter Gemini API Key first.");
      return;
    }
    setFetchingLive(true);
    try {
      const res = await api.fetchLiveModels(draft.api_key);
      onDiscoveredModels(res.models);
      onToast("info", `Found ${res.models.length} live models.`);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setFetchingLive(false);
    }
  };

  const handleFetchMercury = async () => {
    if (!draft.inception_api_key.trim()) {
      onToast("warn", "Enter Inception API Key first.");
      return;
    }
    setFetchingMercury(true);
    try {
      const res = await api.fetchInceptionModels(draft.inception_api_key);
      onDiscoveredInceptionModels(res.models);
      onToast("info", `Found ${res.models.length} Mercury models.`);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setFetchingMercury(false);
    }
  };

  const handleFetchOpenRouter = async () => {
    setFetchingOpenRouter(true);
    try {
      const res = await api.fetchOpenRouterModels(draft.openrouter_api_key || "");
      const latest = await api.fetchProviderModels(false);
      onProviderStatus?.(latest);
      onToast("info", `Loaded ${res.models.length} OpenRouter models.`);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setFetchingOpenRouter(false);
    }
  };

  const handleRefreshProviders = async () => {
    setRefreshingCli(true);
    try {
      const latest = await api.fetchProviderModels(true);
      onProviderStatus?.(latest);
      onToast("info", "Refreshed OpenCode CLI & ChatGPT Codex CLI models.");
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setRefreshingCli(false);
    }
  };

  // "Test connection" sends the DRAFT key/model/base URL (unsaved values
  // included; a masked/blank key means the backend uses the saved one)
  // and shows the provider's real pass/fail + reason.
  const handleTestProvider = async (
    provider: string,
    apiKey: string,
    model: string,
    baseUrl = "",
    accountId = "",
    format = ""
  ) => {
    setProviderTests((prev) => ({ ...prev, [provider]: { testing: true } }));
    try {
      const result = await api.testProvider({
        provider, apiKey, model, baseUrl, accountId, format,
      });
      setProviderTests((prev) => ({
        ...prev,
        [provider]: { testing: false, result },
      }));
      if (result.ok) {
        onToast(
          "info",
          `${result.label || provider} connected (${result.model}, ${result.latencyMs}ms).`
        );
      } else {
        onToast("error", result.error || `${provider} test failed.`);
      }
    } catch (e) {
      const error = e instanceof Error ? e.message : String(e);
      setProviderTests((prev) => ({
        ...prev,
        [provider]: { testing: false, result: { ok: false, error } },
      }));
      onToast("error", error);
    }
  };

  const handleTestMic = async () => {
    setTestingMic(true);
    setMicTestResult("");
    try {
      const res = await onTestMic(draft.input_device);
      const peakPct = Math.round(res.peakLevel * 100);
      const msg = `Web Mic OK: ${res.label} @ ${res.sampleRate}Hz (Peak ${peakPct}%)`;
      setMicTestResult(msg);
      onToast("info", msg);
    } catch (e) {
      const err = e instanceof Error ? e.message : String(e);
      setMicTestResult(`Error: ${err}`);
      onToast("error", err);
    } finally {
      setTestingMic(false);
    }
  };

  const modelChoices = discoveredModels.includes(draft.model_id)
    ? discoveredModels
    : [draft.model_id, ...discoveredModels];
  const mercuryChoices = discoveredInceptionModels.includes(draft.inception_model_id)
    ? discoveredInceptionModels
    : [draft.inception_model_id, ...discoveredInceptionModels];
  const openrouterChoices = Array.from(
    new Set([
      draft.openrouter_model || "deepseek/deepseek-chat-v3-0324:free",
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
  const opencodeCliChoices = Array.from(
    new Set([
      draft.opencode_cli_model || "",
      ...(providerStatus?.opencode_cli?.models || []),
    ])
  ).filter(Boolean);
  const codexCliChoices = Array.from(
    new Set([
      draft.codex_cli_model || "",
      providerStatus?.codex_cli?.defaultModel || "",
      ...(providerStatus?.codex_cli?.models || []),
    ])
  ).filter(Boolean);

  const textProvider =
    draft.non_voice_provider === "gemini_flash"
      ? "gemini"
      : draft.non_voice_provider === "openai"
      ? "mercury"
      : draft.non_voice_provider || "mercury";

  const providerTestButton = (
    provider: string,
    apiKey: string,
    model: string,
    baseUrl = "",
    accountId = "",
    format = ""
  ) => {
    const state = providerTests[provider];
    return (
      <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
        <button
          type="button"
          className="btn btn-ghost"
          style={{ padding: "6px 10px", fontSize: 11, whiteSpace: "nowrap" }}
          disabled={Boolean(state?.testing)}
          onClick={() => void handleTestProvider(provider, apiKey, model, baseUrl, accountId, format)}
        >
          {state?.testing ? "Testing..." : "Test connection"}
        </button>
        {state?.result && (
          <span
            style={{
              fontSize: 11,
              color: state.result.ok ? "#6ee7b7" : "#fca5a5",
              maxWidth: 220,
            }}
          >
            {state.result.ok
              ? `Connected · ${state.result.model} · ${state.result.latencyMs}ms · "${state.result.reply}"`
              : state.result.error}
          </span>
        )}
      </div>
    );
  };

  // One config row per text-brain card; the card UI below renders these
  // so key/model/test/free-limit stay together and Settings stays clean.
  const providerCards: Array<{
    id: string;
    label: string;
    badge?: string;
    freeShort: string;
    freeLong: string;
    keyField: keyof PcSettings;
    keyPlaceholder: string;
    keyUrl?: string;
    modelField: keyof PcSettings;
    defaultModel: string;
    suggested: string[];
    note?: string;
  }> = [
    {
      id: "mercury",
      label: "Inception Mercury",
      badge: "Default",
      freeShort: "Existing default · fallback for every other provider",
      freeLong:
        "Rose's original text brain. If your chosen provider fails, Rose falls back here first, then Gemini.",
      keyField: "inception_api_key",
      keyPlaceholder: "Inception API key (sk-...)",
      modelField: "inception_model_id",
      defaultModel: "mercury-3",
      suggested: mercuryChoices,
    },
    {
      id: "gemini",
      label: "Google Gemini",
      badge: "Free",
      freeShort: "Free · Flash-Lite ~500/day · Gemma 4 ~14,400/day",
      freeLong:
        "Free tier (AI Studio): Flash-Lite ~500 requests/day, Gemma 4 ~14,400/day, main Flash only ~20/day.",
      keyField: "api_key",
      keyPlaceholder: "Gemini API key (same key as voice)",
      keyUrl: "https://aistudio.google.com/apikey",
      modelField: "gemini_text_model",
      defaultModel: "gemini-2.5-flash",
      suggested: ["gemini-2.5-flash-lite", "gemini-2.5-flash"],
      note: "Same Gemini key as voice — this only changes the text model.",
    },
    {
      id: "nvidia",
      label: "NVIDIA NIM",
      badge: "Free",
      freeShort: "Free · ~40 req/min · speed can be slow at times",
      freeLong:
        "Free tier: ~40 requests/minute, no published daily cap. Honest note: speed can be slow at times.",
      keyField: "nvidia_api_key",
      keyPlaceholder: "NVIDIA API key (nvapi-...)",
      keyUrl: "https://build.nvidia.com",
      modelField: "nvidia_model",
      defaultModel: "z-ai/glm-5.3-flash",
      suggested: [
        "z-ai/glm-5.3-flash",
        "nvidia/nemotron-3-ultra-550b-a55b",
        "moonshotai/kimi-k3.1-pro",
        "deepseek-ai/deepseek-v4.1-flash",
      ],
    },
    {
      id: "openrouter",
      label: "OpenRouter",
      badge: "Free models",
      freeShort: "Free · :free models 50/day (1,000/day after $10 credits)",
      freeLong:
        "Free tier: :free models 50 requests/day (1,000/day after a one-time $10 credit purchase). One key, many models.",
      keyField: "openrouter_api_key",
      keyPlaceholder: "OpenRouter API key (sk-or-v1-...)",
      keyUrl: "https://openrouter.ai/keys",
      modelField: "openrouter_model",
      defaultModel: "deepseek/deepseek-chat-v3-0324:free",
      suggested: openrouterChoices,
    },
    {
      id: "cloudflare",
      label: "Cloudflare Workers AI",
      badge: "Free",
      freeShort: "Free · 10,000 Neurons/day · needs your Account ID",
      freeLong:
        "Free tier: 10,000 Neurons/day. Needs your own Account ID in the URL (field below).",
      keyField: "cloudflare_api_key",
      keyPlaceholder: "Cloudflare API token (Workers AI permission)",
      keyUrl: "https://dash.cloudflare.com",
      modelField: "cloudflare_model",
      defaultModel: "@cf/meta/llama-3.1-8b-instruct",
      suggested: [
        "@cf/meta/llama-3.1-8b-instruct",
        "@cf/qwen/qwen2.5-coder-32b-instruct",
        "@cf/mistralai/mistral-small-3.1-24b-instruct",
      ],
    },
    {
      id: "zai",
      label: "Z.ai",
      badge: "Free · no card",
      freeShort: "Free · GLM Flash models · no card needed",
      freeLong:
        "Free: GLM-4.7-Flash / 4.5-Flash / 4.6V-Flash, no card needed. Concurrency 1-2 requests; long context (8K+) may be throttled.",
      keyField: "zai_api_key",
      keyPlaceholder: "Z.ai API key",
      keyUrl: "https://z.ai",
      modelField: "zai_model",
      defaultModel: "glm-4.7-flash",
      suggested: ["glm-4.7-flash", "glm-4.5-flash", "glm-4.6v-flash"],
    },
  ];


  const saveButton = (
    <button
      type="button"
      className="btn btn-cyan"
      style={{ marginTop: 14, width: "100%", padding: "10px 16px" }}
      disabled={saving}
      onClick={() => void handleSave()}
    >
      <Save size={15} />
      {saving ? "Saving..." : "Save Settings"}
    </button>
  );

  return (
    <div className={part === "all" ? "grid-2" : "settings-form-single"}>
      {/* Gemini Live & Voice */}
      {part !== "model" && (
      <div className="panel">
        <div className="panel-header">
          <div className="panel-title">
            <Sliders size={14} />
            Voice Configuration
          </div>
        </div>

        <div className="form-group">
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
            <label className="form-label">Gemini API Key</label>
            {envSources.api_key && (
              <span className="pill-badge" style={{ fontSize: 10 }}>
                Loaded from pc_agent/.env
              </span>
            )}
          </div>
          <input
            type="password"
            className="field"
            value={draft.api_key}
            onChange={(e) => setDraft({ ...draft, api_key: e.target.value })}
            placeholder="AIza... (or set GEMINI_API_KEY in pc_agent/.env)"
          />
        </div>

        <div className="form-group">
          <label className="form-label">Live API Model (Default: gemini-4-live)</label>
          <div style={{ display: "flex", gap: 8 }}>
            <select
              className="select-field"
              value={draft.model_id}
              onChange={(e) => setDraft({ ...draft, model_id: e.target.value })}
            >
              {modelChoices.map((m) => (
                <option key={m} value={m}>
                  {m}
                </option>
              ))}
            </select>
            <button
              type="button"
              className="btn btn-ghost"
              disabled={fetchingLive}
              onClick={() => void handleFetchLive()}
              style={{ whiteSpace: "nowrap" }}
            >
              <RefreshCw size={14} />
              {fetchingLive ? "Fetching..." : "Fetch"}
            </button>
          </div>
        </div>

        <div className="grid-2" style={{ gap: 10 }}>
          <div className="form-group">
            <label className="form-label">Voice</label>
            <select
              className="select-field"
              value={draft.voice_name}
              onChange={(e) => setDraft({ ...draft, voice_name: e.target.value })}
            >
              {availableVoices.map((v) => (
                <option key={v} value={v}>
                  {v}
                </option>
              ))}
            </select>
          </div>

          <div className="form-group">
            <label className="form-label">Language Mode</label>
            <select
              className="select-field"
              value={draft.language_mode}
              onChange={(e) => setDraft({ ...draft, language_mode: e.target.value })}
            >
              {languageModes.map((l) => (
                <option key={l} value={l}>
                  {l}
                </option>
              ))}
            </select>
          </div>
        </div>

        <div className="form-group">
          <label className="form-label">Browser Microphone (Web Audio + Echo Cancellation)</label>
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
            <select
              className="select-field"
              style={{ flex: 1, minWidth: 220 }}
              value={draft.input_device || "auto"}
              onChange={(e) => setDraft({ ...draft, input_device: e.target.value })}
            >
              <option value="auto">Auto (Browser Default Microphone)</option>
              {browserMics.map((d) => (
                <option key={d.deviceId} value={d.deviceId}>
                  {d.label}
                </option>
              ))}
            </select>
            <button
              type="button"
              className="btn btn-ghost"
              disabled={testingMic}
              onClick={() => void handleTestMic()}
            >
              <Mic size={14} />
              {testingMic ? "Testing..." : "Test Browser Mic"}
            </button>
          </div>
          {micTestResult && (
            <span style={{ fontSize: 12, color: "#7dd3fc", fontFamily: "var(--font-mono)" }}>
              {micTestResult}
            </span>
          )}
        </div>

        <label className="toggle-row">
          <input
            type="checkbox"
            checked={draft.local_speaker_playback ?? true}
            onChange={(e) =>
              setDraft({ ...draft, local_speaker_playback: e.target.checked })
            }
          />
          Play Rose&apos;s voice on PC speakers (dashboard stays silent while speakers are active)
        </label>

        <label className="toggle-row">
          <input
            type="checkbox"
            checked={draft.local_mic_input ?? false}
            onChange={(e) =>
              setDraft({ ...draft, local_mic_input: e.target.checked })
            }
          />
          Use PC microphone for live sessions (no browser tab needed to talk; her voice plays on PC speakers, and she can&apos;t hear you while she&apos;s speaking)
        </label>

        <div style={{ display: "flex", flexDirection: "column", gap: 8, marginTop: 4 }}>
          <div className="form-group" style={{ marginBottom: 4 }}>
            <label className="form-label">Real Google Chrome Profile (agent-browser)</label>
            <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
              <select
                className="select-field"
                style={{ flex: 1 }}
                value={draft.chrome_profile || "auto"}
                onChange={(e) => setDraft({ ...draft, chrome_profile: e.target.value })}
              >
                <option value="auto">
                  Auto — Main Chrome Profile
                  {chromeProfiles.find((p) => p.isMain)
                    ? ` (${chromeProfiles.find((p) => p.isMain)?.name || chromeProfiles.find((p) => p.isMain)?.id})`
                    : ""}
                </option>
                {chromeProfiles.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.label}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="btn btn-ghost"
                onClick={async () => {
                  try {
                    const res = await api.syncRealChrome(draft.chrome_profile);
                    if (res.ok) {
                      onToast("info", `Opened chrome://inspect in Chrome (${res.profile}) — enable Remote Debugging toggle once for live logged-in tabs.`);
                    }
                  } catch (e) {
                    onToast("error", e instanceof Error ? e.message : String(e));
                  }
                }}
                title="Open chrome://inspect/#remote-debugging in your real Chrome profile so Rose uses your signed-in tabs directly"
              >
                Sync Real Chrome
              </button>
            </div>
          </div>
          <label className="toggle-row">
            <input
              type="checkbox"
              checked={draft.browser_headed}
              onChange={(e) => setDraft({ ...draft, browser_headed: e.target.checked })}
            />
            Headed Real Chrome (--headed visible window + dashboard stream)
          </label>
          <label className="toggle-row">
            <input
              type="checkbox"
              checked={draft.wake_word_enabled}
              onChange={(e) => setDraft({ ...draft, wake_word_enabled: e.target.checked })}
            />
            Hands-Free Wake Word ("Hey Jarvis" / "Hey Rose" via ONNX)
          </label>
          {draft.wake_word_enabled && (
            <>
              <div className="grid-2" style={{ gap: 10 }}>
                <div className="form-group" style={{ marginBottom: 4 }}>
                  <label className="form-label">Wake Phrase Model</label>
                  <select
                    className="select-field"
                    value={draft.wake_word_mode || "both"}
                    onChange={(e) => setDraft({ ...draft, wake_word_mode: e.target.value })}
                  >
                    <option value="both">Both (Hey Jarvis + Hey Rose)</option>
                    <option value="hey_jarvis">Hey Jarvis only</option>
                    <option value="hey_rose">Hey Rose only</option>
                  </select>
                </div>
                <div className="form-group" style={{ marginBottom: 4 }}>
                  <label className="form-label">
                    Wake Threshold ({Number(draft.wake_word_threshold || 0.45).toFixed(2)})
                  </label>
                  <input
                    type="range"
                    min={0.2}
                    max={0.85}
                    step={0.05}
                    value={draft.wake_word_threshold ?? 0.45}
                    onChange={(e) =>
                      setDraft({ ...draft, wake_word_threshold: parseFloat(e.target.value) })
                    }
                  />
                </div>
              </div>
              <div className="grid-2" style={{ gap: 10 }}>
                <div className="form-group" style={{ marginBottom: 4 }}>
                  <label className="form-label">
                    Confirm Ramp ({(draft.wake_word_confirm_ramp ?? 0.15).toFixed(2)})
                  </label>
                  <input
                    type="range"
                    min={0}
                    max={0.9}
                    step={0.05}
                    value={draft.wake_word_confirm_ramp ?? 0.15}
                    onChange={(e) =>
                      setDraft({ ...draft, wake_word_confirm_ramp: parseFloat(e.target.value) })
                    }
                  />
                  <small>Neighbour-frame bar for the false-positive guard — 0 turns the guard off.</small>
                </div>
                <label className="toggle-row">
                  <input
                    type="checkbox"
                    checked={draft.wake_word_multi_align ?? true}
                    onChange={(e) =>
                      setDraft({ ...draft, wake_word_multi_align: e.target.checked })
                    }
                  />
                  Multi-alignment scoring (catches borderline phrases, ~2x wake CPU)
                </label>
              </div>
            </>
          )}
          <div className="form-group" style={{ marginBottom: 4 }}>
            <label className="form-label">
              Mic Noise Gate ({Math.round((draft.mic_noise_gate || 0) * 100)}%)
            </label>
            <input
              type="range"
              min={0}
              max={0.12}
              step={0.01}
              value={draft.mic_noise_gate ?? 0}
              onChange={(e) =>
                setDraft({ ...draft, mic_noise_gate: parseFloat(e.target.value) })
              }
            />
          </div>
          <label className="toggle-row">
            <input
              type="checkbox"
              checked={draft.send_screenshots}
              onChange={(e) => setDraft({ ...draft, send_screenshots: e.target.checked })}
            />
            Screen Vision (Stream PC screenshots to Gemini Live)
          </label>
          <label className="toggle-row">
            <input
              type="checkbox"
              checked={draft.click_overlay_enabled !== false}
              onChange={(e) => setDraft({ ...draft, click_overlay_enabled: e.target.checked })}
            />
            Click Highlight Ring (On-screen cyan/rose target flash at mouse clicks)
          </label>
          <label className="toggle-row">
            <input
              type="checkbox"
              checked={Boolean(draft.floating_hud_on_start)}
              onChange={(e) => setDraft({ ...draft, floating_hud_on_start: e.target.checked })}
            />
            Desktop Rose widget on startup (floating Rose — off by default)
          </label>
          <label className="form-group">
            Approval level
            <select className="select-field" value={draft.approval_level}
              onChange={(e) => setDraft({ ...draft, approval_level: e.target.value as PcSettings["approval_level"] })}>
              <option value="ask">Ask before changes</option>
              <option value="balanced">Balanced</option>
              <option value="full_auto">Full auto for routine tasks</option>
              <option value="full_access">Full access (Zero popups — auto complete any task)</option>
            </select>
            <small>{draft.approval_level === "ask" ? "Reading and searching run directly. Changes require approval."
              : draft.approval_level === "full_access" ? "Unrestricted mode: ZERO Windows permission popups. Rose executes PowerShell, app launches, UI automation, files and browser tasks continuously until complete."
              : draft.approval_level === "full_auto" ? "Allows UI clicks/typing, browser actions, app launches, agent calls, new files and HTTPS links directly. Only PowerShell commands, file overwrites and credential autofill ask."
              : "Volume, media, scrolling and saved notes run directly."}</small>
          </label>
        </div>
        {/* Voice provider: Gemini Live is the default, tested path.
            OpenAI Realtime sits below it, clearly labelled Testing
            phase — built + mock-tested, not yet live-verified. */}
        <div
          style={{
            border: "1px solid var(--border-subtle)",
            borderRadius: 12,
            padding: "12px 14px",
            marginTop: 12,
            background: "rgba(255,255,255,0.02)",
            display: "flex",
            flexDirection: "column",
            gap: 8,
          }}
        >
          <div style={{ fontSize: 13, fontWeight: 700, color: "var(--text-primary)" }}>
            Voice Provider
          </div>
          {(
            [
              {
                id: "gemini_live",
                label: "Gemini Live",
                badge: "Default",
                desc: "Rose's tested voice — uses the Gemini settings above.",
              },
              {
                id: "openai_realtime",
                label: "OpenAI Realtime",
                badge: "Testing phase",
                desc: "For users with an OpenAI key. Not live-verified yet — try it and report back.",
              },
            ] as const
          ).map((option) => {
            const selected =
              (draft.voice_provider || "gemini_live") === option.id;
            return (
              <div
                key={option.id}
                style={{
                  border: `1px solid ${selected ? "var(--border-glow)" : "var(--border-subtle)"}`,
                  borderRadius: 12,
                  padding: "10px 12px",
                  background: selected ? "rgba(56,189,248,0.06)" : "transparent",
                }}
              >
                <button
                  type="button"
                  onClick={() =>
                    setDraft({ ...draft, voice_provider: option.id })
                  }
                  style={{
                    display: "flex", alignItems: "center", gap: 10,
                    width: "100%", background: "none", border: "none",
                    padding: 0, cursor: "pointer", textAlign: "left",
                    color: "var(--text-primary)",
                  }}
                >
                  <span
                    style={{
                      width: 16, height: 16, borderRadius: "50%", flexShrink: 0,
                      border: `2px solid ${selected ? "var(--accent-cyan)" : "var(--text-muted)"}`,
                      background: selected ? "var(--accent-cyan)" : "transparent",
                      boxShadow: selected ? "inset 0 0 0 3px var(--bg-surface)" : "none",
                    }}
                  />
                  <span style={{ flex: 1, minWidth: 0 }}>
                    <span style={{ fontSize: 13, fontWeight: 700 }}>
                      {option.label}
                      <span
                        className="pill-badge"
                        style={{
                          fontSize: 10, marginLeft: 8,
                          color: option.id === "openai_realtime" ? "#fcd34d" : undefined,
                        }}
                      >
                        {option.badge}
                      </span>
                    </span>
                    <span
                      style={{
                        display: "block", fontSize: 11.5,
                        color: "var(--text-secondary)", marginTop: 1,
                      }}
                    >
                      {option.desc}
                    </span>
                  </span>
                  {selected && (
                    <span className="pill-badge" style={{ fontSize: 10, color: "#6ee7b7" }}>
                      ● In use
                    </span>
                  )}
                </button>
                {selected && option.id === "openai_realtime" && (
                  <div style={{ marginTop: 10, display: "flex", flexDirection: "column", gap: 8 }}>
                    <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                      <input
                        type="password"
                        className="field"
                        style={{ flex: "1 1 200px" }}
                        value={draft.openai_api_key || ""}
                        onChange={(e) =>
                          setDraft({ ...draft, openai_api_key: e.target.value })
                        }
                        placeholder="OpenAI API key (sk-...)"
                      />
                      <input
                        className="field"
                        style={{ flex: "1 1 160px" }}
                        value={draft.openai_realtime_model || "gpt-realtime-2.1"}
                        onChange={(e) =>
                          setDraft({ ...draft, openai_realtime_model: e.target.value })
                        }
                        placeholder="Model (gpt-realtime-2.1)"
                      />
                      <input
                        className="field"
                        style={{ flex: "0 1 120px" }}
                        value={draft.openai_realtime_voice || "alloy"}
                        onChange={(e) =>
                          setDraft({ ...draft, openai_realtime_voice: e.target.value })
                        }
                        placeholder="Voice (alloy)"
                      />
                    </div>
                    <div style={{ fontSize: 11.5, color: "var(--text-secondary)" }}>
                      Honest limits: live audio, barge-in and tool flow
                      are not verified yet, and screen video is not
                      streamed (Rose can still screenshot with tools).
                      Save Settings, then Start talking. Switch back to
                      Gemini Live anytime.
                    </div>
                  </div>
                )}
              </div>
            );
          })}
        </div>
        {part === "voice" && saveButton}
      </div>
      )}

      {/* Inception Mercury & Search */}
      {part !== "voice" && (
      <div className="panel" style={{ display: "flex", flexDirection: "column" }}>
        <div className="panel-header">
          <div className="panel-title">
            <Shield size={14} />
            Non-Voice LLM, Search & Hotkey
          </div>
        </div>

        <div className="form-group">
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
            <label className="form-label">Inception Labs API Key (Mercury Non-Voice & Cron)</label>
            {envSources.inception_api_key && (
              <span className="pill-badge" style={{ fontSize: 10 }}>
                Loaded from pc_agent/.env
              </span>
            )}
          </div>
          <input
            type="password"
            className="field"
            value={draft.inception_api_key}
            onChange={(e) => setDraft({ ...draft, inception_api_key: e.target.value })}
            placeholder="sk-... (or set INCEPTION_API_KEY in pc_agent/.env)"
          />
        </div>

        <div className="grid-2" style={{ gap: 10 }}>
          <div className="form-group">
            <label className="form-label">Mercury Model</label>
            <div style={{ display: "flex", gap: 6 }}>
              <select
                className="select-field"
                value={draft.inception_model_id}
                onChange={(e) => setDraft({ ...draft, inception_model_id: e.target.value })}
              >
                {mercuryChoices.map((m) => (
                  <option key={m} value={m}>
                    {m}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="btn btn-ghost"
                disabled={fetchingMercury}
                onClick={() => void handleFetchMercury()}
              >
                <RefreshCw size={14} />
              </button>
            </div>
          </div>

          <div className="form-group">
            <label className="form-label">Reasoning Effort</label>
            <select
              className="select-field"
              value={draft.mercury_reasoning_effort}
              onChange={(e) =>
                setDraft({ ...draft, mercury_reasoning_effort: e.target.value })
              }
            >
              <option value="high">high</option>
              <option value="medium">medium</option>
              <option value="low">low</option>
            </select>
          </div>
        </div>

        <div className="form-group">
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
            <label className="form-label">
              Tavily Search API Key (Optional — Free DDG/Gemini Fallback)
            </label>
            {envSources.tavily_api_key && (
              <span className="pill-badge" style={{ fontSize: 10 }}>
                Loaded from pc_agent/.env
              </span>
            )}
          </div>
          <input
            type="password"
            className="field"
            value={draft.tavily_api_key}
            onChange={(e) => setDraft({ ...draft, tavily_api_key: e.target.value })}
            placeholder="tvly-... (or set TAVILY_API_KEY in pc_agent/.env)"
          />
        </div>

        <label className="toggle-row" style={{ marginBottom: 12 }}>
          <input
            type="checkbox"
            checked={draft.use_inception_for_non_voice}
            onChange={(e) =>
              setDraft({ ...draft, use_inception_for_non_voice: e.target.checked })
            }
          />
          Use Mercury LLM for Non-Voice & Background Cron Tasks
        </label>

        <div style={{ fontSize: 12, color: "var(--text-secondary)", marginBottom: 10 }}>
          Global Wake-Up Hotkey: <strong>Ctrl + Alt + G</strong> (works from any Windows app)
        </div>

        {/* Multi-provider TEXT brain: one clean card per provider.
            Only the chosen card is expanded (key + model + test in one
            place); the rest are single rows so Settings stays uncluttered.
            Voice provider choice is separate, in Settings -> Voice. */}
        <div
          style={{
            border: "1px solid var(--border-subtle)",
            borderRadius: 12,
            padding: "12px 14px",
            marginBottom: 14,
            background: "rgba(255,255,255,0.02)",
            display: "flex",
            flexDirection: "column",
            gap: 8,
          }}
        >
          <div>
            <div style={{ fontSize: 13, fontWeight: 700, color: "var(--text-primary)" }}>
              Text Brain — pick your AI provider
            </div>
            <div style={{ fontSize: 11.5, color: "var(--text-secondary)", marginTop: 2 }}>
              Runs text chat, background and cron tasks. Tap a provider to
              set it up, test it, then Save Settings. If it ever fails,
              Rose falls back to Mercury, then Gemini — and tells you.
              Keys stay encrypted on this PC.
            </div>
          </div>

          {providerCards.map((card) => {
            const selected = textProvider === card.id;
            const keyValue = String(draft[card.keyField] || "");
            const modelValue = String(draft[card.modelField] || card.defaultModel);
            const ready =
              Boolean(keyValue.trim()) &&
              Boolean(modelValue.trim()) &&
              (card.id !== "cloudflare" ||
                Boolean((draft.cloudflare_account_id || "").trim()));
            return (
              <div
                key={card.id}
                style={{
                  border: `1px solid ${selected ? "var(--border-glow)" : "var(--border-subtle)"}`,
                  borderRadius: 12,
                  padding: "10px 12px",
                  background: selected ? "rgba(56,189,248,0.06)" : "transparent",
                }}
              >
                <button
                  type="button"
                  onClick={() =>
                    setDraft({ ...draft, non_voice_provider: card.id })
                  }
                  style={{
                    display: "flex", alignItems: "center", gap: 10,
                    width: "100%", background: "none", border: "none",
                    padding: 0, cursor: "pointer", textAlign: "left",
                    color: "var(--text-primary)",
                  }}
                >
                  <span
                    style={{
                      width: 16, height: 16, borderRadius: "50%", flexShrink: 0,
                      border: `2px solid ${selected ? "var(--accent-cyan)" : "var(--text-muted)"}`,
                      background: selected ? "var(--accent-cyan)" : "transparent",
                      boxShadow: selected ? "inset 0 0 0 3px var(--bg-surface)" : "none",
                    }}
                  />
                  <span style={{ flex: 1, minWidth: 0 }}>
                    <span style={{ fontSize: 13, fontWeight: 700 }}>
                      {card.label}
                      {card.badge && (
                        <span className="pill-badge" style={{ fontSize: 10, marginLeft: 8 }}>
                          {card.badge}
                        </span>
                      )}
                    </span>
                    <span
                      style={{
                        display: "block", fontSize: 11.5,
                        color: "var(--text-secondary)", marginTop: 1,
                        whiteSpace: "nowrap", overflow: "hidden",
                        textOverflow: "ellipsis",
                      }}
                    >
                      {card.freeShort}
                    </span>
                  </span>
                  <span
                    className="pill-badge"
                    style={{
                      fontSize: 10, flexShrink: 0,
                      color: ready ? "#6ee7b7" : "var(--text-muted)",
                    }}
                  >
                    {selected ? "● In use" : ready ? "Ready" : "No key yet"}
                  </span>
                </button>

                {selected && (
                  <div style={{ marginTop: 10, display: "flex", flexDirection: "column", gap: 8 }}>
                    <div style={{ fontSize: 11.5, color: "var(--text-secondary)" }}>
                      {card.freeLong}
                      {card.keyUrl && (
                        <>
                          {" "}
                          <a href={card.keyUrl} target="_blank" rel="noreferrer">
                            Get a free key ↗
                          </a>
                        </>
                      )}
                    </div>
                    {card.note && (
                      <div style={{ fontSize: 11.5, color: "var(--text-secondary)" }}>
                        {card.note}
                      </div>
                    )}
                    <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                      <input
                        type="password"
                        className="field"
                        style={{ flex: "1 1 200px" }}
                        value={keyValue}
                        onChange={(e) =>
                          setDraft({ ...draft, [card.keyField]: e.target.value })
                        }
                        placeholder={card.keyPlaceholder}
                      />
                      <input
                        className="field"
                        style={{ flex: "1 1 200px" }}
                        value={modelValue}
                        list={`models-${card.id}`}
                        onChange={(e) =>
                          setDraft({ ...draft, [card.modelField]: e.target.value })
                        }
                        placeholder="Model"
                      />
                      <datalist id={`models-${card.id}`}>
                        {card.suggested.map((m) => (
                          <option key={m} value={m} />
                        ))}
                      </datalist>
                      {card.id === "openrouter" && (
                        <button
                          type="button"
                          className="btn btn-ghost"
                          disabled={fetchingOpenRouter}
                          onClick={() => void handleFetchOpenRouter()}
                          title="Fetch live OpenRouter models"
                        >
                          <RefreshCw size={13} />
                        </button>
                      )}
                    </div>
                    {card.id === "cloudflare" && (
                      <div>
                        <input
                          className="field"
                          value={draft.cloudflare_account_id || ""}
                          onChange={(e) =>
                            setDraft({ ...draft, cloudflare_account_id: e.target.value })
                          }
                          placeholder="Cloudflare Account ID (dash.cloudflare.com → right sidebar)"
                        />
                        <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 4 }}>
                          Workers AI needs your Account ID — Rose builds the
                          API URL from it. The token needs Workers AI permission.
                        </div>
                      </div>
                    )}
                    <div style={{ display: "flex", alignItems: "flex-start", gap: 10 }}>
                      {providerTestButton(
                        card.id,
                        keyValue,
                        modelValue,
                        "",
                        card.id === "cloudflare"
                          ? draft.cloudflare_account_id || ""
                          : ""
                      )}
                      <span style={{ fontSize: 11, color: "var(--text-muted)", paddingTop: 6 }}>
                        Test sends one tiny real request. Tool calling
                        depends on the model you pick.
                      </span>
                    </div>
                  </div>
                )}
              </div>
            );
          })}

          {/* Custom provider — its own clean card, three API formats. */}
          <div
            style={{
              border: `1px solid ${textProvider === "custom" ? "var(--border-glow)" : "var(--border-subtle)"}`,
              borderRadius: 12,
              padding: "10px 12px",
              background: textProvider === "custom" ? "rgba(56,189,248,0.06)" : "transparent",
            }}
          >
            <button
              type="button"
              onClick={() => setDraft({ ...draft, non_voice_provider: "custom" })}
              style={{
                display: "flex", alignItems: "center", gap: 10, width: "100%",
                background: "none", border: "none", padding: 0,
                cursor: "pointer", textAlign: "left", color: "var(--text-primary)",
              }}
            >
              <span
                style={{
                  width: 16, height: 16, borderRadius: "50%", flexShrink: 0,
                  border: `2px solid ${textProvider === "custom" ? "var(--accent-cyan)" : "var(--text-muted)"}`,
                  background: textProvider === "custom" ? "var(--accent-cyan)" : "transparent",
                  boxShadow: textProvider === "custom" ? "inset 0 0 0 3px var(--bg-surface)" : "none",
                }}
              />
              <span style={{ flex: 1, minWidth: 0 }}>
                <span style={{ fontSize: 13, fontWeight: 700 }}>Custom provider</span>
                <span
                  style={{
                    display: "block", fontSize: 11.5, color: "var(--text-secondary)",
                    marginTop: 1, whiteSpace: "nowrap", overflow: "hidden",
                    textOverflow: "ellipsis",
                  }}
                >
                  Your own server or gateway — OpenAI, Anthropic or Gemini format
                </span>
              </span>
              <span
                className="pill-badge"
                style={{
                  fontSize: 10, flexShrink: 0,
                  color:
                    draft.custom_provider_base_url && draft.custom_provider_model
                      ? "#6ee7b7"
                      : "var(--text-muted)",
                }}
              >
                {textProvider === "custom"
                  ? "● In use"
                  : draft.custom_provider_base_url && draft.custom_provider_model
                  ? "Ready"
                  : "Not set up"}
              </span>
            </button>

            {textProvider === "custom" && (
              <div style={{ marginTop: 10, display: "flex", flexDirection: "column", gap: 8 }}>
                <div
                  style={{
                    display: "flex", gap: 4, padding: 3, borderRadius: 10,
                    border: "1px solid var(--border-subtle)",
                    background: "rgba(255,255,255,0.02)", alignSelf: "flex-start",
                  }}
                >
                  {(
                    [
                      ["openai", "OpenAI"],
                      ["anthropic", "Anthropic"],
                      ["gemini", "Gemini"],
                    ] as const
                  ).map(([fmt, label]) => {
                    const active = (draft.custom_provider_format || "openai") === fmt;
                    return (
                      <button
                        key={fmt}
                        type="button"
                        onClick={() =>
                          setDraft({ ...draft, custom_provider_format: fmt })
                        }
                        style={{
                          border: "none", borderRadius: 8, padding: "5px 12px",
                          fontSize: 12, fontWeight: 600, cursor: "pointer",
                          background: active ? "var(--accent-cyan)" : "transparent",
                          color: active ? "#082f49" : "var(--text-secondary)",
                        }}
                      >
                        {label}
                      </button>
                    );
                  })}
                </div>
                <div style={{ fontSize: 11.5, color: "var(--text-secondary)" }}>
                  {(draft.custom_provider_format || "openai") === "anthropic"
                    ? "Anthropic format: POST /v1/messages with x-api-key. Example base URL: https://api.anthropic.com"
                    : (draft.custom_provider_format || "openai") === "gemini"
                    ? "Gemini format: native :generateContent with x-goog-api-key. Example base URL: https://generativelanguage.googleapis.com"
                    : "OpenAI format: POST /chat/completions with a Bearer key. Example: http://localhost:11434/v1 (Ollama), LM Studio, vLLM or a gateway."}
                  {" "}Tool calling is mapped in all three formats — the
                  model itself must support it.
                </div>
                <input
                  className="field"
                  value={draft.custom_provider_base_url || ""}
                  onChange={(e) =>
                    setDraft({ ...draft, custom_provider_base_url: e.target.value })
                  }
                  placeholder="Base URL"
                />
                <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                  <input
                    type="password"
                    className="field"
                    style={{ flex: "1 1 200px" }}
                    value={draft.custom_provider_api_key || ""}
                    onChange={(e) =>
                      setDraft({ ...draft, custom_provider_api_key: e.target.value })
                    }
                    placeholder="API key (optional for local servers)"
                  />
                  <input
                    className="field"
                    style={{ flex: "1 1 200px" }}
                    value={draft.custom_provider_model || ""}
                    onChange={(e) =>
                      setDraft({ ...draft, custom_provider_model: e.target.value })
                    }
                    placeholder="Model name"
                  />
                </div>
                {providerTestButton(
                  "custom",
                  draft.custom_provider_api_key || "",
                  draft.custom_provider_model || "",
                  draft.custom_provider_base_url || "",
                  "",
                  draft.custom_provider_format || "openai"
                )}
              </div>
            )}
          </div>

          <div style={{ fontSize: 11.5, color: "var(--text-muted)" }}>
            OpenCode CLI / Codex Auth are still available for chat in the
            provider selector.
          </div>
        </div>

        <div
          style={{
            border: "1px solid var(--border-subtle)",
            borderRadius: 10,
            padding: "10px 12px",
            marginBottom: 14,
            background: "rgba(255,255,255,0.02)",
            display: "flex",
            flexDirection: "column",
            gap: 10,
          }}
        >
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
            <div style={{ fontSize: 12.5, fontWeight: 700, color: "var(--text-primary)" }}>
              External Providers, CLI Auth &amp; Judge Routing
            </div>
            <button
              type="button"
              className="btn btn-ghost"
              style={{ padding: "4px 9px", fontSize: 11 }}
              disabled={refreshingCli}
              onClick={() => void handleRefreshProviders()}
            >
              <RefreshCw size={12} />
              {refreshingCli ? "Scanning..." : "Refresh CLIs"}
            </button>
          </div>

          <div>
            <div className="form-group" style={{ marginBottom: 0 }}>
              <label className="form-label">Judge / Verifier Provider</label>
              <select
                className="select-field"
                value={draft.judge_model || "auto"}
                onChange={(e) => setDraft({ ...draft, judge_model: e.target.value })}
              >
                <option value="auto">Auto (Best Authed)</option>
                <option value="openrouter">OpenRouter ({draft.openrouter_model || "deepseek/deepseek-chat-v3-0324:free"})</option>
                <option value="opencode_cli">OpenCode CLI ({providerStatus?.opencode_cli?.installed ? "Ready" : "Off"})</option>
                <option value="codex_cli">Codex Auth CLI ({providerStatus?.codex_cli?.installed && providerStatus?.codex_cli?.authFound ? "Ready" : "Off"})</option>
                <option value="opencode">OpenCode Zen ({draft.opencode_model || "gpt-5-codex"})</option>
                <option value="openai">OpenAI ({draft.openai_model || "gpt-5-mini"})</option>
                <option value="gemini_flash">Gemini 2.5 Flash</option>
                <option value="local_heuristic">Local Heuristic</option>
              </select>
            </div>

          </div>

          <div className="grid-3" style={{ gap: 10 }}>
            <div className="form-group" style={{ marginBottom: 0 }}>
              <label className="form-label">Coding Agent Provider</label>
              <select
                className="select-field"
                value={draft.coding_model || "auto"}
                onChange={(e) => setDraft({ ...draft, coding_model: e.target.value })}
              >
                <option value="auto">Auto (Free/CLI)</option>
                <option value="opencode_cli">OpenCode CLI</option>
                <option value="codex_cli">Codex Auth CLI</option>
                <option value="openrouter">OpenRouter</option>
                <option value="mercury">Mercury</option>
                <option value="hermes">Hermes Agent</option>
                <option value="opencode">OpenCode Zen</option>
                <option value="openai">OpenAI</option>
                <option value="gemini_flash">Gemini 2.5 Flash</option>
              </select>
            </div>

            <div className="form-group" style={{ marginBottom: 0 }}>
              <label className="form-label">Research Agent Provider</label>
              <select
                className="select-field"
                value={draft.research_model || "auto"}
                onChange={(e) => setDraft({ ...draft, research_model: e.target.value })}
              >
                <option value="auto">Auto (Hermes / Web)</option>
                <option value="hermes">Hermes Agent</option>
                <option value="opencode_cli">OpenCode CLI</option>
                <option value="codex_cli">Codex Auth CLI</option>
                <option value="openrouter">OpenRouter</option>
                <option value="mercury">Mercury</option>
                <option value="gemini_flash">Gemini 2.5 Flash</option>
              </select>
            </div>

            <div className="form-group" style={{ marginBottom: 0 }}>
              <label className="form-label">Review Agent Provider</label>
              <select
                className="select-field"
                value={draft.review_model || "auto"}
                onChange={(e) => setDraft({ ...draft, review_model: e.target.value })}
              >
                <option value="auto">Auto (Mercury / Free)</option>
                <option value="opencode_cli">OpenCode CLI</option>
                <option value="codex_cli">Codex Auth CLI</option>
                <option value="openrouter">OpenRouter</option>
                <option value="mercury">Mercury</option>
                <option value="opencode">OpenCode Zen</option>
                <option value="openai">OpenAI</option>
                <option value="gemini_flash">Gemini 2.5 Flash</option>
                <option value="local_heuristic">Local Heuristic</option>
              </select>
            </div>
          </div>

          {/* OpenCode CLI (Free local login) */}
          <div className="grid-2" style={{ gap: 10 }}>
            <div className="form-group" style={{ marginBottom: 0 }}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 6 }}>
                <label className="form-label">OpenCode CLI Model</label>
                <span className="pill-badge" style={{ fontSize: 10, color: providerStatus?.opencode_cli?.installed ? "#6ee7b7" : "#fca5a5" }}>
                  {providerStatus?.opencode_cli?.installed ? "CLI Ready" : "Not Found"}
                </span>
              </div>
              <select
                className="select-field"
                value={draft.opencode_cli_model || ""}
                onChange={(e) => setDraft({ ...draft, opencode_cli_model: e.target.value })}
              >
                <option value="">CLI Default</option>
                {opencodeCliChoices.map((m) => (
                  <option key={m} value={m}>{m}</option>
                ))}
              </select>
            </div>

            {/* ChatGPT Codex CLI (Subscription Auth) */}
            <div className="form-group" style={{ marginBottom: 0 }}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 6 }}>
                <label className="form-label">Codex CLI Model (ChatGPT Auth)</label>
                <span
                  className="pill-badge"
                  style={{
                    fontSize: 10,
                    color: providerStatus?.codex_cli?.installed && providerStatus?.codex_cli?.authFound
                      ? "#6ee7b7"
                      : providerStatus?.codex_cli?.installed
                      ? "#fcd34d"
                      : "#fca5a5",
                  }}
                >
                  {providerStatus?.codex_cli?.installed
                    ? providerStatus?.codex_cli?.authFound
                      ? "ChatGPT Auth Ready"
                      : "CLI Ready (Login needed)"
                    : "Not Found"}
                </span>
              </div>
              <select
                className="select-field"
                value={draft.codex_cli_model || ""}
                onChange={(e) => setDraft({ ...draft, codex_cli_model: e.target.value })}
              >
                <option value="">Default ({providerStatus?.codex_cli?.defaultModel || "Auto"})</option>
                {codexCliChoices.map((m) => (
                  <option key={m} value={m}>{m}</option>
                ))}
              </select>
            </div>
          </div>

          {/* OpenCode Zen API (Judge/roles; text brain keys are above) */}
          <div>
          </div>
        </div>

        <div
          style={{
            border: "1px solid var(--border-subtle)",
            borderRadius: 10,
            padding: "8px 10px",
            marginBottom: 14,
            background: "rgba(255,255,255,0.02)",
          }}
        >
          <div style={{ fontSize: 12, fontWeight: 600, marginBottom: 6 }}>
            Detected PC Agents & Routing ({pcAgents.filter((a) => a.installed).length} installed)
          </div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
            {pcAgents
              .filter((a) => a.installed)
              .map((a) => (
                <span
                  key={a.id}
                  className="pill-badge"
                  style={{ fontSize: 11 }}
                  title={a.summary || a.domains.join(", ")}
                >
                  {a.label}
                  {a.id === "hermes" ? " (Research Best)" : a.headlessCapable ? " (CLI)" : ""}
                </span>
              ))}
          </div>
        </div>

        {!hideMcp && (
          <McpPanel
            mcpServers={mcpServers}
            onMcpUpdated={onMcpUpdated || (() => {})}
            onToast={onToast}
          />
        )}

        {/* Telegram Remote PC Bridge */}
        <div
          style={{
            border: "1px solid rgba(56, 189, 248, 0.22)",
            borderRadius: 12,
            padding: "10px 12px",
            marginBottom: 14,
            background: "rgba(15, 23, 42, 0.45)",
          }}
        >
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, marginBottom: 8 }}>
            <div style={{ fontSize: 12, fontWeight: 700, color: "#bae6fd" }}>
              Telegram Remote PC Bridge (Phone Control)
            </div>
            <span className="pill-badge" style={{ fontSize: 10 }}>
              {telegramStatus?.running
                ? `LIVE @${telegramStatus.botUsername || "bot"}`
                : telegramStatus?.enabled
                ? "Configured (stopped)"
                : "Disabled"}
            </span>
          </div>
          <label className="toggle-row" style={{ marginBottom: 8 }}>
            <input
              type="checkbox"
              checked={Boolean(draft.telegram_enabled)}
              onChange={(e) => setDraft({ ...draft, telegram_enabled: e.target.checked })}
            />
            Enable Telegram Remote PC Control (DPAPI token + strict Chat ID whitelist)
          </label>
          <div className="grid-2" style={{ gap: 8 }}>
            <input
              type="password"
              className="field"
              value={draft.telegram_bot_token || ""}
              onChange={(e) => setDraft({ ...draft, telegram_bot_token: e.target.value })}
              placeholder="Bot Token from @BotFather"
            />
            <input
              className="field"
              value={draft.telegram_allowed_chat_ids || ""}
              onChange={(e) => setDraft({ ...draft, telegram_allowed_chat_ids: e.target.value })}
              placeholder="Allowed Chat IDs (e.g. 123456789)"
            />
          </div>
          <div style={{ display: "flex", gap: 8, marginTop: 8, flexWrap: "wrap" }}>
            <button
              type="button"
              className="btn btn-ghost"
              style={{ padding: "4px 10px", fontSize: 11 }}
              onClick={async () => {
                try {
                  const res = await api.detectTelegramChatId();
                  if (res.ok && res.chatId) {
                    setDraft((d) => ({ ...d, telegram_allowed_chat_ids: res.chatId }));
                    onToast("info", `Detected Chat ID: ${res.chatId} (click Save Settings to apply)`);
                  } else {
                    onToast("warn", res.error || "Send /start to your bot first.");
                  }
                } catch (e) {
                  onToast("error", e instanceof Error ? e.message : String(e));
                }
              }}
            >
              Detect My Chat ID
            </button>
            <button
              type="button"
              className="btn btn-ghost"
              style={{ padding: "4px 10px", fontSize: 11 }}
              onClick={async () => {
                try {
                  const res = await api.testTelegram();
                  if (res.ok) onToast("info", `Connected to @${res.username || "bot"}!`);
                  else onToast("error", res.error || "Telegram test failed.");
                } catch (e) {
                  onToast("error", e instanceof Error ? e.message : String(e));
                }
              }}
            >
              Test Bot Connection
            </button>
          </div>
          {telegramStatus?.lastError && (
            <div style={{ fontSize: 11, color: "#fca5a5", marginTop: 6 }}>{telegramStatus.lastError}</div>
          )}
        </div>

        <button
          type="button"
          className="btn btn-cyan"
          style={{ marginTop: "auto", width: "100%", padding: "10px 16px" }}
          disabled={saving}
          onClick={() => void handleSave()}
        >
          <Save size={15} />
          {saving ? "Saving..." : "Save Settings"}
        </button>
      </div>
      )}
    </div>
  );
}
