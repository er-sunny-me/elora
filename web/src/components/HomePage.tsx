import { useState } from "react";
import {
  ArrowUp,
  Camera,
  Clock,
  FolderOpen,
  Mic,
  Pin,
  Play,
  Plus,
  Sparkles,
  Square,
  Wrench,
} from "lucide-react";
import { api } from "../api";
import { VoiceWave } from "./VoiceWave";
import { relativeTime } from "./Sidebar";
import type { CronJobItem, MultiAgentOverview, SkillInfo } from "../types";

interface HomePageProps {
  liveConnected: boolean;
  muted: boolean;
  micAmp: number;
  speakerAmp: number;
  modelId: string;
  discoveredModels: string[];
  cronJobs: CronJobItem[];
  multiAgent: MultiAgentOverview | null;
  skills: SkillInfo[];
  onSend: (text: string) => Promise<void>;
  onToggleVoice: () => Promise<void>;
  onModelChange: (modelId: string) => Promise<void>;
  onOpenWorkspace: () => Promise<void>;
  onOpenSkills: () => void;
  onOpenTools: () => void;
  onOpenSchedules: () => void;
  onToast: (level: "info" | "warn" | "error", msg: string) => void;
}

function scheduleLabel(job: CronJobItem): string {
  if (job.nextRunFormatted) return `Next: ${job.nextRunFormatted}`;
  return `${job.schedule_type} · ${job.schedule_value}`;
}

