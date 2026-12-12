import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api";
import {
  listBrowserMicrophones,
  WebAudioEngine,
  type BrowserMicDevice,
} from "../audio/webAudioEngine";
import type {
  AgentState,
  AudioDevicesCatalog,
  ChromeProfileInfo,
  CommandEntry,
  CronJobItem,
  EnvSources,
  LogEntry,
  MemoryItem,
  PcSettings,
  SnapshotPayload,
  ToastItem,
  TaskRun,
} from "../types";

const DEFAULT_SETTINGS: PcSettings = {
  api_key: "",
  model_id: "gemini-4-live",
  voice_name: "Aoede",
  language_mode: "Auto (Match User)",
  send_screenshots: true,
  confirm_sensitive: true,
  approval_level: "balanced",
  global_hotkey: "ctrl+alt+g",
  inception_api_key: "",
  inception_model_id: "mercury-3",
  use_inception_for_non_voice: true,
  tavily_api_key: "",
  openrouter_api_key: "",
  openai_api_key: "",
  opencode_api_key: "",
  judge_model: "auto",
  coding_model: "auto",
  research_model: "auto",
  review_model: "auto",
  non_voice_provider: "mercury",
  openrouter_model: "deepseek/deepseek-chat-v3-0324:free",
  openai_model: "gpt-5-mini",
  opencode_model: "gpt-5-codex",
  opencode_cli_model: "",
  codex_cli_model: "",
  mercury_reasoning_effort: "high",
  gemini_text_model: "gemini-2.5-flash",
  nvidia_api_key: "",
  nvidia_model: "z-ai/glm-5.3-flash",
  cloudflare_api_key: "",
  cloudflare_account_id: "",
  cloudflare_model: "@cf/meta/llama-3.1-8b-instruct",
  zai_api_key: "",
  zai_model: "glm-4.7-flash",
  custom_provider_base_url: "",
  custom_provider_api_key: "",
  custom_provider_model: "",
  custom_provider_format: "openai",
  voice_provider: "gemini_live",
  openai_realtime_model: "gpt-realtime-2.1",
  openai_realtime_voice: "alloy",
  input_device: "auto",
  output_device: "auto",
  chrome_profile: "auto",
  browser_headed: true,
  wake_word_enabled: true,
  wake_word_mode: "both",
  wake_word_threshold: 0.45,
  wake_word_confirm_ramp: 0.15,
  wake_word_multi_align: true,
  mic_noise_gate: 0.0,
  local_speaker_playback: true,
  local_mic_input: false,
  click_overlay_enabled: true,
  telegram_enabled: false,
  telegram_bot_token: "",
  telegram_allowed_chat_ids: "",
  floating_hud_on_start: false,
};


