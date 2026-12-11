import { useCallback, useEffect, useState } from "react";
import {
  Brain,
  Check,
  ChevronLeft,
  Chrome,
  Cpu,
  Crosshair,
  Database,
  ExternalLink,
  KeyRound,
  LayoutDashboard,
  ListChecks,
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
import { McpPanel } from "./components/McpPanel";
import { Sidebar, sessionTitle, type ShellView } from "./components/Sidebar";
import { HomePage } from "./components/HomePage";
import { SettingsHome, type SettingsSection } from "./components/SettingsHome";
import { SkillsPanel } from "./components/SkillsPanel";
import { countActiveWorkers } from "./components/AgentSwarmView";
import { useAgentSocket } from "./hooks/useAgentSocket";
import { THEMES, useTheme } from "./theme";
import type { ActiveTab, SessionInfo, SkillInfo, UiMode, UpdateInfo } from "./types";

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
  // Redesigned shell (11 Dec 2026): home / chat / settings + sidebar.
  const { theme, setTheme, toggleDark } = useTheme();
  const [view, setView] = useState<ShellView>("home");
  const [settingsSection, setSettingsSection] = useState<SettingsSection | null>(null);
  const [sessions, setSessions] = useState<SessionInfo[]>([]);
  const [activeSessionId, setActiveSessionId] = useState("main");
  const [skills, setSkills] = useState<SkillInfo[]>([]);
  const [updateInfo, setUpdateInfo] = useState<UpdateInfo | null>(null);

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
    sessionsVersion,
    textSessionId,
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
              pushToast("info", res.open ? "Floating 2D Rose HUD opened (Always-on-Top)" : "Floating HUD closed");
            } else {
              pushToast("error", res.error || "Failed to toggle Floating HUD");
            }
          } catch (e) {
            pushToast("error", e instanceof Error ? e.message : String(e));
          }
        }}
        title="Launch Always-on-Top Mini Floating Desktop HUD Pill (2D Rose Avatar)"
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
              if (res.ok) pushToast("info", `Released ${res.released ?? 0} Rose Agent Chrome tab(s).`);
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
            ? "Chrome Extension Bridge connected — click to release Rose Agent tab group & badges"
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


  const refreshSessions = useCallback(async () => {
    try {
      const data = await api.listSessions();
      setSessions(data.sessions || []);
      if (data.activeSessionId) setActiveSessionId(data.activeSessionId);
    } catch {
      // Sidebar list is best-effort; chat itself keeps working.
    }
  }, []);

  useEffect(() => {
    void refreshSessions();
  }, [refreshSessions, sessionsVersion]);

  // Coming back home re-reads the list, so a chat started a minute
  // ago shows with its fresh timestamp.
  useEffect(() => {
    if (view === "home") void refreshSessions();
  }, [view, refreshSessions]);

  useEffect(() => {
    if (textSessionId) setActiveSessionId(textSessionId);
  }, [textSessionId]);

  useEffect(() => {
    api.listSkills().then((d) => setSkills(d.skills || [])).catch(() => {});
    api.getUpdateInfo().then(setUpdateInfo).catch(() => {});
  }, []);

  const handleNewChat = async () => {
    try {
      const res = await api.newSession();
      if (!res.ok) throw new Error(res.error || "Could not start a new chat");
      setActiveSessionId(res.sessionId);
      await refreshSessions();
      setView("chat");
    } catch (e) {
      pushToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleOpenSession = async (session: SessionInfo) => {
    try {
      if (session.sessionId !== activeSessionId) {
        const res = await api.switchSession(session.sessionId);
        if (!res.ok) throw new Error(res.error || "Could not open that chat");
        setActiveSessionId(session.sessionId);
        await refreshSessions();
      }
      setView("chat");
    } catch (e) {
      pushToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleDeleteSession = async (session: SessionInfo) => {
    const res = await api.deleteSession(session.sessionId);
    if (!res.ok) {
      pushToast("error", res.error || "Could not delete that chat");
      throw new Error(res.error || "delete failed");
    }
    pushToast("info", `Deleted “${sessionTitle(session)}”.`);
    await refreshSessions();
    if (session.sessionId === activeSessionId) setView("home");
  };

  const handleHomeSend = async (text: string) => {
    await api.sendChat(text);
    setView("chat");
    void refreshSessions();
  };

  const handleToggleVoice = async () => {
    try {
      if (liveConnected) {
        await stopLiveSession();
      } else {
        await startLiveSession();
        setView("chat");
      }
    } catch (e) {
      pushToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleModelChange = async (modelId: string) => {
    try {
      const res = await api.saveSettings({ ...settings, model_id: modelId });
      setSettings(res.settings);
      pushToast("info", `Model set to ${modelId}.`);
    } catch (e) {
      pushToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleOpenWorkspace = async () => {
    try {
      const res = await api.openWorkspaceFolder();
      if (res.ok) {
        pushToast("info", `Workspace opened${res.root ? `: ${res.root}` : ""}.`);
      } else {
        pushToast("warn", res.error || "Could not open the workspace folder.");
      }
    } catch (e) {
      pushToast("error", e instanceof Error ? e.message : String(e));
    }
  };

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
    const openSettings = (section: SettingsSection | null) => {
      setSettingsSection(section);
      setView("settings");
    };

    const settingsPanel = (part: "voice" | "model") => (
      <SettingsPanel
        mode={mode}
        part={part}
        hideMcp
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
    );

    const memoryPanel = (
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
    );

    const renderSettingsSection = () => {
      switch (settingsSection) {
        case "voice":
          return settingsPanel("voice");
        case "model":
          return (
            <>
              <div className="panel" style={{ marginBottom: 14 }}>
                <div className="panel-header">
                  <div className="panel-title">
                    <SlidersHorizontal size={14} />
                    Quick Provider &amp; Model Switcher (auto-saves instantly)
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
              {settingsPanel("model")}
            </>
          );
        case "skills":
          return <SkillsPanel onToast={pushToast} onSkillsLoaded={setSkills} />;
        case "tools":
          return (
            <div className="settings-section-body">
              <div className="settings-group glass">
                <div className="settings-row">
                  <div className="settings-row-text">
                    <span className="settings-row-label">Browser &amp; desktop</span>
                    <span className="settings-row-sub">
                      Chrome profile, click ring, floating Rose HUD, extension link
                    </span>
                  </div>
                </div>
                <div className="tools-controls">{chromeControls}</div>
                <div className="tools-controls">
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
                </div>
              </div>
              <McpPanel
                mcpServers={mcpServers}
                onMcpUpdated={setMcpServers}
                onToast={pushToast}
              />
            </div>
          );
        case "memory":
        case "schedules":
          return memoryPanel;
        case "appearance":
          return (
            <div className="settings-section-body">
              <div className="settings-group-label">Theme</div>
              <div className="settings-group glass">
                {THEMES.map((t) => (
                  <button
                    key={t.id}
                    type="button"
                    className="settings-row settings-row-btn"
                    onClick={() => setTheme(t.id)}
                  >
                    <span
                      className="theme-swatch"
                      style={{ background: t.swatch }}
                      aria-hidden="true"
                    />
                    <span className="settings-row-text">
                      <span className="settings-row-label">
                        {t.label}
                        {t.id === "dark" ? " (default)" : ""}
                      </span>
                      <span className="settings-row-sub">{t.description}</span>
                    </span>
                    {theme === t.id && <Check size={16} className="theme-check" />}
                  </button>
                ))}
              </div>
              <div className="settings-group-label">Interface style</div>
              <div className="settings-group glass">
                <div className="settings-row">
                  <div className="settings-row-text">
                    <span className="settings-row-label">JARVIS HUD</span>
                    <span className="settings-row-sub">
                      The old 3-column command-center layout
                    </span>
                  </div>
                  <button
                    type="button"
                    className="btn btn-ghost"
                    onClick={() => handleModeChange("jarvis")}
                  >
                    <Cpu size={14} /> Open
                  </button>
                </div>
              </div>
            </div>
          );
        case "logs":
          return (
            <div className="settings-section-body">
              <div className="settings-group glass logs-list">
                {logs.length === 0 ? (
                  <div className="settings-row">
                    <span className="settings-row-label">No activity yet</span>
                  </div>
                ) : (
                  [...logs].reverse().slice(0, 120).map((entry) => (
                    <div key={entry.id} className="settings-row log-row">
                      <div className="settings-row-text">
                        <span className="settings-row-label">
                          {entry.who} · {entry.kind}
                        </span>
                        <span className="settings-row-sub">{entry.text}</span>
                      </div>
                      <span className="settings-row-value">{entry.ts}</span>
                    </div>
                  ))
                )}
              </div>
            </div>
          );
        case "about":
          return (
            <div className="settings-section-body">
              <div className="settings-group glass">
                <div className="settings-row">
                  <div className="settings-row-text">
                    <span className="settings-row-label">Rose PC</span>
                    <span className="settings-row-sub">
                      {updateInfo
                        ? `Version ${updateInfo.currentCommit}${updateInfo.subject ? ` — ${updateInfo.subject}` : ""}`
                        : "Checking version…"}
                    </span>
                  </div>
                </div>
                <div className="settings-row">
                  <div className="settings-row-text">
                    <span className="settings-row-label">Updates</span>
                    <span className="settings-row-sub">
                      {updateInfo?.updateAvailable
                        ? `${updateInfo.behindBy} new update${updateInfo.behindBy === 1 ? "" : "s"} available. Say “update karo” in chat and Rose will update and restart herself.`
                        : "You are on the latest version Rose knows about. Updates are checked at startup."}
                    </span>
                  </div>
                  {updateInfo?.updateAvailable && <span className="update-dot" />}
                </div>
                {(updateInfo?.incomingCommits || []).slice(0, 5).map((subject) => (
                  <div key={subject} className="settings-row">
                    <span className="settings-row-sub">• {subject}</span>
                  </div>
                ))}
              </div>
            </div>
          );
        case "agents":
          return (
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
          );
        case "goals":
          return (
            <IntelligencePanel
              mode={mode}
              overview={intelligenceOverview}
              workspaceRoot={workspaceRoot}
              goalPlans={goalPlans}
              onRefreshGoalPlans={refreshGoalPlans}
              onRefresh={refreshIntelligence}
              onToast={pushToast}
            />
          );
        case "vault":
          return (
            <VaultPanel
              mode={mode}
              entries={vaultEntries}
              onRefresh={refreshVault}
              onToast={pushToast}
            />
          );
        default:
          return null;
      }
    };

    const activeSession = sessions.find((s) => s.sessionId === activeSessionId);
    const chatLogs = logs.filter(
      (entry) => (entry.sessionId ?? "main") === activeSessionId
    );

    return (
      <div className="app-shell shell">
        <Sidebar
          view={view}
          state={state}
          speakerAmp={speakerAmp}
          activeWorkers={activeAgentCount}
          wsConnected={wsConnected}
          theme={theme}
          updateAvailable={Boolean(updateInfo?.updateAvailable)}
          sessions={sessions}
          activeSessionId={activeSessionId}
          onNewChat={() => void handleNewChat()}
          onOpenSession={(session) => void handleOpenSession(session)}
          onDeleteSession={handleDeleteSession}
          onCustomize={() => openSettings("appearance")}
          onAutomate={() => openSettings("schedules")}
          onSettings={() => openSettings(null)}
          onToggleDark={toggleDark}
        />

        <main className="shell-main">
          {onboardingBanner}
          {view === "home" && (
            <HomePage
              liveConnected={liveConnected}
              muted={muted}
              micAmp={micAmp}
              speakerAmp={speakerAmp}
              modelId={settings.model_id}
              discoveredModels={discoveredModels}
              cronJobs={cronJobs}
              multiAgent={multiAgent}
              skills={skills}
              onSend={handleHomeSend}
              onToggleVoice={handleToggleVoice}
              onModelChange={handleModelChange}
              onOpenWorkspace={handleOpenWorkspace}
              onOpenSkills={() => openSettings("skills")}
              onOpenTools={() => openSettings("tools")}
              onOpenSchedules={() => openSettings("schedules")}
              onToast={pushToast}
            />
          )}

          {view === "chat" && (
            <div className="chat-page">
              <div className="chat-header">
                <button type="button" className="chat-home-btn glass" onClick={() => setView("home")}>
                  <ChevronLeft size={15} /> Home
                </button>
                <span className="chat-title">
                  {activeSession ? sessionTitle(activeSession) : "Chat"}
                </span>
                {combinedActiveBadge > 0 && (
                  <button
                    type="button"
                    className="chat-agents-pill"
                    onClick={() => openSettings("agents")}
                    title="View running agents and tasks"
                  >
                    {combinedActiveBadge} running
                  </button>
                )}
              </div>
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
                logs={chatLogs}
                commands={commands}
                telemetry={telemetry}
                multiAgent={multiAgent}
                pcAgents={pcAgents}
                onOpenTasks={() => openSettings("agents")}
                onToast={pushToast}
              />
            </div>
          )}

          {view === "settings" && (
            <SettingsHome
              section={settingsSection}
              updateAvailable={Boolean(updateInfo?.updateAvailable)}
              onOpenSection={setSettingsSection}
            >
              {renderSettingsSection()}
            </SettingsHome>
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