export function HomePage({
  liveConnected,
  muted,
  micAmp,
  speakerAmp,
  modelId,
  discoveredModels,
  cronJobs,
  multiAgent,
  skills,
  onSend,
  onToggleVoice,
  onModelChange,
  onOpenWorkspace,
  onOpenSkills,
  onOpenTools,
  onOpenSchedules,
  onToast,
}: HomePageProps) {
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [showAttachMenu, setShowAttachMenu] = useState(false);
  const [previewB64, setPreviewB64] = useState<string | null>(null);

  const modelOptions = Array.from(new Set([modelId, ...discoveredModels].filter(Boolean)));
  const enabledJobs = cronJobs.filter((j) => j.enabled);
  const pinnedJobs = enabledJobs.slice(0, 2);
  const recommendedSkills = [...skills]
    .filter((s) => s.eligible)
    .sort((a, b) => (b.usage?.activations || 0) - (a.usage?.activations || 0))
    .slice(0, 3);
  const recentRuns = [...(multiAgent?.runs || [])]
    .sort((a, b) => (b.updatedAt || b.createdAt || 0) - (a.updatedAt || a.createdAt || 0))
    .slice(0, 4);

  const submit = async () => {
    const text = input.trim();
    if (!text || busy) return;
    setBusy(true);
    try {
      await onSend(text);
      setInput("");
      setPreviewB64(null);
    } finally {
      setBusy(false);
    }
  };

  const captureScreen = async () => {
    setShowAttachMenu(false);
    try {
      const res = await api.captureScreenshot();
      if (res.ok && res.imageBase64) {
        setPreviewB64(res.imageBase64);
        onToast("info", "Screen captured — ask Rose about it, or just say “check screen”.");
      } else {
        onToast("warn", "Could not capture the screen.");
      }
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <div className="home-page">
      <h1 className="home-heading">Let’s Start Building!</h1>

      <form
        className="home-prompt glass"
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <textarea
          className="home-prompt-input"
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              void submit();
            }
          }}
          placeholder="What do you want Rose to do?"
          rows={2}
          aria-label="What do you want Rose to do?"
        />
        {previewB64 && (
          <div className="home-prompt-preview">
            <img src={`data:image/jpeg;base64,${previewB64}`} alt="Screen capture preview" />
            <button
              type="button"
              className="btn btn-ghost"
              style={{ padding: "3px 8px", fontSize: 11 }}
              onClick={() => setPreviewB64(null)}
            >
              Remove
            </button>
          </div>
        )}
        <div className="home-prompt-bar">
          <div className="attach-wrap">
            <button
              type="button"
              className="icon-btn"
              onClick={() => setShowAttachMenu((v) => !v)}
              title="Attach"
              aria-label="Attach"
            >
              <Plus size={17} />
            </button>
            {showAttachMenu && (
              <div className="attach-menu glass">
                <button type="button" onClick={() => void captureScreen()}>
                  <Camera size={14} /> Capture screen
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setShowAttachMenu(false);
                    void onOpenWorkspace();
                  }}
                >
                  <FolderOpen size={14} /> Open workspace folder
                </button>
              </div>
            )}
          </div>

          <label className="model-picker" title="Live voice model">
            <span>Model</span>
            <select
              value={modelId}
              onChange={(e) => void onModelChange(e.target.value)}
              aria-label="Model"
            >
              {modelOptions.map((m) => (
                <option key={m} value={m}>
                  {m}
                </option>
              ))}
            </select>
          </label>

          <div className="home-prompt-spacer" />

          {/* Wave sits right beside the mic button, small and inline. */}
          <VoiceWave micAmp={micAmp} speakerAmp={speakerAmp} active={liveConnected} muted={muted} />
          <button
            type="button"
            className={`start-talking-btn ${liveConnected ? "live" : ""}`}
            onClick={() => void onToggleVoice()}
            title={liveConnected ? "Stop voice" : "Start talking to Rose"}
          >
            {liveConnected ? <Square size={13} /> : <Mic size={14} />}
            {liveConnected ? "Stop" : "Start talking"}
          </button>
          <button
            type="submit"
            className="send-circle-btn"
            disabled={busy || !input.trim()}
            title="Send"
            aria-label="Send"
          >
            <ArrowUp size={16} />
          </button>
        </div>
      </form>

      <div className="home-chips">
        <button type="button" className="home-chip glass" onClick={() => void onOpenWorkspace()}>
          <FolderOpen size={14} /> Open Workspace
        </button>
        <button type="button" className="home-chip glass" onClick={onOpenSkills}>
          <Sparkles size={14} /> Skills
        </button>
        <button type="button" className="home-chip glass" onClick={onOpenTools}>
          <Wrench size={14} /> Tools &amp; MCP
        </button>
      </div>

      <section className="home-section">
        <h2>Recommended automations</h2>
        {recommendedSkills.length === 0 ? (
          <div className="home-empty glass">
            No skills installed yet.{" "}
            <button type="button" className="link-btn" onClick={onOpenSkills}>
              See Skills
            </button>
          </div>
        ) : (
          <div className="home-card-row">
            {recommendedSkills.map((skill) => (
              <button
                key={skill.name}
                type="button"
                className="home-card glass"
                onClick={() => setInput(`Use the ${skill.name} skill: `)}
                title={`Start a chat using the ${skill.name} skill`}
              >
                <span className="home-card-icon">
                  <Sparkles size={16} />
                </span>
                <span className="home-card-title">{skill.name}</span>
                <span className="home-card-desc">{skill.description || "Installed skill"}</span>
              </button>
            ))}
          </div>
        )}
      </section>

      <section className="home-section">
        <h2>Pinned automations</h2>
        {pinnedJobs.length === 0 ? (
          <div className="home-empty glass">
            No automations yet.{" "}
            <button type="button" className="link-btn" onClick={onOpenSchedules}>
              Create one in Schedules
            </button>
          </div>
        ) : (
          <div className="home-card-row two">
            {pinnedJobs.map((job) => (
              <div key={job.id} className="home-card glass pinned">
                <div className="home-card-top">
                  <span className="home-card-title">
                    <Pin size={13} /> {job.title}
                  </span>
                  <button
                    type="button"
                    className="icon-btn"
                    title={`Run “${job.title}” now`}
                    aria-label={`Run ${job.title} now`}
                    onClick={async () => {
                      try {
                        await api.runCronJob(job.id);
                        onToast("info", `Started “${job.title}”.`);
                      } catch (e) {
                        onToast("error", e instanceof Error ? e.message : String(e));
                      }
                    }}
                  >
                    <Play size={14} />
                  </button>
                </div>
                <span className="home-card-desc">{job.instruction}</span>
                <div className="home-card-meta">
                  <span>
                    <Clock size={12} /> {scheduleLabel(job)}
                  </span>
                  <span>{job.run_count} runs</span>
                  <span className={job.lastOutcome === "ok" ? "outcome-ok" : ""}>
                    {job.lastOutcome ? `Last: ${job.lastOutcome}` : "Not run yet"}
                  </span>
                </div>
              </div>
            ))}
          </div>
        )}
      </section>

      <section className="home-section">
        <div className="home-section-head">
          <h2>Recent Automation Activity</h2>
          <button type="button" className="link-btn" onClick={onOpenSchedules}>
            <Plus size={13} /> Add
          </button>
        </div>
        {recentRuns.length === 0 && enabledJobs.length === 0 ? (
          <div className="home-empty glass">
            Nothing has run yet. Automations and agent runs will show up here.
          </div>
        ) : (
          <div className="home-activity glass">
            {recentRuns.map((run) => (
              <div key={run.runId} className="home-activity-row">
                <span className={`status-dot ${run.status === "RUNNING" || run.status === "QUEUED" ? "online" : "idle"}`} />
                <div className="home-activity-text">
                  <span className="home-activity-title">{run.objective}</span>
                  <span className="home-activity-sub">
                    {run.status.toLowerCase()} · {relativeTime((run.updatedAt || run.createdAt || 0) / 1000)}
                  </span>
                </div>
              </div>
            ))}
            {recentRuns.length === 0 &&
              enabledJobs.slice(0, 4).map((job) => (
                <div key={job.id} className="home-activity-row">
                  <span className="status-dot idle" />
                  <div className="home-activity-text">
                    <span className="home-activity-title">{job.title}</span>
                    <span className="home-activity-sub">
                      {scheduleLabel(job)} · {job.run_count} runs
                    </span>
                  </div>
                </div>
              ))}
          </div>
        )}
      </section>
    </div>
  );
}
