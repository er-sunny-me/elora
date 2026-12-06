import { useState } from "react";
import { Cpu, GitBranch, Layers, ListChecks, Play, ShieldCheck, Square, Swords, Trash2 } from "lucide-react";
import { api } from "../api";
import { ExecutionPanel } from "./ExecutionPanel";
import { AgentRunCard, BATTLE_CONTENDER_OPTIONS, MODE_LABELS, SpawnedWorkerStrip } from "./AgentSwarmView";
import { ProviderSelector } from "./ProviderSelector";
import type {
  MultiAgentMode,
  MultiAgentOverview,
  PcAgentInfo,
  PcSettings,
  ProviderModelsStatus,
  TaskRun,
  UiMode,
} from "../types";

interface TaskPanelProps {
  mode: UiMode;
  tasks: TaskRun[];
  multiAgent?: MultiAgentOverview | null;
  pcAgents?: PcAgentInfo[];
  settings?: PcSettings;
  providerStatus?: ProviderModelsStatus | null;
  discoveredModels?: string[];
  discoveredInceptionModels?: string[];
  onProviderStatus?: (ps: ProviderModelsStatus) => void;
  onSettingsSaved?: (s: PcSettings) => void;
  onToast?: (level: "info" | "warn" | "error", msg: string) => void;
}

const STATE_BADGE_STYLE: Record<TaskRun["state"], { border: string; color: string }> = {
  running: { border: "rgba(56, 189, 248, 0.55)", color: "#67e8f9" },
  queued: { border: "rgba(245, 158, 11, 0.5)", color: "#fcd34d" },
  answered: { border: "rgba(16, 185, 129, 0.45)", color: "#6ee7b7" },
  failed: { border: "rgba(239, 68, 68, 0.5)", color: "#fca5a5" },
  cancelled: { border: "rgba(148, 163, 184, 0.3)", color: "#94a3b8" },
  interrupted: { border: "rgba(167, 139, 250, 0.45)", color: "#ddd6fe" },
};

