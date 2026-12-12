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
    baseUrl = ""
  ) => {
    setProviderTests((prev) => ({ ...prev, [provider]: { testing: true } }));
    try {
      const result = await api.testProvider({ provider, apiKey, model, baseUrl });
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
      draft.openrouter_model || "openai/gpt-5-mini",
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
      : draft.non_voice_provider || "mercury";

  const providerTestButton = (
    provider: string,
    apiKey: string,
    model: string,
    baseUrl = ""
  ) => {
    const state = providerTests[provider];
    return (
      <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
        <button
          type="button"
          className="btn btn-ghost"
          style={{ padding: "6px 10px", fontSize: 11, whiteSpace: "nowrap" }}
          disabled={Boolean(state?.testing)}
          onClick={() => void handleTestProvider(provider, apiKey, model, baseUrl)}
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

  const providerRadio = (value: string, label: string) => (
    <label
      className="toggle-row"
      style={{ marginBottom: 0, fontWeight: 700, fontSize: 12.5 }}
    >
      <input
        type="radio"
        name="text-provider"
        checked={textProvider === value}
        onChange={() => setDraft({ ...draft, non_voice_provider: value })}
      />
      {label}
    </label>
  );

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
            Gemini Live & Voice Configuration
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
            Auto-Launch Floating 2D Rose HUD Pill on startup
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

        {/* Multi-provider TEXT brain. Voice is Gemini Live only and is
            never changed by this choice. */}
        <div
          style={{
            border: "1px solid var(--border-subtle)",
            borderRadius: 10,
            padding: "10px 12px",
            marginBottom: 14,
            background: "rgba(255,255,255,0.02)",
            display: "flex",
            flexDirection: "column",
            gap: 12,
          }}
        >
          <div>
            <div style={{ fontSize: 12.5, fontWeight: 700, color: "var(--text-primary)" }}>
              Text Brain — Multi-Provider (Non-Voice Chat &amp; Tasks)
            </div>
            <div style={{ fontSize: 11.5, color: "var(--text-secondary)", marginTop: 2 }}>
              Pick which API runs text chat, background and cron tasks. Voice
              always stays on Gemini Live. If the chosen provider fails, Rose
              falls back to Mercury, then Gemini text — and tells you in the
              chat log. Keys are saved encrypted on this PC; click Save
              Settings after changing anything here.
            </div>
          </div>

          {/* Mercury (default) */}
          <div style={{ display: "flex", justifyContent: "space-between", gap: 10, alignItems: "flex-start" }}>
            <div>
              {providerRadio("mercury", "Inception Mercury (default)")}
              <div style={{ fontSize: 11.5, color: "var(--text-secondary)", marginTop: 2 }}>
                Uses the Inception key + Mercury model above.
              </div>
            </div>
            {providerTestButton("mercury", draft.inception_api_key, draft.inception_model_id)}
          </div>

          {/* Gemini text */}
          <div style={{ display: "flex", justifyContent: "space-between", gap: 10, alignItems: "flex-start" }}>
            <div style={{ flex: 1 }}>
              {providerRadio("gemini", "Gemini (text)")}
              <div style={{ fontSize: 11.5, color: "var(--text-secondary)", margin: "2px 0 6px" }}>
                Same Gemini API key as voice; this only changes the text model.
              </div>
              <input
                className="field"
                value={draft.gemini_text_model || "gemini-2.5-flash"}
                onChange={(e) => setDraft({ ...draft, gemini_text_model: e.target.value })}
                placeholder="Model (e.g. gemini-2.5-flash)"
              />
            </div>
            {providerTestButton("gemini", draft.api_key, draft.gemini_text_model || "gemini-2.5-flash")}
          </div>

          {/* OpenAI */}
          <div style={{ display: "flex", justifyContent: "space-between", gap: 10, alignItems: "flex-start" }}>
            <div style={{ flex: 1 }}>
              <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                {providerRadio("openai", "OpenAI")}
                {envSources.openai_api_key && (
                  <span className="pill-badge" style={{ fontSize: 10 }}>Loaded from .env</span>
                )}
              </div>
              <div style={{ display: "flex", gap: 6, marginTop: 6 }}>
                <input
                  type="password"
                  className="field"
                  value={draft.openai_api_key || ""}
                  onChange={(e) => setDraft({ ...draft, openai_api_key: e.target.value })}
                  placeholder="sk-... (OPENAI_API_KEY)"
                />
                <input
                  className="field"
                  value={draft.openai_model || "gpt-5-mini"}
                  onChange={(e) => setDraft({ ...draft, openai_model: e.target.value })}
                  placeholder="Model (e.g. gpt-5-mini)"
                />
              </div>
            </div>
            {providerTestButton("openai", draft.openai_api_key || "", draft.openai_model || "gpt-5-mini")}
          </div>

          {/* OpenRouter */}
          <div style={{ display: "flex", justifyContent: "space-between", gap: 10, alignItems: "flex-start" }}>
            <div style={{ flex: 1 }}>
              <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                {providerRadio("openrouter", "OpenRouter")}
                {envSources.openrouter_api_key && (
                  <span className="pill-badge" style={{ fontSize: 10 }}>Loaded from .env</span>
                )}
              </div>
              <div style={{ fontSize: 11.5, color: "var(--text-secondary)", margin: "2px 0 6px" }}>
                One key for Claude, GPT, Gemini, DeepSeek and more.
              </div>
              <div style={{ display: "flex", gap: 6 }}>
                <input
                  type="password"
                  className="field"
                  value={draft.openrouter_api_key || ""}
                  onChange={(e) => setDraft({ ...draft, openrouter_api_key: e.target.value })}
                  placeholder="sk-or-v1-... (OPENROUTER_API_KEY)"
                />
                <select
                  className="select-field"
                  value={draft.openrouter_model || "openai/gpt-5-mini"}
                  onChange={(e) => setDraft({ ...draft, openrouter_model: e.target.value })}
                >
                  {openrouterChoices.map((m) => (
                    <option key={m} value={m}>{m}</option>
                  ))}
                </select>
                <button
                  type="button"
                  className="btn btn-ghost"
                  disabled={fetchingOpenRouter}
                  onClick={() => void handleFetchOpenRouter()}
                  title="Fetch live OpenRouter models"
                >
                  <RefreshCw size={13} />
                </button>
              </div>
            </div>
            {providerTestButton("openrouter", draft.openrouter_api_key || "", draft.openrouter_model || "openai/gpt-5-mini")}
          </div>

          {/* Custom OpenAI-compatible */}
          <div style={{ display: "flex", justifyContent: "space-between", gap: 10, alignItems: "flex-start" }}>
            <div style={{ flex: 1 }}>
              <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                {providerRadio("custom", "Custom (OpenAI-compatible)")}
                {envSources.custom_provider_api_key && (
                  <span className="pill-badge" style={{ fontSize: 10 }}>Loaded from .env</span>
                )}
              </div>
              <div style={{ fontSize: 11.5, color: "var(--text-secondary)", margin: "2px 0 6px" }}>
                Any OpenAI-compatible server: Ollama, LM Studio, vLLM, a gateway.
                Key is optional for local servers.
              </div>
              <input
                className="field"
                value={draft.custom_provider_base_url || ""}
                onChange={(e) => setDraft({ ...draft, custom_provider_base_url: e.target.value })}
                placeholder="Base URL (e.g. http://localhost:11434/v1)"
              />
              <div style={{ display: "flex", gap: 6, marginTop: 6 }}>
                <input
                  type="password"
                  className="field"
                  value={draft.custom_provider_api_key || ""}
                  onChange={(e) => setDraft({ ...draft, custom_provider_api_key: e.target.value })}
                  placeholder="API key (optional)"
                />
                <input
                  className="field"
                  value={draft.custom_provider_model || ""}
                  onChange={(e) => setDraft({ ...draft, custom_provider_model: e.target.value })}
                  placeholder="Model (e.g. llama3.1)"
                />
              </div>
            </div>
            {providerTestButton(
              "custom",
              draft.custom_provider_api_key || "",
              draft.custom_provider_model || "",
              draft.custom_provider_base_url || ""
            )}
          </div>

          <div style={{ fontSize: 11.5, color: "var(--text-secondary)" }}>
            No direct Anthropic option: Claude models work through OpenRouter
            (or a custom gateway) above. OpenCode CLI / Codex Auth remain
            available for chat in the provider selector.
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
                <option value="openrouter">OpenRouter ({draft.openrouter_model || "openai/gpt-5-mini"})</option>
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
