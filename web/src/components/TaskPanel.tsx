import { useState } from "react";
import { Cpu, ListChecks, Play, RotateCcw, ShieldCheck, Square, Trash2 } from "lucide-react";
import { api } from "../api";
import { ExecutionPanel } from "./ExecutionPanel";
import type { MultiAgentMode, MultiAgentOverview, TaskRun, UiMode } from "../types";

interface TaskPanelProps {
  mode: UiMode;
  tasks: TaskRun[];
  multiAgent?: MultiAgentOverview | null;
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

export function TaskPanel({ mode, tasks, multiAgent, onToast }: TaskPanelProps) {
  const [prompt, setPrompt] = useState("");
  const [maObjective, setMaObjective] = useState("");
  const [maRunning, setMaRunning] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const [confirmClear, setConfirmClear] = useState(false);

  const hudClass = mode === "jarvis" ? "panel hud-corners" : "panel";
  const hasFinished = tasks.some((t) => t.state !== "running" && t.state !== "queued");
  const maCfg = multiAgent?.config;
  const maRuns = multiAgent?.runs || [];

  async function handleRunMultiAgent() {
    const clean = maObjective.trim();
    if (!clean || maRunning) return;
    setMaRunning(true);
    try {
      await api.runMultiAgent({
        objective: clean,
        mode: maCfg?.executionMode || "auto",
        background: true,
        enhance: true,
      });
      setMaObjective("");
      onToast?.("info", "Voice-linked Multi-Agent DAG run started.");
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
            value={maCfg?.executionMode || "auto"}
            aria-label="Voice Multi-Agent Mode"
            onChange={(e) =>
              void change(() =>
                api.updateMultiAgentConfig({ executionMode: e.target.value as MultiAgentMode })
              )
            }
          >
            <option value="auto">Mode: Auto</option>
            <option value="single">Mode: Single</option>
            <option value="multi_agent">Mode: Multi-Agent DAG</option>
            <option value="multi_task">Mode: Multi-Task Parallel</option>
            <option value="multi_model">Mode: Multi-Model Judge</option>
          </select>
        </div>
      </div>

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
          placeholder="Prompt goal (auto-enhanced into Research -> Coding -> Testing -> Judge DAG; Gemini Live also uses this)..."
        />
        <button type="submit" className="btn btn-primary" disabled={maRunning || !maObjective.trim()}>
          <Play size={14} />
          {maRunning ? "Starting..." : "Run DAG"}
        </button>
      </form>

      {maRuns.length > 0 && (
        <div className="list-stack" style={{ maxHeight: 300 }}>
          {maRuns.map((run) => (
            <article className="list-card" key={run.runId} style={{ flexDirection: "column", gap: 8 }}>
              <div style={{ display: "flex", width: "100%", justifyContent: "space-between", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                  <span className="pill-badge">{run.status}</span>
                  <span className="pill-badge">{run.mode}</span>
                  <strong style={{ fontSize: 13, color: "#f1f5f9" }}>{run.objective.slice(0, 120)}</strong>
                </div>
                <div style={{ display: "flex", gap: 6 }}>
                  {run.status === "RUNNING" && (
                    <button
                      type="button"
                      className="btn btn-danger"
                      style={{ padding: "4px 9px", fontSize: 11 }}
                      onClick={() => void change(() => api.cancelMultiAgentRun(run.runId))}
                    >
                      <Square size={11} /> Cancel
                    </button>
                  )}
                  {(run.status === "FAILED" || run.status === "PARTIAL" || run.status === "CANCELLED") && (
                    <button
                      type="button"
                      className="btn btn-ghost"
                      style={{ padding: "4px 9px", fontSize: 11 }}
                      onClick={() => void change(() => api.resumeMultiAgentRun(run.runId))}
                    >
                      <RotateCcw size={11} /> Resume
                    </button>
                  )}
                </div>
              </div>
              <div style={{ display: "flex", gap: 6, flexWrap: "wrap", width: "100%" }}>
                {run.tasks.map((nt) => (
                  <div
                    key={nt.taskId}
                    style={{
                      padding: "6px 9px",
                      borderRadius: 8,
                      background: "rgba(15, 23, 42, 0.75)",
                      border: "1px solid rgba(148, 163, 184, 0.16)",
                      fontSize: 11,
                      fontFamily: "var(--font-mono)",
                      maxWidth: "100%",
                    }}
                  >
                    <div>
                      <strong>{nt.assignedAgent}</strong> ({nt.assignedModel}) · {nt.status}
                      {nt.resourceUsage?.latencyMs ? ` · ${nt.resourceUsage.latencyMs}ms` : ""}
                    </div>
                    {nt.output?.summary && (
                      <div style={{ color: "#cbd5e1", marginTop: 2 }}>{nt.output.summary}</div>
                    )}
                    {nt.error && <div style={{ color: "#fca5a5", marginTop: 2 }}>{nt.error}</div>}
                  </div>
                ))}
              </div>
              {run.result?.voiceSummary && (
                <div style={{ fontSize: 12, color: "#94a3b8", lineHeight: 1.4 }}>
                  {run.result.voiceSummary}
                </div>
              )}
            </article>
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
