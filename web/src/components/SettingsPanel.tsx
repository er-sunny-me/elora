import { useEffect, useState } from "react";
import { Mic, RefreshCw, Save, Shield, Sliders } from "lucide-react";
import { api } from "../api";
import type { BrowserMicDevice } from "../audio/webAudioEngine";
import type { ChromeProfileInfo, EnvSources, PcAgentInfo, PcSettings, UiMode } from "../types";

interface SettingsPanelProps {
  mode: UiMode;
  settings: PcSettings;
  envSources: EnvSources;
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
  mode,
  settings,
  envSources,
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
  const [testingMic, setTestingMic] = useState(false);
  const [micTestResult, setMicTestResult] = useState<string>("");

  useEffect(() => {
    setDraft(settings);
  }, [settings]);

  const hudClass = mode === "jarvis" ? "panel hud-corners" : "panel";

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

  return (
    <div className="grid-2">
      {/* Gemini Live & Voice */}
      <div className={hudClass}>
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
      </div>

      {/* Inception Mercury & Search */}
      <div className={hudClass} style={{ display: "flex", flexDirection: "column" }}>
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
    </div>
  );
}
