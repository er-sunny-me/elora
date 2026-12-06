import {
  Bot,
  CheckCircle2,
  Clock3,
  Code2,
  Cpu,
  FlaskConical,
  GitBranch,
  Loader2,
  RotateCcw,
  Scale,
  Search,
  ShieldCheck,
  Square,
  XCircle,
} from "lucide-react";
import type { MultiAgentMode, MultiAgentRun, MultiAgentTask } from "../types";

export const MODE_LABELS: Record<MultiAgentMode, { label: string; hint: string }> = {
  auto: {
    label: "Auto",
    hint: "Simple goals run fast with 1 agent; complex goals auto-spawn a team.",
  },
  single: {
    label: "Single Agent",
    hint: "Fast single-step execution with one matched agent.",
  },
  multi_agent: {
    label: "Multi-Agent Team",
    hint: "Dependent pipeline: Research -> Coding -> Testing (self-repair) -> Judge.",
  },
  multi_task: {
    label: "Multi-Task Parallel",
    hint: "Independent tasks run concurrently side-by-side without waiting.",
  },
  multi_model: {
    label: "Multi-Model Judge",
    hint: "Runs multiple free models in parallel and Judge picks the best verified output.",
  },
};

function roleMeta(role: string) {
  const r = role.toLowerCase();
  if (r === "research") return { title: "Research", tone: "sky", Icon: Search };
  if (r === "coding") return { title: "Coding", tone: "rose", Icon: Code2 };
  if (r === "testing") return { title: "Testing", tone: "amber", Icon: FlaskConical };
  if (r === "review") return { title: "Review", tone: "violet", Icon: ShieldCheck };
  if (r === "judge") return { title: "Judge", tone: "emerald", Icon: Scale };
  return { title: role || "Agent", tone: "slate", Icon: Bot };
}

function statusMeta(status: string) {
  switch (status) {
    case "RUNNING":
      return { label: "Running", cls: "is-running", Icon: Loader2 };
    case "COMPLETED":
      return { label: "Done", cls: "is-done", Icon: CheckCircle2 };
    case "FAILED":
      return { label: "Failed", cls: "is-failed", Icon: XCircle };
    case "WAITING_FOR_DEPENDENCY":
      return { label: "Waiting", cls: "is-waiting", Icon: Clock3 };
    case "CANCELLED":
      return { label: "Cancelled", cls: "is-cancelled", Icon: XCircle };
    default:
      return { label: "Queued", cls: "is-queued", Icon: Clock3 };
  }
}

export function countActiveWorkers(runs: MultiAgentRun[]): number {
  return runs.reduce((acc, run) => {
    if (run.status !== "RUNNING" && run.status !== "QUEUED") return acc;
    return (
      acc +
      run.tasks.filter(
        (t) => t.status === "RUNNING" || t.status === "QUEUED" || t.status === "WAITING_FOR_DEPENDENCY"
      ).length
    );
  }, 0);
}

interface SpawnedWorkerStripProps {
  runs: MultiAgentRun[];
  onOpenTasks?: () => void;
  compact?: boolean;
}

export function SpawnedWorkerStrip({ runs, onOpenTasks, compact = false }: SpawnedWorkerStripProps) {
  const activeRun =
    runs.find((r) => r.status === "RUNNING" || r.status === "QUEUED") || runs[0];
  if (!activeRun) return null;

  const isLive = activeRun.status === "RUNNING" || activeRun.status === "QUEUED";
  const doneCount = activeRun.tasks.filter((t) => t.status === "COMPLETED").length;

  return (
    <div className={`swarm-strip ${isLive ? "is-live" : ""}`}>
      <div className="swarm-strip-head">
        <div className="swarm-strip-title">
          <span className={`swarm-pulse-dot ${isLive ? "live" : activeRun.status === "COMPLETED" ? "done" : "warn"}`} />
          <span>
            {isLive ? "Live Spawned Agents" : "Latest Agent Swarm"} ·{" "}
            <strong>{MODE_LABELS[activeRun.mode]?.label || activeRun.mode}</strong>
          </span>
          <span className="swarm-strip-count">
            {doneCount}/{activeRun.tasks.length} workers
          </span>
        </div>
        {onOpenTasks && (
          <button type="button" className="swarm-strip-link" onClick={onOpenTasks}>
            Manage in Agents
          </button>
        )}
      </div>

      <div className="swarm-chips">
        <div className="swarm-worker-pill is-done">
          <Cpu size={12} />
          <span>Supervisor</span>
          <span className="swarm-worker-sub">Gemini Live</span>
        </div>
        {activeRun.tasks.map((t) => {
          const rm = roleMeta(t.assignedAgent);
          const sm = statusMeta(t.status);
          const RoleIcon = rm.Icon;
          const StatusIcon = sm.Icon;
          return (
            <div
              key={t.taskId}
              className={`swarm-worker-pill ${sm.cls}`}
              title={`${rm.title} (${t.assignedModelId || t.assignedModel}) — ${sm.label}${t.output?.summary ? `: ${t.output.summary}` : ""}`}
            >
              <RoleIcon size={12} />
              <span>{rm.title}</span>
              {!compact && <span className="swarm-worker-sub">{t.assignedModelId || t.assignedModel}</span>}
              <StatusIcon size={11} className={t.status === "RUNNING" ? "spin-icon" : ""} />
            </div>
          );
        })}
      </div>
    </div>
  );
}

