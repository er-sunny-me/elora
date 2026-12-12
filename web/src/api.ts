import type { CronJobItem, CronManualQueue, CronRunRecord, ExecutionSnapshot, MemoryItem, PcSettings, SnapshotPayload } from "./types";

const API_BASE =
  window.location.port === "5173" ? "http://127.0.0.1:8765" : "";

async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    headers: { "Content-Type": "application/json" },
    ...init,
  });
  const data = await res.json();
  if (!res.ok && data?.error) {
    throw new Error(String(data.error));
  }
  return data as T;
}

function executionRequest<T>(path: string, body?: unknown) {
  let token = sessionStorage.getItem("rose.execution.session");
  if (!token) {
    token = crypto.randomUUID().replaceAll("-", "");
    sessionStorage.setItem("rose.execution.session", token);
  }
  return requestJson<T>(path, {
    method: body === undefined ? "GET" : "POST",
    headers: {"Content-Type": "application/json", "X-Execution-Session": token},
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

export const api = {
  executions: () => executionRequest<ExecutionSnapshot>("/api/execution"),
  startExecution: (body: object) => executionRequest("/api/execution", body),
  controlExecution: (request_id: string, action: string, task_id?: string) =>
    executionRequest("/api/execution/control", {request_id, action, task_id}),
  cancelQueuedTask: (id: number) => requestJson("/api/tasks/cancel", { method: "POST", body: JSON.stringify({ id }) }),
  clearTaskHistory: () => requestJson("/api/tasks/history", { method: "DELETE" }),
  clearCommands: () => requestJson<{ ok: boolean }>("/api/commands", { method: "DELETE" }),
  runMultiAgent: (payload: {
    objective: string;
    mode?: string;
    workingDir?: string;
    background?: boolean;
    enhance?: boolean;
    contenders?: string[];
  }) =>
    requestJson<{ ok: boolean; run: import("./types").MultiAgentRun }>("/api/multi-agent/run", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  cancelMultiAgentRun: (runId: string) =>
    requestJson<{ ok: boolean }>("/api/multi-agent/cancel", { method: "POST", body: JSON.stringify({ runId }) }),
  resumeMultiAgentRun: (runId: string) =>
    requestJson<{ ok: boolean; run: import("./types").MultiAgentRun }>("/api/multi-agent/resume", {
      method: "POST",
      body: JSON.stringify({ runId }),
    }),
  updateMultiAgentConfig: (patch: Partial<import("./types").MultiAgentConfig>) =>
    requestJson<{ ok: boolean; config: import("./types").MultiAgentConfig }>("/api/multi-agent/config", {
      method: "POST",
      body: JSON.stringify(patch),
    }),
  getSnapshot: () => requestJson<SnapshotPayload>("/api/state"),
  saveSettings: (settings: PcSettings) =>
    requestJson<{ ok: boolean; settings: PcSettings }>("/api/settings", {
      method: "POST",
      body: JSON.stringify(settings),
    }),
  fetchLiveModels: (apiKey: string) =>
    requestJson<{ ok: boolean; models: string[] }>("/api/models/live", {
      method: "POST",
      body: JSON.stringify({ apiKey }),
    }),
  fetchInceptionModels: (apiKey: string) =>
    requestJson<{ ok: boolean; models: string[] }>("/api/models/inception", {
      method: "POST",
      body: JSON.stringify({ apiKey }),
    }),
  fetchOpenRouterModels: (apiKey = "") =>
    requestJson<{ ok: boolean; models: string[] }>("/api/models/openrouter", {
      method: "POST",
      body: JSON.stringify({ apiKey }),
    }),
  testProvider: (body: {
    provider: string;
    apiKey?: string;
    model?: string;
    baseUrl?: string;
    accountId?: string;
    format?: string;
  }) =>
    requestJson<import("./types").ProviderTestResult>("/api/providers/test", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  fetchProviderModels: (refresh = false) =>
    requestJson<import("./types").ProviderModelsStatus & { ok: boolean }>(
      `/api/models/providers${refresh ? "?refresh=1" : ""}`
    ),
  startSession: (clientId: string) =>
    requestJson<{ ok: boolean; error?: string }>("/api/session/start", {
      method: "POST",
      body: JSON.stringify({ clientId }),
    }),
  stopSession: () =>
    requestJson<{ ok: boolean }>("/api/session/stop", {
      method: "POST",
      body: "{}",
    }),
  toggleMute: () =>
    requestJson<{ ok: boolean; muted: boolean }>("/api/session/mute", {
      method: "POST",
      body: "{}",
    }),
  setWakeArmed: (armed: boolean) =>
    requestJson<{ ok: boolean; wakeArmed: boolean; pcWakeActive: boolean }>(
      "/api/wake_armed",
      {
        method: "POST",
        body: JSON.stringify({ armed }),
      }
    ),
  sendChat: (text: string) =>
    requestJson<{ ok: boolean; mode?: string }>("/api/chat", {
      method: "POST",
      body: JSON.stringify({ text }),
    }),
  // Conversations (sidebar): list / new / open / delete.
  listSessions: () =>
    requestJson<import("./types").SessionsOverview>("/api/sessions"),
  newSession: (label?: string) =>
    requestJson<{ ok: boolean; sessionId: string; error?: string }>(
      "/api/sessions/new",
      { method: "POST", body: JSON.stringify(label ? { label } : {}) }
    ),
  switchSession: (sessionId: string) =>
    requestJson<{ ok: boolean; sessionId: string; messages?: number; error?: string }>(
      "/api/sessions/switch",
      { method: "POST", body: JSON.stringify({ sessionId }) }
    ),
  deleteSession: (sessionId: string) =>
    requestJson<{ ok: boolean; sessionId: string; error?: string }>(
      `/api/sessions/${encodeURIComponent(sessionId)}`,
      { method: "DELETE" }
    ),
  getUpdateInfo: () =>
    requestJson<import("./types").UpdateInfo>("/api/update"),
  listSkills: () =>
    requestJson<import("./types").SkillsOverview>("/api/skills"),
  refreshSkills: () =>
    requestJson<import("./types").SkillsOverview>("/api/skills/refresh", {
      method: "POST",
      body: "{}",
    }),
  getMemories: (q = "") =>
    requestJson<{ items: MemoryItem[] }>(
      `/api/memories${q.trim() ? `?q=${encodeURIComponent(q.trim())}` : ""}`
    ),
  addMemory: (content: string, category = "note", importance = 4) =>
    requestJson<{ ok: boolean; id?: number }>("/api/memories", {
      method: "POST",
      body: JSON.stringify({ content, category, importance }),
    }),
  deleteMemory: (id: number) =>
    requestJson<{ ok: boolean }>(`/api/memories/${id}`, {
      method: "DELETE",
    }),
  getCronJobs: () => requestJson<{ items: CronJobItem[] }>("/api/cron"),
  // Run 101 — the create form sends staggerMs too (OpenClaw
  // staggerMs, Run 100 limitation (77)): optional, in milliseconds
  // (0 = exact); omitted entirely when the create input is blank,
  // so the backend default window applies. The backend validates it
  // in create_cron_job and refuses a bad value with a 400.
  // Run 105 — maxRuns joins it the same way (OpenClaw maxRuns
  // 1–100): omitted when the create input is blank, so the job is
  // unlimited; the backend validates it the same way.
  addCronJob: (payload: {
    title: string;
    instruction: string;
    scheduleType: string;
    scheduleValue: string;
    autoExecute: boolean;
    staggerMs?: number;
    maxRuns?: number;
  }) =>
    requestJson<{ ok: boolean; id?: number }>("/api/cron", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  deleteCronJob: (id: number) =>
    requestJson<{ ok: boolean }>(`/api/cron/${id}`, {
      method: "DELETE",
    }),
  toggleCronJob: (id: number, enabled: boolean) =>
    requestJson<{ ok: boolean }>("/api/cron/toggle", {
      method: "POST",
      body: JSON.stringify({ id, enabled }),
    }),
  // Run 91 — queued manual run (OpenClaw enqueueRun): POST only
  // admits the run and returns { enqueued, runId } at once — the
  // fire happens on the scheduler's worker thread, so a long macro
  // no longer blocks this request. A refused run (disabled,
  // queue-full) is still a 200 with ran:false; only a missing
  // job is a 404, which requestJson throws as an Error. Run 93: a
  // repeat run of a job that is already firing is admitted and
  // queues behind it instead of being refused. Run 94: an admitted
  // run's answer carries its live queue position (queuePosition /
  // runsAhead / queuedCount), and a queue-full refusal carries the
  // waiting count — OpenClaw returns neither.
  runCronJob: (id: number) =>
    requestJson<{ ok: boolean; enqueued?: boolean; runId?: string; ran?: boolean; reason?: string; jobId?: number; queuePosition?: number; runsAhead?: number; queuedCount?: number }>(`/api/cron/${id}/run`, {
      method: "POST",
      body: "{}",
    }),
  // Run 91 — follow a queued manual run to its outcome (OpenClaw
  // waitForManualRun): polls GET /api/cron/runs/<runId> until the
  // record says done. A 404 means the run is no longer tracked (the
  // app restarted, or the finished-records cap dropped it). Run 94:
  // while the record is queued it carries queuePosition/runsAhead/
  // queuedCount, so the poller can show where the run stands.
  getCronRun: (runId: string) =>
    requestJson<{ ok: boolean; run: CronRunRecord }>(`/api/cron/runs/${encodeURIComponent(runId)}`),
  // Run 94 — per-job manual-run queue state without knowing any
  // run id: the firing run plus the waiting runs in firing order.
  // OpenClaw has no such read (its queuedManualRuns map is keyed
  // by run id with no per-job view).
  getCronJobQueue: (id: number) =>
    requestJson<{ ok: boolean; queue: CronManualQueue }>(`/api/cron/${id}/queue`),
  // Run 96 — batched manual-run queue state for every job with runs
  // waiting: one GET replaces the badge sweep's one-GET-per-job
  // (Run 95 limitation (73)). Jobs with nothing waiting are absent
  // from the map, so the panel drops their badge. OpenClaw has no
  // such read (its queuedManualRuns map is keyed by run id with no
  // per-job view at all).
  getCronJobQueues: () =>
    requestJson<{ ok: boolean; queues: Record<number, CronManualQueue> }>(
      `/api/cron/queues`,
    ),
  // Run 90 — dashboard edit UI for the Run 88 PUT /api/cron/<id>
  // endpoint (OpenClaw cron.update). A partial patch: only the fields
  // present change; explicit null clears activeHours / timezone /
  // staggerMs. requestJson throws the backend's error string on a 400,
  // so a bad schedule/timezone/window surfaces as the toast message.
  // Run 100 — staggerMs joined the patch: the edit form sends it in
  // milliseconds (0 = exact), null clears back to the default window.
  // Run 105 — maxRuns joined it the same way: a whole number 1–100,
  // null clears back to unlimited.
  updateCronJob: (id: number, patch: {
    title?: string;
    instruction?: string;
    scheduleType?: string;
    scheduleValue?: string;
    autoExecute?: boolean;
    activeHours?: string | null;
    timezone?: string | null;
    staggerMs?: number | null;
    maxRuns?: number | null;
  }) =>
    requestJson<CronJobItem & { changed?: string[] }>(`/api/cron/${id}`, {
      method: "PUT",
      body: JSON.stringify(patch),
    }),
  captureScreenshot: () =>
    requestJson<{ ok: boolean; imageBase64: string }>("/api/screenshot", {
      method: "POST",
      body: "{}",
    }),
  launchChromeCdp: () =>
    requestJson<{ ok: boolean; alreadyRunning?: boolean; port?: number; profile?: string; error?: string }>(
      "/api/browser/launch-chrome",
      {
        method: "POST",
        body: "{}",
      }
    ),
  switchBrowserProfile: (profile: string) =>
    requestJson<{ ok: boolean; profile?: string; profileLabel?: string; isMain?: boolean; error?: string }>(
      "/api/browser/profile",
      {
        method: "POST",
        body: JSON.stringify({ profile }),
      }
    ),
  syncRealChrome: (profile?: string) =>
    requestJson<{ ok: boolean; profile?: string; error?: string }>(
      "/api/browser/sync-chrome",
      {
        method: "POST",
        body: JSON.stringify(profile ? { profile } : {}),
      }
    ),
  releaseExtensionTabs: () =>
    requestJson<{ ok: boolean; released?: number; error?: string }>("/api/extension/release", {
      method: "POST",
      body: "{}",
    }),
  getIntelligenceOverview: (q = "", project = "") =>
    requestJson<import("./types").IntelligenceOverview>(
      `/api/intelligence/overview?q=${encodeURIComponent(q)}&project=${encodeURIComponent(project)}`
    ),
  exportIntelligenceData: () => requestJson<Record<string, unknown>>("/api/intelligence/export"),
  listGoalPlans: () =>
    requestJson<{ ok: boolean; plans: import("./types").GoalPlan[] }>("/api/intelligence/plan_goals"),
  // Run 30: one plan's full record, WITH the planner report (the list
  // endpoint strips it). The panel's full-report viewer fetches this.
  getGoalPlan: (id: string) =>
    requestJson<{ ok: boolean; report?: import("./types").GoalPlanReport; error?: string }>(
      `/api/intelligence/plan_goal?id=${encodeURIComponent(id)}`,
    ),
  startGoalPlan: (goal: string) =>
    requestJson<{ ok: boolean; planId?: string; status?: string; error?: string }>("/api/intelligence/plan_goal", {
      method: "POST",
      body: JSON.stringify({ goal }),
    }),
  decideGoalPlan: (id: string, approved: boolean) =>
    requestJson<{ ok: boolean; status?: string; error?: string }>("/api/intelligence/plan_goal/decision", {
      method: "POST",
      body: JSON.stringify({ id, approved }),
    }),
  updateIntelligenceControls: (updates: Record<string, unknown>) =>
    requestJson<{ ok: boolean }>("/api/intelligence/controls", {
      method: "POST",
      body: JSON.stringify(updates),
    }),
  manageGoal: (payload: Record<string, unknown>) =>
    requestJson<{ ok: boolean }>("/api/intelligence/goals", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  deleteGoal: (id: number) =>
    requestJson<{ ok: boolean }>(`/api/intelligence/goal/${id}`, { method: "DELETE" }),
  correctUserModel: (payload: Record<string, unknown>) =>
    requestJson<{ ok: boolean }>("/api/intelligence/user-model/correct", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  deleteUserModelEntry: (id: number) =>
    requestJson<{ ok: boolean }>(`/api/intelligence/user-model/${id}`, { method: "DELETE" }),
  deleteRelationship: (id: number) =>
    requestJson<{ ok: boolean }>(`/api/intelligence/relationship/${id}`, { method: "DELETE" }),
  feedbackRecommendation: (id: number, accepted: boolean, note = "") =>
    requestJson<{ ok: boolean }>("/api/intelligence/recommendations/feedback", {
      method: "POST",
      body: JSON.stringify({ id, accepted, note }),
    }),
  rollbackLearningBatch: (batchId: string) =>
    requestJson<{ ok: boolean }>("/api/intelligence/rollback", {
      method: "POST",
      body: JSON.stringify({ batchId }),
    }),
  recalibrateIntelligence: () =>
    requestJson<{ ok: boolean }>("/api/intelligence/recalibrate", { method: "POST", body: "{}" }),
  openWorkspaceFolder: () =>
    requestJson<{ ok: boolean; root?: string; error?: string }>("/api/workspace/open", {
      method: "POST",
      body: "{}",
    }),
  resumeProjectSession: (payload: { project?: string; agent?: string; session?: string; workingDir?: string; prompt?: string }) =>
    requestJson<{ ok: boolean; error?: string }>("/api/projects/resume", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  deleteProject: (id: number) =>
    requestJson<{ ok: boolean }>(`/api/projects/${id}`, { method: "DELETE" }),
  getVaultEntries: (q = "") =>
    requestJson<{ entries: import("./types").VaultEntryMeta[]; neverSites?: string[] }>(
      `/api/vault?q=${encodeURIComponent(q)}`
    ),
  acceptVaultSavePrompt: (promptId: string) =>
    requestJson<{ ok: boolean; error?: string }>("/api/vault/save-prompt/accept", {
      method: "POST",
      body: JSON.stringify({ promptId }),
    }),
  dismissVaultSavePrompt: (promptId: string, never: boolean) =>
    requestJson<{ ok: boolean; error?: string }>("/api/vault/save-prompt/dismiss", {
      method: "POST",
      body: JSON.stringify({ promptId, never }),
    }),
  removeVaultNeverSite: (domain: string) =>
    requestJson<{ ok: boolean; neverSites?: string[] }>(
      `/api/vault/never/${encodeURIComponent(domain)}`,
      { method: "DELETE" }
    ),
  saveVaultEntry: (payload: {
    id?: number;
    label: string;
    siteUrl: string;
    username: string;
    email: string;
    password: string;
    notes?: string;
  }) =>
    requestJson<{ ok: boolean; error?: string }>("/api/vault", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  revealVaultEntry: (id: number) =>
    requestJson<{ ok: boolean; username?: string; email?: string; password?: string; notes?: string }>(
      "/api/vault/reveal",
      { method: "POST", body: JSON.stringify({ id }) }
    ),
  vaultBlindAutofill: (payload: { id?: number; siteOrUrl?: string; field?: string; method?: string }) =>
    requestJson<{ ok: boolean; error?: string }>("/api/vault/autofill", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  deleteVaultEntry: (id: number) =>
    requestJson<{ ok: boolean }>(`/api/vault/${id}`, { method: "DELETE" }),
  // Agent Link (Settings): status never carries the token; the token
  // endpoint returns a fresh token exactly once for show + copy.
  getAgentLink: (refresh = false) =>
    requestJson<{ ok: boolean; agentLink: import("./types").AgentLinkStatus }>(
      `/api/agent-link${refresh ? "?refresh=1" : ""}`
    ),
  regenerateAgentLinkToken: () =>
    requestJson<{ ok: boolean; token: string; agentLink: import("./types").AgentLinkStatus }>(
      "/api/agent-link/token",
      { method: "POST", body: "{}" }
    ),
  listMcpServers: () =>
    requestJson<import("./types").McpServersOverview & { ok: boolean }>("/api/mcp/servers"),
  saveMcpServer: (payload: {
    id?: string;
    name: string;
    transport?: "stdio" | "http";
    command?: string;
    args?: string[] | string;
    env?: Record<string, string>;
    url?: string;
    headers?: Record<string, string>;
    cwd?: string;
    enabled?: boolean;
    auto_connect?: boolean;
    connect?: boolean;
  }) =>
    requestJson<{ ok: boolean; server?: import("./types").McpServerInfo; overview?: import("./types").McpServersOverview; error?: string }>(
      "/api/mcp/servers",
      {
        method: "POST",
        body: JSON.stringify(payload),
      }
    ),
  toggleMcpServer: (id: string, action: "connect" | "disconnect" = "connect") =>
    requestJson<{ ok: boolean; error?: string; overview?: import("./types").McpServersOverview }>(
      "/api/mcp/servers/toggle",
      {
        method: "POST",
        body: JSON.stringify({ id, action }),
      }
    ),
  deleteMcpServer: (id: string) =>
    requestJson<{ ok: boolean; overview?: import("./types").McpServersOverview }>(
      `/api/mcp/servers?id=${encodeURIComponent(id)}`,
      { method: "DELETE" }
    ),
  toggleDesktopHud: (action: "toggle" | "show" | "hide" = "toggle") =>
    requestJson<{ ok: boolean; open?: boolean; url?: string; error?: string }>("/api/desktop-hud/toggle", {
      method: "POST",
      body: JSON.stringify({ action }),
    }),
  getMemoryFiles: () =>
    requestJson<import("./types").MemoryFilesOverview>("/api/memory-files"),
  saveMemoryFiles: (payload: { soul?: string; identity?: string; memory?: string }) =>
    requestJson<import("./types").MemoryFilesOverview>("/api/memory-files", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  consolidateMemoryFiles: (reason = "manual_compress", force = true) =>
    requestJson<{
      ok: boolean;
      skipped?: boolean;
      reason?: string;
      usedLlm?: boolean;
      estTokens?: number;
      memoryFiles?: import("./types").MemoryFilesOverview;
    }>("/api/memory-files/consolidate", {
      method: "POST",
      body: JSON.stringify({ reason, force }),
    }),
  listMacros: () => requestJson<import("./types").MacrosOverview & { ok: boolean }>("/api/macros"),
  startMacroRecording: (name: string, description = "") =>
    requestJson<{ ok: boolean; error?: string }>("/api/macros/start", {
      method: "POST",
      body: JSON.stringify({ name, description }),
    }),
  stopMacroRecording: (save = true) =>
    requestJson<{ ok: boolean; macro?: import("./types").MacroItem; overview?: import("./types").MacrosOverview; error?: string }>(
      "/api/macros/stop",
      { method: "POST", body: JSON.stringify({ save }) }
    ),
  replayMacro: (id: string) =>
    requestJson<{ ok: boolean; executed?: number; errors?: string[]; error?: string }>("/api/macros/replay", {
      method: "POST",
      body: JSON.stringify({ id }),
    }),
  promoteMacroToCron: (payload: { id: string; scheduleType?: string; scheduleValue?: string; title?: string }) =>
    requestJson<{ ok: boolean; error?: string }>("/api/macros/to-cron", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  deleteMacro: (id: string) =>
    requestJson<{ ok: boolean; overview?: import("./types").MacrosOverview }>(
      `/api/macros?id=${encodeURIComponent(id)}`,
      { method: "DELETE" }
    ),
  setRagRoots: (roots: string[]) =>
    requestJson<import("./types").RagStatus>("/api/rag/roots", {
      method: "POST",
      body: JSON.stringify({ roots }),
    }),
  indexRagRoots: (force = false) =>
    requestJson<{ ok: boolean; indexedFiles: number; totalFiles: number; totalChunks: number; elapsedMs: number; status?: import("./types").RagStatus }>(
      "/api/rag/index",
      { method: "POST", body: JSON.stringify({ force }) }
    ),
  searchRag: (q: string, root = "") =>
    requestJson<{ ok: boolean; query: string; elapsedMs: number; hits: import("./types").RagHit[] }>(
      `/api/rag/search?q=${encodeURIComponent(q)}&root=${encodeURIComponent(root)}`
    ),
  testTelegram: () =>
    requestJson<{ ok: boolean; username?: string; firstName?: string; error?: string }>("/api/telegram/test", {
      method: "POST",
      body: "{}",
    }),
  detectTelegramChatId: () =>
    requestJson<{ ok: boolean; chatId?: string; chats?: { chatId: string; name: string; username: string }[]; error?: string }>(
      "/api/telegram/detect-chat",
      { method: "POST", body: "{}" }
    ),
};