export function useAgentSocket() {
  const [wsConnected, setWsConnected] = useState(false);
  const [state, setState] = useState<AgentState>("idle");
  const [statusText, setStatusText] = useState("Connecting to Rose PC Backend...");
  const [muted, setMuted] = useState(false);
  const [liveConnected, setLiveConnected] = useState(false);
  const [micAmp, setMicAmp] = useState(0);
  const [speakerAmp, setSpeakerAmp] = useState(0);
  // True while Gemini's voice is playing on the PC speakers. The
  // dashboard then skips its own browser playback of the same PCM —
  // the WS server is loopback-only, so the browser is always on this
  // PC and playing both would double the voice.
  const [localSpeakerActive, setLocalSpeakerActive] = useState(false);
  // True while the PC mic feeds Gemini (Run 15). The dashboard then
  // sends no browser-mic PCM (exactly one live input) and takes its
  // mic meter from the backend engine.
  const [localMicActive, setLocalMicActive] = useState(false);
  // True while the PC mic is open for idle wake-word listening
  // (Run 16). The dashboard then opens no browser mic for wake
  // listening — the backend engine already hears "Hey Rose".
  const [pcWakeActive, setPcWakeActive] = useState(false);

  const [settings, setSettings] = useState<PcSettings>(DEFAULT_SETTINGS);
  const [envSources, setEnvSources] = useState<EnvSources>({
    api_key: false,
    inception_api_key: false,
    tavily_api_key: false,
    openrouter_api_key: false,
    openai_api_key: false,
    opencode_api_key: false,
  });
  const [providerStatus, setProviderStatus] = useState<import("../types").ProviderModelsStatus | null>(null);
  const [availableVoices, setAvailableVoices] = useState<string[]>([
    "Aoede",
    "Charon",
    "Fenrir",
    "Kore",
    "Puck",
  ]);
  const [languageModes, setLanguageModes] = useState<string[]>([
    "Auto (Match User)",
    "English",
    "Hinglish (Hindi + English)",
    "Hindi",
  ]);
  const [discoveredModels, setDiscoveredModels] = useState<string[]>(["gemini-4-live"]);
  const [discoveredInceptionModels, setDiscoveredInceptionModels] = useState<string[]>([
    "mercury-3",
    "mercury-2.5",
    "mercury-2",
  ]);
  const [audioDevices, setAudioDevices] = useState<AudioDevicesCatalog>({
    inputs: [],
    outputs: [],
  });
  const [activeInput, setActiveInput] = useState("");
  const [activeOutput, setActiveOutput] = useState("");
  const [browserMics, setBrowserMics] = useState<BrowserMicDevice[]>([]);
  const [chromeProfiles, setChromeProfiles] = useState<ChromeProfileInfo[]>([]);
  const [activeChromeProfile, setActiveChromeProfile] = useState<string>("Default");
  const [mainChromeProfile, setMainChromeProfile] = useState<string>("Default");
  const [browserDashboardUrl, setBrowserDashboardUrl] = useState("http://127.0.0.1:4848");
  const [wakeAvailable, setWakeAvailable] = useState(false);
  const [wakeArmed, setWakeArmed] = useState(false);
  const [wakeBanner, setWakeBanner] = useState<{ word: string; score: number } | null>(null);
  const [cdpChromeConnected, setCdpChromeConnected] = useState(false);
  const [realChromeSyncEnabled, setRealChromeSyncEnabled] = useState(false);
  const [pcAgents, setPcAgents] = useState<import("../types").PcAgentInfo[]>([]);
  const [workspaceRoot, setWorkspaceRoot] = useState<string>("");
  const [intelligenceOverview, setIntelligenceOverview] = useState<import("../types").IntelligenceOverview | null>(null);
  const [multiAgent, setMultiAgent] = useState<import("../types").MultiAgentOverview | null>(null);
  const [mcpServers, setMcpServers] = useState<import("../types").McpServersOverview | null>(null);
  const [macros, setMacros] = useState<import("../types").MacrosOverview | null>(null);
  const [ragStatus, setRagStatus] = useState<import("../types").RagStatus | null>(null);
  const [telegramStatus, setTelegramStatus] = useState<import("../types").TelegramStatus | null>(null);
  const [desktopHud, setDesktopHud] = useState<import("../types").DesktopHudStatus | null>(null);
  const [extensionBridge, setExtensionBridge] = useState<import("../types").ExtensionBridgeStatus | null>(null);
  const [memoryFiles, setMemoryFiles] = useState<import("../types").MemoryFilesOverview | null>(null);
  const [goalPlans, setGoalPlans] = useState<import("../types").GoalPlan[]>([]);
  const [vaultEntries, setVaultEntries] = useState<import("../types").VaultEntryMeta[]>([]);
  // Blind "Save password?" prompts from browser sign-ins (queue).
  const [vaultSavePrompts, setVaultSavePrompts] = useState<import("../types").VaultSavePrompt[]>([]);
  const [liveVision, setLiveVision] = useState<{
    imageBase64: string;
    activeWindow: string;
    ts: string;
  } | null>(null);

  const [logs, setLogs] = useState<LogEntry[]>([]);
  // Bumped whenever the conversation list changes server-side
  // (new / switch / delete) so the sidebar re-reads /api/sessions.
  const [sessionsVersion, setSessionsVersion] = useState(0);
  const [textSessionId, setTextSessionId] = useState("main");
  const [commands, setCommands] = useState<CommandEntry[]>([]);
  const [tasks, setTasks] = useState<TaskRun[]>([]);
  const [memories, setMemories] = useState<MemoryItem[]>([]);
  const [cronJobs, setCronJobs] = useState<CronJobItem[]>([]);
  const [toasts, setToasts] = useState<ToastItem[]>([]);

  const wsRef = useRef<WebSocket | null>(null);
  const clientId = useRef("");
  const [ownsAudio, setOwnsAudio] = useState(false);
  const audioRef = useRef<WebAudioEngine>(new WebAudioEngine());
  const settingsRef = useRef<PcSettings>(DEFAULT_SETTINGS);
  const mutedRef = useRef(false);
  const localSpeakerActiveRef = useRef(false);
  const localMicActiveRef = useRef(false);
  const pcWakeActiveRef = useRef(false);
  // Last backend wake-armed value (snapshot/state). The backend
  // default is armed, so the ref starts true.
  const wakeArmedRef = useRef(true);
  const toastSeq = useRef(0);

  const pushToast = useCallback((level: ToastItem["level"], message: string) => {
    toastSeq.current += 1;
    const id = toastSeq.current;
    setToasts((prev) => [...prev, { id, level, message }]);
    window.setTimeout(() => {
      setToasts((prev) => prev.filter((t) => t.id !== id));
    }, 4200);
  }, []);

  const applySnapshot = useCallback((snap: SnapshotPayload) => {
    setState(snap.state);
    setStatusText(snap.status);
    setMuted(snap.muted);
    setLiveConnected(snap.liveConnected);
    setOwnsAudio(Boolean(snap.audioOwner && snap.audioOwner === clientId.current));
    setSettings(snap.settings);
    settingsRef.current = snap.settings;
    if (typeof snap.localSpeakerActive === "boolean") setLocalSpeakerActive(snap.localSpeakerActive);
    if (typeof snap.localMicActive === "boolean") setLocalMicActive(snap.localMicActive);
    if (typeof snap.pcWakeActive === "boolean") setPcWakeActive(snap.pcWakeActive);
    if (typeof snap.wakeArmed === "boolean") {
      wakeArmedRef.current = snap.wakeArmed;
      // PC-mic mode: the backend owns wake listening, so the toggle
      // follows the backend flag (Run 17). Browser mode keeps the
      // per-tab flag — arming there only opens this tab's mic.
      if (snap.settings.local_mic_input) setWakeArmed(snap.wakeArmed);
    }
    if (snap.envSources) setEnvSources(snap.envSources);
    setAvailableVoices(snap.availableVoices);
    setLanguageModes(snap.languageModes);
    setDiscoveredModels(snap.discoveredModels);
    setDiscoveredInceptionModels(snap.discoveredInceptionModels);
    if (snap.audioDevices) setAudioDevices(snap.audioDevices);
    if (snap.chromeProfiles) setChromeProfiles(snap.chromeProfiles);
    if (snap.activeChromeProfile) setActiveChromeProfile(snap.activeChromeProfile);
    if (snap.mainChromeProfile) setMainChromeProfile(snap.mainChromeProfile);
    if (snap.browserDashboardUrl) setBrowserDashboardUrl(snap.browserDashboardUrl);
    if (typeof snap.wakeAvailable === "boolean") setWakeAvailable(snap.wakeAvailable);
    if (typeof snap.cdpChromeConnected === "boolean") setCdpChromeConnected(snap.cdpChromeConnected);
    if (typeof snap.realChromeSyncEnabled === "boolean") setRealChromeSyncEnabled(snap.realChromeSyncEnabled);
    if (snap.pcAgents) setPcAgents(snap.pcAgents);
    if (snap.workspaceRoot) setWorkspaceRoot(snap.workspaceRoot);
    if (snap.intelligenceOverview) setIntelligenceOverview(snap.intelligenceOverview);
    if (snap.multiAgent) setMultiAgent(snap.multiAgent);
    if (snap.mcpServers) setMcpServers(snap.mcpServers);
    if (snap.macros) setMacros(snap.macros);
    if (snap.ragStatus) setRagStatus(snap.ragStatus);
    if (snap.telegramStatus) setTelegramStatus(snap.telegramStatus);
    if (snap.desktopHud) setDesktopHud(snap.desktopHud);
    if (snap.extensionBridge) setExtensionBridge(snap.extensionBridge);
    if (snap.memoryFiles) setMemoryFiles(snap.memoryFiles);
    if (snap.providerStatus) setProviderStatus(snap.providerStatus);
    if (snap.vaultEntries) setVaultEntries(snap.vaultEntries);
    if (snap.activeInput) setActiveInput(snap.activeInput);
    if (snap.activeOutput) setActiveOutput(snap.activeOutput);
    setLogs(snap.logs);
    if (snap.textSession?.sessionId) setTextSessionId(snap.textSession.sessionId);
    setCommands(snap.commands || []);
    setTasks(snap.tasks || []);
    setMemories(snap.memories);
    setCronJobs(snap.cronJobs);
  }, []);

  const refreshVault = useCallback(async () => {
    try {
      const v = await api.getVaultEntries();
      setVaultEntries(v.entries || []);
    } catch {
      // ignore transient failures
    }
  }, []);

  const refreshIntelligence = useCallback(async () => {
    try {
      const ov = await api.getIntelligenceOverview();
      setIntelligenceOverview(ov);
    } catch {
      // ignore transient poll failures
    }
  }, []);

  const refreshGoalPlans = useCallback(async () => {
    // Run 28: the Goal Plans panel list — kept beside the overview
    // refresh so a plan finishing (or a reload) always re-syncs it.
    try {
      const res = await api.listGoalPlans();
      setGoalPlans(res.plans || []);
    } catch {
      // ignore transient poll failures
    }
  }, []);

  const refreshData = useCallback(async (memQuery = "") => {
    try {
      const [memRes, cronRes] = await Promise.all([
        api.getMemories(memQuery),
        api.getCronJobs(),
      ]);
      setMemories(memRes.items);
      setCronJobs(cronRes.items);
    } catch {
      // ignore transient poll failures
    }
  }, []);

  const refreshBrowserMics = useCallback(async () => {
    try {
      const list = await listBrowserMicrophones();
      setBrowserMics(list);
    } catch {
      // ignore if mediaDevices unavailable
    }
  }, []);

  const ensureBrowserAudioStarted = useCallback(async () => {
    const eng = audioRef.current;
    if (eng.isRunning) return true;
    try {
      const label = await eng.start({
        deviceId: settingsRef.current.input_device,
        muted: mutedRef.current,
        onMicPcm: (buf) => {
          // PC-mic mode: the backend engine owns the mic — a tab
          // whose browser mic was already running (e.g. wake
          // listening) must not send PCM the backend will ignore.
          // The backend gate is the backstop; this just saves the
          // round-trip. pcWakeActive covers idle wake listening,
          // localMicActive the live session.
          if (localMicActiveRef.current || pcWakeActiveRef.current) return;
          const ws = wsRef.current;
          if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send(buf);
          }
        },
        onMicAmp: (amp) => setMicAmp(amp),
        onSpeakerAmp: (amp) => setSpeakerAmp(amp),
      });
      setActiveInput(label);
      void refreshBrowserMics();
      return true;
    } catch (e) {
      eng.stop();
      const msg = e instanceof Error ? e.message : String(e);
      pushToast("error", `Browser Mic error: ${msg}`);
      return false;
    }
  }, [pushToast, refreshBrowserMics]);

  const startLiveSession = useCallback(async () => {
    if (!clientId.current) throw new Error("Wait for the dashboard to connect.");
    // PC-mic mode: the backend engine owns the mic — opening the
    // browser mic too would feed Gemini two interleaved inputs.
    // (If the PC mic then fails to open, the backend falls back to
    // browser mode and the auto-start effect below opens it.)
    if (!settingsRef.current.local_mic_input) {
      if (!(await ensureBrowserAudioStarted())) return;
    }
    // PC-mic mode: the backend flag rules wake listening — forcing
    // the toggle ON here would lie after the session ends if the
    // user had disarmed it. Browser mode still arms, so wake
    // listening resumes when the session ends.
    if (settingsRef.current.wake_word_enabled && !settingsRef.current.local_mic_input) {
      setWakeArmed(true);
    }
    try {
      const res = await api.startSession(clientId.current);
      if (!res.ok) throw new Error(res.error || "Voice session could not start.");
    } catch (error) {
      audioRef.current.stop();
      setActiveInput("");
      throw error;
    }
  }, [ensureBrowserAudioStarted]);

  const stopLiveSession = useCallback(async () => {
    await api.stopSession();
  }, []);

  const toggleWakeArmed = useCallback(async () => {
    // PC-mic mode: the backend engine owns wake listening — the
    // toggle must arm/disarm the backend, not just this tab's flag
    // (Run 17: before this, Wake OFF lied while the PC mic kept
    // listening). The backend broadcasts state, so every tab's
    // toggle follows. A failed call leaves the toggle unchanged.
    if (settingsRef.current.local_mic_input) {
      if (!settingsRef.current.wake_word_enabled) {
        pushToast("warn", "Enable Wake Word in Settings first.");
        return;
      }
      try {
        const res = await api.setWakeArmed(!wakeArmed);
        setWakeArmed(Boolean(res.wakeArmed));
        pushToast(
          "info",
          res.wakeArmed
            ? "Hands-free wake listening active on the PC mic — say 'Hey Jarvis' or 'Hey Rose'!"
            : "Wake listening paused on the PC mic."
        );
      } catch {
        pushToast("error", "Could not change wake listening — backend unreachable.");
      }
      return;
    }
    if (wakeArmed) {
      setWakeArmed(false);
      if (!ownsAudio) {
        audioRef.current.stop();
        setActiveInput("");
      }
      return;
    }
    if (!settingsRef.current.wake_word_enabled) {
      pushToast("warn", "Enable Wake Word in Settings first.");
      return;
    }
    const ok = await ensureBrowserAudioStarted();
    if (ok) {
      setWakeArmed(true);
      pushToast("info", "Hands-free wake listening active — say 'Hey Jarvis' or 'Hey Rose'!");
    }
  }, [wakeArmed, ownsAudio, ensureBrowserAudioStarted, pushToast]);

  const testBrowserMic = useCallback(
    async (deviceId: string) => {
      const res = await audioRef.current.testMic(deviceId);
      await refreshBrowserMics();
      return res;
    },
    [refreshBrowserMics]
  );

  useEffect(() => {
    settingsRef.current = settings;
    audioRef.current.setNoiseGate(settings.mic_noise_gate || 0);
  }, [settings]);

  useEffect(() => {
    mutedRef.current = muted;
    audioRef.current.setMuted(muted);
  }, [muted]);

  useEffect(() => {
    localSpeakerActiveRef.current = localSpeakerActive;
  }, [localSpeakerActive]);

  useEffect(() => {
    localMicActiveRef.current = localMicActive;
  }, [localMicActive]);

  useEffect(() => {
    pcWakeActiveRef.current = pcWakeActive;
  }, [pcWakeActive]);

  useEffect(() => {
    // Switching into PC-mic mode in Settings hands wake listening to
    // the backend — the toggle follows the backend flag, not the
    // stale per-tab value (e.g. disarmed in browser mode, then
    // switched: the backend is listening, so the toggle reads ON).
    if (settings.local_mic_input) {
      setWakeArmed(wakeArmedRef.current);
    }
  }, [settings.local_mic_input]);

  useEffect(() => {
    const activeVoice = ownsAudio && (liveConnected || state === "connecting");
    const passiveWake =
      wakeArmed &&
      settings.wake_word_enabled &&
      wakeAvailable &&
      wsConnected &&
      (state === "idle" || state === "error");
    if (!activeVoice && !passiveWake) {
      if (audioRef.current.isRunning) {
        audioRef.current.stop();
        setActiveInput("");
      }
    } else if (activeVoice && localMicActive) {
      // PC mic owns the session input — stop the browser mic (it may
      // have started for wake listening) so it neither sends PCM the
      // backend ignores nor overwrites the Active Input label. Wake
      // listening restarts it when the session ends, via passiveWake.
      if (audioRef.current.isRunning) {
        audioRef.current.stop();
        setActiveInput("");
      }
    } else if (passiveWake && pcWakeActive) {
      // PC mic owns wake listening — the backend engine hears "Hey
      // Rose" already. Keep the browser mic shut (it may have started
      // before the backend flag arrived) so the detector never sees
      // two interleaved inputs.
      if (audioRef.current.isRunning) {
        audioRef.current.stop();
        setActiveInput("");
      }
    } else {
      void ensureBrowserAudioStarted();
    }
  }, [
    ownsAudio,
    liveConnected,
    state,
    wakeArmed,
    settings.wake_word_enabled,
    wakeAvailable,
    wsConnected,
    localMicActive,
    pcWakeActive,
    ensureBrowserAudioStarted,
  ]);

  useEffect(() => {
    void refreshBrowserMics();
    const md = navigator.mediaDevices;
    if (!md?.addEventListener) return;
    const onChange = () => void refreshBrowserMics();
    md.addEventListener("devicechange", onChange);
    return () => md.removeEventListener("devicechange", onChange);
  }, [refreshBrowserMics]);

  useEffect(() => {
    let cancelled = false;
    let reconnectTimer: number | undefined;

    const connect = async () => {
      let wsPort = 8766;
      try {
        const snap = await api.getSnapshot();
        if (cancelled) return;
        applySnapshot(snap);
        // Run 28: plans are not part of the snapshot — fetch them once
        // per (re)connect so a reload still shows awaiting plans.
        void refreshGoalPlans();
        wsPort = snap.wsPort || 8766;
      } catch {
        setStatusText("Waiting for Python PC backend on 127.0.0.1:8765...");
      }

      const ws = new WebSocket(`ws://127.0.0.1:${wsPort}`);
      ws.binaryType = "arraybuffer";
      wsRef.current = ws;

      ws.onopen = () => {
        if (!cancelled) setWsConnected(true);
      };

      ws.onclose = () => {
        if (cancelled) return;
        clientId.current = "";
        setOwnsAudio(false);
        audioRef.current.stop();
        setActiveInput("");
        setLiveConnected(false);
        setState("idle");
        setWsConnected(false);
        reconnectTimer = window.setTimeout(connect, 2000);
      };

      ws.onerror = () => {
        ws.close();
      };

      ws.onmessage = (evt) => {
        if (evt.data instanceof ArrayBuffer) {
          // Local speakers own the voice while active — playing the
          // same PCM in the browser too would double it.
          if (!localSpeakerActiveRef.current) {
            void audioRef.current.playPcm24k(evt.data);
          }
          return;
        }
        try {
          const msg = JSON.parse(String(evt.data));
          switch (msg.type) {
            case "execution_changed":
              window.dispatchEvent(new Event("rose-execution-refresh"));
              break;
            case "tasks":
              setTasks(msg.tasks as TaskRun[]);
              break;
            case "snapshot":
              window.dispatchEvent(new Event("rose-execution-refresh"));
              clientId.current = String(msg.clientId || "");
              applySnapshot(msg.snapshot as SnapshotPayload);
              break;
            case "state":
              setOwnsAudio(Boolean(msg.audioOwner && msg.audioOwner === clientId.current));
              setState(msg.state as AgentState);
              setStatusText(String(msg.status || ""));
              setMuted(Boolean(msg.muted));
              setLiveConnected(Boolean(msg.liveConnected));
              if (typeof msg.localSpeakerActive === "boolean") {
                setLocalSpeakerActive(msg.localSpeakerActive);
              }
              if (typeof msg.localMicActive === "boolean") {
                setLocalMicActive(msg.localMicActive);
              }
              if (typeof msg.pcWakeActive === "boolean") {
                setPcWakeActive(msg.pcWakeActive);
              }
              if (typeof msg.wakeArmed === "boolean") {
                wakeArmedRef.current = msg.wakeArmed;
                // PC-mic mode only: the backend owns wake listening,
                // so the toggle follows its flag (Run 17).
                if (settingsRef.current.local_mic_input) {
                  setWakeArmed(msg.wakeArmed);
                }
              }
              break;
            case "audio_flush":
              audioRef.current.flushPlayback();
              break;
            case "wake_detected": {
              const word = String(msg.word || "Hey Jarvis");
              const score = Number(msg.score || 0);
              void audioRef.current.playWakeChime();
              setWakeBanner({ word, score });
              pushToast("info", `Wake detected: ${word} (${Math.round(score * 100)}%)`);
              window.setTimeout(() => setWakeBanner(null), 3500);
              break;
            }
            case "vision_frame":
              setLiveVision({
                imageBase64: String(msg.imageBase64 || ""),
                activeWindow: String(msg.activeWindow || "Desktop"),
                ts: String(msg.ts || ""),
              });
              break;
            case "amplitude":
              if (!audioRef.current.isRunning) {
                setMicAmp(Number(msg.mic || 0));
                setSpeakerAmp(Number(msg.speaker || 0));
              } else if (localMicActiveRef.current) {
                // PC mic owns input — the browser mic meter would lie
                // (its PCM is ignored), so both meters come from the
                // backend engine instead.
                setMicAmp(Number(msg.mic || 0));
                setSpeakerAmp(Number(msg.speaker || 0));
              } else if (localSpeakerActiveRef.current) {
                // Browser playback is suppressed while the PC speakers
                // own the voice, so the speaker meter comes from the
                // backend engine instead. The mic meter still comes
                // from the browser mic above (isRunning).
                setSpeakerAmp(Number(msg.speaker || 0));
              }
              break;
            case "settings":
              setSettings(msg.settings as PcSettings);
              break;
            case "log": {
              const entry = msg.entry as LogEntry;
              setLogs((prev) => {
                if (prev.some((x) => x.id === entry.id)) return prev;
                return [...prev.slice(-299), entry];
              });
              break;
            }
            case "log_update": {
              const entry = msg.entry as LogEntry;
              setLogs((prev) => {
                const idx = prev.findIndex((x) => x.id === entry.id);
                if (idx === -1) return [...prev.slice(-299), entry];
                const next = [...prev];
                next[idx] = entry;
                return next;
              });
              break;
            }
            case "command": {
              const cmd = msg.command as CommandEntry;
              if (cmd && typeof cmd.id === "number") {
                setCommands((prev) => {
                  const idx = prev.findIndex((x) => x.id === cmd.id);
                  if (idx === -1) return [...prev.slice(-119), cmd];
                  const next = [...prev];
                  next[idx] = cmd;
                  return next;
                });
              }
              break;
            }
            case "commands_cleared":
              setCommands([]);
              break;
            case "logs_reset":
              // A conversation was deleted; the server sends the
              // surviving chat lines so every open tab agrees.
              setLogs((msg.logs as LogEntry[]) || []);
              break;
            case "sessions_changed":
              setSessionsVersion((v) => v + 1);
              break;
            case "multi_agent_update": {
              const run = msg.run as import("../types").MultiAgentRun;
              if (run && run.runId) {
                setMultiAgent((prev) => {
                  const base = prev || {
                    config: {
                      executionMode: "auto",
                      freeOnly: true,
                      maxConcurrentAgents: 3,
                      maxConcurrentTasks: 4,
                      maxModelCallsPerRequest: 12,
                      maxRetriesPerTask: 2,
                      taskVerification: true,
                    },
                    runs: [],
                  };
                  const exists = base.runs.some((r) => r.runId === run.runId);
                  const nextRuns = exists
                    ? base.runs.map((r) => (r.runId === run.runId ? run : r))
                    : [run, ...base.runs].slice(0, 15);
                  return { ...base, runs: nextRuns };
                });
              }
              break;
            }
            case "multi_agent_config": {
              const cfg = msg.config as import("../types").MultiAgentConfig;
              if (cfg) {
                setMultiAgent((prev) => (prev ? { ...prev, config: cfg } : { config: cfg, runs: [] }));
              }
              break;
            }
            case "multi_agent_overview": {
              const ov = msg.overview as import("../types").MultiAgentOverview;
              if (ov && ov.config) {
                setMultiAgent(ov);
              }
              break;
            }
            case "extension_status": {
              const st = msg.extensionBridge as import("../types").ExtensionBridgeStatus;
              if (st) setExtensionBridge(st);
              break;
            }
            case "provider_status": {
              const ps = msg.providerStatus as import("../types").ProviderModelsStatus;
              if (ps) {
                setProviderStatus(ps);
              }
              break;
            }
            case "mcp_changed": {
              const ms = msg.mcpServers as import("../types").McpServersOverview;
              if (ms) {
                setMcpServers(ms);
              }
              break;
            }
            case "macros_changed": {
              const mo = msg.macros as import("../types").MacrosOverview;
              if (mo) {
                setMacros(mo);
              }
              break;
            }
            case "memory_files_changed": {
              const mf = msg.memoryFiles as import("../types").MemoryFilesOverview;
              if (mf) {
                setMemoryFiles(mf);
              }
              break;
            }
            case "skills_changed": {
              void refreshIntelligence();
              break;
            }
            case "telegram_status": {
              const ts = msg.telegramStatus as import("../types").TelegramStatus;
              if (ts) {
                setTelegramStatus(ts);
              }
              break;
            }
            case "data_changed":
              void refreshData();
              break;
            case "intelligence_changed":
              void refreshIntelligence();
              break;
            case "goal_plan_finished":
              // Run 28: a plan finished or was decided — re-list so the
              // Goal Plans panel shows the new status (and any pending
              // moves) without a manual refresh.
              void refreshGoalPlans();
              void refreshIntelligence();
              break;
            case "goal_plan_progress": {
              // Run 31: a running plan's step flipped — patch that plan's
              // progress in place instead of re-listing. A plan the list
              // has not loaded yet is ignored; the next refresh picks it
              // up with its progress attached.
              const planId = msg.planId as string;
              const progress = msg.progress as import("../types").GoalPlanProgress;
              if (typeof planId === "string" && progress && typeof progress === "object") {
                setGoalPlans((prev) =>
                  prev.map((p) => (p.id === planId ? { ...p, progress } : p))
                );
              }
              break;
            }
            case "vault_changed":
              void refreshVault();
              break;
            case "vault_save_prompt": {
              const promptId = String(msg.promptId || "");
              if (promptId) {
                setVaultSavePrompts((prev) =>
                  prev.some((p) => p.promptId === promptId)
                    ? prev
                    : [
                        ...prev,
                        {
                          promptId,
                          domain: String(msg.domain || ""),
                          siteUrl: String(msg.siteUrl || ""),
                          usernameMasked: String(msg.usernameMasked || ""),
                          isUpdate: Boolean(msg.isUpdate),
                          expiresInSec: Number(msg.expiresInSec) || 120,
                          receivedAt: Date.now(),
                        },
                      ]
                );
              }
              break;
            }
            case "vault_save_prompt_closed": {
              const promptId = String(msg.promptId || "");
              setVaultSavePrompts((prev) => prev.filter((p) => p.promptId !== promptId));
              break;
            }
            case "toast":
              pushToast(
                (msg.level as ToastItem["level"]) || "info",
                String(msg.message || "")
              );
              break;
          }
        } catch {
          // ignore malformed event
        }
      };
    };

    void connect();

    return () => {
      cancelled = true;
      if (reconnectTimer) window.clearTimeout(reconnectTimer);
      audioRef.current.stop();
      wsRef.current?.close();
    };
  }, [applySnapshot, pushToast, refreshData, refreshGoalPlans]);

  return {
    wsConnected,
    state,
    statusText,
    muted,
    liveConnected,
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
    audioDevices,
    browserMics,
    chromeProfiles,
    activeChromeProfile,
    mainChromeProfile,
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
    setTelegramStatus,
    desktopHud,
    setDesktopHud,
    extensionBridge,
    setExtensionBridge,
    memoryFiles,
    setMemoryFiles,
    providerStatus,
    setProviderStatus,
    refreshIntelligence,
    goalPlans,
    refreshGoalPlans,
    vaultEntries,
    refreshVault,
    vaultSavePrompts,
    setVaultSavePrompts,
    setCdpChromeConnected,
    liveVision,
    toggleWakeArmed,
    activeInput,
    activeOutput,
    startLiveSession,
    stopLiveSession,
    testBrowserMic,
    logs,
    sessionsVersion,
    textSessionId,
    commands,
    tasks,
    memories,
    cronJobs,
    toasts,
    pushToast,
    refreshData,
  };
}
