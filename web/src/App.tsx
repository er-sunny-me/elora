import { useState } from "react";
import {
  Brain,
  Chrome,
  Cpu,
  Crosshair,
  Database,
  ExternalLink,
  KeyRound,
  LayoutDashboard,
  ListChecks,
  MessageSquare,
  Mic,
  PictureInPicture2,
  Settings,
  SlidersHorizontal,
  X,
} from "lucide-react";
import { api } from "./api";
import { IntelligencePanel } from "./components/IntelligencePanel";
import { MemoryCronPanel } from "./components/MemoryCronPanel";
import { VaultPanel } from "./components/VaultPanel";
import { SettingsPanel } from "./components/SettingsPanel";
import { VoiceConsole } from "./components/VoiceConsole";
import { TaskPanel } from "./components/TaskPanel";
import { ProviderSelector } from "./components/ProviderSelector";
import { countActiveWorkers } from "./components/AgentSwarmView";
import { useAgentSocket } from "./hooks/useAgentSocket";
import type { ActiveTab, UiMode } from "./types";

export function App() {
  const [mode, setMode] = useState<UiMode>(() => {
    const migrated = window.localStorage.getItem("rose_ui_layout_v2");
    if (!migrated) {
      window.localStorage.setItem("rose_ui_layout_v2", "1");
      window.localStorage.setItem("rose_ui_mode", "normal");
      return "normal";
    }
    const saved = window.localStorage.getItem("rose_ui_mode");
    return saved === "normal" || saved === "jarvis" ? saved : "normal";
  });
  const [tab, setTab] = useState<ActiveTab>("voice");
  const [showProviderDrawer, setShowProviderDrawer] = useState(false);
  const [onboardingKey, setOnboardingKey] = useState("");
  const [onboardingBusy, setOnboardingBusy] = useState(false);
  const [onboardingDismissed, setOnboardingDismissed] = useState(false);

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
    multiAgent,
    mcpServers,
    setMcpServers,
    macros,
    setMacros,
    ragStatus,
    setRagStatus,
    telegramStatus,
    desktopHud,
    setDesktopHud,
    extensionBridge,
    memoryFiles,
    setMemoryFiles,
    providerStatus,
    setProviderStatus,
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
  const activeAgentCount = countActiveWorkers(multiAgent?.runs || []);
  const combinedActiveBadge = activeTaskCount + activeAgentCount;
  const activeJudgeKey = settings.judge_model && settings.judge_model !== "auto" ? settings.judge_model : "auto";
  const activeJudgeLabel =
    activeJudgeKey === "openrouter"
      ? `OpenRouter · ${settings.openrouter_model || "openai/gpt-5-mini"}`
      : activeJudgeKey === "opencode_cli"
      ? `OpenCode CLI · ${settings.opencode_cli_model || providerStatus?.opencode_cli?.configuredModel || "default"}`
      : activeJudgeKey === "codex_cli"
      ? `Codex Auth · ${settings.codex_cli_model || providerStatus?.codex_cli?.configuredModel || "default"}`
      : activeJudgeKey === "opencode"
      ? `OpenCode API · ${settings.opencode_model || "gpt-5-codex"}`
      : activeJudgeKey === "openai"
      ? `OpenAI · ${settings.openai_model || "gpt-5-mini"}`
      : activeJudgeKey === "auto"
      ? "Judge: Auto"
      : `Judge: ${activeJudgeKey}`;

  const chromeControls = (
    <>
      {chromeProfiles.length > 0 && (
        <select
          className="select-field"
          style={{ width: "auto", maxWidth: 170, padding: "5px 8px", fontSize: 12 }}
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
        className={`btn ${settings.click_overlay_enabled !== false ? "btn-cyan" : "btn-ghost"}`}
        style={{ padding: "5px 9px", fontSize: 12 }}
        onClick={async () => {
          const next = settings.click_overlay_enabled === false;
          try {
            const res = await api.saveSettings({ ...settings, click_overlay_enabled: next });
            setSettings(res.settings);
            pushToast("info", next ? "Click Highlight Ring ON" : "Click Highlight Ring OFF");
          } catch (e) {
            pushToast("error", e instanceof Error ? e.message : String(e));
          }
        }}
        title="Toggle on-screen glowing click ring overlay for desktop clicks"
      >
        <Crosshair size={13} />
        Click Ring {settings.click_overlay_enabled !== false ? "ON" : "OFF"}
      </button>
      <button
        type="button"
        className={`btn ${desktopHud?.open ? "btn-cyan" : "btn-ghost"}`}
        style={{ padding: "5px 9px", fontSize: 12 }}
        onClick={async () => {
          try {
            const res = await api.toggleDesktopHud("toggle");
            if (res.ok) {
              setDesktopHud((prev) => ({
                open: Boolean(res.open),
                url: res.url || prev?.url || "",
                chromiumAvailable: prev?.chromiumAvailable ?? true,
              }));
              pushToast("info", res.open ? "Floating 2D Elora HUD opened (Always-on-Top)" : "Floating HUD closed");
            } else {
              pushToast("error", res.error || "Failed to toggle Floating HUD");
            }
          } catch (e) {
            pushToast("error", e instanceof Error ? e.message : String(e));
          }
        }}
        title="Launch Always-on-Top Mini Floating Desktop HUD Pill (2D Elora Avatar)"
      >
        <PictureInPicture2 size={13} />
        {desktopHud?.open ? "HUD ON" : "Float HUD"}
      </button>
      <button
        type="button"
        className={`btn ${cdpChromeConnected ? "btn-primary" : "btn-ghost"}`}
        style={{ padding: "5px 9px", fontSize: 12 }}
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
        {realChromeSyncEnabled ? "Live Chrome" : cdpChromeConnected ? "Chrome 9222 ON" : "Chrome 9222"}
      </button>
      <button
        type="button"
        className={`btn ${extensionBridge?.connected ? "btn-primary" : "btn-ghost"}`}
        style={{ padding: "5px 9px", fontSize: 12 }}
        onClick={async () => {
          if (extensionBridge?.connected) {
            try {
              const res = await api.releaseExtensionTabs();
              if (res.ok) pushToast("info", `Released ${res.released ?? 0} Elora Agent Chrome tab(s).`);
            } catch (e) {
              pushToast("error", e instanceof Error ? e.message : String(e));
            }
            return;
          }
          const extPath = extensionBridge?.extensionPath || "chrome-extension";
          try {
            await navigator.clipboard.writeText(extPath);
            pushToast(
              "info",
              `Copied extension folder path: ${extPath}. Open chrome://extensions -> Developer mode -> Load unpacked.`
            );
          } catch {
            pushToast("info", `Load unpacked Chrome extension from: ${extPath}`);
          }
        }}
        title={
          extensionBridge?.connected
            ? "Chrome Extension Bridge connected — click to release Elora Agent tab group & badges"
            : `Chrome Extension Bridge offline — click to copy extension path (${extensionBridge?.extensionPath || "chrome-extension"})`
        }
      >
        <Chrome size={13} />
        {extensionBridge?.connected ? "Ext Linked" : "Load Ext"}
      </button>
    </>
  );

  const showOnboarding = wsConnected && !settings.api_key?.trim() && !envSources?.api_key && !onboardingDismissed;

  const handleQuickSaveKey = async () => {
    const trimmed = onboardingKey.trim();
    if (!trimmed) {
      pushToast("warn", "Paste your Gemini API Key first.");
      return;
    }
    setOnboardingBusy(true);
    try {
      const res = await api.saveSettings({ ...settings, api_key: trimmed });
      setSettings(res.settings);
      setOnboardingKey("");
      pushToast("info", "Gemini API Key saved! Tap Start / Ask Rose to begin.");
    } catch (e) {
      pushToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setOnboardingBusy(false);
    }
  };

  const onboardingBanner = showOnboarding ? (
    <div
      className="panel"
      style={{
        marginBottom: 12,
        padding: "12px 16px",
        border: "1px solid rgba(56, 189, 248, 0.45)",
        background: "rgba(14, 24, 42, 0.86)",
        display: "flex",
        alignItems: "center",
        gap: 10,
        flexWrap: "wrap",
      }}
    >
      <KeyRound size={16} color="#38bdf8" />
      <div style={{ flex: "1 1 240px", fontSize: 13 }}>
        <strong style={{ color: "#e0f2fe" }}>First-Run Quick Setup:</strong>{" "}
        <span style={{ color: "var(--text-muted)" }}>
          Paste your{" "}
          <a
            href="https://aistudio.google.com/apikey"
            target="_blank"
            rel="noreferrer"
            style={{ color: "#38bdf8" }}
          >
            Gemini API Key
          </a>{" "}
          to enable Voice Live &amp; AI tools.
        </span>
      </div>
      <input
        type="password"
        className="field"
        style={{ flex: "1 1 220px", maxWidth: 320 }}
        value={onboardingKey}
        onChange={(e) => setOnboardingKey(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter") void handleQuickSaveKey();
        }}
        placeholder="AIza... (saved encrypted in Rose_AI_Workspace)"
      />
      <button
        type="button"
        className="btn btn-primary"
        disabled={onboardingBusy}
        onClick={() => void handleQuickSaveKey()}
      >
        {onboardingBusy ? "Saving..." : "Save & Start"}
      </button>
      <button
        type="button"
        className="btn btn-ghost"
        style={{ padding: "5px 8px" }}
        onClick={() => setOnboardingDismissed(true)}
        title="Dismiss for now"
      >
        <X size={13} />
      </button>
    </div>
  ) : null;

  const mainViews = (
    <>
      {tab === "tasks" && (
        <TaskPanel
          mode={mode}
          tasks={tasks}
          multiAgent={multiAgent}
          pcAgents={pcAgents}
          settings={settings}
          providerStatus={providerStatus}
          discoveredModels={discoveredModels}
          discoveredInceptionModels={discoveredInceptionModels}
          onProviderStatus={setProviderStatus}
          onSettingsSaved={setSettings}
          onToast={pushToast}
        />
      )}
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
          multiAgent={multiAgent}
          pcAgents={pcAgents}
          onOpenTasks={() => setTab("tasks")}
          onToast={pushToast}
        />
      )}
      {tab === "memory" && (
        <MemoryCronPanel
          mode={mode}
          memories={memories}
          cronJobs={cronJobs}
          macros={macros}
          onMacrosChanged={setMacros}
          ragStatus={ragStatus}
          onRagStatusChanged={setRagStatus}
          memoryFiles={memoryFiles}
          onMemoryFilesChanged={setMemoryFiles}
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
          providerStatus={providerStatus}
          onProviderStatus={setProviderStatus}
          mcpServers={mcpServers}
          onMcpUpdated={setMcpServers}
          telegramStatus={telegramStatus}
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
    </>
  );

  if (mode === "normal") {
    return (
      <div className="app-shell mode-normal simple-shell">
        <aside className="left-rail" aria-label="Primary Navigation">
          <button
            type="button"
            className="rail-logo-btn"
            onClick={() => setTab("voice")}
            title={`Elora · ${state}`}
          >
            <span
              className={`rail-ring ${
                state === "acting" ? "acting" : state !== "idle" && state !== "error" ? "live" : ""
              }`}
            />
          </button>

          <div className="rail-nav">
            <button
              type="button"
              className={`rail-btn ${tab === "voice" ? "active" : ""}`}
              onClick={() => setTab("voice")}
              title="Chat & Voice"
            >
              <MessageSquare size={17} />
              <span className="rail-label">Chat</span>
            </button>
            <button
              type="button"
              className={`rail-btn ${tab === "tasks" ? "active" : ""}`}
              onClick={() => setTab("tasks")}
              title="Spawned Agents & Tasks"
            >
              <ListChecks size={17} />
              <span className="rail-label">Agents</span>
              {combinedActiveBadge > 0 && (
                <span className="rail-badge">{combinedActiveBadge}</span>
              )}
            </button>
            <button
              type="button"
              className={`rail-btn ${tab === "memory" ? "active" : ""}`}
              onClick={() => setTab("memory")}
              title="Memory & Cron"
            >
              <Database size={17} />
              <span className="rail-label">Memory</span>
            </button>
            <button
              type="button"
              className={`rail-btn ${tab === "intelligence" ? "active" : ""}`}
              onClick={() => setTab("intelligence")}
              title="Intelligence & Goals"
            >
              <Brain size={17} />
              <span className="rail-label">Goals</span>
            </button>
            <button
              type="button"
              className={`rail-btn ${tab === "vault" ? "active" : ""}`}
              onClick={() => setTab("vault")}
              title="Password Vault"
            >
              <KeyRound size={17} />
              <span className="rail-label">Vault</span>
            </button>
          </div>

          <div className="rail-bottom">
            <button
              type="button"
              className="rail-btn"
              onClick={() => handleModeChange("jarvis")}
              title="Switch to JARVIS HUD"
            >
              <Cpu size={17} />
              <span className="rail-label">HUD</span>
            </button>
            <button
              type="button"
              className={`rail-btn ${tab === "settings" ? "active" : ""}`}
              onClick={() => setTab("settings")}
              title="Settings"
            >
              <Settings size={17} />
              <span className="rail-label">Settings</span>
            </button>
          </div>
        </aside>

        <div className="simple-stage">
          <header className="simple-topbar">
            <div style={{ display: "flex", alignItems: "center", gap: 10, minWidth: 0 }}>
              <span className="simple-brand">Elora</span>
              <span className={`simple-status-dot ${wsConnected ? "online" : "offline"}`} title={wsConnected ? "Connected" : "Reconnecting"} />
              <button
                type="button"
                className={`simple-agents-pill ${showProviderDrawer ? "is-live" : ""}`}
                onClick={() => setShowProviderDrawer((v) => !v)}
                title="Switch Judge, Coding, Research, Review & Chat providers/models"
              >
                <SlidersHorizontal size={12} />
                <span>{settings.model_id} · {activeJudgeLabel}</span>
              </button>
              <span
                className={`simple-model-pill ${liveConnected ? "is-live-pill" : ""}`}
                title={liveConnected ? "Gemini Live voice ON — fast tasks answered here" : wakeArmed ? "Wake word armed — bolo 'Hey Rose'" : "Live voice off — Chat/Auto se message bhejo"}
              >
                {liveConnected ? "● Live" : wakeArmed ? "Wake ON" : "Live OFF"}
              </span>
              <button
                type="button"
                className={`simple-agents-pill ${activeAgentCount > 0 ? "is-live" : ""}`}
                onClick={() => setTab("tasks")}
                title="View spawned agents & DAG tasks"
              >
                <span className={`swarm-pulse-dot ${activeAgentCount > 0 ? "live" : "done"}`} />
                {activeAgentCount > 0
                  ? `${activeAgentCount} agents running`
                  : `${multiAgent?.runs?.length || 0} swarms`}
              </button>
            </div>
            <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
              {chromeControls}
              <button
                type="button"
                className="btn btn-ghost"
                style={{ padding: "5px 9px", fontSize: 12 }}
                onClick={() => handleModeChange("jarvis")}
                title="Switch to 3-column JARVIS HUD"
              >
                <Cpu size={13} />
                JARVIS
              </button>
            </div>
          </header>

          {showProviderDrawer && (
            <div className="provider-drawer">
              <div className="provider-drawer-top">
                <span>Quick Provider &amp; Model Switcher (auto-saves instantly)</span>
                <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                  <button
                    type="button"
                    className="btn btn-ghost"
                    style={{ padding: "3px 8px", fontSize: 11 }}
                    onClick={() => {
                      setShowProviderDrawer(false);
                      setTab("settings");
                    }}
                  >
                    API Keys &amp; Settings
                  </button>
                  <button
                    type="button"
                    className="btn btn-ghost"
                    style={{ padding: "3px 6px" }}
                    onClick={() => setShowProviderDrawer(false)}
                    title="Close"
                  >
                    <X size={13} />
                  </button>
                </div>
              </div>
              <ProviderSelector
                settings={settings}
                providerStatus={providerStatus}
                discoveredModels={discoveredModels}
                discoveredInceptionModels={discoveredInceptionModels}
                onSettingsSaved={setSettings}
                onProviderStatus={setProviderStatus}
                onToast={pushToast}
              />
            </div>
          )}

          <main className="simple-main">
            {onboardingBanner}
            {mainViews}
          </main>
        </div>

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
          <div className="brand-title">R.O.S.E // JARVIS HUD</div>
          <button
            type="button"
            className="pill-badge"
            style={{ cursor: "pointer", background: showProviderDrawer ? "rgba(56,189,248,0.18)" : undefined }}
            onClick={() => setShowProviderDrawer((v) => !v)}
            title="Switch Judge, Coding, Research, Review & Chat providers/models"
          >
            {settings.model_id} · {activeJudgeLabel}
          </button>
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
          {chromeControls}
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
              className="mode-btn"
              onClick={() => handleModeChange("normal")}
            >
              <LayoutDashboard size={13} />
              Simple
            </button>
            <button
              type="button"
              className="mode-btn active-jarvis"
              onClick={() => handleModeChange("jarvis")}
            >
              <Cpu size={13} />
              JARVIS
            </button>
          </div>
        </div>
      </header>

      {showProviderDrawer && (
        <div className="provider-drawer">
          <div className="provider-drawer-top">
            <span>Quick Provider &amp; Model Switcher (auto-saves instantly)</span>
            <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
              <button
                type="button"
                className="btn btn-ghost"
                style={{ padding: "3px 8px", fontSize: 11 }}
                onClick={() => {
                  setShowProviderDrawer(false);
                  setTab("settings");
                }}
              >
                API Keys &amp; Settings
              </button>
              <button
                type="button"
                className="btn btn-ghost"
                style={{ padding: "3px 6px" }}
                onClick={() => setShowProviderDrawer(false)}
                title="Close"
              >
                <X size={13} />
              </button>
            </div>
          </div>
          <ProviderSelector
            settings={settings}
            providerStatus={providerStatus}
            discoveredModels={discoveredModels}
            discoveredInceptionModels={discoveredInceptionModels}
            onSettingsSaved={setSettings}
            onProviderStatus={setProviderStatus}
            onToast={pushToast}
          />
        </div>
      )}

      <main className="main-content">
        {onboardingBanner}
        {mainViews}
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
