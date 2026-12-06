import { useEffect, useState } from "react";
import {
  Activity,
  Brain,
  Check,
  Clock,
  Download,
  Edit3,
  FolderOpen,
  Lightbulb,
  Network,
  Pause,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  Target,
  Trash2,
  UserCheck,
  X,
} from "lucide-react";
import { api } from "../api";
import type { GoalPlan, GoalPlanReport, IntelligenceOverview, UiMode } from "../types";

interface IntelligencePanelProps {
  mode: UiMode;
  overview: IntelligenceOverview | null;
  workspaceRoot?: string;
  goalPlans: GoalPlan[];
  onRefreshGoalPlans: () => Promise<void>;
  onRefresh: () => Promise<void>;
  onToast: (level: "info" | "warn" | "error", msg: string) => void;
}

// Run 28: the Goal Plans panel. A plan's status is backend-owned
// (running / awaiting_approval / applied / partially_applied / declined /
// failed / completed) — the labels below only render it, never decide it.
const PLAN_STATUS_LABEL: Record<string, string> = {
  running: "Running…",
  awaiting_approval: "Awaiting approval",
  applied: "Applied",
  partially_applied: "Partially applied",
  declined: "Declined",
  failed: "Failed",
  completed: "Completed",
};

const planBasename = (p: string) => p.split(/[\\/]/).pop() || p;

// Run 30: render one step's result readably for the full-report viewer.
// A `summary`/`preview` string first, fact/key-point lists as bullets,
// anything else as capped JSON. Never throws — the report comes from the
// backend and may hold any shape. The rendered text is capped (the raw
// JSON below it carries the full value, capped separately at 8000 chars),
// so one big step result (e.g. `gather_sources` with full source bodies)
// cannot flood the panel.
const REPORT_TEXT_CAP = 4000;
const renderStepResultText = (result: unknown): string => {
  let text: string;
  if (result == null) return "";
  if (typeof result === "string") text = result;
  else if (typeof result === "number" || typeof result === "boolean") text = String(result);
  else if (Array.isArray(result)) {
    text = result
      .map((item) => (typeof item === "string" ? item : JSON.stringify(item) ?? ""))
      .join("\n");
  } else if (typeof result === "object") {
    const obj = result as Record<string, unknown>;
    if (typeof obj.summary === "string" && obj.summary) text = obj.summary;
    else if (typeof obj.preview === "string" && obj.preview) text = obj.preview;
    else {
      const list = obj.facts ?? obj.keyPoints;
      if (Array.isArray(list) && list.length > 0) {
        text = list
          .map((item) => {
            if (typeof item === "string") return `- ${item}`;
            if (item && typeof item === "object" && typeof (item as Record<string, unknown>).fact === "string")
              return `- ${String((item as Record<string, unknown>).fact)}`;
            return `- ${JSON.stringify(item) ?? ""}`;
          })
          .join("\n");
      } else {
        try {
          text = JSON.stringify(obj, null, 2);
        } catch {
          text = String(obj);
        }
      }
    }
  } else {
    text = String(result);
  }
  return text.length > REPORT_TEXT_CAP
    ? `${text.slice(0, REPORT_TEXT_CAP)}\n… (truncated — Raw JSON below holds more)`
    : text;
};

const formatConfidence = (c: number | null | undefined): string =>
  c == null || Number.isNaN(c) ? "—" : `${Math.round(c * 100)}%`;

// Run 33: live elapsed time for a running step, from its `startedAtMs`
// stamp — one decimal under a minute ("3.2s"), then minutes ("1m 05s").
// Never throws on a bad stamp; a negative/clock-skew elapsed reads 0.
const formatElapsed = (startedAtMs: number | null | undefined, nowMs: number): string => {
  if (startedAtMs == null || !Number.isFinite(startedAtMs)) return "";
  const ms = Math.max(0, nowMs - startedAtMs);
  const s = Math.floor(ms / 1000);
  if (s < 60) return `${(ms / 1000).toFixed(1)}s`;
  return `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`;
};

// Run 29: labels for a plan's compact result summary (backend-owned
// kind, panel only renders it).
const PLAN_RESULT_LABEL: Record<string, string> = {
  research: "Research summary",
  summary: "Summary",
  compare: "Comparison",
  file: "File saved",
  download: "Download",
};

// Run 31: live step-progress marks for a running plan. The mark is text,
// not an icon component — the panel renders the step name next to it.
// Colours match the report viewer's error/amber usage; running uses the
// cyan accent the panel already uses for actions.
const PLAN_PROGRESS_MARK: Record<string, { mark: string; color: string }> = {
  pending: { mark: "○", color: "var(--text-muted)" },
  running: { mark: "●", color: "#22d3ee" },
  ok: { mark: "✓", color: "#4ade80" },
  substituted: { mark: "⇄", color: "#4ade80" },
  skipped: { mark: "↷", color: "#fbbf24" },
  failed: { mark: "✗", color: "#f87171" },
  not_run: { mark: "–", color: "var(--text-muted)" },
};

type SubView = "graph" | "temporal" | "goals" | "model" | "recs" | "quality";

