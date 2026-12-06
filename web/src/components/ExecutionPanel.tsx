import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api";
import type { ExecutionSnapshot } from "../types";

const modes = { auto: "Auto", single: "Single Agent", multi_agent: "Multi-Agent", multi_task: "Multi-Task", multi_model: "Multi-Model" };
const terminal = ["COMPLETED", "FAILED", "CANCELLED"];

function seconds(start: number | null, end: number | null) {
  return start === null ? "Queued" : `${Math.max(0, (end ?? Date.now() / 1000) - start).toFixed(1)} s`;
}

export function ExecutionPanel() {
  const [snapshot, setSnapshot] = useState<ExecutionSnapshot>();
  const [mode, setMode] = useState("auto");
  const [prompt, setPrompt] = useState("");
  const [graph, setGraph] = useState("");
  const [agents, setAgents] = useState("");
  const [tasks, setTasks] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const version = useRef(0);
  const refresh = useCallback(async () => {
    const sequence = ++version.current;
    try {
      const next = await api.executions();
      if (sequence === version.current) setSnapshot(next);
    } catch (e) {
      if (sequence === version.current) setError(String(e));
    }
  }, []);
  useEffect(() => {
    void refresh();
    let timer: number | undefined;
    const schedule = () => {
      if (timer === undefined) timer = window.setTimeout(() => { timer = undefined; void refresh(); }, 100);
    };
    window.addEventListener("elora-execution-refresh", schedule);
    const fallback = window.setInterval(schedule, 8000);
    return () => {
      version.current++;
      window.clearTimeout(timer);
      window.clearInterval(fallback);
      window.removeEventListener("elora-execution-refresh", schedule);
    };
  }, [refresh]);

  async function action(fn: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try { await fn(); await refresh(); }
    catch (e) { setError(e instanceof Error ? e.message : String(e)); }
    finally { setBusy(false); }
  }
  if (snapshot && !snapshot.enabled && !snapshot.error) return null;
  return <section className="panel execution-panel">
    <div className="panel-header"><h2 className="panel-title">Agent execution</h2>
      {snapshot?.enabled && <span className="pill-badge">{snapshot.free_only ? "Free only" : "Paid models enabled"}</span>}
    </div>
    {snapshot?.error && <p role="alert">{snapshot.error}</p>}
    <form onSubmit={e => {
      e.preventDefault();
      void action(async () => {
        await api.startExecution({objective: prompt, mode, ...(graph.trim() ? {tasks: JSON.parse(graph)} : {}),
          ...(agents ? {parallel_agents: Number(agents)} : {}), ...(tasks ? {parallel_tasks: Number(tasks)} : {})});
        setPrompt("");
      });
    }}>
      <label>Objective<textarea className="field" required value={prompt} onChange={e => setPrompt(e.target.value)}
        placeholder={mode === "multi_task" ? "Enter one independent task per line" : "Describe your task, or try “system status”"} /></label>
      <div className="execution-controls">
        <label>Agent mode<select className="field" value={mode} onChange={e => setMode(e.target.value)}>
          {Object.entries(modes).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
        </select></label>
        <label>Parallel agents<input className="field" type="number" min="1" max={snapshot?.limits?.agents}
          placeholder={String(snapshot?.limits?.agents ?? 3)} value={agents} onChange={e => setAgents(e.target.value)} /></label>
        <label>Parallel tasks<input className="field" type="number" min="1" max={snapshot?.limits?.tasks}
          placeholder={String(snapshot?.limits?.tasks ?? 4)} value={tasks} onChange={e => setTasks(e.target.value)} /></label>
      </div>
      <details><summary>Task graph (optional JSON)</summary><textarea className="field" aria-label="Task graph JSON"
        value={graph} onChange={e => setGraph(e.target.value)} /></details>
      <button className="btn btn-cyan" disabled={busy || !prompt.trim() || !snapshot?.enabled}>Run objective</button>
    </form>
    {error && <p role="alert" className="log-item kind-error">{error}</p>}
    {snapshot?.runs.map(run => {
      const control = (op: string, id?: string) => void action(() => api.controlExecution(run.request_id, op, id));
      return <article className="list-card execution-run" key={run.request_id}>
        <strong>{run.objective}</strong>
        <div>{run.status} · {modes[run.decision.execution_mode as keyof typeof modes] || "Planning"} · {seconds(run.created_at, run.ended_at)}</div>
        <div>{run.resource_usage.calls} model calls · {run.resource_usage.reported_tokens} reported tokens
          {run.resource_usage.unmetered_calls > 0 && ` · ${run.resource_usage.unmetered_calls} calls without token counts`}</div>
        {run.decision.routing_reason && <small>{run.decision.routing_reason}</small>}
        {run.error && <p role="alert">{run.error}</p>}
        <div className="execution-controls">{!terminal.includes(run.status) &&
          <><button className="btn btn-ghost" disabled={busy} onClick={() => control(run.paused ? "resume" : "pause")}>
            {run.paused ? "Resume" : "Pause queue"}</button>
          <button className="btn btn-danger" disabled={busy} onClick={() => control("cancel")}>Stop run</button></>}
          {["FAILED", "CANCELLED"].includes(run.status) &&
            <button className="btn btn-ghost" disabled={busy} onClick={() => control("retry")}>Retry unfinished</button>}
        </div>
        {run.tasks.map(t => <div className="execution-task" key={t.task_id}>
          <strong>{t.task_id}</strong> · {t.status} · {t.assigned_agent} · {t.current_model || t.used_model || t.assigned_model || t.tool || "Automatic model"}
          <div>{t.objective}</div>
          {t.dependencies.length > 0 && <small>Depends on {t.dependencies.join(", ")}</small>}
          {t.error && <div role="alert">{t.error}</div>}
          {t.output && <details><summary>{t.verification || "Result"} · {seconds(t.started_at, t.ended_at)}</summary><pre>{t.output}</pre></details>}
          {t.status === "WAITING_FOR_APPROVAL" && <div><strong>Write {t.input.name}</strong>
            <pre>{t.input.text ?? (t.input.from_task ? [t.input.from_task] : t.dependencies)
              .map(id => run.tasks.find(n => n.task_id === id)?.output).join("\n")}</pre>
            <button className="btn btn-cyan" disabled={busy} onClick={() => control("approve", t.task_id)}>Approve write</button></div>}
          {!terminal.includes(t.status) && <button className="btn btn-ghost" disabled={busy} onClick={() => control("cancel", t.task_id)}>Cancel task</button>}
          {t.status === "FAILED" && terminal.includes(run.status) &&
            <button className="btn btn-ghost" disabled={busy} onClick={() => control("retry", t.task_id)}>Retry task</button>}
        </div>)}
      </article>;
    })}
  </section>;
}
