import { useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowUp,
  Bot,
  Camera,
  ChevronDown,
  Cpu,
  GitBranch,
  Globe,
  Layers,
  Mic,
  MicOff,
  Monitor,
  Play,
  Sparkles,
  Square,
  Swords,
  Trash2,
  Volume2,
  X,
} from "lucide-react";
import { api } from "../api";
import type {
  AgentState,
  CommandEntry,
  LogEntry,
  MultiAgentOverview,
  MultiAgentRun,
  PcAgentInfo,
  } from "../types";
import {
  AgentRunCard,
  BATTLE_CONTENDER_OPTIONS,
  SpawnedWorkerStrip,
  countActiveWorkers,
} from "./AgentSwarmView";
import { RoseAvatar } from "./RoseAvatar";
import { VoiceWave } from "./VoiceWave";

interface VoiceConsoleProps {
  liveConnected: boolean;
  state: AgentState;
  muted: boolean;
  micAmp: number;
  speakerAmp: number;
  activeInput: string;
  wakeAvailable: boolean;
  wakeArmed: boolean;
  wakeBanner: { word: string; score: number } | null;
  liveVision: { imageBase64: string; activeWindow: string; ts: string } | null;
  onToggleWake: () => Promise<void>;
  onStartLive: () => Promise<void>;
  onStopLive: () => Promise<void>;
  logs: LogEntry[];
  commands: CommandEntry[];
  multiAgent?: MultiAgentOverview | null;
  pcAgents?: PcAgentInfo[];
  onOpenTasks?: () => void;
  onToast: (level: "info" | "warn" | "error", msg: string) => void;
}

const QUICK_CHIPS = [
  { label: "Check screen", icon: Monitor },
  { label: "Open browser", icon: Globe },
  { label: "Browser status", icon: Globe },
  { label: "System status", icon: Cpu },
  { label: "Volume down", icon: Volume2 },
];