export function TaskPanel({
  mode,
  tasks,
  multiAgent,
  pcAgents,
  settings,
  providerStatus,
  discoveredModels = [],
  discoveredInceptionModels = [],
  onProviderStatus,
  onSettingsSaved,
  onToast,
}: TaskPanelProps) {
  const [prompt, setPrompt] = useState("");
  const [maObjective, setMaObjective] = useState("");
  const [maRunning, setMaRunning] = useState(false);
  const [battleContenders, setBattleContenders] = useState<string[]>([
    "codex_cli",
    "opencode_cli",
    "openrouter",
    "mercury",
  ]);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const [confirmClear, setConfirmClear] = useState(false);

  const hudClass = mode === "jarvis" ? "panel hud-corners" : "panel";
  const hasFinished = tasks.some((t) => t.state !== "running" && t.state !== "queued");
  const maCfg = multiAgent?.config;
  const maRuns = multiAgent?.runs || [];
  const activeModeKey = (maCfg?.executionMode || "auto") as MultiAgentMode;
  const installedAgents = (pcAgents || []).filter((a) => a.installed);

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

  async function handleRunMultiAgent(overrideText?: string, overrideMode?: MultiAgentMode) {
    const clean = (overrideText ?? maObjective).trim();
    if (!clean || maRunning) return;
    setMaRunning(true);
    try {
      const targetMode = overrideMode || activeModeKey;
      await api.runMultiAgent({
        objective: clean,
        mode: targetMode,
        background: true,
        enhance: true,
        contenders: targetMode === "multi_model" ? battleContenders : undefined,
      });
      if (overrideText === undefined) setMaObjective("");
      onToast?.("info", `Spawned ${MODE_LABELS[targetMode]?.label || targetMode} DAG run.`);
    } catch (e) {
      onToast?.("error", e instanceof Error ? e.message : String(e));
    } finally {
      setMaRunning(false);
    }
  }

  async function change(action: () => Promise<unknown>) {
    setError("");
    try {
      await action();
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      setError(msg);
      onToast?.("error", msg);
    }
  }

  async function handleRunTask() {
    const clean = prompt.trim();
    if (!clean || submitting) return;
    setSubmitting(true);
    setError("");
    try {
      await api.sendChat(clean);
      setPrompt("");
      setConfirmClear(false);
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      setError(msg);
      onToast?.("error", msg);
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
    <ExecutionPanel />
    <section className={hudClass} style={{ display: "flex", flexDirection: "column", gap: 12 }}>
      <div className="panel-header" style={{ marginBottom: 0 }}>
        <div className="panel-title">
          <Cpu size={14} />
          Voice-Linked Multi-Agent DAG (Supervisor + Workers)
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
          <span
            className="pill-badge"
            style={{
              borderColor: maCfg?.freeOnly !== false ? "rgba(16, 185, 129, 0.45)" : "rgba(245, 158, 11, 0.45)",
              color: maCfg?.freeOnly !== false ? "#6ee7b7" : "#fcd34d",
            }}
          >
            <ShieldCheck size={11} style={{ marginRight: 4, verticalAlign: "-2px" }} />
            {maCfg?.freeOnly !== false ? "FREE_ONLY" : "PAID ALLOWED"}
          </span>
          <select
            className="select-field"
            style={{ width: "auto", padding: "4px 8px", fontSize: 12 }}
            value={activeModeKey}
            aria-label="Voice Multi-Agent Mode"
            onChange={(e) =>
              void change(() =>
                api.updateMultiAgentConfig({ executionMode: e.target.value as MultiAgentMode })
              )
            }
          >
            <option value="auto">Mode: Auto</option>
            <option value="single">Mode: Single</option>
            <option value="multi_agent">Mode: Multi-Agent Team</option>
            <option value="multi_task">Mode: Multi-Task Parallel</option>
            <option value="multi_model">Mode: Multi-Model Judge</option>
          </select>
        </div>
      </div>

      <div className="mode-hint-bar">
        <span>{MODE_LABELS[activeModeKey]?.hint}</span>
        <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
          <button
            type="button"
            className="chip chip-accent"
            disabled={maRunning}
            onClick={() =>
              void handleRunMultiAgent(
                "Research repository files and run verification tests",
                "multi_agent"
              )
            }
          >
            <GitBranch size={12} /> Quick Test: Multi-Agent
          </button>
          <button
            type="button"
            className="chip chip-accent"
            disabled={maRunning}
            onClick={() =>
              void handleRunMultiAgent(
                "Search Hermes documentation and inspect workspace files",
                "multi_task"
              )
            }
          >
            <Layers size={12} /> Quick Test: Multi-Task
          </button>
          <button
            type="button"
            className="chip chip-accent"
            disabled={maRunning}
            onClick={() =>
              void handleRunMultiAgent(
                "Compare fastest reliable approaches to write a Python health-check script with retry",
                "multi_model"
              )
            }
          >
            <Swords size={12} /> Quick Test: Provider Battle
          </button>
        </div>
      </div>

      {activeModeKey === "multi_model" && (
        <div className="contender-bar">
          <span className="contender-label">Battle Contenders (2-4):</span>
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

      {installedAgents.length > 0 && (
        <div className="external-open-row">
          <span className="external-open-label">Local PC Agents:</span>
          {installedAgents.map((a) => (
            <span
              key={a.id}
              className={`external-open-chip ${a.currentlyOpen ? "" : "is-idle"}`}
              title={a.summary || a.label}
            >
              <span className={`swarm-pulse-dot ${a.currentlyOpen ? "live" : "done"}`} />
              {a.label}
              {a.currentlyOpen ? " (Open)" : ""}
            </span>
          ))}
        </div>
      )}

      {settings && onSettingsSaved && (
        <ProviderSelector
          compact
          settings={settings}
          providerStatus={providerStatus}
          discoveredModels={discoveredModels}
          discoveredInceptionModels={discoveredInceptionModels}
          onSettingsSaved={onSettingsSaved}
          onProviderStatus={onProviderStatus}
          onToast={onToast}
        />
      )}

      {maRuns.length > 0 && <SpawnedWorkerStrip runs={maRuns} />}

      <form
        className="input-row"
        style={{ marginTop: 0 }}
        onSubmit={(e) => {
          e.preventDefault();
          void handleRunMultiAgent();
        }}
      >
        <input
          className="field"
          value={maObjective}
          onChange={(e) => setMaObjective(e.target.value)}
          placeholder="Prompt goal (spawns Research -> Coding -> Testing -> Judge workers live)..."
        />
        <button type="submit" className="btn btn-primary" disabled={maRunning || !maObjective.trim()}>
          <Play size={14} />
          {maRunning ? "Spawning..." : "Spawn & Run"}
        </button>
      </form>

      {maRuns.length > 0 && (
        <div className="list-stack" style={{ maxHeight: 460 }}>
          {maRuns.map((run) => (
            <AgentRunCard
              key={run.runId}
              run={run}
              onCancel={(id) => void change(() => api.cancelMultiAgentRun(id))}
              onResume={(id) => void change(() => api.resumeMultiAgentRun(id))}
            />
          ))}
        </div>
      )}
    </section>
    <section className={hudClass} style={{ display: "flex", flexDirection: "column", gap: 12 }}>
      <div className="panel-header" style={{ marginBottom: 0 }}>
        <div className="panel-title">
          <ListChecks size={14} />
          Mercury Tasks & Execution History
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <span className="pill-badge">{tasks.length} runs</span>
          {hasFinished && (
            <button
              type="button"
              className="btn btn-ghost"
              style={{ padding: "5px 10px", fontSize: 12 }}
              onClick={() => {
                if (confirmClear) {
                  void change(api.clearTaskHistory);
                  setConfirmClear(false);
                } else {
                  setConfirmClear(true);
                }
              }}
            >
              <Trash2 size={13} />
              {confirmClear ? "Confirm clear" : "Clear finished"}
            </button>
          )}
        </div>
      </div>

      <form
        className="input-row"
        style={{ marginTop: 0 }}
        onSubmit={(e) => {
          e.preventDefault();
          void handleRunTask();
        }}
      >
        <input
          className="field"
          value={prompt}
          onChange={(e) => setPrompt(e.target.value)}
          placeholder="Queue or run an autonomous Mercury task (works when voice is off)..."
        />
        <button
          type="submit"
          className="btn btn-cyan"
          disabled={submitting || !prompt.trim()}
        >
          <Play size={14} />
          {submitting ? "Queuing..." : "Run Task"}
        </button>
      </form>

      {error && (
        <div className="log-item kind-error" role="alert">
          {error}
        </div>
      )}

      {tasks.length === 0 ? (
        <div style={{ color: "var(--text-muted)", fontSize: 13, padding: "8px 2px" }}>
          No tasks yet. Type a command above or in Voice Agent chat while voice is off.
        </div>
      ) : (
        <div className="list-stack" style={{ maxHeight: 540 }}>
          {tasks.map((t) => {
            const st = STATE_BADGE_STYLE[t.state];
            return (
              <article className="list-card" key={t.id}>
                <div style={{ flex: 1, minWidth: 0, overflowWrap: "anywhere" }}>
                  <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap", marginBottom: 4 }}>
                    <span
                      className="pill-badge"
                      style={{
                        borderColor: st.border,
                        color: st.color,
                        textTransform: "uppercase",
                        fontSize: 10,
                      }}
                    >
                      {t.state}
                    </span>
                    <strong style={{ fontSize: 13, color: "#f1f5f9" }}>{t.title}</strong>
                  </div>

                  <div style={{ fontSize: 11, color: "var(--text-muted)", fontFamily: "var(--font-mono)", marginBottom: 6 }}>
                    #{t.id} · {new Date(t.started_at).toLocaleString()}
                  </div>

                  {t.steps.length > 0 && (
                    <details style={{ marginBottom: 6 }}>
                      <summary
                        style={{
                          cursor: "pointer",
                          fontSize: 12,
                          color: "#7dd3fc",
                          fontFamily: "var(--font-mono)",
                        }}
                      >
                        {t.steps.length} tool step{t.steps.length === 1 ? "" : "s"}
                      </summary>
                      <ol
                        style={{
                          margin: "6px 0 0",
                          paddingLeft: 18,
                          fontSize: 12,
                          fontFamily: "var(--font-mono)",
                          color: "var(--text-secondary)",
                          display: "flex",
                          flexDirection: "column",
                          gap: 3,
                        }}
                      >
                        {t.steps.map((s, i) => (
                          <li key={i} style={{ marginBottom: 4 }}>
                            <div>
                              <strong>{s.tool}</strong> ·{" "}
                              <span
                                style={{
                                  color:
                                    s.outcome === "verified"
                                      ? "#6ee7b7"
                                      : s.outcome === "failed"
                                      ? "#fca5a5"
                                      : "#cbd5e1",
                                }}
                              >
                                {s.outcome}
                              </span>
                              {typeof s.exitCode === "number" && (
                                <span style={{ color: s.exitCode === 0 ? "#6ee7b7" : "#fca5a5" }}>
                                  {" "}· exit {s.exitCode}
                                </span>
                              )}
                              {typeof s.durationMs === "number" && (
                                <span style={{ color: "var(--text-muted)" }}> · {s.durationMs}ms</span>
                              )}
                            </div>
                            {s.command && (
                              <pre className="cmd-code" style={{ marginTop: 3 }}>
                                {s.tool === "run_powershell" ? `PS> ${s.command}` : s.command}
                              </pre>
                            )}
                            {s.output && (
                              <pre className="cmd-output" style={{ marginTop: 3, maxHeight: 110 }}>
                                {s.output}
                              </pre>
                            )}
                          </li>
                        ))}
                      </ol>
                    </details>
                  )}

                  {t.summary && (
                    <p
                      style={{
                        margin: 0,
                        fontSize: 13,
                        lineHeight: 1.45,
                        color: "#cbd5e1",
                        whiteSpace: "pre-wrap",
                      }}
                    >
                      {t.summary}
                    </p>
                  )}
                </div>

                {t.state === "running" && (
                  <button
                    type="button"
                    className="btn btn-danger"
                    style={{ padding: "5px 10px", fontSize: 12 }}
                    onClick={() => void change(api.stopSession)}
                  >
                    <Square size={12} />
                    Stop
                  </button>
                )}

                {t.state === "queued" && (
                  <button
                    type="button"
                    className="btn btn-ghost"
                    style={{ padding: "5px 10px", fontSize: 12 }}
                    onClick={() => void change(() => api.cancelQueuedTask(t.id))}
                  >
                    Cancel
                  </button>
                )}
              </article>
            );
          })}
        </div>
      )}
    </section>
    </div>
  );
}
