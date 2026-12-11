import { useEffect, useState } from "react";
import { Calendar, CircleDot, Clock, Database, FileText, FolderSearch, Pause, Pencil, Play, Plus, RefreshCw, Save, Search, Sparkles, Square, Trash2, Zap } from "lucide-react";
import { api } from "../api";
import { QUEUE_BADGE_POLL_MS, mergeQueueBadges, queueBadgeText } from "../cronQueue";
import { createStaggerMs, formatStaggerLabel, parseStaggerMinutes, staggerInputValue } from "../cronStagger";
import { createMaxRuns, formatMaxRunsLabel, maxRunsInputValue, parseMaxRuns } from "../cronMaxRuns";
import type { CronJobItem, CronManualQueue, MacrosOverview, MemoryFilesOverview, MemoryItem, RagHit, RagStatus } from "../types";

type MemoryFileTab = "identity" | "memory" | "soul";

interface MemoryCronPanelProps {
  part: "memory" | "schedules";
  memories: MemoryItem[];
  cronJobs: CronJobItem[];
  macros?: MacrosOverview | null;
  onMacrosChanged?: (m: MacrosOverview) => void;
  ragStatus?: RagStatus | null;
  onRagStatusChanged?: (r: RagStatus) => void;
  memoryFiles?: MemoryFilesOverview | null;
  onMemoryFilesChanged?: (mf: MemoryFilesOverview) => void;
  onRefresh: (query?: string) => Promise<void>;
  onToast: (level: "info" | "warn" | "error", msg: string) => void;
}

