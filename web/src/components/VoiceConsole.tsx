import { useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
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
  Send,
  Sparkles,
  Square,
  Swords,
  Terminal,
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
  TelemetryData,
  UiMode,
} from "../types";
import {
  AgentRunCard,
  BATTLE_CONTENDER_OPTIONS,
  SpawnedWorkerStrip,
  countActiveWorkers,
} from "./AgentSwarmView";
import { RoseAvatar } from "./RoseAvatar";
import { JarvisOrb } from "./JarvisOrb";
import { VoiceWave } from "./VoiceWave";

interface VoiceConsoleProps {
  liveConnected: boolean;
  mode: UiMode;
  state: AgentState;
  statusText: string;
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
  telemetry: TelemetryData;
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
  mode,
  state,
  statusText,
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
  telemetry,
  multiAgent,
  pcAgents,
  onOpenTasks,
  onToast,
}: VoiceConsoleProps) {
  const [input, setInput] = useState("");
  const [use2dAvatar, setUse2dAvatar] = useState(true);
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
  const [rightFeedTab, setRightFeedTab] = useState<"commands" | "agents" | "logs">("commands");
  const logEndRef = useRef<HTMLDivElement | null>(null);
  const cmdEndRef = useRef<HTMLDivElement | null>(null);
  const simpleEndRef = useRef<HTMLDivElement | null>(null);

  const isActive = state !== "idle" && state !== "error";
  const maRuns = multiAgent?.runs || [];
  const activeWorkerCount = countActiveWorkers(maRuns);
  const openExternalAgents = (pcAgents || []).filter((a) => a.installed && a.currentlyOpen);
  const visibleLogs = logs.filter((l) => l.id > clearedBeforeId);
  const actionLogs = visibleLogs.filter(
    (l) => l.kind === "action" || l.kind === "system" || l.kind === "error"
  );
  const chatLogs =
    mode === "jarvis"
      ? visibleLogs.filter((l) => l.kind === "chat" || l.kind === "reminder")
      : visibleLogs;

  useEffect(() => {
    logEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [logs]);

  useEffect(() => {
    cmdEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [commands]);

  useEffect(() => {
    if (mode === "normal") {
      simpleEndRef.current?.scrollIntoView({ behavior: "smooth" });
    }
  }, [logs, commands, maRuns.length, mode, simpleFilter]);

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

  const renderControls = () => (
    <>
      {wakeBanner && (
        <div
          style={{
            margin: "0 auto",
            padding: "6px 14px",
            borderRadius: 999,
            background: "linear-gradient(135deg, rgba(16,185,129,0.28), rgba(56,189,248,0.28))",
            border: "1px solid rgba(103, 232, 249, 0.7)",
            color: "#e0f2fe",
            fontFamily: "var(--font-mono)",
            fontSize: 12,
            fontWeight: 700,
            letterSpacing: "0.08em",
            boxShadow: "0 0 22px rgba(56, 189, 248, 0.45)",
          }}
        >
          ⚡ WAKE DETECTED · {wakeBanner.word.toUpperCase()} ({Math.round(wakeBanner.score * 100)}%)
        </div>
      )}
      <div className="status-line">{statusText}</div>
      {(liveConnected || wakeArmed) && (
        <div
          style={{
            display: "flex",
            flexDirection: "column",
            alignItems: "center",
            gap: 4,
            width: "100%",
            maxWidth: 380,
            margin: "0 auto",
          }}
        >
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              width: "100%",
              fontSize: 11,
              color: "var(--text-secondary)",
              fontFamily: "var(--font-mono)",
            }}
          >
            <span>
              {activeInput
                ? `${liveConnected ? "LIVE MIC" : "WAKE STANDBY"}: ${activeInput}`
                : "MIC ACTIVE"}
            </span>
            <span>{muted ? "MUTED" : `${Math.round(micAmp * 100)}%`}</span>
          </div>
          <div className="progress-track" style={{ width: "100%", height: 5 }}>
            <div
              className="progress-fill"
              style={{
                width: `${muted ? 0 : Math.min(100, Math.round(micAmp * 100))}%`,
                background: liveConnected
                  ? "linear-gradient(90deg, #10b981, #38bdf8)"
                  : "linear-gradient(90deg, #a78bfa, #38bdf8)",
              }}
            />
          </div>
        </div>
      )}
      <div className="btn-row">
        <button
          type="button"
          className="btn btn-primary"
          disabled={isActive}
          onClick={() => void handleToggleSession()}
        >
          <Play size={15} />
          Start Live
        </button>
        {wakeAvailable && (
          <button
            type="button"
            className={`btn ${wakeArmed ? "btn-cyan" : "btn-ghost"}`}
            onClick={() => void onToggleWake()}
            title="Hands-free 'Hey Jarvis' / 'Hey Rose' wake word"
          >
            <Sparkles size={14} />
            {wakeArmed ? "Wake: ON" : "Wake: OFF"}
          </button>
        )}
        <button type="button" className="btn btn-ghost" onClick={() => void handleMute()}>
          {muted ? <MicOff size={15} /> : <Mic size={15} />}
          {muted ? "Muted" : "Mic On"}
        </button>
        <button
          type="button"
          className="btn btn-danger"
          disabled={!isActive}
          onClick={() => void onStopLive()}
        >
          <Square size={14} />
          {state === "acting" && !liveConnected ? "Stop tasks" : "Stop"}
        </button>
      </div>
      <div className="chip-row">
        {QUICK_CHIPS.map(({ label, icon: Icon }) => (
          <button
            key={label}
            type="button"
            className="chip"
            onClick={() => void handleSend(label)}
          >
            <Icon size={12} />
            {label}
          </button>
        ))}
      </div>
    </>
  );

  const renderLogList = (items: LogEntry[], emptyText: string) => (
    <div className="log-scroll">
      {items.length === 0 ? (
        <div style={{ color: "var(--text-muted)", fontSize: 13, padding: "12px 4px" }}>
          {emptyText}
        </div>
      ) : (
        items.map((item) => {
          const whoClass =
            item.who === "You"
              ? "who-you"
              : item.who.startsWith("Rose")
              ? "who-rose"
              : "";
          return (
            <div key={item.id} className={`log-item kind-${item.kind} ${whoClass}`}>
              <div className="log-meta">
                <span className="log-who">{item.who}</span>
                <span>{item.ts}</span>
              </div>
              <div>{item.text}</div>
            </div>
          );
        })
      )}
      <div ref={logEndRef} />
    </div>
  );

  const renderCommandFeed = (emptyText: string, maxHeight = 280) => (
    <div className="cmd-scroll" style={{ maxHeight }}>
      {commands.length === 0 ? (
        <div style={{ color: "var(--text-muted)", fontSize: 13, padding: "10px 4px" }}>
          {emptyText}
        </div>
      ) : (
        commands.map((cmd) => {
          const hasOutput = Boolean(cmd.stdout || cmd.stderr || cmd.summary);
          const autoOpen = cmd.status === "failed" || cmd.status === "blocked" || cmd.status === "running" || cmd.tool === "run_powershell";
          return (
            <div key={cmd.id} className={`cmd-card cmd-status-${cmd.status}`}>
              <div className="cmd-head">
                <div className="cmd-head-left">
                  <span className={`cmd-badge cmd-badge-${cmd.status}`}>
                    {cmd.status === "running"
                      ? "RUNNING"
                      : cmd.exitCode !== null
                      ? `EXIT ${cmd.exitCode}`
                      : cmd.status.toUpperCase()}
                  </span>
                  <span className="cmd-tool">{cmd.tool}</span>
                  <span className="cmd-source">{cmd.source}</span>
                </div>
                <div className="cmd-head-right">
                  {cmd.durationMs !== null && <span>{cmd.durationMs}ms</span>}
                  <span>{cmd.ts}</span>
                </div>
              </div>
              {cmd.command && (
                <pre className="cmd-code">
                  {cmd.tool === "run_powershell" ? `PS> ${cmd.command}` : cmd.command}
                </pre>
              )}
              {cmd.summary && (
                <div className="cmd-summary-line">
                  {cmd.summary}
                </div>
              )}
              {hasOutput && (
                <details className="cmd-details" open={autoOpen}>
                  <summary>
                    {cmd.stderr ? "Stderr / Output" : cmd.stdout ? "Output" : "Result"}
                  </summary>
                  {(cmd.stdout || cmd.stderr || cmd.summary) && (
                    <pre className="cmd-output">
                      {[cmd.stdout, cmd.stderr ? `[stderr]\n${cmd.stderr}` : "", !cmd.stdout && !cmd.stderr ? cmd.summary : ""]
                        .filter(Boolean)
                        .join("\n")}
                    </pre>
                  )}
                </details>
              )}
            </div>
          );
        })
      )}
      <div ref={cmdEndRef} />
    </div>
  );

  const renderInputBar = () => (
    <form
      className="input-row"
      onSubmit={(e) => {
        e.preventDefault();
        void handleSend();
      }}
    >
      <input
        className="field"
        value={input}
        onChange={(e) => setInput(e.target.value)}
        placeholder="Type command or message (uses Gemini Live if active, else Mercury LLM)..."
      />
      <button type="submit" className="btn btn-cyan" disabled={busy || !input.trim()}>
        <Send size={15} />
        Send
      </button>
    </form>
  );

  if (mode === "normal") {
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

  // JARVIS HUD Mode
  return (
    <div className="workspace-jarvis">
      {/* Left HUD: System Telemetry & Vision */}
      <div className="panel hud-corners" style={{ display: "flex", flexDirection: "column", gap: 12 }}>
        <div className="panel-header">
          <div className="panel-title">
            <Cpu size={14} />
            SYSTEM TELEMETRY
          </div>
          <span className="pill-badge">WIN-HOST</span>
        </div>

        <div className="metric-block">
          <div className="metric-head">
            <span>CPU CORE LOAD</span>
            <span>{telemetry.cpuPercent.toFixed(1)}%</span>
          </div>
          <div className="progress-track">
            <div className="progress-fill" style={{ width: `${Math.min(100, telemetry.cpuPercent)}%` }} />
          </div>
        </div>

        <div className="metric-block">
          <div className="metric-head">
            <span>MEMORY MATRIX</span>
            <span>
              {telemetry.ramUsedGB}/{telemetry.ramTotalGB} GB ({telemetry.ramPercent.toFixed(0)}%)
            </span>
          </div>
          <div className="progress-track">
            <div
              className="progress-fill"
              style={{
                width: `${Math.min(100, telemetry.ramPercent)}%`,
                background: "linear-gradient(90deg, #10b981, #34d399)",
              }}
            />
          </div>
        </div>

        <div className="list-card" style={{ flexDirection: "column", gap: 4 }}>
          <div style={{ fontSize: 11, color: "#67e8f9", fontFamily: "var(--font-mono)" }}>
            ACTIVE WINDOW
          </div>
          <div style={{ fontSize: 12, color: "#e2e8f0", wordBreak: "break-word" }}>
            {telemetry.activeWindow || "Desktop"}
          </div>
        </div>

        <div className="list-card" style={{ justifyContent: "space-between", fontFamily: "var(--font-mono)", fontSize: 12 }}>
          <span style={{ color: "var(--text-secondary)" }}>
            <Monitor size={12} style={{ verticalAlign: "-2px", marginRight: 5 }} />
            {telemetry.screenWidth}x{telemetry.screenHeight}
          </span>
          <span style={{ color: "#34d399" }}>
            {telemetry.batteryPercent !== null
              ? `BAT ${telemetry.batteryPercent}%${telemetry.powerPlugged ? " ⚡" : ""}`
              : "AC POWER"}
          </span>
        </div>

        <div style={{ marginTop: "auto", display: "flex", flexDirection: "column", gap: 8 }}>
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
            <span style={{ fontSize: 11, fontFamily: "var(--font-mono)", color: "#67e8f9" }}>
              {liveVision ? `LIVE VISION · ${liveVision.ts}` : "VISION FEED"}
            </span>
            <button
              type="button"
              className="btn btn-ghost"
              style={{ padding: "5px 10px", fontSize: 11 }}
              onClick={() => void handleCapturePreview()}
              disabled={capturing}
            >
              <Camera size={13} />
              {capturing ? "Scanning..." : "Scan Now"}
            </button>
          </div>
          {(liveVision?.imageBase64 || previewB64) && (
            <img
              src={`data:image/jpeg;base64,${previewB64 || liveVision?.imageBase64}`}
              alt="Desktop Vision Snapshot"
              style={{
                width: "100%",
                borderRadius: 10,
                border: "1px solid rgba(56, 189, 248, 0.35)",
              }}
            />
          )}
        </div>
      </div>

      {/* Center HUD: Arc Reactor & Neural Transcript */}
      <div className="panel hud-corners" style={{ display: "flex", flexDirection: "column", gap: 12 }}>
        <div className="panel-header" style={{ marginBottom: 0 }}>
          <div className="panel-title">
            <Activity size={14} />
            MARK-IV NEURAL CORE
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
            <button
              type="button"
              className="btn btn-ghost"
              style={{ padding: "2px 8px", fontSize: 10 }}
              onClick={() => setUse2dAvatar((v) => !v)}
              title="Switch between interactive 2D Rose Puppet and Arc Orb"
            >
              {use2dAvatar ? "2D Rose" : "HUD Orb"}
            </button>
            <span style={{ fontFamily: "var(--font-mono)", fontSize: 11, color: "#67e8f9" }}>
              CTRL+ALT+G
            </span>
          </div>
        </div>

        <div className="orb-stage">
          {use2dAvatar ? (
            <RoseAvatar
              state={state}
              speakerAmp={speakerAmp}
              activeWorkers={activeWorkerCount}
              size={196}
            />
          ) : (
            <JarvisOrb
              mode="jarvis"
              state={state}
              micAmp={micAmp}
              speakerAmp={speakerAmp}
              onToggle={() => void handleToggleSession()}
            />
          )}
        </div>

        {renderControls()}

        <div style={{ borderTop: "1px solid rgba(56, 189, 248, 0.16)", paddingTop: 10, flex: 1, display: "flex", flexDirection: "column" }}>
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: 8 }}>
            <div className="panel-title">COMMUNICATION STREAM</div>
            {visibleLogs.length > 0 && (
              <button
                type="button"
                className="btn btn-ghost"
                style={{ padding: "3px 8px", fontSize: 11 }}
                onClick={() => setClearedBeforeId(logs[logs.length - 1]?.id ?? 0)}
              >
                <Trash2 size={11} />
                Clear
              </button>
            )}
          </div>
          {renderLogList(chatLogs, "Awaiting voice or text directive...")}
          {renderInputBar()}
        </div>
      </div>

      {/* Right HUD: Autonomous Execution Feed */}
      <div className="panel hud-corners" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        <div className="panel-header" style={{ marginBottom: 2 }}>
          <div className="panel-title">
            <Terminal size={14} />
            {rightFeedTab === "commands"
              ? "LIVE COMMANDS"
              : rightFeedTab === "agents"
              ? "SPAWNED AGENTS"
              : "EXECUTION TELEMETRY"}
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
            <button
              type="button"
              className={`btn ${rightFeedTab === "commands" ? "btn-cyan" : "btn-ghost"}`}
              style={{ padding: "3px 8px", fontSize: 11 }}
              onClick={() => setRightFeedTab("commands")}
            >
              Commands ({commands.length})
            </button>
            <button
              type="button"
              className={`btn ${rightFeedTab === "agents" ? "btn-cyan" : "btn-ghost"}`}
              style={{ padding: "3px 8px", fontSize: 11 }}
              onClick={() => setRightFeedTab("agents")}
            >
              Agents ({activeWorkerCount > 0 ? `${activeWorkerCount} live` : maRuns.length})
            </button>
            <button
              type="button"
              className={`btn ${rightFeedTab === "logs" ? "btn-cyan" : "btn-ghost"}`}
              style={{ padding: "3px 8px", fontSize: 11 }}
              onClick={() => setRightFeedTab("logs")}
            >
              Logs ({actionLogs.length})
            </button>
            {rightFeedTab === "commands" && commands.length > 0 && (
              <button
                type="button"
                className="btn btn-ghost"
                style={{ padding: "3px 7px", fontSize: 11 }}
                onClick={() => void handleClearCommands()}
                title="Clear command history"
              >
                <Trash2 size={11} />
              </button>
            )}
          </div>
        </div>
        {rightFeedTab === "commands" ? (
          renderCommandFeed(
            "No commands executed yet. PowerShell, agent & tool runs stream here live.",
            520
          )
        ) : rightFeedTab === "agents" ? (
          <div className="cmd-scroll" style={{ maxHeight: 540 }}>
            {maRuns.length === 0 ? (
              <div style={{ color: "var(--text-muted)", fontSize: 13, padding: "10px 4px" }}>
                No agent swarms spawned yet. Run Multi-Agent or Multi-Task to watch spawned workers live.
              </div>
            ) : (
              <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                {maRuns.map((run) => (
                  <AgentRunCard
                    key={run.runId}
                    run={run}
                    compact
                    onCancel={(id) => void handleCancelRun(id)}
                    onResume={(id) => void handleResumeRun(id)}
                  />
                ))}
              </div>
            )}
          </div>
        ) : (
          renderLogList(
            actionLogs,
            "No tool calls yet. Autonomous PC actions will stream here in real time."
          )
        )}
      </div>
    </div>
  );
}