export function IntelligencePanel({
  mode,
  overview,
  workspaceRoot,
  goalPlans,
  onRefreshGoalPlans,
  onRefresh,
  onToast,
}: IntelligencePanelProps) {
  const [subView, setSubView] = useState<SubView>("graph");
  const [goalTitle, setGoalTitle] = useState("");
  const [goalHorizon, setGoalHorizon] = useState("short_term");
  const [goalProject, setGoalProject] = useState("");
  const [planGoal, setPlanGoal] = useState("");
  const [startingPlan, setStartingPlan] = useState(false);
  const [decidingPlanId, setDecidingPlanId] = useState<string | null>(null);
  // Run 30: full-report viewer — one fetched report per plan, cached by id
  // (a finished plan's report never changes), open for one plan at a time.
  const [openReportPlanId, setOpenReportPlanId] = useState<string | null>(null);
  const [planReports, setPlanReports] = useState<Record<string, GoalPlanReport | null>>({});
  const [loadingReportPlanId, setLoadingReportPlanId] = useState<string | null>(null);
  // Run 33: ticking clock for a running step's live elapsed time. The
  // interval only runs while some plan has a running step with a start
  // stamp, so a quiet panel never re-renders on a timer.
  const [nowMs, setNowMs] = useState(() => Date.now());
  const anyStepRunning = goalPlans.some(
    (p) => p.status === "running" && (p.progress?.steps || []).some((s) => s.status === "running" && s.startedAtMs != null)
  );
  useEffect(() => {
    if (!anyStepRunning) return;
    const id = window.setInterval(() => setNowMs(Date.now()), 500);
    return () => window.clearInterval(id);
  }, [anyStepRunning]);

  // The hook also loads plans on (re)connect and on goal_plan_finished —
  // this covers opening the Intelligence tab after plans already exist.
  useEffect(() => {
    void onRefreshGoalPlans();
  }, [onRefreshGoalPlans]);
  const [editingEntryId, setEditingEntryId] = useState<number | null>(null);
  const [editValue, setEditValue] = useState("");
  const [newPrefKey, setNewPrefKey] = useState("");
  const [newPrefVal, setNewPrefVal] = useState("");
  const [newPrefScope, setNewPrefScope] = useState("global");

  const hudClass = mode === "jarvis" ? "panel hud-corners" : "panel";

  if (!overview) {
    return (
      <div className={hudClass}>
        <div style={{ color: "var(--text-secondary)", fontSize: 13 }}>
          Loading User Intelligence Engine...
        </div>
      </div>
    );
  }

  const controls = overview.controls;
  const kg = overview.knowledgeGraph;
  const temporal = overview.temporal;
  const changes = overview.behaviourChanges || [];
  const goals = overview.goals || [];
  const projects = overview.projects || [];
  const codingSessions = overview.codingSessions || [];
  const recs = overview.recommendations || [];
  const causal = overview.causalHypotheses || [];
  const um = overview.userModel;
  const quality = overview.quality;

  const handleTogglePause = async () => {
    try {
      await api.updateIntelligenceControls({ learningPaused: !controls.learningPaused });
      await onRefresh();
      onToast("info", controls.learningPaused ? "Continuous learning resumed." : "Continuous learning paused.");
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleExport = async () => {
    try {
      const data = await api.exportIntelligenceData();
      const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `rose-intelligence-export-${new Date().toISOString().slice(0, 10)}.json`;
      a.click();
      URL.revokeObjectURL(url);
      onToast("info", "Exported User Intelligence JSON.");
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleCreateGoal = async () => {
    const clean = goalTitle.trim();
    if (!clean) return;
    try {
      await api.manageGoal({
        action: "upsert",
        title: clean,
        horizon: goalHorizon,
        project: goalProject.trim(),
      });
      setGoalTitle("");
      setGoalProject("");
      await onRefresh();
      onToast("info", `Goal added: ${clean}`);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleStartPlan = async () => {
    const clean = planGoal.trim();
    if (!clean || startingPlan) return;
    setStartingPlan(true);
    try {
      const res = await api.startGoalPlan(clean);
      if (!res.ok) throw new Error(res.error || "Could not start plan");
      setPlanGoal("");
      await onRefreshGoalPlans();
      onToast("info", "Goal plan started — it will appear below when it finishes.");
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setStartingPlan(false);
    }
  };

  const handleDecidePlan = async (planId: string, approved: boolean) => {
    if (decidingPlanId) return;
    setDecidingPlanId(planId);
    try {
      const res = await api.decideGoalPlan(planId, approved);
      if (!res.ok) throw new Error(res.error || "Decision failed");
      await onRefreshGoalPlans();
      onToast("info", approved ? "Plan approved — file moves applied." : "Plan declined — nothing was moved.");
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setDecidingPlanId(null);
    }
  };

  // Run 30: open/close a plan's full report. A running plan has no report
  // yet, so the button is only rendered for finished plans. The fetch runs
  // once per plan — the cached report stays valid because a finished plan's
  // report never changes (deciding only changes its status/moves).
  const handleToggleReport = async (planId: string) => {
    if (openReportPlanId === planId) {
      setOpenReportPlanId(null);
      return;
    }
    if (planId in planReports) {
      setOpenReportPlanId(planId);
      return;
    }
    if (loadingReportPlanId) return;
    setLoadingReportPlanId(planId);
    try {
      const res = await api.getGoalPlan(planId);
      if (!res.ok) throw new Error(res.error || "Could not load plan report");
      setPlanReports((prev) => ({ ...prev, [planId]: res.report ?? null }));
      setOpenReportPlanId(planId);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setLoadingReportPlanId(null);
    }
  };

  const handleUpsertModelPref = async () => {
    const k = newPrefKey.trim();
    const v = newPrefVal.trim();
    if (!k || !v) return;
    try {
      await api.correctUserModel({
        action: "upsert",
        section: "confirmed_preferences",
        key: k,
        value: v,
        contextScope: newPrefScope.trim() || "global",
      });
      setNewPrefKey("");
      setNewPrefVal("");
      await onRefresh();
      onToast("info", `Confirmed preference saved (${k}).`);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      {/* Top Intelligence Control Strip */}
      <div className={hudClass} style={{ padding: "12px 16px" }}>
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: 10 }}>
          <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
            <Brain size={16} color="#38bdf8" />
            <strong style={{ fontSize: 14 }}>User Intelligence Engine</strong>
            <span className="pill-badge">{controls.activeModelVersion}</span>
            <span className="pill-badge">{controls.maxAutonomyLabel}</span>
            <span className="pill-badge">
              KG: {kg.totalEntities} entities · {kg.totalRelationships} links
            </span>
            <span className="pill-badge">Goals: {goals.filter((g) => g.status === "active").length} active</span>
          </div>

          <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            <button
              type="button"
              className={`btn ${controls.learningPaused ? "btn-amber" : "btn-ghost"}`}
              onClick={() => void handleTogglePause()}
            >
              {controls.learningPaused ? <Play size={13} /> : <Pause size={13} />}
              {controls.learningPaused ? "Resume Learning" : "Pause Learning"}
            </button>
            <button type="button" className="btn btn-ghost" onClick={() => void onRefresh()}>
              <RefreshCw size={13} />
              Refresh
            </button>
            <button type="button" className="btn btn-cyan" onClick={() => void handleExport()}>
              <Download size={13} />
              Export JSON
            </button>
            {workspaceRoot && (
              <button
                type="button"
                className="btn btn-ghost"
                onClick={async () => {
                  try {
                    const res = await api.openWorkspaceFolder();
                    if (res.ok) onToast("info", `Opened ${res.root}`);
                  } catch (e) {
                    onToast("error", e instanceof Error ? e.message : String(e));
                  }
                }}
                title={workspaceRoot}
              >
                <FolderOpen size={13} />
                Desktop Folder
              </button>
            )}
          </div>
        </div>

        <nav className="nav-tabs" style={{ marginTop: 12 }}>
          <button type="button" className={`nav-tab ${subView === "graph" ? "active" : ""}`} onClick={() => setSubView("graph")}>
            <Network size={13} /> Knowledge Graph
          </button>
          <button type="button" className={`nav-tab ${subView === "temporal" ? "active" : ""}`} onClick={() => setSubView("temporal")}>
            <Clock size={13} /> Temporal & Changes
          </button>
          <button type="button" className={`nav-tab ${subView === "goals" ? "active" : ""}`} onClick={() => setSubView("goals")}>
            <Target size={13} /> Goals & Intent
          </button>
          <button type="button" className={`nav-tab ${subView === "model" ? "active" : ""}`} onClick={() => setSubView("model")}>
            <UserCheck size={13} /> User Model
          </button>
          <button type="button" className={`nav-tab ${subView === "recs" ? "active" : ""}`} onClick={() => setSubView("recs")}>
            <Lightbulb size={13} /> Recommendations & Causal
          </button>
          <button type="button" className={`nav-tab ${subView === "quality" ? "active" : ""}`} onClick={() => setSubView("quality")}>
            <Activity size={13} /> Quality & Controls
          </button>
        </nav>
      </div>

      {/* 1. KNOWLEDGE GRAPH & MEMORY RELATIONSHIPS */}
      {subView === "graph" && (
        <div className="grid-2">
          <div className={hudClass}>
            <div className="panel-header">
              <div className="panel-title"><Network size={14} /> Memory Relationships ({kg.relationships.length})</div>
              <span className="pill-badge">Context-Scoped</span>
            </div>
            <div className="list-stack">
              {kg.relationships.length === 0 ? (
                <div style={{ fontSize: 13, color: "var(--text-muted)" }}>
                  No graph relationships extracted yet — interact with Rose or save memories to populate.
                </div>
              ) : (
                kg.relationships.map((rel) => (
                  <div key={rel.id} className="list-card">
                    <div style={{ flex: 1 }}>
                      <div style={{ fontSize: 13, fontWeight: 600, color: "#e2e8f0" }}>
                        {rel.source.name} <span style={{ color: "#38bdf8" }}>—{rel.relation}→</span> {rel.target.name}
                      </div>
                      <div style={{ display: "flex", gap: 6, flexWrap: "wrap", marginTop: 4 }}>
                        <span className="pill-badge" style={{ fontSize: 10 }}>{rel.contextScope}</span>
                        <span className="pill-badge" style={{ fontSize: 10 }}>{rel.epistemicLevel}</span>
                        <span className="pill-badge" style={{ fontSize: 10 }}>conf {(rel.confidence * 100).toFixed(0)}%</span>
                        <span className="pill-badge" style={{ fontSize: 10 }}>v{rel.version}</span>
                      </div>
                      {rel.evidence.length > 0 && (
                        <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 4 }}>
                          Evidence ({rel.evidence.length}): {rel.evidence[rel.evidence.length - 1]?.note || rel.evidence[rel.evidence.length - 1]?.source}
                        </div>
                      )}
                    </div>
                    <button
                      type="button"
                      className="btn btn-danger"
                      style={{ padding: "5px 8px" }}
                      onClick={async () => {
                        await api.deleteRelationship(rel.id);
                        await onRefresh();
                      }}
                      title="Delete relationship"
                    >
                      <Trash2 size={13} />
                    </button>
                  </div>
                ))
              )}
            </div>
          </div>

          <div className={hudClass}>
            <div className="panel-header">
              <div className="panel-title"><Brain size={14} /> Knowledge Entities ({kg.entities.length})</div>
              <span className="pill-badge">Deduplicated</span>
            </div>
            <div className="list-stack">
              {kg.entities.length === 0 ? (
                <div style={{ fontSize: 13, color: "var(--text-muted)" }}>No entities tracked yet.</div>
              ) : (
                kg.entities.map((ent) => (
                  <div key={ent.id} className="list-card">
                    <div style={{ flex: 1 }}>
                      <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
                        <span className="pill-badge" style={{ fontSize: 10 }}>{ent.type}</span>
                        <strong style={{ fontSize: 13 }}>{ent.name}</strong>
                        <span style={{ fontSize: 11, color: "var(--text-muted)" }}>
                          ({ent.epistemicLevel}, {(ent.confidence * 100).toFixed(0)}%)
                        </span>
                      </div>
                      {ent.description && (
                        <div style={{ fontSize: 12, color: "var(--text-secondary)", marginTop: 3 }}>
                          {ent.description}
                        </div>
                      )}
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>
        </div>
      )}

      {/* 2. TEMPORAL BEHAVIOUR & CHANGE TIMELINE */}
      {subView === "temporal" && (
        <div className="grid-2">
          <div className={hudClass}>
            <div className="panel-header">
              <div className="panel-title"><Clock size={14} /> Temporal Behaviour Analysis</div>
              <span className="pill-badge">
                {temporal.totalObservations} obs · {temporal.sufficientEvidence ? "Sufficient" : "Warming Up"}
              </span>
            </div>
            <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBottom: 12 }}>
              <span className="pill-badge">Active Days: {temporal.activeDays}</span>
              <span className="pill-badge">Consistency: {(temporal.consistencyScore * 100).toFixed(0)}%</span>
              {temporal.topDomains.map((d) => (
                <span key={d.domain} className="pill-badge">{d.domain}: {d.count}</span>
              ))}
            </div>

            <div style={{ fontSize: 11, color: "var(--text-muted)", marginBottom: 6 }}>Hourly Activity (24h local time)</div>
            <div style={{ display: "grid", gridTemplateColumns: "repeat(24, 1fr)", gap: 2, alignItems: "end", height: 54, marginBottom: 12 }}>
              {temporal.hourlyDistribution.map((cnt, hr) => {
                const maxC = Math.max(1, ...temporal.hourlyDistribution);
                const hPx = Math.max(4, Math.round((cnt / maxC) * 44));
                return (
                  <div
                    key={hr}
                    title={`${hr}:00 — ${cnt} events`}
                    style={{
                      height: hPx,
                      borderRadius: 3,
                      background: cnt > 0 ? "rgba(56, 189, 248, 0.75)" : "rgba(148,163,184,0.18)",
                    }}
                  />
                );
              })}
            </div>

            <div style={{ fontSize: 12, fontWeight: 600, marginBottom: 6 }}>Recurring Intervals</div>
            <div className="list-stack">
              {temporal.recurringActivities.length === 0 ? (
                <div style={{ fontSize: 12, color: "var(--text-muted)" }}>
                  Requires ≥3 repeated observations before reporting intervals.
                </div>
              ) : (
                temporal.recurringActivities.map((r) => (
                  <div key={r.subject} className="list-card">
                    <span>{r.subject} ({r.cadence})</span>
                    <span className="pill-badge">{r.count}x · ~{r.medianIntervalHours}h</span>
                  </div>
                ))
              )}
            </div>
          </div>

          <div className={hudClass}>
            <div className="panel-header">
              <div className="panel-title"><Activity size={14} /> Behaviour Change Timeline ({changes.length})</div>
              <span className="pill-badge">Deviations vs Trends</span>
            </div>
            <div className="list-stack">
              {changes.length === 0 ? (
                <div style={{ fontSize: 13, color: "var(--text-muted)" }}>
                  No routine shifts or behaviour changes detected yet.
                </div>
              ) : (
                changes.map((c) => (
                  <div key={c.id} className="list-card">
                    <div style={{ flex: 1 }}>
                      <div style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" }}>
                        <span className="pill-badge" style={{ fontSize: 10 }}>{c.classification}</span>
                        <strong style={{ fontSize: 13 }}>{c.subject}</strong>
                        <span style={{ fontSize: 11, color: "var(--text-muted)" }}>
                          {c.supportCount}x · {(c.confidence * 100).toFixed(0)}%
                        </span>
                      </div>
                      <div style={{ fontSize: 12, color: "var(--text-secondary)", marginTop: 4 }}>{c.summary}</div>
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>
        </div>
      )}

      {/* 3. GOALS & INTENT DASHBOARD */}
      {subView === "goals" && (
        <div className={hudClass}>
          <div className="panel-header">
            <div className="panel-title"><Target size={14} /> Goals & Intent Dashboard ({goals.length})</div>
            <span className="pill-badge">Explicit & Tracked</span>
          </div>

          <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBottom: 14 }}>
            <input
              className="field"
              style={{ flex: 2, minWidth: 200 }}
              value={goalTitle}
              onChange={(e) => setGoalTitle(e.target.value)}
              placeholder="New goal or objective (e.g. Ship Rose Intelligence Engine)"
            />
            <select className="select-field" style={{ width: 130 }} value={goalHorizon} onChange={(e) => setGoalHorizon(e.target.value)}>
              <option value="short_term">short_term</option>
              <option value="long_term">long_term</option>
              <option value="project">project</option>
              <option value="milestone">milestone</option>
            </select>
            <input
              className="field"
              style={{ width: 140 }}
              value={goalProject}
              onChange={(e) => setGoalProject(e.target.value)}
              placeholder="Project (optional)"
            />
            <button type="button" className="btn btn-cyan" onClick={() => void handleCreateGoal()}>
              <Plus size={14} /> Add Goal
            </button>
          </div>

          <div className="list-stack">
            {goals.length === 0 ? (
              <div style={{ fontSize: 13, color: "var(--text-muted)" }}>No goals recorded yet.</div>
            ) : (
              goals.map((g) => (
                <div key={g.id} className="list-card">
                  <div style={{ flex: 1 }}>
                    <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                      <span className="pill-badge" style={{ fontSize: 10 }}>{g.status.toUpperCase()}</span>
                      <span className="pill-badge" style={{ fontSize: 10 }}>{g.horizon}</span>
                      {g.project && <span className="pill-badge" style={{ fontSize: 10 }}>{g.project}</span>}
                      <strong style={{ fontSize: 13 }}>{g.title}</strong>
                      <span style={{ fontSize: 12, color: "#38bdf8", fontFamily: "var(--font-mono)" }}>
                        {g.progressPct.toFixed(0)}%
                      </span>
                    </div>
                    {g.description && (
                      <div style={{ fontSize: 12, color: "var(--text-secondary)", marginTop: 4 }}>{g.description}</div>
                    )}
                    {g.recentProgress.length > 0 && (
                      <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 3 }}>
                        Latest: {g.recentProgress[0].note}
                      </div>
                    )}
                  </div>
                  <div style={{ display: "flex", gap: 6 }}>
                    {g.status === "active" && (
                      <>
                        <button
                          type="button"
                          className="btn btn-ghost"
                          style={{ padding: "5px 8px", fontSize: 11 }}
                          onClick={async () => {
                            await api.manageGoal({ action: "progress", goalId: g.id, deltaPct: 20, note: "Manual +20% update" });
                            await onRefresh();
                          }}
                        >
                          +20%
                        </button>
                        <button
                          type="button"
                          className="btn btn-primary"
                          style={{ padding: "5px 8px" }}
                          onClick={async () => {
                            await api.manageGoal({ action: "complete", goalId: g.id });
                            await onRefresh();
                          }}
                          title="Mark completed"
                        >
                          <Check size={13} />
                        </button>
                      </>
                    )}
                    <button
                      type="button"
                      className="btn btn-danger"
                      style={{ padding: "5px 8px" }}
                      onClick={async () => {
                        await api.deleteGoal(g.id);
                        await onRefresh();
                      }}
                      title="Delete goal"
                    >
                      <Trash2 size={13} />
                    </button>
                  </div>
                </div>
              ))
            )}
          </div>

          {/* Goal Plans (Run 26 start, Run 27 approval gate, Run 28 panel,
              Run 29 result summary, Run 30 full-report viewer, Run 31 live
              step progress) — multi-step plans. An organise plan stops at
              awaiting_approval with its file moves listed here; Approve
              applies them through the registry (never overwrites), Decline
              moves nothing. Finished research/write/download plans show
              their result summary instead of just a status, and "View full
              report" opens the whole planner report (steps, replans,
              confidences, full step results) for any finished plan. A
              running plan shows each step live as it flips
              pending → running → ok/failed. */}
          <div style={{ marginTop: 18, paddingTop: 14, borderTop: "1px solid var(--border-subtle)" }}>
            <div className="panel-header" style={{ marginBottom: 10 }}>
              <div className="panel-title">
                <Target size={14} /> Goal Plans ({goalPlans.length})
              </div>
              <button
                type="button"
                className="btn btn-ghost"
                style={{ padding: "4px 8px", fontSize: 11 }}
                onClick={() => void onRefreshGoalPlans()}
                title="Refresh goal plans"
              >
                <RefreshCw size={12} /> Refresh
              </button>
            </div>

            <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBottom: 12 }}>
              <input
                className="field"
                style={{ flex: 2, minWidth: 220 }}
                value={planGoal}
                onChange={(e) => setPlanGoal(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") void handleStartPlan();
                }}
                placeholder="Run a multi-step plan (e.g. Organize my Downloads folder)"
              />
              <button
                type="button"
                className="btn btn-cyan"
                disabled={startingPlan || !planGoal.trim()}
                onClick={() => void handleStartPlan()}
              >
                <Play size={14} /> {startingPlan ? "Starting…" : "Run Plan"}
              </button>
            </div>

            <div className="list-stack">
              {goalPlans.length === 0 ? (
                <div style={{ fontSize: 13, color: "var(--text-muted)" }}>
                  No goal plans yet — run one above. Organise plans pause here for your approval before moving any file.
                </div>
              ) : (
                goalPlans.map((plan) => {
                  const awaiting = plan.status === "awaiting_approval";
                  const pending = plan.pendingMoves || [];
                  const applied = plan.appliedMoves || [];
                  const skipped = plan.skippedMoves || [];
                  const deciding = decidingPlanId === plan.id;
                  // Run 31: live step progress, guarded — a malformed
                  // progress payload must never crash the panel render.
                  const progressSteps = plan.progress?.steps || [];
                  // Run 30: the full report for this plan, when open.
                  // `undefined` = not fetched yet (button only shows for
                  // finished plans, so a fetch happens on first open);
                  // `null` = fetched, but the backend stored no report.
                  const reportOpen = openReportPlanId === plan.id;
                  const report = reportOpen ? planReports[plan.id] : undefined;
                  return (
                    <div key={plan.id} className="list-card">
                      <div style={{ flex: 1 }}>
                        <div style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" }}>
                          <span className="pill-badge" style={{ fontSize: 10 }}>
                            {(PLAN_STATUS_LABEL[plan.status] || plan.status).toUpperCase()}
                          </span>
                          <strong style={{ fontSize: 13 }}>{plan.goal}</strong>
                          <span style={{ fontSize: 11, color: "var(--text-muted)" }}>
                            {new Date(plan.startedAt).toLocaleString()}
                          </span>
                        </div>
                        {plan.error && (
                          <div style={{ fontSize: 12, color: "#f87171", marginTop: 4 }}>{plan.error}</div>
                        )}
                        {/* Run 31: live step progress for a running plan —
                            each step flips pending → running → ok/failed as
                            the planner reports it (WS `goal_plan_progress`,
                            no polling). Before the first event the planner
                            is still decomposing, so the panel says so. A
                            finished plan hides this — the full report below
                            carries the same steps with their results. */}
                        {plan.status === "running" && (
                          <div style={{ marginTop: 8 }}>
                            {!plan.progress || plan.progress.total === 0 ? (
                              <div style={{ fontSize: 12, color: "var(--text-muted)" }}>Starting plan…</div>
                            ) : (
                              <>
                                <div style={{ fontSize: 12, color: "var(--text-secondary)" }}>
                                  Step{" "}
                                  {progressSteps.filter((s) => s.status !== "pending" && s.status !== "running")
                                    .length + (plan.progress.currentStep ? 1 : 0)}{" "}
                                  of {plan.progress.total}
                                  {plan.progress.currentStep ? ` — running: ${plan.progress.currentStep}` : ""}
                                </div>
                                <div
                                  style={{
                                    height: 4,
                                    borderRadius: 2,
                                    background: "var(--border-subtle)",
                                    marginTop: 5,
                                    overflow: "hidden",
                                  }}
                                >
                                  <div
                                    style={{
                                      height: "100%",
                                      width: `${Math.round(
                                        (progressSteps.filter(
                                          (s) => s.status === "ok" || s.status === "substituted" || s.status === "skipped" || s.status === "failed" || s.status === "not_run"
                                        ).length /
                                          Math.max(plan.progress.total, 1)) *
                                          100
                                      )}%`,
                                      background: "#22d3ee",
                                      transition: "width 0.3s",
                                    }}
                                  />
                                </div>
                                {progressSteps.map((step) => {
                                  const mark = PLAN_PROGRESS_MARK[step.status] || PLAN_PROGRESS_MARK.pending;
                                  return (
                                    <div
                                      key={step.name}
                                      style={{ display: "flex", gap: 6, alignItems: "center", marginTop: 4, fontSize: 12 }}
                                    >
                                      <span style={{ color: mark.color, fontFamily: "var(--font-mono)" }}>{mark.mark}</span>
                                      <span style={{ fontFamily: "var(--font-mono)", color: "var(--text-secondary)" }}>
                                        {step.name}
                                      </span>
                                      <span style={{ fontSize: 11, color: "var(--text-muted)" }}>
                                        {step.confidence != null && `conf ${formatConfidence(step.confidence)}`}
                                        {step.attempts != null && step.attempts > 1 && ` · ${step.attempts} attempts`}
                                        {/* Run 32: per-step latency — only
                                            once the step finished (a
                                            running step has none yet, and
                                            a never-run step took 0ms). */}
                                        {step.latencyMs != null && step.latencyMs > 0 && ` · ${Math.round(step.latencyMs)}ms`}
                                        {/* Run 33: live elapsed for the step
                                            still running — ticks every 500ms
                                            from its startedAtMs stamp; a
                                            finished step shows latencyMs
                                            above instead. */}
                                        {step.status === "running" && step.startedAtMs != null &&
                                          ` · ${formatElapsed(step.startedAtMs, nowMs)}`}
                                        {step.usedAlternative && ` · via ${step.usedAlternative}`}
                                      </span>
                                    </div>
                                  );
                                })}
                              </>
                            )}
                          </div>
                        )}
                        {/* Run 29: what a finished non-organise plan produced —
                            research/summarise text, or the file/download it
                            verified. Organise plans have no summary (their
                            move list below is the result). */}
                        {plan.resultSummary && (
                          <div style={{ marginTop: 8 }}>
                            <div style={{ fontSize: 11, color: "var(--text-muted)", marginBottom: 3 }}>
                              {PLAN_RESULT_LABEL[plan.resultSummary.kind] || "Result"}
                              {plan.resultSummary.detail ? ` · ${plan.resultSummary.detail}` : ""}
                            </div>
                            <div
                              style={{
                                fontSize: 12,
                                color: "var(--text-secondary)",
                                whiteSpace: "pre-wrap",
                                wordBreak: "break-word",
                                maxHeight: 160,
                                overflowY: "auto",
                              }}
                            >
                              {plan.resultSummary.text}
                            </div>
                          </div>
                        )}
                        {awaiting && pending.length > 0 && (
                          <div style={{ marginTop: 8 }}>
                            <div style={{ fontSize: 11, color: "var(--text-muted)", marginBottom: 4 }}>
                              {pending.length} file move{pending.length === 1 ? "" : "s"} waiting for approval
                              {plan.pendingTarget ? ` — target: ${plan.pendingTarget}` : ""}:
                            </div>
                            {pending.map((m, i) => (
                              <div
                                key={`${m.from}-${i}`}
                                style={{ fontSize: 12, fontFamily: "var(--font-mono)", color: "var(--text-secondary)", marginTop: 2 }}
                                title={`${m.from} → ${m.to}`}
                              >
                                {planBasename(m.from)} → {m.category ? `${m.category}/` : ""}
                                {planBasename(m.to)}
                              </div>
                            ))}
                          </div>
                        )}
                        {!awaiting && (applied.length > 0 || skipped.length > 0) && (
                          <div style={{ fontSize: 12, color: "var(--text-secondary)", marginTop: 6 }}>
                            {applied.length > 0 && `${applied.length} move${applied.length === 1 ? "" : "s"} applied`}
                            {applied.length > 0 && skipped.length > 0 && " · "}
                            {skipped.length > 0 &&
                              `${skipped.length} skipped${skipped[0]?.reason ? ` (${skipped[0].reason})` : ""}`}
                          </div>
                        )}
                        {plan.status === "declined" && (
                          <div style={{ fontSize: 12, color: "var(--text-secondary)", marginTop: 6 }}>
                            Declined — no files were moved.
                          </div>
                        )}
                        {/* Run 30: full-report viewer — the whole planner
                            report (steps, replans, confidences, full step
                            results), fetched once per plan. A running plan
                            has no report yet, so the button hides until it
                            finishes. The 600-char summary above stays the
                            quick view; this is the complete one. */}
                        {plan.status !== "running" && (
                          <button
                            type="button"
                            className="btn btn-ghost"
                            style={{ padding: "4px 8px", fontSize: 11, marginTop: 8 }}
                            disabled={loadingReportPlanId === plan.id}
                            onClick={() => void handleToggleReport(plan.id)}
                          >
                            {loadingReportPlanId === plan.id
                              ? "Loading report…"
                              : reportOpen
                                ? "Hide full report"
                                : "View full report"}
                          </button>
                        )}
                        {reportOpen && (
                          <div style={{ marginTop: 10, paddingTop: 10, borderTop: "1px solid var(--border-subtle)" }}>
                            {report === null && (
                              <div style={{ fontSize: 12, color: "var(--text-muted)" }}>
                                No report stored for this plan.
                              </div>
                            )}
                            {report && (
                              <>
                                <div style={{ fontSize: 12, color: "var(--text-secondary)" }}>
                                  {report.decomposition?.source
                                    ? `Decomposed via ${report.decomposition.source}`
                                    : "Steps supplied by caller"}
                                  {report.decomposition?.confidence != null &&
                                    ` · confidence ${formatConfidence(report.decomposition.confidence)}`}
                                  {` · min ${formatConfidence(report.minConfidence)} · mean ${formatConfidence(report.meanConfidence)}`}
                                  {report.latencyMs != null && ` · ${Math.round(report.latencyMs)}ms`}
                                </div>
                                {report.lowConfidenceSteps && report.lowConfidenceSteps.length > 0 && (
                                  <div style={{ fontSize: 12, color: "#fbbf24", marginTop: 4 }}>
                                    Low-confidence steps: {report.lowConfidenceSteps.join(", ")}
                                  </div>
                                )}
                                {(report.steps || []).map((step) => {
                                  const text = renderStepResultText(step.result);
                                  return (
                                    <div key={step.name} style={{ marginTop: 8 }}>
                                      <div style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" }}>
                                        <span className="pill-badge" style={{ fontSize: 10 }}>
                                          {step.status.toUpperCase()}
                                        </span>
                                        <strong style={{ fontSize: 12 }}>{step.name}</strong>
                                        {step.provider && (
                                          <span style={{ fontSize: 11, color: "var(--text-muted)" }}>{step.provider}</span>
                                        )}
                                        <span style={{ fontSize: 11, color: "var(--text-muted)" }}>
                                          conf {formatConfidence(step.confidence)}
                                          {step.attempts != null && step.attempts > 1 && ` · ${step.attempts} attempts`}
                                          {step.latencyMs != null && ` · ${Math.round(step.latencyMs)}ms`}
                                          {step.usedAlternative && ` · via ${step.usedAlternative}`}
                                        </span>
                                      </div>
                                      {step.error && (
                                        <div style={{ fontSize: 12, color: "#f87171", marginTop: 2 }}>{step.error}</div>
                                      )}
                                      {text && (
                                        <div
                                          style={{
                                            fontSize: 12,
                                            color: "var(--text-secondary)",
                                            whiteSpace: "pre-wrap",
                                            wordBreak: "break-word",
                                            maxHeight: 300,
                                            overflowY: "auto",
                                            marginTop: 4,
                                          }}
                                        >
                                          {text}
                                        </div>
                                      )}
                                      {step.result != null && (
                                        <details style={{ marginTop: 4 }}>
                                          <summary style={{ fontSize: 11, color: "var(--text-muted)", cursor: "pointer" }}>
                                            Raw step result (JSON)
                                          </summary>
                                          <pre
                                            style={{
                                              fontSize: 11,
                                              fontFamily: "var(--font-mono)",
                                              whiteSpace: "pre-wrap",
                                              wordBreak: "break-word",
                                              maxHeight: 240,
                                              overflowY: "auto",
                                              marginTop: 4,
                                            }}
                                          >
                                            {(() => {
                                              try {
                                                return JSON.stringify(step.result, null, 2)?.slice(0, 8000) ?? "";
                                              } catch {
                                                return String(step.result);
                                              }
                                            })()}
                                          </pre>
                                        </details>
                                      )}
                                    </div>
                                  );
                                })}
                                {(report.replans || []).length > 0 && (
                                  <div style={{ marginTop: 8 }}>
                                    <div style={{ fontSize: 11, color: "var(--text-muted)", marginBottom: 3 }}>
                                      Re-plans ({report.replans?.length}):
                                    </div>
                                    {(report.replans || []).map((r, i) => (
                                      <div key={i} style={{ fontSize: 12, color: "var(--text-secondary)" }}>
                                        {r.action} — {r.step}
                                        {r.attempt != null && ` (attempt ${r.attempt})`}
                                        {r.error ? `: ${r.error}` : ""}
                                      </div>
                                    ))}
                                  </div>
                                )}
                              </>
                            )}
                          </div>
                        )}
                      </div>
                      {awaiting && (
                        <div style={{ display: "flex", gap: 6 }}>
                          <button
                            type="button"
                            className="btn btn-primary"
                            style={{ padding: "5px 10px", fontSize: 11 }}
                            disabled={deciding}
                            onClick={() => void handleDecidePlan(plan.id, true)}
                            title="Approve — apply the listed file moves"
                          >
                            <Check size={12} /> {deciding ? "…" : "Approve"}
                          </button>
                          <button
                            type="button"
                            className="btn btn-danger"
                            style={{ padding: "5px 10px", fontSize: 11 }}
                            disabled={deciding}
                            onClick={() => void handleDecidePlan(plan.id, false)}
                            title="Decline — move nothing"
                          >
                            <X size={12} /> Decline
                          </button>
                        </div>
                      )}
                    </div>
                  );
                })
              )}
            </div>
          </div>

          {/* Tracked Projects, History & Coding Agent Sessions */}
          <div style={{ marginTop: 18, paddingTop: 14, borderTop: "1px solid var(--border-subtle)" }}>
            <div className="panel-header" style={{ marginBottom: 10 }}>
              <div className="panel-title">
                <FolderOpen size={14} /> Remembered Projects & Resumable Sessions ({projects.length})
              </div>
              <span className="pill-badge">{codingSessions.length} coding sessions</span>
            </div>
            <div className="list-stack">
              {projects.length === 0 ? (
                <div style={{ fontSize: 13, color: "var(--text-muted)" }}>
                  Kisi project par Antigravity, Claude Code, OpenCode, ya Hermes chalaane par history aur resume state yahan save hogi.
                </div>
              ) : (
                projects.map((p) => (
                  <div key={p.id} className="list-card">
                    <div style={{ flex: 1 }}>
                      <div style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" }}>
                        <strong style={{ fontSize: 13 }}>{p.name}</strong>
                        <span className="pill-badge" style={{ fontSize: 10 }}>{p.lastAgent || "agent"}</span>
                        {p.lastSessionId && (
                          <span className="pill-badge" style={{ fontSize: 10 }}>sess: {p.lastSessionId.slice(0, 18)}</span>
                        )}
                        <span className="pill-badge" style={{ fontSize: 10 }}>{p.openCount}x</span>
                      </div>
                      {p.rootPath && (
                        <div style={{ fontSize: 11, color: "#38bdf8", fontFamily: "var(--font-mono)", marginTop: 2 }}>
                          {p.rootPath}
                        </div>
                      )}
                      {p.lastSummary && (
                        <div style={{ fontSize: 12, color: "var(--text-secondary)", marginTop: 3 }}>
                          Last checkpoint: {p.lastSummary}
                        </div>
                      )}
                      {p.history && p.history.length > 0 && (
                        <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 3 }}>
                          History ({p.history.length}): {p.history[0].action} via {p.history[0].agentId}
                        </div>
                      )}
                    </div>
                    <div style={{ display: "flex", gap: 6 }}>
                      <button
                        type="button"
                        className="btn btn-primary"
                        style={{ padding: "5px 10px", fontSize: 11 }}
                        onClick={async () => {
                          try {
                            const r = await api.resumeProjectSession({ project: p.name });
                            if (r.ok) {
                              onToast("info", `Resumed ${p.name} (${p.lastAgent})`);
                              await onRefresh();
                            } else {
                              onToast("error", r.error || "Could not resume project");
                            }
                          } catch (err) {
                            onToast("error", err instanceof Error ? err.message : String(err));
                          }
                        }}
                      >
                        <Play size={12} /> Resume
                      </button>
                      <button
                        type="button"
                        className="btn btn-danger"
                        style={{ padding: "5px 8px" }}
                        onClick={async () => {
                          await api.deleteProject(p.id);
                          await onRefresh();
                        }}
                        title="Remove project record"
                      >
                        <Trash2 size={13} />
                      </button>
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>
        </div>
      )}

      {/* 4. PERSONAL USER MODEL EXPLORER */}
      {subView === "model" && (
        <div className={hudClass}>
          <div className="panel-header">
            <div className="panel-title"><UserCheck size={14} /> Personal User Model ({um.totalEntries} entries)</div>
            <span className="pill-badge">Evidence-Backed & Editable</span>
          </div>

          <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBottom: 14 }}>
            <input
              className="field"
              style={{ flex: 1, minWidth: 140 }}
              value={newPrefKey}
              onChange={(e) => setNewPrefKey(e.target.value)}
              placeholder="Preference key (e.g. research_tool)"
            />
            <input
              className="field"
              style={{ flex: 2, minWidth: 180 }}
              value={newPrefVal}
              onChange={(e) => setNewPrefVal(e.target.value)}
              placeholder="Value (e.g. Hermes Agent)"
            />
            <input
              className="field"
              style={{ width: 130 }}
              value={newPrefScope}
              onChange={(e) => setNewPrefScope(e.target.value)}
              placeholder="global"
            />
            <button type="button" className="btn btn-cyan" onClick={() => void handleUpsertModelPref()}>
              <Plus size={14} /> Save Pref
            </button>
          </div>

          <div className="list-stack">
            {Object.entries(um.sections).map(([sec, entries]) =>
              entries.length === 0 ? null : (
                <div key={sec} style={{ marginBottom: 10 }}>
                  <div style={{ fontSize: 12, fontWeight: 600, color: "#38bdf8", marginBottom: 6, textTransform: "uppercase" }}>
                    {sec.replace(/_/g, " ")} ({entries.length})
                  </div>
                  {entries.map((entry) => (
                    <div key={entry.id} className="list-card" style={{ marginBottom: 6 }}>
                      <div style={{ flex: 1 }}>
                        <div style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" }}>
                          <strong>{entry.key}</strong>:
                          {editingEntryId === entry.id ? (
                            <input
                              className="field"
                              style={{ width: 220, padding: "4px 8px" }}
                              value={editValue}
                              onChange={(e) => setEditValue(e.target.value)}
                            />
                          ) : (
                            <span>{entry.value}</span>
                          )}
                          <span className="pill-badge" style={{ fontSize: 10 }}>{entry.contextScope}</span>
                          <span className="pill-badge" style={{ fontSize: 10 }}>{entry.epistemicLevel}</span>
                          <span className="pill-badge" style={{ fontSize: 10 }}>{(entry.confidence * 100).toFixed(0)}%</span>
                        </div>
                        {entry.evidence.length > 0 && (
                          <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 3 }}>
                            Evidence ({entry.evidence.length}): {entry.evidence[entry.evidence.length - 1]?.note || entry.evidence[entry.evidence.length - 1]?.source}
                          </div>
                        )}
                      </div>
                      <div style={{ display: "flex", gap: 6 }}>
                        {editingEntryId === entry.id ? (
                          <button
                            type="button"
                            className="btn btn-primary"
                            style={{ padding: "5px 8px" }}
                            onClick={async () => {
                              await api.correctUserModel({ action: "correct", entryId: entry.id, value: editValue, reason: "Dashboard user edit" });
                              setEditingEntryId(null);
                              await onRefresh();
                            }}
                          >
                            <Check size={13} />
                          </button>
                        ) : (
                          <button
                            type="button"
                            className="btn btn-ghost"
                            style={{ padding: "5px 8px" }}
                            onClick={() => {
                              setEditingEntryId(entry.id);
                              setEditValue(entry.value);
                            }}
                            title="Correct entry"
                          >
                            <Edit3 size={13} />
                          </button>
                        )}
                        <button
                          type="button"
                          className="btn btn-danger"
                          style={{ padding: "5px 8px" }}
                          onClick={async () => {
                            await api.deleteUserModelEntry(entry.id);
                            await onRefresh();
                          }}
                          title="Delete entry"
                        >
                          <Trash2 size={13} />
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              )
            )}
          </div>
        </div>
      )}

      {/* 5. RECOMMENDATIONS, UNCERTAINTY & CAUSAL INSPECTOR */}
      {subView === "recs" && (
        <div className="grid-2">
          <div className={hudClass}>
            <div className="panel-header">
              <div className="panel-title"><Lightbulb size={14} /> Advanced Recommendations ({recs.length})</div>
              <span className="pill-badge">Ranked by Fit & Cost</span>
            </div>
            <div className="list-stack">
              {recs.length === 0 ? (
                <div style={{ fontSize: 13, color: "var(--text-muted)" }}>No pending recommendations right now.</div>
              ) : (
                recs.map((r) => (
                  <div key={r.id} className="list-card">
                    <div style={{ flex: 1 }}>
                      <div style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" }}>
                        <span className="pill-badge" style={{ fontSize: 10 }}>{r.status.toUpperCase()}</span>
                        <span className="pill-badge" style={{ fontSize: 10 }}>score {r.score}</span>
                        <span className="pill-badge" style={{ fontSize: 10 }}>conf {(r.confidence * 100).toFixed(0)}%</span>
                        <span className="pill-badge" style={{ fontSize: 10 }}>{r.autonomyLabel}</span>
                      </div>
                      <strong style={{ fontSize: 13, display: "block", marginTop: 4 }}>{r.title}</strong>
                      <div style={{ fontSize: 12, color: "var(--text-secondary)", marginTop: 2 }}>{r.rationale}</div>
                    </div>
                    {r.status === "pending" && (
                      <div style={{ display: "flex", gap: 6 }}>
                        <button
                          type="button"
                          className="btn btn-primary"
                          style={{ padding: "5px 8px" }}
                          onClick={async () => {
                            await api.feedbackRecommendation(r.id, true, "Accepted in UI");
                            await onRefresh();
                          }}
                          title="Mark helpful / accept"
                        >
                          <Check size={13} />
                        </button>
                        <button
                          type="button"
                          className="btn btn-danger"
                          style={{ padding: "5px 8px" }}
                          onClick={async () => {
                            await api.feedbackRecommendation(r.id, false, "Rejected in UI");
                            await onRefresh();
                          }}
                          title="Reject"
                        >
                          <X size={13} />
                        </button>
                      </div>
                    )}
                  </div>
                ))
              )}
            </div>
          </div>

          <div className={hudClass}>
            <div className="panel-header">
              <div className="panel-title"><ShieldAlert size={14} /> Causal & Uncertainty Inspector ({causal.length})</div>
              <span className="pill-badge">Correlation != Causation</span>
            </div>
            <div className="list-stack">
              {causal.length === 0 ? (
                <div style={{ fontSize: 13, color: "var(--text-muted)" }}>
                  No causal hypotheses logged yet — tentative explanations remain labeled correlation_only until counterfactual evidence accumulates.
                </div>
              ) : (
                causal.map((h) => (
                  <div key={h.id} className="list-card">
                    <div style={{ flex: 1 }}>
                      <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                        <span className="pill-badge" style={{ fontSize: 10 }}>{h.relationshipNature}</span>
                        <span className="pill-badge" style={{ fontSize: 10 }}>conf {(h.confidence * 100).toFixed(0)}%</span>
                      </div>
                      <strong style={{ fontSize: 13, display: "block", marginTop: 4 }}>
                        {h.phenomenon} ← {h.proposedCause}
                      </strong>
                      {h.counterfactual && (
                        <div style={{ fontSize: 12, color: "var(--text-secondary)", marginTop: 2 }}>
                          Counterfactual: {h.counterfactual}
                        </div>
                      )}
                      <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 3 }}>
                        Supporting: {h.supportingEvidence.length} · Contradicting: {h.contradictingEvidence.length}
                      </div>
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>
        </div>
      )}

      {/* 6. QUALITY MONITOR, CONTROLS & ROLLBACK */}
      {subView === "quality" && (
        <div className="grid-2">
          <div className={hudClass}>
            <div className="panel-header">
              <div className="panel-title"><Activity size={14} /> Learning Quality & Calibration</div>
              <button
                type="button"
                className="btn btn-ghost"
                style={{ padding: "4px 8px", fontSize: 11 }}
                onClick={async () => {
                  await api.recalibrateIntelligence();
                  await onRefresh();
                  onToast("info", "Calibration check completed.");
                }}
              >
                Recalibrate
              </button>
            </div>
            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 8, marginBottom: 12 }}>
              <div className="list-card">
                <span>Prediction Accuracy</span>
                <strong>{quality.calibration.accuracy !== null ? `${(quality.calibration.accuracy * 100).toFixed(1)}%` : "N/A"}</strong>
              </div>
              <div className="list-card">
                <span>Brier Score</span>
                <strong>{quality.calibration.brierScore !== null ? quality.calibration.brierScore : "N/A"}</strong>
              </div>
              <div className="list-card">
                <span>Rec Usefulness</span>
                <strong>{quality.recommendationUsefulness !== null ? `${(quality.recommendationUsefulness * 100).toFixed(1)}%` : "N/A"}</strong>
              </div>
              <div className="list-card">
                <span>Avg Pipeline Latency</span>
                <strong>{quality.avgProcessingLatencyMs} ms</strong>
              </div>
              <div className="list-card">
                <span>Conflicts Resolved</span>
                <strong>{quality.preferenceConflictsResolved}</strong>
              </div>
              <div className="list-card">
                <span>Model Drift / Failures</span>
                <strong>{quality.calibration.driftDetected ? "DRIFT" : "Stable"} · {quality.learningFailures} err</strong>
              </div>
            </div>

            <div style={{ fontSize: 12, fontWeight: 600, marginBottom: 6 }}>Autonomy & Privacy Permissions</div>
            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              <div className="form-group" style={{ marginBottom: 4 }}>
                <label className="form-label">Max Autonomy Level ({controls.maxAutonomyLabel})</label>
                <select
                  className="select-field"
                  value={controls.maxAutonomyLevel}
                  onChange={async (e) => {
                    await api.updateIntelligenceControls({ maxAutonomyLevel: Number(e.target.value) });
                    await onRefresh();
                  }}
                >
                  <option value={0}>L0: Observe only</option>
                  <option value={1}>L1: Learn memories & graph</option>
                  <option value={2}>L2: Predict patterns</option>
                  <option value={3}>L3: Recommend (Require approval to act)</option>
                  <option value={4}>L4: Execute pre-authorized low-risk actions</option>
                </select>
              </div>
              <label className="toggle-row">
                <input
                  type="checkbox"
                  checked={controls.consentTemporalTracking}
                  onChange={async (e) => {
                    await api.updateIntelligenceControls({ consentTemporalTracking: e.target.checked });
                    await onRefresh();
                  }}
                />
                Consent: Temporal pattern observation
              </label>
              <label className="toggle-row">
                <input
                  type="checkbox"
                  checked={controls.consentProactiveRecommendations}
                  onChange={async (e) => {
                    await api.updateIntelligenceControls({ consentProactiveRecommendations: e.target.checked });
                    await onRefresh();
                  }}
                />
                Consent: Ranked proactive recommendations
              </label>
            </div>
          </div>

          <div className={hudClass}>
            <div className="panel-header">
              <div className="panel-title"><RotateCcw size={14} /> Learning Batches & Rollback</div>
              <span className="pill-badge">{quality.recentLearningBatches.length} recent</span>
            </div>
            <div className="list-stack">
              {quality.recentLearningBatches.length === 0 ? (
                <div style={{ fontSize: 13, color: "var(--text-muted)" }}>No learning batches processed yet.</div>
              ) : (
                quality.recentLearningBatches.map((b) => (
                  <div key={b.batch_id} className="list-card">
                    <div style={{ flex: 1 }}>
                      <div style={{ fontSize: 11, fontFamily: "var(--font-mono)", color: "#38bdf8" }}>
                        {b.batch_id} · {b.status} · {b.latency_ms}ms
                      </div>
                      <div style={{ fontSize: 12, color: "var(--text-secondary)" }}>[{b.source}] {b.summary}</div>
                    </div>
                    {b.status === "completed" && (
                      <button
                        type="button"
                        className="btn btn-danger"
                        style={{ padding: "5px 8px", fontSize: 11 }}
                        onClick={async () => {
                          await api.rollbackLearningBatch(b.batch_id);
                          await onRefresh();
                          onToast("warn", `Rolled back learning batch ${b.batch_id}`);
                        }}
                        title="Rollback this learning batch"
                      >
                        <RotateCcw size={12} /> Rollback
                      </button>
                    )}
                  </div>
                ))
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