export function MemoryCronPanel({
  part,
  memories,
  cronJobs,
  macros,
  onMacrosChanged,
  ragStatus,
  onRagStatusChanged,
  memoryFiles,
  onMemoryFilesChanged,
  onRefresh,
  onToast,
}: MemoryCronPanelProps) {
  const [memInput, setMemInput] = useState("");
  const [cronTitle, setCronTitle] = useState("");
  const [cronType, setCronType] = useState("once");
  const [cronVal, setCronVal] = useState("10m");
  const [cronAuto, setCronAuto] = useState(false);
  // Run 101 — stagger window for the job being created, in minutes
  // as typed: blank = default (5 min), "0" = exact. Same helpers as
  // the Run 100 edit form; blank omits the key on create (the edit
  // form sends null to clear, a new job has nothing to clear).
  const [cronStagger, setCronStagger] = useState("");
  // Run 105 — run budget for the job being created, as typed:
  // blank = unlimited, otherwise a whole number 1–100. Same helpers
  // as the stagger field; blank omits the key on create (the edit
  // form sends null to clear, a new job has nothing to clear).
  const [cronMaxRuns, setCronMaxRuns] = useState("");
  const [macroName, setMacroName] = useState("");
  const [macroBusy, setMacroBusy] = useState("");
  const [ragQuery, setRagQuery] = useState("");
  const [ragHits, setRagHits] = useState<RagHit[]>([]);
  const [ragElapsed, setRagElapsed] = useState<number | null>(null);
  const [ragIndexing, setRagIndexing] = useState(false);
  const [activeFileTab, setActiveFileTab] = useState<MemoryFileTab>("identity");
  const [fileDrafts, setFileDrafts] = useState<Record<MemoryFileTab, string>>({
    identity: memoryFiles?.identity || "",
    memory: memoryFiles?.memory || "",
    soul: memoryFiles?.soul || "",
  });
  const [fileDirty, setFileDirty] = useState<Record<MemoryFileTab, boolean>>({
    identity: false,
    memory: false,
    soul: false,
  });
  const [memFileBusy, setMemFileBusy] = useState<"" | "saving" | "compressing" | "loading">("");

  useEffect(() => {
    if (!memoryFiles) return;
    setFileDrafts((prev) => ({
      identity: fileDirty.identity ? prev.identity : (memoryFiles.identity ?? prev.identity),
      memory: fileDirty.memory ? prev.memory : (memoryFiles.memory ?? prev.memory),
      soul: fileDirty.soul ? prev.soul : (memoryFiles.soul ?? prev.soul),
    }));
  }, [memoryFiles, fileDirty.identity, fileDirty.memory, fileDirty.soul]);

  useEffect(() => {
    if (memoryFiles) return;
    void api.getMemoryFiles()
      .then((res) => {
        onMemoryFilesChanged?.(res);
      })
      .catch(() => {
        // ignore if backend not ready yet
      });
  }, [memoryFiles, onMemoryFilesChanged]);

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
    // Run 101 — stagger: parse first, so a bad value stops the
    // create with a toast instead of failing the whole POST on the
    // backend (same rule as the Run 100 edit save).
    const stagger = createStaggerMs(cronStagger);
    if (!stagger.ok) {
      onToast("error", stagger.error);
      return;
    }
    // Run 105 — max runs: parse first, so a bad value stops the
    // create with a toast instead of failing the whole POST on the
    // backend (same rule as the stagger field above).
    const budget = createMaxRuns(cronMaxRuns);
    if (!budget.ok) {
      onToast("error", budget.error);
      return;
    }
    try {
      await api.addCronJob({
        title,
        instruction: title,
        scheduleType: cronType,
        scheduleValue: cronVal.trim() || "10m",
        autoExecute: cronAuto,
        ...(stagger.staggerMs !== undefined ? { staggerMs: stagger.staggerMs } : {}),
        ...(budget.maxRuns !== undefined ? { maxRuns: budget.maxRuns } : {}),
      });
      setCronTitle("");
      setCronStagger("");
      setCronMaxRuns("");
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

  const [cronRunning, setCronRunning] = useState(0);

  // Run 94 — queue position of the run the dashboard is currently
  // following (OpenClaw exposes none): while the polled record is
  // still queued, the job card shows "Queued · position N of M
  // waiting (K ahead)" under its schedule line, updated once a
  // second from the record. Cleared when the run settles.
  const [cronQueueNote, setCronQueueNote] = useState<{
    id: number;
    position: number;
    ahead: number;
    waiting: number;
  } | null>(null);

  // Run 95 — queue badges for EVERY job's firing or waiting manual
  // runs (Run 94 limitation (72)): the note above only follows the
  // run the dashboard itself started, so a run enqueued by the agent
  // tool was invisible on its card. This map holds the live queue
  // (GET /api/cron/queues, Run 96 batched endpoint — one GET for
  // every job, replacing Run 95's one-GET-per-job sweep) for each job
  // that currently has a run firing or waiting, polled every 5s; a
  // job with nothing firing or waiting has no entry. Run 98: a
  // firing-only job shows "Running…" (before, only waiting runs had
  // a badge). The merge keeps a badge on a failed poll (no flicker)
  // and drops it when the queue empties or the job leaves the list.
  // Polling pauses while the tab is hidden and resumes with an
  // immediate sweep when it comes back.
  const [cronQueueBadges, setCronQueueBadges] = useState<Record<number, CronManualQueue>>({});

  useEffect(() => {
    if (cronJobs.length === 0) {
      setCronQueueBadges({});
      return;
    }
    let cancelled = false;
    let inFlight = false;
    const sweep = async () => {
      if (document.visibilityState === "hidden") return;
      // A slow backend must not stack sweeps: a sweep that is still
      // waiting skips its tick, and the next tick retries. The
      // finally keeps a stray throw from wedging polling off.
      if (inFlight) return;
      inFlight = true;
      try {
        // Run 96 — one batched GET for every job's queue (Run 95
        // did one GET per job). A job absent from the map has
        // nothing firing or waiting, so its badge drops; a job that
        // left the list is not in `results` at all, so the merge drops
        // it too. A failed sweep never reaches setState, so every
        // previous badge stays — a transient backend blip must not
        // flicker real queues off the cards; the next tick retries.
        const res = await api.getCronJobQueues();
        if (!cancelled) {
          const results = cronJobs.map((j) => ({
            id: j.id,
            queue: res.queues[j.id] ?? null,
          }));
          setCronQueueBadges((prev) => mergeQueueBadges(prev, results));
        }
      } catch {
        // Keep every previous badge; the next tick retries.
      } finally {
        inFlight = false;
      }
    };
    void sweep();
    const timer = setInterval(() => void sweep(), QUEUE_BADGE_POLL_MS);
    const onVisible = () => {
      if (document.visibilityState === "visible") void sweep();
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      cancelled = true;
      clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [cronJobs]);

  // Run 90 — dashboard edit UI (OpenClaw cron.update, Run 88 endpoint).
  // One job editable at a time; the draft is prefilled from the job and
  // Save sends only the fields that actually changed, so an untouched
  // edit is a no-op (the backend would return changed == [] anyway).
  // A blank timezone/active-hours clears that field (null); the store
  // normalises a blank string to None the same way. Run 100 added the
  // stagger field to the same form (blank = default window).
  const [editingCronId, setEditingCronId] = useState<number | null>(null);
  const [editTitle, setEditTitle] = useState("");
  const [editInstruction, setEditInstruction] = useState("");
  const [editType, setEditType] = useState("once");
  const [editVal, setEditVal] = useState("");
  const [editAuto, setEditAuto] = useState(false);
  const [editTz, setEditTz] = useState("");
  const [editHours, setEditHours] = useState("");
  // Run 100 — stagger window in minutes, as typed: blank = default
  // (5 min), "0" = exact. Prefilled from the stored milliseconds via
  // staggerInputValue; compared as a string on save, so an untouched
  // field never rewrites the stored value.
  const [editStagger, setEditStagger] = useState("");
  // Run 105 — run budget, as typed: blank = unlimited. Prefilled
  // from the stored value via maxRunsInputValue; compared as a
  // string on save, so an untouched field never rewrites it.
  const [editMaxRuns, setEditMaxRuns] = useState("");
  const [cronSaving, setCronSaving] = useState(0);

  const startEditCron = (j: CronJobItem) => {
    setEditingCronId(j.id);
    setEditTitle(j.title);
    setEditInstruction(j.instruction);
    setEditType(j.schedule_type);
    setEditVal(j.schedule_value);
    setEditAuto(Boolean(j.auto_execute));
    setEditTz(j.timezone ?? "");
    setEditHours(j.active_hours ?? "");
    setEditStagger(staggerInputValue(j.stagger_ms));
    setEditMaxRuns(maxRunsInputValue(j.max_runs));
  };

  const handleSaveCronEdit = async (j: CronJobItem) => {
    const title = editTitle.trim();
    const instruction = editInstruction.trim();
    const val = editVal.trim();
    const tz = editTz.trim();
    const hours = editHours.trim();
    if (!title) {
      onToast("error", "Title cannot be empty.");
      return;
    }
    if (!instruction) {
      onToast("error", "Instruction cannot be empty.");
      return;
    }
    if (!val) {
      onToast("error", "Schedule value cannot be empty.");
      return;
    }
    const patch: Parameters<typeof api.updateCronJob>[1] = {};
    if (title !== j.title) patch.title = title;
    if (instruction !== j.instruction) patch.instruction = instruction;
    if (editType !== j.schedule_type) patch.scheduleType = editType;
    if (val !== j.schedule_value) patch.scheduleValue = val;
    if (editAuto !== Boolean(j.auto_execute)) patch.autoExecute = editAuto;
    if (tz !== (j.timezone ?? "")) patch.timezone = tz === "" ? null : tz;
    if (hours !== (j.active_hours ?? "")) patch.activeHours = hours === "" ? null : hours;
    // Run 100 — stagger: parse first, so a bad value stops the save
    // with a toast instead of failing the whole patch at the backend.
    // String comparison against the prefill: an untouched field sends
    // nothing, even when the stored milliseconds round for display.
    if (editStagger !== staggerInputValue(j.stagger_ms)) {
      const parsed = parseStaggerMinutes(editStagger);
      if (!parsed.ok) {
        onToast("error", parsed.error);
        return;
      }
      patch.staggerMs = parsed.staggerMs;
    }
    // Run 105 — max runs: parse first, same toast-before-save rule
    // as stagger. String comparison against the prefill: an untouched
    // field sends nothing; blank clears back to unlimited (null).
    if (editMaxRuns !== maxRunsInputValue(j.max_runs)) {
      const parsed = parseMaxRuns(editMaxRuns);
      if (!parsed.ok) {
        onToast("error", parsed.error);
        return;
      }
      patch.maxRuns = parsed.maxRuns;
    }
    if (Object.keys(patch).length === 0) {
      setEditingCronId(null);
      return;
    }
    setCronSaving(j.id);
    try {
      await api.updateCronJob(j.id, patch);
      setEditingCronId(null);
      await onRefresh(memInput);
      onToast("info", `Updated: ${title}`);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setCronSaving(0);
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

  // Run 91 — queued manual run (OpenClaw enqueueRun +
  // waitForManualRun): POST only admits the run and returns a runId
  // at once, so the button polls GET /api/cron/runs/<runId> once a
  // second (up to 120s) for the outcome. The button stays busy while
  // polling so a double-click cannot enqueue the job twice. A 404
  // while polling means the run is no longer tracked (the app
  // restarted, or the finished-records cap dropped it) — the job may
  // still have fired, so the toast says so instead of claiming it
  // did not run.
  const handleRunCron = async (id: number, title: string) => {
    if (cronRunning !== 0) return;
    setCronRunning(id);
    const toastRunResult = (result: { ran?: boolean; reason?: string; queuedCount?: number }) => {
      if (result.ran) {
        onToast("info", `Ran now: ${title}`);
      } else if (result.reason === "disabled") {
        onToast("warn", `"${title}" is paused — enable it to run it now.`);
      } else if (result.reason === "queue-full") {
        // Run 93: the job already has waiting runs behind the one
        // that is firing. Run 94: the refusal carries the waiting
        // count, so the toast says the real number; 3 is only the
        // fallback for a stale server that does not send it yet.
        const waiting = result.queuedCount ?? 3;
        onToast("warn", `"${title}" already has ${waiting} runs waiting — try again when one finishes.`);
      } else if (result.reason === "already-running") {
        // Only a poll fire racing the worker can still return this
        // as a run outcome (Run 93 admission never refuses it).
        onToast("warn", `"${title}" is already running.`);
      } else {
        onToast("warn", `"${title}" did not run (${result.reason || "unknown reason"}).`);
      }
    };
    try {
      const res = await api.runCronJob(id);
      if (!res.enqueued || !res.runId) {
        // Refused at admission (disabled / queue-full) — the
        // old Run 89 result shape, no run to follow.
        await onRefresh(memInput);
        toastRunResult(res);
        return;
      }
      // Run 94 — the admission answer says where the run stands:
      // only toast when it is actually waiting behind other runs;
      // a run that fires at once needs no queue note.
      if ((res.runsAhead ?? 0) > 0) {
        const position = res.queuePosition ?? 1;
        const waiting = res.queuedCount ?? 1;
        const ahead = res.runsAhead ?? 0;
        setCronQueueNote({ id, position, ahead, waiting });
        onToast(
          "info",
          `"${title}" queued — position ${position} of ${waiting} waiting (${ahead} run${ahead === 1 ? "" : "s"} ahead).`,
        );
      }
      for (let attempt = 0; attempt < 120; attempt++) {
        await new Promise((resolve) => setTimeout(resolve, 1000));
        let run;
        try {
          run = await api.getCronRun(res.runId);
        } catch (e) {
          await onRefresh(memInput);
          onToast("error", `"${title}" run is no longer tracked — it may still have run. Check the job list.`);
          return;
        }
        // Run 94 — while the record is still queued, keep the card
        // note live: the position moves up as earlier runs finish.
        if (run.run.status === "queued" && run.run.queuePosition !== null) {
          setCronQueueNote({
            id,
            position: run.run.queuePosition,
            ahead: run.run.runsAhead,
            waiting: run.run.queuedCount,
          });
        } else {
          setCronQueueNote(null);
        }
        if (run.run.status === "done" && run.run.result) {
          await onRefresh(memInput);
          toastRunResult(run.run.result);
          return;
        }
      }
      await onRefresh(memInput);
      onToast("warn", `"${title}" is still running after 2 minutes — check the job list for its outcome.`);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setCronRunning(0);
      setCronQueueNote(null);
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

  const handleReloadMemoryFiles = async () => {
    setMemFileBusy("loading");
    try {
      const res = await api.getMemoryFiles();
      onMemoryFilesChanged?.(res);
      setFileDirty({ identity: false, memory: false, soul: false });
      setFileDrafts({ identity: res.identity || "", memory: res.memory || "", soul: res.soul || "" });
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setMemFileBusy("");
    }
  };

  const handleSaveActiveMemoryFile = async () => {
    setMemFileBusy("saving");
    try {
      const res = await api.saveMemoryFiles({ [activeFileTab]: fileDrafts[activeFileTab] });
      onMemoryFilesChanged?.(res);
      setFileDirty((prev) => ({ ...prev, [activeFileTab]: false }));
      onToast("info", `${activeFileTab.toUpperCase()}.md saved (~${res.estTokens} tokens total).`);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setMemFileBusy("");
    }
  };

  const handleConsolidateNow = async () => {
    setMemFileBusy("compressing");
    try {
      const res = await api.consolidateMemoryFiles("manual_compress", true);
      if (res.memoryFiles) {
        onMemoryFilesChanged?.(res.memoryFiles);
        setFileDirty({ identity: false, memory: false, soul: false });
        setFileDrafts({
          identity: res.memoryFiles.identity || "",
          memory: res.memoryFiles.memory || "",
          soul: res.memoryFiles.soul || "",
        });
      }
      if (res.skipped) {
        onToast("info", `Nothing new to compress (${res.reason || "empty"}).`);
      } else {
        onToast(
          "info",
          `Compressed memory (${res.usedLlm ? "LLM" : "deterministic"}, ~${res.estTokens ?? res.memoryFiles?.estTokens ?? 0} tokens).`,
        );
      }
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setMemFileBusy("");
    }
  };

  const activeFilePath =
    activeFileTab === "identity"
      ? memoryFiles?.paths?.identity
      : activeFileTab === "memory"
        ? memoryFiles?.paths?.memory
        : memoryFiles?.paths?.soul;

  return (
    <div className="grid-2">
      {part === "memory" && (
        <>
      {/* Persona & Compressed Memory (IDENTITY.md / MEMORY.md / SOUL.md) */}
      <div className="panel" style={{ gridColumn: "1 / -1" }}>
        <div className="panel-header" style={{ flexWrap: "wrap", gap: 8 }}>
          <div className="panel-title">
            <FileText size={14} />
            Persona &amp; Compressed Memory Files
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            <span className="pill-badge">~{memoryFiles?.estTokens ?? 0} prompt tokens</span>
            <span className="pill-badge">{memoryFiles?.pendingTurns ?? 0} pending turns</span>
            <button
              type="button"
              className="btn"
              disabled={Boolean(memFileBusy)}
              onClick={() => void handleReloadMemoryFiles()}
              title="Reload from workspace disk"
            >
              <RefreshCw size={13} />
              Reload
            </button>
            <button
              type="button"
              className="btn btn-primary"
              disabled={Boolean(memFileBusy)}
              onClick={() => void handleConsolidateNow()}
              title="Summarize recent conversation turns & compress MEMORY.md / IDENTITY.md"
            >
              <Sparkles size={13} />
              {memFileBusy === "compressing" ? "Compressing..." : "Compress & Summarize Now"}
            </button>
          </div>
        </div>

        <div style={{ display: "flex", gap: 8, marginBottom: 10, flexWrap: "wrap", alignItems: "center" }}>
          {(
            [
              ["identity", "IDENTITY.md (User & Likes)"],
              ["memory", "MEMORY.md (Compressed Facts & Digests)"],
              ["soul", "SOUL.md (Rose Persona)"],
            ] as const
          ).map(([key, label]) => (
            <button
              key={key}
              type="button"
              className={`btn ${activeFileTab === key ? "btn-cyan" : ""}`}
              onClick={() => setActiveFileTab(key)}
            >
              {label}
              {fileDirty[key] ? " *" : ""}
            </button>
          ))}
          <button
            type="button"
            className="btn btn-cyan"
            style={{ marginLeft: "auto" }}
            disabled={Boolean(memFileBusy)}
            onClick={() => void handleSaveActiveMemoryFile()}
          >
            <Save size={13} />
            {memFileBusy === "saving" ? "Saving..." : `Save ${activeFileTab.toUpperCase()}.md`}
          </button>
        </div>

        {activeFilePath && (
          <div style={{ fontSize: 11, color: "var(--text-muted)", fontFamily: "var(--font-mono)", marginBottom: 6 }}>
            {activeFilePath}
          </div>
        )}

        <textarea
          className="field"
          rows={9}
          style={{ width: "100%", fontFamily: "var(--font-mono)", fontSize: 12.5, lineHeight: 1.45, resize: "vertical" }}
          value={fileDrafts[activeFileTab]}
          onChange={(e) => {
            const val = e.target.value;
            setFileDirty((prev) => ({ ...prev, [activeFileTab]: true }));
            setFileDrafts((prev) => ({ ...prev, [activeFileTab]: val }));
          }}
          placeholder={`Contents of ${activeFileTab.toUpperCase()}.md...`}
        />
      </div>

        </>
      )}
      {part === "memory" && (
        <>
      {/* Vector Memory */}
      <div className="panel">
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
                  <div style={{ fontSize: 13, color: "var(--text-primary)" }}>{m.content}</div>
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

        </>
      )}
      {part === "schedules" && (
        <>
      {/* Reminders & Cron */}
      <div className="panel">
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

        {/* Run 101 — stagger window for the new job, in minutes:
            blank = default (5 min), 0 = fire exactly on schedule.
            Only top-of-hour recurring schedules stagger; once /
            interval jobs ignore it (backend rule, same as the Run
            100 edit form). A bad value stops the create with a
            toast — nothing is sent. */}
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBottom: 12 }}>
          <input
            className="field"
            style={{ flex: 1, minWidth: 200 }}
            value={cronStagger}
            onChange={(e) => setCronStagger(e.target.value)}
            placeholder="Stagger in minutes, 0 = exact (blank = default 5 min)"
            aria-label="Stagger in minutes"
            inputMode="decimal"
          />
          {/* Run 105 — run budget for the new job: blank = unlimited,
              a whole number 1–100 caps the total fires, then the job
              disables itself. A bad value stops the create with a
              toast — nothing is sent. */}
          <input
            className="field"
            style={{ flex: 1, minWidth: 200 }}
            value={cronMaxRuns}
            onChange={(e) => setCronMaxRuns(e.target.value)}
            placeholder="Max runs, 1–100 (blank = unlimited)"
            aria-label="Max runs"
            inputMode="numeric"
          />
        </div>

        <div className="list-stack">
          {cronJobs.length === 0 ? (
            <div style={{ color: "var(--text-muted)", fontSize: 13 }}>No scheduled reminders or cron jobs.</div>
          ) : (
            cronJobs.map((j) => {
              // Run 95 — this job's queue badge text, computed once:
              // the dashboard's own queue note (below) wins while it
              // is following a run of this job; otherwise the polled
              // badge from GET /api/cron/queues. Run 98 — a firing
              // run of this dashboard is the same exception: its
              // Run-now button already spins, so `ownRunFiring`
              // hides the "Running…" badge (a queued run behind it
              // still shows "Queued · N waiting").
              const queueBadge =
                !cronQueueNote || cronQueueNote.id !== j.id
                  ? queueBadgeText(cronQueueBadges[j.id], cronRunning === j.id)
                  : null;
              return (
              <div key={j.id} style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              <div className="list-card">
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
                  {cronQueueNote && cronQueueNote.id === j.id && (
                    <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2 }}>
                      Queued · position {cronQueueNote.position} of {cronQueueNote.waiting} waiting (
                      {cronQueueNote.ahead} run{cronQueueNote.ahead === 1 ? "" : "s"} ahead)
                    </div>
                  )}
                  {/* Run 95 — queue badge: firing or waiting manual
                      runs on this job, whoever enqueued them
                      (dashboard Run-now or the agent tool). Null
                      while the dashboard's own queue note above is
                      showing for this job — that note names the
                      dashboard run's own position, so the two would
                      say the same queue twice — and null for the
                      dashboard's own firing run, whose Run-now button
                      already spins (Run 98). */}
                  {queueBadge !== null && (
                    <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2 }}>
                      {queueBadge}
                    </div>
                  )}
                  {j.lastOutcome && (
                    <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2 }}>
                      Last run · {j.lastOutcome}
                    </div>
                  )}
                  {/* Run 100 — explicit stagger, when set: the card
                      already shows the staggered next-run time, this
                      line says why. A job on the default window shows
                      nothing here (its stagger_ms is null). */}
                  {j.stagger_ms !== null && j.stagger_ms !== undefined && (
                    <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2 }}>
                      Stagger · {formatStaggerLabel(j.stagger_ms)}
                    </div>
                  )}
                  {/* Run 105 — run budget, when set: "Runs 2/5" while
                      it still has runs left, "Completed · 5/5 runs"
                      once the budget is spent (the job is disabled by
                      then — this line says why it stopped). A job
                      without a budget shows nothing here. */}
                  {j.max_runs !== null && j.max_runs !== undefined && (
                    <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2 }}>
                      {formatMaxRunsLabel(j.max_runs, j.run_count ?? 0)}
                    </div>
                  )}
                </div>
                <div style={{ display: "flex", gap: 6 }}>
                  <button
                    type="button"
                    className="btn btn-ghost"
                    style={{ padding: "5px 8px" }}
                    onClick={() => void startEditCron(j)}
                    disabled={editingCronId !== null}
                    title="Edit job"
                  >
                    <Pencil size={13} />
                  </button>
                  <button
                    type="button"
                    className="btn btn-ghost"
                    style={{ padding: "5px 8px" }}
                    onClick={() => void handleRunCron(j.id, j.title)}
                    disabled={!j.enabled || cronRunning === j.id}
                    title={j.enabled ? "Run this job now" : "Enable the job to run it now"}
                  >
                    <Zap size={13} />
                  </button>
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
              {editingCronId === j.id && (
                <div className="list-card" style={{ flexDirection: "column", alignItems: "stretch", gap: 8 }}>
                  <input
                    className="field"
                    value={editTitle}
                    onChange={(e) => setEditTitle(e.target.value)}
                    placeholder="Title"
                    aria-label="Job title"
                  />
                  <input
                    className="field"
                    value={editInstruction}
                    onChange={(e) => setEditInstruction(e.target.value)}
                    placeholder="What should Rose do when this fires?"
                    aria-label="Job instruction"
                  />
                  <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                    <select
                      className="select-field"
                      style={{ width: 105 }}
                      value={editType}
                      onChange={(e) => setEditType(e.target.value)}
                      aria-label="Schedule type"
                    >
                      <option value="once">once</option>
                      <option value="daily">daily</option>
                      <option value="interval">interval</option>
                      <option value="cron">cron</option>
                    </select>
                    <input
                      className="field"
                      style={{ width: 96 }}
                      value={editVal}
                      onChange={(e) => setEditVal(e.target.value)}
                      placeholder="10m"
                      aria-label="Schedule value"
                    />
                    <label className="toggle-row" style={{ marginBottom: 0 }}>
                      <input
                        type="checkbox"
                        checked={editAuto}
                        onChange={(e) => setEditAuto(e.target.checked)}
                      />
                      Auto-execute
                    </label>
                  </div>
                  <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                    <input
                      className="field"
                      style={{ flex: 1, minWidth: 140 }}
                      value={editTz}
                      onChange={(e) => setEditTz(e.target.value)}
                      placeholder="Timezone, e.g. Asia/Kolkata (blank = PC local)"
                      aria-label="Timezone"
                    />
                    <input
                      className="field"
                      style={{ flex: 1, minWidth: 140 }}
                      value={editHours}
                      onChange={(e) => setEditHours(e.target.value)}
                      placeholder="Active hours, e.g. 09:00-17:00 (blank = always)"
                      aria-label="Active hours"
                    />
                    {/* Run 100 — stagger window in minutes: blank =
                        default (5 min), 0 = fire exactly on schedule.
                        Only top-of-hour recurring schedules stagger;
                        once/interval jobs ignore it (backend rule). */}
                    <input
                      className="field"
                      style={{ flex: 1, minWidth: 140 }}
                      value={editStagger}
                      onChange={(e) => setEditStagger(e.target.value)}
                      placeholder="Stagger in minutes, 0 = exact (blank = default 5 min)"
                      aria-label="Stagger in minutes"
                      inputMode="decimal"
                    />
                    {/* Run 105 — run budget: blank = unlimited, a
                        whole number 1–100 caps the total fires
                        (scheduled + manual), then the job disables
                        itself. Raising it above the spent count on a
                        job that stopped on its budget starts it again. */}
                    <input
                      className="field"
                      style={{ flex: 1, minWidth: 140 }}
                      value={editMaxRuns}
                      onChange={(e) => setEditMaxRuns(e.target.value)}
                      placeholder="Max runs, 1–100 (blank = unlimited)"
                      aria-label="Max runs"
                      inputMode="numeric"
                    />
                  </div>
                  <div style={{ display: "flex", gap: 8 }}>
                    <button
                      type="button"
                      className="btn btn-primary"
                      disabled={cronSaving === j.id}
                      onClick={() => void handleSaveCronEdit(j)}
                    >
                      <Save size={13} />
                      {cronSaving === j.id ? "Saving..." : "Save"}
                    </button>
                    <button
                      type="button"
                      className="btn"
                      disabled={cronSaving === j.id}
                      onClick={() => setEditingCronId(null)}
                    >
                      Cancel
                    </button>
                  </div>
                </div>
              )}
              </div>
              );
            })
          )}
        </div>
      </div>

        </>
      )}
      {part === "schedules" && (
        <>
      {/* Watch Me Once Macro Recorder -> Cron Skill */}
      <div className="panel">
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

        </>
      )}
      {part === "memory" && (
        <>
      {/* Instant Local Workspace RAG Search */}
      <div className="panel">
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
              <pre style={{ margin: 0, fontSize: 11, whiteSpace: "pre-wrap", color: "var(--text-secondary)", maxHeight: 80, overflow: "hidden" }}>
                {h.snippet}
              </pre>
            </div>
          ))}
        </div>
      </div>
        </>
      )}
    </div>
  );
}