export function VoiceConsole({
  liveConnected,
  state,
  muted,
  micAmp,
  speakerAmp,
  activeInput,
  wakeAvailable,
  wakeArmed,
  wakeBanner,
  liveVision,
  onToggleWake,
  onStartLive,
  onStopLive,
  logs,
  commands,
  multiAgent,
  pcAgents,
  onOpenTasks,
  onToast,
}: VoiceConsoleProps) {
  const [input, setInput] = useState("");
  const [composerMode, setComposerMode] = useState<"chat" | "multi_agent" | "multi_task" | "multi_model">("chat");
  const [battleContenders, setBattleContenders] = useState<string[]>([
    "codex_cli",
    "opencode_cli",
    "openrouter",
    "mercury",
  ]);
  const [busy, setBusy] = useState(false);
  const [previewB64, setPreviewB64] = useState<string | null>(null);
  const [capturing, setCapturing] = useState(false);
  const [clearedBeforeId, setClearedBeforeId] = useState(0);
  const [simpleFilter, setSimpleFilter] = useState<"all" | "chat" | "agents" | "commands">("all");
  const simpleEndRef = useRef<HTMLDivElement | null>(null);

  // Voice-session activity only: a text task also sets state to
  // "acting", and keying off state alone made the Live button read
  // "Stop" (and stop the task) when no voice session existed.
  const isActive = liveConnected || state === "connecting";
  const maRuns = multiAgent?.runs || [];
  const activeWorkerCount = countActiveWorkers(maRuns);
  const openExternalAgents = (pcAgents || []).filter((a) => a.installed && a.currentlyOpen);
  const visibleLogs = logs.filter((l) => l.id > clearedBeforeId);

  useEffect(() => {
      simpleEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [logs, commands, maRuns.length, simpleFilter]);

  const timelineItems = useMemo(() => {
    const items: Array<
      | { kind: "log"; atMs: number; order: number; data: LogEntry }
      | { kind: "cmd"; atMs: number; order: number; data: CommandEntry }
      | { kind: "swarm"; atMs: number; order: number; data: MultiAgentRun }
    > = [];
    if (simpleFilter === "all" || simpleFilter === "chat") {
      visibleLogs.forEach((l, idx) => {
        if (l.kind === "action") return;
        items.push({ kind: "log", atMs: l.atMs ?? idx, order: idx, data: l });
      });
    }
    if (simpleFilter === "all" || simpleFilter === "commands") {
      commands.forEach((c, idx) => {
        items.push({ kind: "cmd", atMs: c.atMs ?? 10_000_000 + idx, order: 100_000 + idx, data: c });
      });
    }
    if (simpleFilter === "all" || simpleFilter === "agents") {
      maRuns.forEach((r, idx) => {
        items.push({
          kind: "swarm",
          atMs: r.createdAt ?? r.updatedAt ?? 20_000_000 + idx,
          order: 200_000 + idx,
          data: r,
        });
      });
    }
    items.sort((a, b) => (a.atMs !== b.atMs ? a.atMs - b.atMs : a.order - b.order));
    return items;
  }, [visibleLogs, commands, maRuns, simpleFilter]);

  const handleClearCommands = async () => {
    try {
      await api.clearCommands();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleToggleSession = async () => {
    try {
      if (isActive) {
        await onStopLive();
      } else {
        await onStartLive();
      }
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleMute = async () => {
    try {
      await api.toggleMute();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const toggleContender = (id: string) => {
    setBattleContenders((prev) =>
      prev.includes(id)
        ? prev.length > 2
          ? prev.filter((x) => x !== id)
          : prev
        : prev.length < 4
        ? [...prev, id]
        : [...prev.slice(1), id]
    );
  };

  const handleSend = async (
    textToSend?: string,
    overrideMode?: "chat" | "multi_agent" | "multi_task" | "multi_model"
  ) => {
    const clean = (textToSend ?? input).trim();
    if (!clean || busy) return;
    const activeMode = overrideMode ?? composerMode;
    if (textToSend === undefined) setInput("");
    setBusy(true);
    try {
      if (activeMode === "multi_agent" || activeMode === "multi_task" || activeMode === "multi_model") {
        await api.runMultiAgent({
          objective: clean,
          mode: activeMode,
          background: true,
          enhance: true,
          contenders: activeMode === "multi_model" ? battleContenders : undefined,
        });
        onToast(
          "info",
          activeMode === "multi_model"
            ? `Provider Battle launched (${battleContenders.length} contenders vs Judge)!`
            : activeMode === "multi_agent"
            ? "Spawned Multi-Agent Team (Research -> Coding -> Testing -> Judge)."
            : "Spawned Parallel Multi-Task workers."
        );
      } else {
        await api.sendChat(clean);
      }
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const handleCancelRun = async (runId: string) => {
    try {
      await api.cancelMultiAgentRun(runId);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleResumeRun = async (runId: string) => {
    try {
      await api.resumeMultiAgentRun(runId);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleCapturePreview = async () => {
    setCapturing(true);
    try {
      const res = await api.captureScreenshot();
      if (res.ok && res.imageBase64) {
        setPreviewB64(res.imageBase64);
      }
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setCapturing(false);
    }
  };

  return (
    <div className="simple-chat-shell">
      <div className="simple-status-strip">
        <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
          <RoseAvatar
            state={state}
            speakerAmp={speakerAmp}
            activeWorkers={activeWorkerCount}
            size={46}
          />
          {/* No status pill here: the sidebar carries the one
              "Online · Ready" line for the whole UI. */}
          {(liveConnected || wakeArmed) && (
            <span className="simple-mic-pill">
              {activeInput ? activeInput.split("(")[0].trim() : "Mic"} ·{" "}
              {muted ? "Muted" : `${Math.round(micAmp * 100)}%`}
            </span>
          )}
          {wakeBanner && (
            <span className="simple-wake-pill">
              ⚡ {wakeBanner.word} ({Math.round(wakeBanner.score * 100)}%)
            </span>
          )}
        </div>

        <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
          <div className="simple-filter-group" role="group" aria-label="Stream filter">
            <button
              type="button"
              className={`simple-filter-btn ${simpleFilter === "all" ? "active" : ""}`}
              onClick={() => setSimpleFilter("all")}
            >
              All
            </button>
            <button
              type="button"
              className={`simple-filter-btn ${simpleFilter === "chat" ? "active" : ""}`}
              onClick={() => setSimpleFilter("chat")}
            >
              Chat
            </button>
            <button
              type="button"
              className={`simple-filter-btn ${simpleFilter === "agents" ? "active" : ""}`}
              onClick={() => setSimpleFilter("agents")}
            >
              Agents ({maRuns.length})
            </button>
            <button
              type="button"
              className={`simple-filter-btn ${simpleFilter === "commands" ? "active" : ""}`}
              onClick={() => setSimpleFilter("commands")}
            >
              Commands ({commands.length})
            </button>
          </div>
          {(visibleLogs.length > 0 || commands.length > 0) && (
            <button
              type="button"
              className="btn btn-ghost"
              style={{ padding: "4px 8px", fontSize: 11 }}
              onClick={() => {
                setClearedBeforeId(logs[logs.length - 1]?.id ?? 0);
                void handleClearCommands();
              }}
              title="Clear view"
            >
              <Trash2 size={12} />
            </button>
          )}
        </div>
      </div>

      {(maRuns.length > 0 || openExternalAgents.length > 0) && (
        <div className="simple-swarm-banner">
          <SpawnedWorkerStrip runs={maRuns} onOpenTasks={onOpenTasks} />
          {openExternalAgents.length > 0 && (
            <div className="external-open-row">
              <span className="external-open-label">PC Apps Open:</span>
              {openExternalAgents.map((a) => (
                <span key={a.id} className="external-open-chip">
                  <span className="swarm-pulse-dot live" />
                  {a.label}
                </span>
              ))}
            </div>
          )}
        </div>
      )}

      <div className="chat-thread">
        {timelineItems.length === 0 ? (
          <div className="simple-empty-state">
            <div className="simple-empty-orb" />
            <h3>Ask Rose anything</h3>
            <p>
              Talk via <strong>Live Voice</strong>, send a chat prompt, or spawn a{" "}
              <strong>Multi-Agent Team</strong> &amp; watch every worker live.
              <br />
              Quick tasks (chat, browser status, screen) happen instantly — bigger coding or research work is handed to agents automatically.
            </p>
            <div className="chip-row" style={{ marginTop: 14 }}>
              {QUICK_CHIPS.map(({ label, icon: Icon }) => (
                <button
                  key={label}
                  type="button"
                  className="chip"
                  onClick={() => void handleSend(label, "chat")}
                >
                  <Icon size={12} />
                  {label}
                </button>
              ))}
              <button
                type="button"
                className="chip chip-accent"
                onClick={() =>
                  void handleSend("Research repository structure and verify tests", "multi_agent")
                }
              >
                <GitBranch size={12} />
                Test Multi-Agent Team
              </button>
              <button
                type="button"
                className="chip chip-accent"
                onClick={() =>
                  void handleSend("Search Hermes docs and inspect repository files", "multi_task")
                }
              >
                <Layers size={12} />
                Test Parallel Multi-Task
              </button>
            </div>
          </div>
        ) : (
          timelineItems.map((item) => {
            if (item.kind === "swarm") {
              return (
                <div key={`swarm-${item.data.runId}`} className="msg-row msg-row-assistant">
                  <div style={{ width: "100%", maxWidth: "94%" }}>
                    <AgentRunCard
                      run={item.data}
                      onCancel={(id) => void handleCancelRun(id)}
                      onResume={(id) => void handleResumeRun(id)}
                    />
                  </div>
                </div>
              );
            }
            if (item.kind === "log") {
              const l = item.data;
              const isUser = l.who === "You";
              const isErr = l.kind === "error";
              const isSys = l.kind === "system" || l.kind === "reminder";
              return (
                <div
                  key={`log-${l.id}`}
                  className={`msg-row ${isUser ? "msg-row-user" : "msg-row-assistant"}`}
                >
                  <div
                    className={`msg-bubble ${
                      isUser
                        ? "msg-bubble-user"
                        : isErr
                        ? "msg-bubble-error"
                        : isSys
                        ? "msg-bubble-system"
                        : "msg-bubble-rose"
                    }`}
                  >
                    {!isUser && (
                      <div className="msg-meta">
                        <span>{l.who}</span>
                        <span>{l.ts}</span>
                      </div>
                    )}
                    <div className="msg-text">{l.text}</div>
                    {isUser && <div className="msg-time-user">{l.ts}</div>}
                  </div>
                </div>
              );
            }

            const cmd = item.data;
            const statusLabel =
              cmd.status === "running"
                ? "Running"
                : cmd.status === "ok"
                ? cmd.exitCode !== null
                  ? `Done · Exit ${cmd.exitCode}`
                  : "Done"
                : cmd.status === "blocked"
                ? "Blocked"
                : cmd.exitCode !== null
                ? `Exit ${cmd.exitCode}`
                : "Failed";
            const openByDefault =
              cmd.status === "running" || cmd.status === "failed" || cmd.status === "blocked";
            const outputBody = [
              cmd.stdout,
              cmd.stderr ? `[stderr]\n${cmd.stderr}` : "",
              !cmd.stdout && !cmd.stderr ? cmd.summary : "",
            ]
              .filter(Boolean)
              .join("\n");

            return (
              <div key={`cmd-${cmd.id}`} className="msg-row msg-row-assistant">
                <details className={`inline-cmd-card status-${cmd.status}`} open={openByDefault}>
                  <summary className="inline-cmd-summary">
                    <span className={`inline-cmd-status status-${cmd.status}`}>{statusLabel}</span>
                    <span className="inline-cmd-title">
                      <strong>{cmd.tool}</strong>
                      {cmd.summary ? ` — ${cmd.summary}` : cmd.command ? ` — ${cmd.command}` : ""}
                    </span>
                    <span className="inline-cmd-right">
                      {cmd.durationMs !== null && <span>{cmd.durationMs}ms</span>}
                      <span className="inline-cmd-toggle">
                        See output <ChevronDown size={13} />
                      </span>
                    </span>
                  </summary>

                  <div className="inline-cmd-body">
                    {cmd.command && (
                      <pre className="cmd-code">
                        {cmd.tool === "run_powershell" ? `PS> ${cmd.command}` : cmd.command}
                      </pre>
                    )}
                    {outputBody ? (
                      <pre className="cmd-output">{outputBody}</pre>
                    ) : (
                      <div style={{ fontSize: 12, color: "var(--text-muted)", fontFamily: "var(--font-mono)" }}>
                        {cmd.status === "running" ? "Waiting for output..." : "No output returned."}
                      </div>
                    )}
                  </div>
                </details>
              </div>
            );
          })
        )}
        <div ref={simpleEndRef} />
      </div>

      {(previewB64 || liveVision?.imageBase64) && previewB64 && (
        <div className="simple-preview-strip">
          <img
            src={`data:image/jpeg;base64,${previewB64}`}
            alt="Screen capture preview"
          />
          <button
            type="button"
            className="btn btn-ghost"
            style={{ padding: "3px 6px" }}
            onClick={() => setPreviewB64(null)}
            title="Close preview"
          >
            <X size={13} />
          </button>
        </div>
      )}

      <div className="composer-dock">
        <div className="composer-mode-bar" role="group" aria-label="Run mode">
          <button
            type="button"
            className={`composer-mode-pill ${composerMode === "chat" ? "active" : ""}`}
            onClick={() => setComposerMode("chat")}
            title="Send normal chat or voice prompt"
          >
            <Bot size={12} />
            Chat / Auto
          </button>
          <button
            type="button"
            className={`composer-mode-pill ${composerMode === "multi_agent" ? "active" : ""}`}
            onClick={() => setComposerMode("multi_agent")}
            title="Spawn Research -> Coding -> Testing -> Judge team"
          >
            <GitBranch size={12} />
            Spawn Multi-Agent
          </button>
          <button
            type="button"
            className={`composer-mode-pill ${composerMode === "multi_task" ? "active" : ""}`}
            onClick={() => setComposerMode("multi_task")}
            title="Spawn independent parallel workers"
          >
            <Layers size={12} />
            Spawn Multi-Task
          </button>
          <button
            type="button"
            className={`composer-mode-pill ${composerMode === "multi_model" ? "active" : ""}`}
            onClick={() => setComposerMode("multi_model")}
            title="Run chosen providers side-by-side and Judge crowns a winner"
          >
            <Swords size={12} />
            Provider Battle
          </button>
          <span className="composer-mode-hint">Chat/Auto = quick tasks instantly, Battle = models race</span>
        </div>

        {composerMode === "multi_model" && (
          <div className="contender-bar">
            <span className="contender-label">Contenders (2-4):</span>
            {BATTLE_CONTENDER_OPTIONS.map((opt) => {
              const picked = battleContenders.includes(opt.id);
              return (
                <button
                  key={opt.id}
                  type="button"
                  className={`contender-chip ${picked ? "picked" : ""}`}
                  onClick={() => toggleContender(opt.id)}
                >
                  {picked ? "✓ " : "+ "}
                  {opt.label}
                </button>
              );
            })}
          </div>
        )}

        <form
          className="composer-pill"
          onSubmit={(e) => {
            e.preventDefault();
            void handleSend();
          }}
        >
          <input
            className="composer-input"
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder={
              composerMode === "multi_model"
                ? "Enter prompt to race selected providers side-by-side..."
                : composerMode === "multi_agent"
                ? "Describe goal -> spawns Research, Coding, Testing & Judge agents..."
                : composerMode === "multi_task"
                ? "Describe parallel work -> spawns independent workers side-by-side..."
                : "Message Rose… quick tasks instantly, big tasks auto-delegated"
            }
          />
        <div className="composer-actions">
          <button
            type="button"
            className="composer-icon-btn"
            onClick={() => void handleCapturePreview()}
            disabled={capturing}
            title="Capture screen preview"
          >
            <Camera size={16} />
          </button>
          {wakeAvailable && (
            <button
              type="button"
              className={`composer-icon-btn ${wakeArmed ? "active-cyan" : ""}`}
              onClick={() => void onToggleWake()}
              title={wakeArmed ? "Wake word ON (Hey Rose / Hey Jarvis)" : "Wake word OFF"}
            >
              <Sparkles size={16} />
            </button>
          )}
          {/* Small wave right beside the mic button while voice is on. */}
          <VoiceWave
            micAmp={micAmp}
            speakerAmp={speakerAmp}
            active={liveConnected}
            muted={muted}
          />
          <button
            type="button"
            className={`composer-icon-btn ${muted ? "active-red" : ""}`}
            onClick={() => void handleMute()}
            title={muted ? "Unmute mic" : "Mute mic"}
          >
            {muted ? <MicOff size={16} /> : <Mic size={16} />}
          </button>
          <button
            type="button"
            className={`composer-live-btn ${isActive ? "live" : ""}`}
            onClick={() => void handleToggleSession()}
            title={isActive ? "Stop session" : "Start Gemini Live Voice"}
          >
            {isActive ? <Square size={13} /> : <Play size={13} />}
            <span>{isActive ? "Stop" : "Live"}</span>
          </button>
          <button
            type="submit"
            className="composer-send-btn"
            disabled={busy || !input.trim()}
            title="Send message"
          >
            <ArrowUp size={16} />
          </button>
        </div>
      </form>
      </div>
    </div>
  );
}
