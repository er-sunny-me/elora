import { useState } from "react";
import { Brain, Cpu, Database, ExternalLink, Chrome, KeyRound, LayoutDashboard, ListChecks, Mic, Settings } from "lucide-react";
import { api } from "./api";
import { IntelligencePanel } from "./components/IntelligencePanel";
import { MemoryCronPanel } from "./components/MemoryCronPanel";
import { VaultPanel } from "./components/VaultPanel";
import { SettingsPanel } from "./components/SettingsPanel";
import { VoiceConsole } from "./components/VoiceConsole";
import { TaskPanel } from "./components/TaskPanel";
import { useAgentSocket } from "./hooks/useAgentSocket";
import type { ActiveTab, UiMode } from "./types";

export function App() {
  const [mode, setMode] = useState<UiMode>(() => {
    const saved = window.localStorage.getItem("rose_ui_mode");
    return saved === "normal" || saved === "jarvis" ? saved : "jarvis";
  });
  const [tab, setTab] = useState<ActiveTab>("voice");

  const {
    wsConnected,
    liveConnected,
    state,
    statusText,
    muted,
    micAmp,
    speakerAmp,
    settings,
    setSettings,
    envSources,
    availableVoices,
    languageModes,
    discoveredModels,
    setDiscoveredModels,
    discoveredInceptionModels,
    setDiscoveredInceptionModels,
    browserMics,
    chromeProfiles,
    activeChromeProfile,
    browserDashboardUrl,
    wakeAvailable,
    wakeArmed,
    wakeBanner,
    cdpChromeConnected,
    realChromeSyncEnabled,
    pcAgents,
    workspaceRoot,
    intelligenceOverview,
    refreshIntelligence,
    goalPlans,
    refreshGoalPlans,
    vaultEntries,
    refreshVault,
    setCdpChromeConnected,
    liveVision,
    toggleWakeArmed,
    activeInput,
    startLiveSession,
    stopLiveSession,
    testBrowserMic,
    logs,
    commands,
    tasks,
    telemetry,
    memories,
    cronJobs,
    toasts,
    pushToast,
    refreshData,
  } = useAgentSocket();

  const handleModeChange = (next: UiMode) => {
    setMode(next);
    window.localStorage.setItem("rose_ui_mode", next);
  };
  const activeTaskCount = tasks.filter((t) => t.state === "running" || t.state === "queued").length;

  return (
    <div className={`app-shell mode-${mode}`}>
      {mode === "jarvis" && (
        <>
          <div className="jarvis-grid-bg" />
          <div className="jarvis-scanline" />
        </>
      )}

      <header className="topbar">
        <div className="brand-group">
          <div
            className={`brand-dot ${
              state === "acting"
                ? "acting"
                : state !== "idle" && state !== "error"
                ? "live"
                : ""
            }`}
          />
          <div className="brand-title">
            {mode === "jarvis" ? "R.O.S.E // JARVIS HUD" : "Rose Live Agent (PC)"}
          </div>
          <span className="pill-badge">{settings.model_id}</span>
          <span className={`pill-badge ${wsConnected ? "ws-online" : "ws-offline"}`}>
            {wsConnected ? "LINK ACTIVE" : "RECONNECTING"}
          </span>
        </div>

        <nav className="nav-tabs" aria-label="Main Tabs">
          <button
            type="button"
            className={`nav-tab ${tab === "voice" ? "active" : ""}`}
            onClick={() => setTab("voice")}
          >
            <Mic size={14} />
            Voice Agent
          </button>
          <button
            type="button"
            className={`nav-tab ${tab === "tasks" ? "active" : ""}`}
            onClick={() => setTab("tasks")}
          >
            <ListChecks size={14} />
            Tasks
            {activeTaskCount > 0 && (
              <span className="pill-badge" style={{ padding: "1px 6px", fontSize: 10 }}>
                {activeTaskCount}
              </span>
            )}
          </button>
          <button
            type="button"
            className={`nav-tab ${tab === "memory" ? "active" : ""}`}
            onClick={() => setTab("memory")}
          >
            <Database size={14} />
            Memory & Cron
          </button>
          <button
            type="button"
            className={`nav-tab ${tab === "intelligence" ? "active" : ""}`}
            onClick={() => setTab("intelligence")}
          >
            <Brain size={14} />
            Intelligence
          </button>
          <button
            type="button"
            className={`nav-tab ${tab === "vault" ? "active" : ""}`}
            onClick={() => setTab("vault")}
          >
            <KeyRound size={14} />
            Pass Vault
          </button>
          <button
            type="button"
            className={`nav-tab ${tab === "settings" ? "active" : ""}`}
            onClick={() => setTab("settings")}
          >
            <Settings size={14} />
            Settings
          </button>
        </nav>

        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
          {chromeProfiles.length > 0 && (
            <select
              className="select-field"
              style={{ width: "auto", maxWidth: 195, padding: "5px 8px", fontSize: 12 }}
              value={activeChromeProfile}
              title="Switch active Chrome profile immediately"
              onChange={async (e) => {
                const nextProf = e.target.value;
                try {
                  const res = await api.switchBrowserProfile(nextProf);
                  if (res.ok) {
                    pushToast("info", `Switched Chrome profile to ${res.profileLabel || res.profile}`);
                  } else {
                    pushToast("error", res.error || "Failed to switch Chrome profile");
                  }
                } catch (err) {
                  pushToast("error", err instanceof Error ? err.message : String(err));
                }
              }}
            >
              {chromeProfiles.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name ? `${p.name}${p.isMain ? " (Main)" : ""}` : p.label}
                </option>
              ))}
            </select>
          )}
          <button
            type="button"
            className={`btn ${cdpChromeConnected ? "btn-primary" : "btn-ghost"}`}
            style={{ padding: "6px 10px", fontSize: 12 }}
            onClick={async () => {
              try {
                const res = await api.launchChromeCdp();
                if (res.ok) {
                  setCdpChromeConnected(true);
                  pushToast("info", `Real Chrome CDP active (${res.profile || activeChromeProfile})`);
                }
              } catch (e) {
                pushToast("error", e instanceof Error ? e.message : String(e));
              }
            }}
            title="Launch selected Chrome profile with CDP port 9222 (--auto-connect)"
          >
            <Chrome size={13} />
            {realChromeSyncEnabled ? "Live Chrome ON" : cdpChromeConnected ? "Chrome 9222 ON" : "Chrome 9222"}
          </button>
          <a
            href={browserDashboardUrl}
            target="_blank"
            rel="noreferrer"
            className="btn btn-ghost"
            style={{ padding: "6px 10px", fontSize: 12, textDecoration: "none" }}
            title="Open agent-browser live observability dashboard"
          >
            <ExternalLink size={13} />
            Browser HUD
          </a>
          <div className="mode-switch" role="group" aria-label="Interface Mode">
          <button
            type="button"
            className={`mode-btn ${mode === "normal" ? "active-normal" : ""}`}
            onClick={() => handleModeChange("normal")}
          >
            <LayoutDashboard size={13} />
            Normal
          </button>
          <button
            type="button"
            className={`mode-btn ${mode === "jarvis" ? "active-jarvis" : ""}`}
            onClick={() => handleModeChange("jarvis")}
          >
            <Cpu size={13} />
            JARVIS
          </button>
          </div>
        </div>
      </header>

      <main className="main-content">
        {tab === "tasks" && <TaskPanel mode={mode} tasks={tasks} onToast={pushToast} />}
        {tab === "voice" && (
          <VoiceConsole
            mode={mode}
            liveConnected={liveConnected}
            state={state}
            statusText={statusText}
            muted={muted}
            micAmp={micAmp}
            speakerAmp={speakerAmp}
            activeInput={activeInput}
            wakeAvailable={wakeAvailable}
            wakeArmed={wakeArmed}
            wakeBanner={wakeBanner}
            liveVision={liveVision}
            onToggleWake={toggleWakeArmed}
            onStartLive={startLiveSession}
            onStopLive={stopLiveSession}
            logs={logs}
            commands={commands}
            telemetry={telemetry}
            onToast={pushToast}
          />
        )}

        {tab === "memory" && (
          <MemoryCronPanel
            mode={mode}
            memories={memories}
            cronJobs={cronJobs}
            onRefresh={refreshData}
            onToast={pushToast}
          />
        )}

        {tab === "intelligence" && (
          <IntelligencePanel
            mode={mode}
            overview={intelligenceOverview}
            workspaceRoot={workspaceRoot}
            goalPlans={goalPlans}
            onRefreshGoalPlans={refreshGoalPlans}
            onRefresh={refreshIntelligence}
            onToast={pushToast}
          />
        )}

        {tab === "vault" && (
          <VaultPanel
            mode={mode}
            entries={vaultEntries}
            onRefresh={refreshVault}
            onToast={pushToast}
          />
        )}

        {tab === "settings" && (
          <SettingsPanel
            mode={mode}
            settings={settings}
            envSources={envSources}
            browserMics={browserMics}
            chromeProfiles={chromeProfiles}
            pcAgents={pcAgents}
            onTestMic={testBrowserMic}
            availableVoices={availableVoices}
            languageModes={languageModes}
            discoveredModels={discoveredModels}
            discoveredInceptionModels={discoveredInceptionModels}
            onSettingsSaved={setSettings}
            onDiscoveredModels={setDiscoveredModels}
            onDiscoveredInceptionModels={setDiscoveredInceptionModels}
            onToast={pushToast}
          />
        )}
      </main>

      {toasts.length > 0 && (
        <div className="toast-stack" aria-live="polite">
          {toasts.map((t) => (
            <div key={t.id} className={`toast ${t.level}`}>
              {t.message}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export default App;