interface AgentRunCardProps {
  run: MultiAgentRun;
  onCancel?: (runId: string) => void;
  onResume?: (runId: string) => void;
  compact?: boolean;
}

export function AgentRunCard({ run, onCancel, onResume, compact = false }: AgentRunCardProps) {
  const modeInfo = MODE_LABELS[run.mode];
  const isRunning = run.status === "RUNNING" || run.status === "QUEUED";
  const canResume = run.status === "FAILED" || run.status === "PARTIAL" || run.status === "CANCELLED";

  return (
    <article className={`swarm-run-card status-${run.status.toLowerCase()}`}>
      <div className="swarm-run-top">
        <div className="swarm-run-badges">
          <span className={`swarm-run-status status-${run.status.toLowerCase()}`}>
            {isRunning && <Loader2 size={11} className="spin-icon" />}
            {run.status}
          </span>
          <span className="swarm-mode-tag">
            <GitBranch size={11} />
            {modeInfo?.label || run.mode}
          </span>
          {run.result?.modelCalls !== undefined && (
            <span className="swarm-meta-tag">{run.result.modelCalls} calls</span>
          )}
        </div>
        <div className="swarm-run-actions">
          {isRunning && onCancel && (
            <button
              type="button"
              className="btn btn-danger"
              style={{ padding: "4px 9px", fontSize: 11 }}
              onClick={() => onCancel(run.runId)}
            >
              <Square size={11} /> Cancel
            </button>
          )}
          {canResume && onResume && (
            <button
              type="button"
              className="btn btn-ghost"
              style={{ padding: "4px 9px", fontSize: 11 }}
              onClick={() => onResume(run.runId)}
            >
              <RotateCcw size={11} /> Resume
            </button>
          )}
        </div>
      </div>

      <div className="swarm-run-objective">{run.objective}</div>

      <div className={`swarm-workers-grid ${compact ? "compact" : ""}`}>
        {run.tasks.map((t) => (
          <SpawnedWorkerTile key={t.taskId} task={t} compact={compact} />
        ))}
      </div>

      {run.result?.voiceSummary && (
        <div className="swarm-voice-summary">
          <strong>Supervisor Summary:</strong> {run.result.voiceSummary}
        </div>
      )}
    </article>
  );
}

function SpawnedWorkerTile({ task, compact }: { task: MultiAgentTask; compact?: boolean }) {
  const rm = roleMeta(task.assignedAgent);
  const sm = statusMeta(task.status);
  const RoleIcon = rm.Icon;
  const StatusIcon = sm.Icon;
  const pct =
    task.status === "COMPLETED"
      ? 100
      : task.status === "FAILED" || task.status === "CANCELLED"
      ? 100
      : Math.max(8, Number(task.progress || 0));

  return (
    <div className={`worker-node-card tone-${rm.tone} ${sm.cls}`}>
      <div className="worker-node-head">
        <div className="worker-node-role">
          <span className={`worker-role-icon tone-${rm.tone}`}>
            <RoleIcon size={13} />
          </span>
          <div>
            <div className="worker-role-name">{rm.title}</div>
            <div className="worker-model-name">
              {task.assignedModelId && task.assignedModelId !== task.assignedModel
                ? `${task.assignedModel} · ${task.assignedModelId}`
                : task.assignedModel}
            </div>
          </div>
        </div>
        <span className={`worker-status-pill ${sm.cls}`}>
          <StatusIcon size={11} className={task.status === "RUNNING" ? "spin-icon" : ""} />
          {sm.label}
        </span>
      </div>

      <div className="worker-progress-track">
        <div className={`worker-progress-bar ${sm.cls}`} style={{ width: `${pct}%` }} />
      </div>

      <div className="worker-node-meta">
        <span>
          {task.dependencies.length > 0
            ? `After: ${task.dependencies.join(", ").replaceAll("_stage", "")}`
            : "Independent branch"}
        </span>
        {task.resourceUsage?.latencyMs ? <span>{task.resourceUsage.latencyMs}ms</span> : null}
      </div>

      {!compact && task.output?.summary && (
        <div className="worker-node-summary">{task.output.summary}</div>
      )}
      {task.error && <div className="worker-node-error">{task.error}</div>}
    </div>
  );
}
