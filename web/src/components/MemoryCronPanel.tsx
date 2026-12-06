import { useState } from "react";
import { Calendar, CircleDot, Clock, Database, FolderSearch, Pause, Play, Plus, RefreshCw, Search, Square, Trash2 } from "lucide-react";
import { api } from "../api";
import type { CronJobItem, MacrosOverview, MemoryItem, RagHit, RagStatus, UiMode } from "../types";

interface MemoryCronPanelProps {
  mode: UiMode;
  memories: MemoryItem[];
  cronJobs: CronJobItem[];
  macros?: MacrosOverview | null;
  onMacrosChanged?: (m: MacrosOverview) => void;
  ragStatus?: RagStatus | null;
  onRagStatusChanged?: (r: RagStatus) => void;
  onRefresh: (query?: string) => Promise<void>;
  onToast: (level: "info" | "warn" | "error", msg: string) => void;
}

export function MemoryCronPanel({
  mode,
  memories,
  cronJobs,
  macros,
  onMacrosChanged,
  ragStatus,
  onRagStatusChanged,
  onRefresh,
  onToast,
}: MemoryCronPanelProps) {
  const [memInput, setMemInput] = useState("");
  const [cronTitle, setCronTitle] = useState("");
  const [cronType, setCronType] = useState("once");
  const [cronVal, setCronVal] = useState("10m");
  const [cronAuto, setCronAuto] = useState(false);
  const [macroName, setMacroName] = useState("");
  const [macroBusy, setMacroBusy] = useState("");
  const [ragQuery, setRagQuery] = useState("");
  const [ragHits, setRagHits] = useState<RagHit[]>([]);
  const [ragElapsed, setRagElapsed] = useState<number | null>(null);
  const [ragIndexing, setRagIndexing] = useState(false);

  const hudClass = mode === "jarvis" ? "panel hud-corners" : "panel";

  const handleSearch = async () => {
    await onRefresh(memInput);
  };

  const handleAddMemory = async () => {
    const clean = memInput.trim();
    if (!clean) return;
    try {
      await api.addMemory(clean, "note", 4);
      setMemInput("");
      await onRefresh();
      onToast("info", "Memory saved.");
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleDeleteMemory = async (id: number) => {
    try {
      await api.deleteMemory(id);
      await onRefresh(memInput);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleAddCron = async () => {
    const title = cronTitle.trim() || "Reminder";
    try {
      await api.addCronJob({
        title,
        instruction: title,
        scheduleType: cronType,
        scheduleValue: cronVal.trim() || "10m",
        autoExecute: cronAuto,
      });
      setCronTitle("");
      await onRefresh(memInput);
      onToast("info", `Scheduled: ${title}`);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleDeleteCron = async (id: number) => {
    try {
      await api.deleteCronJob(id);
      await onRefresh(memInput);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleToggleCron = async (id: number, nextEnabled: boolean) => {
    try {
      await api.toggleCronJob(id, nextEnabled);
      await onRefresh(memInput);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleToggleMacroRec = async () => {
    setMacroBusy("__rec__");
    try {
      if (macros?.recording) {
        const res = await api.stopMacroRecording(true);
        if (res.overview) onMacrosChanged?.(res.overview);
        onToast("info", `Macro saved (${res.macro?.stepCount || 0} steps).`);
      } else {
        await api.startMacroRecording(macroName.trim() || "Workflow Macro");
        setMacroName("");
        const ov = await api.listMacros();
        onMacrosChanged?.(ov);
        onToast("info", "Watch-Me-Once recording started! Perform your steps, then click Stop.");
      }
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setMacroBusy("");
    }
  };

  const handleReplayMacro = async (id: string) => {
    setMacroBusy(id);
    try {
      const res = await api.replayMacro(id);
      if (res.ok) onToast("info", `Replayed ${res.executed || 0} macro steps.`);
      else onToast("error", res.error || (res.errors || []).join("; ") || "Macro replay error");
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setMacroBusy("");
    }
  };

  const handleMacroToCron = async (id: string, name: string) => {
    setMacroBusy(`cron:${id}`);
    try {
      await api.promoteMacroToCron({ id, scheduleType: "daily", scheduleValue: "09:00", title: `Macro: ${name}` });
      await onRefresh(memInput);
      onToast("info", `Scheduled "${name}" daily at 09:00.`);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setMacroBusy("");
    }
  };

  const handleDeleteMacro = async (id: string) => {
    setMacroBusy(id);
    try {
      const res = await api.deleteMacro(id);
      if (res.overview) onMacrosChanged?.(res.overview);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setMacroBusy("");
    }
  };

  const handleRagSearch = async () => {
    const clean = ragQuery.trim();
    if (!clean) return;
    try {
      const res = await api.searchRag(clean);
      setRagHits(res.hits || []);
      setRagElapsed(res.elapsedMs);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleRagReindex = async () => {
    setRagIndexing(true);
    try {
      const res = await api.indexRagRoots(false);
      if (res.status) onRagStatusChanged?.(res.status);
      onToast("info", `Indexed ${res.totalFiles} files (${res.totalChunks} chunks) in ${res.elapsedMs}ms.`);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setRagIndexing(false);
    }
  };

  const handleToggleRagRoot = async (rootPath: string) => {
    const cur = ragStatus?.roots || [];
    const exists = cur.some((r) => r.toLowerCase() === rootPath.toLowerCase());
    const next = exists ? cur.filter((r) => r.toLowerCase() !== rootPath.toLowerCase()) : [...cur, rootPath];
    try {
      const st = await api.setRagRoots(next);
      onRagStatusChanged?.(st);
      await handleRagReindex();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <div className="grid-2">
      {/* Vector Memory */}
      <div className={hudClass}>
        <div className="panel-header">
          <div className="panel-title">
            <Database size={14} />
            SQLite Vector Memory
          </div>
          <span className="pill-badge">{memories.length} items</span>
        </div>

        <div className="input-row" style={{ marginTop: 0, marginBottom: 12 }}>
          <input
            className="field"
            value={memInput}
            onChange={(e) => setMemInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") void handleSearch();
            }}
            placeholder="Search or type a new memory note..."
          />
          <button type="button" className="btn btn-cyan" onClick={() => void handleSearch()}>
            <Search size={14} />
            Search
          </button>
          <button type="button" className="btn btn-primary" onClick={() => void handleAddMemory()}>
            <Plus size={14} />
            Add
          </button>
        </div>

        <div className="list-stack">
          {memories.length === 0 ? (
            <div style={{ color: "var(--text-muted)", fontSize: 13 }}>No memories found.</div>
          ) : (
            memories.map((m) => (
              <div key={m.id} className="list-card">
                <div style={{ flex: 1 }}>
                  <div style={{ fontSize: 11, color: "#38bdf8", fontFamily: "var(--font-mono)", marginBottom: 3 }}>
                    #{m.id} · [{m.category}]
                  </div>
                  <div style={{ fontSize: 13, color: "#e2e8f0" }}>{m.content}</div>
                </div>
                <button
                  type="button"
                  className="btn btn-danger"
                  style={{ padding: "5px 8px" }}
                  onClick={() => void handleDeleteMemory(m.id)}
                  title="Delete memory"
                >
                  <Trash2 size={13} />
                </button>
              </div>
            ))
          )}
        </div>
      </div>

      {/* Reminders & Cron */}
      <div className={hudClass}>
        <div className="panel-header">
          <div className="panel-title">
            <Clock size={14} />
            Reminders & Cron Scheduler
          </div>
          <span className="pill-badge">{cronJobs.length} jobs</span>
        </div>

        <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBottom: 10 }}>
          <input
            className="field"
            style={{ flex: 2, minWidth: 160 }}
            value={cronTitle}
            onChange={(e) => setCronTitle(e.target.value)}
            placeholder="Reminder or task (e.g. Paani peelo)"
          />
          <select
            className="select-field"
            style={{ width: 105 }}
            value={cronType}
            onChange={(e) => setCronType(e.target.value)}
          >
            <option value="once">once</option>
            <option value="daily">daily</option>
            <option value="interval">interval</option>
            <option value="cron">cron</option>
          </select>
          <input
            className="field"
            style={{ width: 96 }}
            value={cronVal}
            onChange={(e) => setCronVal(e.target.value)}
            placeholder="10m"
          />
          <button type="button" className="btn btn-amber" onClick={() => void handleAddCron()}>
            <Plus size={14} />
            Add
          </button>
        </div>

        <label className="toggle-row" style={{ marginBottom: 12 }}>
          <input
            type="checkbox"
            checked={cronAuto}
            onChange={(e) => setCronAuto(e.target.checked)}
          />
          Auto-execute autonomously with tools when due
        </label>

        <div className="list-stack">
          {cronJobs.length === 0 ? (
            <div style={{ color: "var(--text-muted)", fontSize: 13 }}>No scheduled reminders or cron jobs.</div>
          ) : (
            cronJobs.map((j) => (
              <div key={j.id} className="list-card">
                <div style={{ flex: 1 }}>
                  <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 3 }}>
                    <span
                      className="pill-badge"
                      style={{
                        borderColor: j.enabled ? "rgba(16,185,129,0.4)" : "rgba(148,163,184,0.25)",
                        color: j.enabled ? "#6ee7b7" : "#94a3b8",
                      }}
                    >
                      {j.enabled ? "ACTIVE" : "INACTIVE"}
                    </span>
                    {Boolean(j.auto_execute) && (
                      <span
                        className="pill-badge"
                        style={{ borderColor: "rgba(245,158,11,0.45)", color: "#fcd34d" }}
                      >
                        AUTO
                      </span>
                    )}
                    <strong style={{ fontSize: 13 }}>{j.title}</strong>
                  </div>
                  <div style={{ fontSize: 12, color: "var(--text-secondary)", fontFamily: "var(--font-mono)" }}>
                    {j.schedule_type}: {j.schedule_value} → {j.nextRunFormatted}
                  </div>
                  {j.lastOutcome && (
                    <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2 }}>
                      Last run · {j.lastOutcome}
                    </div>
                  )}
                </div>
                <div style={{ display: "flex", gap: 6 }}>
                  <button
                    type="button"
                    className="btn btn-ghost"
                    style={{ padding: "5px 8px" }}
                    onClick={() => void handleToggleCron(j.id, !j.enabled)}
                    title={j.enabled ? "Pause job" : "Resume job"}
                  >
                    {j.enabled ? <Pause size={13} /> : <Play size={13} />}
                  </button>
                  <button
                    type="button"
                    className="btn btn-danger"
                    style={{ padding: "5px 8px" }}
                    onClick={() => void handleDeleteCron(j.id)}
                    title="Delete job"
                  >
                    <Trash2 size={13} />
                  </button>
                </div>
              </div>
            ))
          )}
        </div>
      </div>

      {/* Watch Me Once Macro Recorder -> Cron Skill */}
      <div className={hudClass}>
        <div className="panel-header">
          <div className="panel-title">
            <CircleDot size={14} />
            Watch-Me-Once Macro Recorder
          </div>
          <span className="pill-badge">
            {macros?.recording ? "REC ● LIVE" : `${macros?.macros?.length || 0} macros`}
          </span>
        </div>

        <div className="input-row" style={{ marginTop: 0, marginBottom: 12 }}>
          <input
            className="field"
            disabled={Boolean(macros?.recording)}
            value={macroName}
            onChange={(e) => setMacroName(e.target.value)}
            placeholder={macros?.recording ? `Recording: ${macros.activeName}...` : "Macro name (e.g. Daily Standup Report)..."}
          />
          <button
            type="button"
            className={`btn ${macros?.recording ? "btn-danger" : "btn-primary"}`}
            disabled={macroBusy === "__rec__"}
            onClick={() => void handleToggleMacroRec()}
          >
            {macros?.recording ? <Square size={14} /> : <CircleDot size={14} />}
            {macros?.recording ? "Stop & Save" : "Record"}
          </button>
        </div>

        <div className="list-stack" style={{ maxHeight: 300 }}>
          {!macros?.macros?.length ? (
            <div style={{ color: "var(--text-muted)", fontSize: 13 }}>
              No macros recorded yet. Click Record, perform clicks/typing once, then Stop to reuse or schedule daily.
            </div>
          ) : (
            macros.macros.map((m) => (
              <div key={m.id} className="list-card">
                <div style={{ flex: 1 }}>
                  <div style={{ fontSize: 13, fontWeight: 600 }}>{m.name}</div>
                  <div style={{ fontSize: 11, color: "var(--text-muted)", fontFamily: "var(--font-mono)" }}>
                    {m.stepCount} steps · {m.steps.slice(0, 3).map((s) => s.kind).join(" → ")}
                  </div>
                </div>
                <div style={{ display: "flex", gap: 5 }}>
                  <button
                    type="button"
                    className="btn btn-cyan"
                    style={{ padding: "4px 8px", fontSize: 11 }}
                    disabled={macroBusy === m.id}
                    onClick={() => void handleReplayMacro(m.id)}
                  >
                    <Play size={12} />
                    Run
                  </button>
                  <button
                    type="button"
                    className="btn btn-ghost"
                    style={{ padding: "4px 8px", fontSize: 11 }}
                    disabled={macroBusy === `cron:${m.id}`}
                    onClick={() => void handleMacroToCron(m.id, m.name)}
                    title="Promote macro to daily 09:00 Cron job"
                  >
                    <Calendar size={12} />
                    Daily Cron
                  </button>
                  <button
                    type="button"
                    className="btn btn-danger"
                    style={{ padding: "4px 7px", fontSize: 11 }}
                    disabled={macroBusy === m.id}
                    onClick={() => void handleDeleteMacro(m.id)}
                  >
                    <Trash2 size={12} />
                  </button>
                </div>
              </div>
            ))
          )}
        </div>
      </div>

      {/* Instant Local Workspace RAG Search */}
      <div className={hudClass}>
        <div className="panel-header">
          <div className="panel-title">
            <FolderSearch size={14} />
            Local Codebase &amp; Docs Search (FTS5 RAG)
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
            <span className="pill-badge">
              {ragStatus?.fileCount || 0} files · {ragStatus?.chunkCount || 0} chunks
            </span>
            <button
              type="button"
              className="btn btn-ghost"
              style={{ padding: "3px 8px", fontSize: 11 }}
              disabled={ragIndexing}
              onClick={() => void handleRagReindex()}
            >
              <RefreshCw size={12} className={ragIndexing ? "spin-icon" : ""} />
              {ragIndexing ? "Indexing..." : "Re-Index"}
            </button>
          </div>
        </div>

        {(ragStatus?.suggestedRoots?.length || 0) > 0 && (
          <div style={{ display: "flex", flexWrap: "wrap", gap: 5, marginBottom: 10 }}>
            {ragStatus?.suggestedRoots.map((sr) => {
              const active = ragStatus.roots.some((r) => r.toLowerCase() === sr.path.toLowerCase());
              return (
                <button
                  key={sr.path}
                  type="button"
                  className={`contender-chip ${active ? "picked" : ""}`}
                  onClick={() => void handleToggleRagRoot(sr.path)}
                  title={sr.path}
                >
                  {active ? "✓ " : "+ "}
                  {sr.label}
                </button>
              );
            })}
          </div>
        )}

        <div className="input-row" style={{ marginTop: 0, marginBottom: 10 }}>
          <input
            className="field"
            value={ragQuery}
            onChange={(e) => setRagQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") void handleRagSearch();
            }}
            placeholder="Instant search function, file, or docs..."
          />
          <button type="button" className="btn btn-cyan" onClick={() => void handleRagSearch()}>
            <Search size={14} />
            Search
          </button>
        </div>

        {ragElapsed !== null && (
          <div style={{ fontSize: 11, color: "#7dd3fc", fontFamily: "var(--font-mono)", marginBottom: 6 }}>
            {ragHits.length} hits in {ragElapsed}ms
          </div>
        )}

        <div className="list-stack" style={{ maxHeight: 260 }}>
          {ragHits.map((h, i) => (
            <div key={`${h.path}-${h.startLine}-${i}`} className="list-card" style={{ flexDirection: "column", alignItems: "stretch", gap: 4 }}>
              <div style={{ display: "flex", justifyContent: "space-between", fontSize: 11.5, color: "#7dd3fc", fontFamily: "var(--font-mono)" }}>
                <span>{h.relPath}:{h.startLine}-{h.endLine}</span>
                {h.symbolHint && <span>{h.symbolHint}</span>}
              </div>
              <pre style={{ margin: 0, fontSize: 11, whiteSpace: "pre-wrap", color: "#cbd5e1", maxHeight: 80, overflow: "hidden" }}>
                {h.snippet}
              </pre>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}
