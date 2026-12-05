import { useState } from "react";
import { Clock, Database, Pause, Play, Plus, Search, Trash2 } from "lucide-react";
import { api } from "../api";
import type { CronJobItem, MemoryItem, UiMode } from "../types";

interface MemoryCronPanelProps {
  mode: UiMode;
  memories: MemoryItem[];
  cronJobs: CronJobItem[];
  onRefresh: (query?: string) => Promise<void>;
  onToast: (level: "info" | "warn" | "error", msg: string) => void;
}

export function MemoryCronPanel({
  mode,
  memories,
  cronJobs,
  onRefresh,
  onToast,
}: MemoryCronPanelProps) {
  const [memInput, setMemInput] = useState("");
  const [cronTitle, setCronTitle] = useState("");
  const [cronType, setCronType] = useState("once");
  const [cronVal, setCronVal] = useState("10m");
  const [cronAuto, setCronAuto] = useState(false);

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
    </div>
  );
}
