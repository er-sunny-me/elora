export type AgentState =
  | "idle"
  | "connecting"
  | "listening"
  | "speaking"
  | "acting"
  | "error";


export interface TaskStep {
  tool: string;
  outcome: "returned" | "verified" | "failed";
  command?: string;
  output?: string;
  exitCode?: number;
  durationMs?: number;
}

export interface TaskRun {
  id: number;
  title: string;
  started_at: number;
  state: "queued" | "running" | "answered" | "failed" | "cancelled" | "interrupted";
  summary: string;
  steps: TaskStep[];
}

export type MultiAgentMode = "auto" | "single" | "multi_agent" | "multi_task" | "multi_model";

export interface MultiAgentTask {
  taskId: string;
  objective: string;
  assignedAgent: string;
  assignedModel: string;
  assignedModelId?: string;
  dependencies: string[];
  status: string;
  progress: number;
  error?: string | null;
  output?: { ok?: boolean; summary?: string; provider?: string; battleWinner?: string; winnerTaskId?: string; winnerProvider?: string } | null;
  resourceUsage?: { modelCalls?: number; latencyMs?: number };
}

export interface BattleResultSummary {
  winnerTaskId?: string;
  winnerProvider?: string;
  summary?: string;
}

export interface MultiAgentRun {
  runId: string;
  objective: string;
  mode: MultiAgentMode;
  freeOnly?: boolean;
  status: string;
  tasks: MultiAgentTask[];
  result?: {
    completedCount?: number;
    failedCount?: number;
    totalTasks?: number;
    modelCalls?: number;
    voiceSummary?: string;
    battle?: BattleResultSummary | null;
  };
  createdAt?: number;
  updatedAt?: number;
}

export interface MultiAgentConfig {
  executionMode: MultiAgentMode;
  freeOnly: boolean;
  maxConcurrentAgents: number;
  maxConcurrentTasks: number;
  maxModelCallsPerRequest: number;
  maxRetriesPerTask: number;
  taskVerification: boolean;
}

export interface MultiAgentOverview {
  config: MultiAgentConfig;
  runs: MultiAgentRun[];
  judgeModel?: string;
  configuredModels?: Record<string, string>;
  availableProviders?: Record<string, boolean>;
  modelUsage?: Record<string, { calls: number; failures: number; avgLatencyMs: number }>;
  circuitBreakers?: Record<string, { failures: number; open: boolean; cooldownRemainingSec: number }>;
}

export interface TextProviderStatus {
  id: string;
  label: string;
  baseUrl: string;
  model: string;
  defaultModel: string;
  hasKey: boolean;
  envKey: string;
  keyHint: string;
  keyUrl?: string;
  freeLimit?: string;
  suggestedModels?: string[];
  format?: string;
  accountId?: string;
  ready: boolean;
  missing: string;
}

export interface ProviderTestResult {
  ok: boolean;
  provider?: string;
  label?: string;
  model?: string;
  latencyMs?: number;
  reply?: string;
  error?: string;
}

export interface ProviderModelsStatus {
  judgeModel?: string;
  nonVoiceProvider?: string;
  voiceProvider?: string;
  textProviders?: TextProviderStatus[];
  opencode_cli?: {
    installed: boolean;
    cliPath?: string | null;
    configuredModel: string;
    models: string[];
  };
  codex_cli?: {
    installed: boolean;
    cliPath?: string | null;
    authFound: boolean;
    defaultModel: string;
    configuredModel: string;
    models: string[];
  };
  openrouter?: {
    hasKey: boolean;
    configuredModel: string;
    models: string[];
  };
  opencode?: {
    hasKey: boolean;
    configuredModel: string;
    models: string[];
  };
  openai?: {
    hasKey: boolean;
    configuredModel: string;
    models: string[];
  };
}

export interface CommandEntry {
  id: number;
  ts: string;
  atMs?: number;
  source: string;
  tool: string;
  command: string;
  status: "running" | "ok" | "failed" | "blocked" | "unverified";
  exitCode: number | null;
  durationMs: number | null;
  stdout: string;
  stderr: string;
  summary: string;
}

export interface PcSettings {
  api_key: string;
  model_id: string;
  voice_name: string;
  language_mode: string;
  send_screenshots: boolean;
  confirm_sensitive: boolean;
  approval_level: "ask" | "balanced" | "full_auto" | "full_access";
  global_hotkey: string;
  inception_api_key: string;
  inception_model_id: string;
  use_inception_for_non_voice: boolean;
  tavily_api_key: string;
  openrouter_api_key?: string;
  openai_api_key?: string;
  opencode_api_key?: string;
  judge_model?: string;
  coding_model?: string;
  research_model?: string;
  review_model?: string;
  non_voice_provider?: string;
  openrouter_model?: string;
  openai_model?: string;
  opencode_model?: string;
  opencode_cli_model?: string;
  codex_cli_model?: string;
  mercury_reasoning_effort: string;
  gemini_text_model?: string;
  nvidia_api_key?: string;
  nvidia_model?: string;
  cloudflare_api_key?: string;
  cloudflare_account_id?: string;
  cloudflare_model?: string;
  zai_api_key?: string;
  zai_model?: string;
  custom_provider_base_url?: string;
  custom_provider_api_key?: string;
  custom_provider_model?: string;
  custom_provider_format?: string;
  voice_provider?: string;
  openai_realtime_model?: string;
  openai_realtime_voice?: string;
  input_device: string;
  output_device: string;
  chrome_profile: string;
  browser_headed: boolean;
  wake_word_enabled: boolean;
  wake_word_mode: string;
  wake_word_threshold: number;
  wake_word_confirm_ramp: number;
  wake_word_multi_align: boolean;
  mic_noise_gate: number;
  local_speaker_playback: boolean;
  local_mic_input: boolean;
  click_overlay_enabled?: boolean;
  telegram_enabled?: boolean;
  telegram_bot_token?: string;
  telegram_allowed_chat_ids?: string;
  floating_hud_on_start?: boolean;
  agent_link_enabled?: boolean;
  // Masked by the backend ("••••••••" when set); never the real token.
  agent_link_token?: string;
}

export interface AgentLinkPeer {
  name: string;
  ip: string;
  firstSeenAt: number;
  lastSeenAt: number;
  lastAction: string;
  requests: number;
}

export interface AgentLinkStatus {
  enabled: boolean;
  running: boolean;
  port: number;
  bindIp: string;
  url: string;
  tailscale: {
    available: boolean;
    ip: string;
    name: string;
    dnsName: string;
    error?: string;
  };
  hasToken: boolean;
  error: string;
  peers: AgentLinkPeer[];
}

export interface MacroStep {
  kind: string;
  x?: number;
  y?: number;
  button?: string;
  text?: string;
  keys?: string;
  url?: string;
  windowTitle?: string;
  delayMs?: number;
}

export interface MacroItem {
  id: string;
  name: string;
  description: string;
  steps: MacroStep[];
  stepCount: number;
  createdAt: number;
  updatedAt: number;
}

export interface MacrosOverview {
  recording: boolean;
  activeName: string;
  macrosDir: string;
  macros: MacroItem[];
}

export interface RagHit {
  path: string;
  root: string;
  relPath: string;
  startLine: number;
  endLine: number;
  symbolHint: string;
  snippet: string;
  score: number;
}

export interface RagStatus {
  ok: boolean;
  dbPath: string;
  roots: string[];
  suggestedRoots: { label: string; path: string }[];
  fileCount: number;
  chunkCount: number;
  lastIndexedAt?: number | null;
  indexing: boolean;
}

export interface TelegramStatus {
  enabled: boolean;
  running: boolean;
  hasToken: boolean;
  botUsername: string;
  allowedChatIds: string[];
  lastError: string;
  lastMessageAt?: number | null;
  messagesHandled: number;
}

export interface DesktopHudStatus {
  open: boolean;
  url: string;
  chromiumAvailable: boolean;
}

export interface McpToolSummary {
  name: string;
  mcpName: string;
  description: string;
}

export interface McpServerInfo {
  id: string;
  name: string;
  transport: "stdio" | "http";
  command: string;
  args: string[];
  env: Record<string, string>;
  url: string;
  headers: Record<string, string>;
  cwd: string;
  enabled: boolean;
  auto_connect: boolean;
  status: string;
  error?: string | null;
  toolCount: number;
  tools: McpToolSummary[];
}

export interface McpTemplateInfo {
  id: string;
  name: string;
  description: string;
  transport: "stdio" | "http";
  command: string;
  args: string[];
  envKeys: string[];
}

export interface McpServersOverview {
  configPath: string;
  servers: McpServerInfo[];
  templates: McpTemplateInfo[];
  totalTools: number;
}

export interface ChromeProfileInfo {
  id: string;
  label: string;
  name?: string;
  email?: string;
  isMain?: boolean;
}

export interface PcAgentInfo {
  id: string;
  label: string;
  domains: string[];
  installed: boolean;
  cliPath?: string | null;
  appName?: string | null;
  headlessCapable?: boolean;
  currentlyOpen?: boolean;
  summary?: string;
}

export interface AudioDeviceInfo {
  index: number;
  name: string;
  hostapi: string;
  label: string;
  defaultSamplerate: number;
  priority: number;
}

export interface AudioDevicesCatalog {
  inputs: AudioDeviceInfo[];
  outputs: AudioDeviceInfo[];
}

export interface LogEntry {
  id: number;
  ts: string;
  atMs?: number;
  who: string;
  text: string;
  kind: "chat" | "action" | "system" | "error" | "reminder";
  /** Conversation this line belongs to; absent on legacy lines = "main". */
  sessionId?: string;
}

/** One saved conversation in the sidebar (GET /api/sessions). */
export interface SessionInfo {
  sessionId: string;
  label: string | null;
  createdAt: number | null;
  updatedAt: number | null;
  messages: number;
  compactions: number;
  hasSummary: boolean;
  active?: boolean;
}

export interface SessionsOverview {
  ok: boolean;
  activeSessionId: string;
  sessions: SessionInfo[];
}

/** One installed skill (GET /api/skills). */
export interface SkillInfo {
  name: string;
  description: string;
  source: string;
  eligible: boolean;
  ineligibleReason?: string | null;
  userInvocable: boolean;
  allowedTools: string[];
  version?: string | null;
  usage?: { activations?: number; successes?: number; failures?: number };
}

export interface SkillsOverview {
  ok: boolean;
  skills: SkillInfo[];
  errors: Record<string, string>;
  collisions: string[][];
  stats: Record<string, unknown>;
}

/** Running version + known update state (GET /api/update). */
export interface UpdateInfo {
  ok: boolean;
  currentCommit: string;
  subject?: string;
  commitDate?: string;
  updateAvailable: boolean;
  behindBy: number;
  incomingCommits: string[];
}

export interface TelemetryData {
  cpuPercent: number;
  ramPercent: number;
  ramUsedGB: number;
  ramTotalGB: number;
  batteryPercent: number | null;
  powerPlugged: boolean | null;
  screenWidth: number;
  screenHeight: number;
  activeWindow: string;
}

export interface MemoryItem {
  id: number;
  category: string;
  content: string;
  tags: string;
  importance: number;
  created_at: number;
  score?: number;
}

export interface CronJobItem {
  id: number;
  title: string;
  instruction: string;
  schedule_type: string;
  schedule_value: string;
  enabled: number;
  auto_execute: number;
  action_type: string;
  action_target: string;
  // Run 90 — edit form fields (Run 80 active hours, Run 82 timezone,
  // Run 84 stagger). GET /api/cron already returns the raw columns;
  // the type just did not declare them yet.
  active_hours?: string | null;
  timezone?: string | null;
  stagger_ms?: number | null;
  // Run 105 — run budget (OpenClaw cron maxRuns): null = unlimited;
  // run_count is how many fires the job already spent (scheduled +
  // manual). GET /api/cron already returns the raw columns; the type
  // just did not declare them yet.
  max_runs?: number | null;
  run_count: number;
  next_run_at: number;
  nextRunFormatted: string;
  lastOutcome?: string | null;
}

// Run 91 — queued manual run record (OpenClaw enqueueRun /
// waitForManualRun): POST /api/cron/<id>/run returns { enqueued,
// runId } at once, and GET /api/cron/runs/<runId> returns this.
// `result` is the Run 89 run-result shape (ok/ran/reason/jobId) and
// is null until the run settles; it never carries instruction text.
export interface CronRunRecord {
  runId: string;
  jobId: number;
  status: "queued" | "running" | "done";
  result: { ok: boolean; ran?: boolean; reason?: string; jobId?: number } | null;
  createdAtMs: number;
  finishedAtMs: number | null;
  // Run 94 — live queue position while the run is still waiting
  // (OpenClaw exposes none): 1-based among the job's waiting
  // runs, runsAhead counts the runs that must fire first, and
  // queuedCount is how many runs of the job are waiting in total.
  // A settled record has queuePosition null and the counts 0.
  queuePosition: number | null;
  runsAhead: number;
  queuedCount: number;
}

// Run 94 — per-job manual-run queue state (GET /api/cron/<id>/queue):
// the firing run, if any, plus the waiting runs in firing order.
export interface CronManualQueue {
  jobId: number;
  runningRunId: string | null;
  queued: Array<{
    runId: string;
    queuePosition: number;
    runsAhead: number;
    createdAtMs: number;
  }>;
}

export interface EnvSources {
  api_key: boolean;
  inception_api_key: boolean;
  tavily_api_key: boolean;
  openrouter_api_key?: boolean;
  openai_api_key?: boolean;
  opencode_api_key?: boolean;
  custom_provider_api_key?: boolean;
  nvidia_api_key?: boolean;
  cloudflare_api_key?: boolean;
  zai_api_key?: boolean;
}

export interface IntelligenceOverview {
  controls: {
    learningPaused: boolean;
    maxAutonomyLevel: number;
    maxAutonomyLabel: string;
    allowLlmEnrichment: boolean;
    consentTemporalTracking: boolean;
    consentProactiveRecommendations: boolean;
    activeModelVersion: string;
  };
  knowledgeGraph: {
    entities: { id: number; type: string; name: string; description: string; confidence: number; epistemicLevel: string }[];
    relationships: {
      id: number;
      source: { name: string; type: string };
      relation: string;
      target: { name: string; type: string };
      contextScope: string;
      confidence: number;
      epistemicLevel: string;
      version: number;
      evidence: { source?: string; note?: string }[];
    }[];
    totalEntities: number;
    totalRelationships: number;
  };
  temporal: {
    totalObservations: number;
    activeDays: number;
    consistencyScore: number;
    sufficientEvidence: boolean;
    hourlyDistribution: number[];
    topDomains: { domain: string; count: number }[];
    recurringActivities: { subject: string; count: number; medianIntervalHours: number; cadence: string }[];
  };
  behaviourChanges: { id: number; changeType: string; subject: string; summary: string; classification: string; confidence: number; supportCount: number }[];
  goals: { id: number; title: string; horizon: string; project: string; description: string; status: string; progressPct: number; recentProgress: { note: string }[] }[];
  projects?: {
    id: number;
    name: string;
    rootPath: string;
    lastAgent: string;
    lastSessionId: string;
    lastSessionTitle: string;
    lastPrompt: string;
    lastSummary: string;
    openCount: number;
    lastActiveAt: number;
    history: { id: number; agentId: string; sessionId: string; action: string; summary: string; recordedAt: number }[];
  }[];
  codingSessions?: {
    id: number;
    agentId: string;
    sessionKey: string;
    sessionTitle: string;
    workingDir: string;
    lastSummary: string;
    isExternal: boolean;
    lastUsedAt: number;
  }[];
  recommendations: { id: number; category: string; title: string; rationale: string; score: number; confidence: number; autonomyLabel: string; status: string }[];
  causalHypotheses: { id: number; phenomenon: string; proposedCause: string; counterfactual: string; relationshipNature: string; confidence: number; supportingEvidence: string[]; contradictingEvidence: string[] }[];
  userModel: {
    sections: Record<string, { id: number; key: string; value: string; contextScope: string; epistemicLevel: string; confidence: number; evidence: { source?: string; note?: string }[] }[]>;
    totalEntries: number;
  };
  quality: {
    calibration: { evaluatedCount: number; accuracy: number | null; brierScore: number | null; driftDetected: boolean };
    recommendationUsefulness: number | null;
    learningFailures: number;
    preferenceConflictsResolved: number;
    avgProcessingLatencyMs: number;
    recentLearningBatches: { batch_id: string; source: string; summary: string; status: string; latency_ms: number }[];
  };
}

export interface GoalPlanMove {
  from: string;
  to: string;
  category?: string;
  reason?: string;
}

// One multi-step goal plan (Run 26 start, Run 27 approval gate, Run 28
// dashboard panel, Run 29 result summary). The list endpoint strips the
// full `report` — the panel shows status + move lists, plus the compact
// `resultSummary` for finished non-organise plans (research/summarise/
// compare text, write/download file info). Organise plans have no summary —
// their move list is the summary.
export interface GoalPlanResultSummary {
  kind: "research" | "summary" | "compare" | "file" | "download";
  text: string;
  detail?: string;
}

// Run 30: the full planner report behind one goal plan — fetched per plan
// via GET /api/intelligence/plan_goal?id=... (the list endpoint strips it,
// Run 28). Step `result` is whatever the step handler returned (a dict with
// `summary`/`facts`/`path`/..., or a plain value); the panel renders it
// readably and never assumes a shape.
export interface GoalPlanStepRecord {
  name: string;
  status: string;
  attempts?: number;
  provider?: string | null;
  confidence?: number | null;
  escalateBelow?: number | null;
  latencyMs?: number;
  error?: string | null;
  usedAlternative?: string | null;
  result?: unknown;
}

export interface GoalPlanReport {
  ok?: boolean;
  status?: string;
  plan?: string;
  steps?: GoalPlanStepRecord[];
  results?: Record<string, unknown>;
  replans?: { step?: string; action?: string; attempt?: number; error?: string }[];
  minConfidence?: number | null;
  meanConfidence?: number | null;
  lowConfidenceSteps?: string[];
  latencyMs?: number;
  error?: string | null;
  decomposition?: { source?: string; confidence?: number | null };
}

// Run 31: live step progress for a running goal plan — the list
// endpoint carries it (small, unlike the full report), so the panel can
// show each step flipping pending → running → ok/failed without polling.
// `progress` is null until the planner's first event (a goal that fails
// decomposition has no steps to show).
export interface GoalPlanProgressStep {
  name: string;
  status: string;
  attempts?: number;
  confidence?: number | null;
  // Run 32: per-step latency in ms — the same number the finished report
  // stores; null while the step is pending/running, 0 for a step that
  // never ran.
  latencyMs?: number | null;
  // Run 33: wall-clock start (epoch ms) of the currently running
  // attempt — the panel ticks the live elapsed time from it; null while
  // the step is pending, and cleared once it finishes (latencyMs then
  // carries the time).
  startedAtMs?: number | null;
  usedAlternative?: string;
}

export interface GoalPlanProgress {
  total: number;
  currentIndex?: number | null;
  currentStep?: string | null;
  steps: GoalPlanProgressStep[];
}

export interface GoalPlan {
  id: string;
  goal: string;
  status: string;
  decision?: string;
  error?: string | null;
  startedAt: number;
  progress?: GoalPlanProgress | null;
  resultSummary?: GoalPlanResultSummary;
  pendingMoves?: GoalPlanMove[];
  pendingTarget?: string;
  appliedMoves?: GoalPlanMove[];
  skippedMoves?: GoalPlanMove[];
}

/** Blind save-password prompt from a browser sign-in. Never carries the
 * password or the full username — domain + masked login id only. */
export interface VaultSavePrompt {
  promptId: string;
  domain: string;
  siteUrl: string;
  usernameMasked: string;
  isUpdate: boolean;
  expiresInSec: number;
  receivedAt: number;
}

export interface VaultEntryMeta {
  id: number;
  label: string;
  siteUrl: string;
  domain: string;
  hasUsername: boolean;
  hasEmail: boolean;
  hasPassword: boolean;
  lastUsedAt?: number | null;
  updatedAt?: number;
}

export interface MemoryFilesOverview {
  ok?: boolean;
  paths: {
    soul: string;
    identity: string;
    memory: string;
  };
  soul: string;
  identity: string;
  memory: string;
  estTokens: number;
  pendingTurns: number;
  stats?: {
    lastConsolidatedAt?: number;
    lastReason?: string;
    digestsCount?: number;
    factsUpdated?: number;
    [key: string]: unknown;
  };
}

export interface SnapshotPayload {
  audioOwner?: string | null;
  tasks: TaskRun[];
  state: AgentState;
  status: string;
  muted: boolean;
  liveConnected: boolean;
  wsPort: number;
  settings: PcSettings;
  localSpeakerActive?: boolean;
  localMicActive?: boolean;
  pcWakeActive?: boolean;
  wakeArmed?: boolean;
  envSources?: EnvSources;
  availableVoices: string[];
  languageModes: string[];
  discoveredModels: string[];
  discoveredInceptionModels: string[];
  audioDevices?: AudioDevicesCatalog;
  chromeProfiles?: ChromeProfileInfo[];
  activeChromeProfile?: string;
  mainChromeProfile?: string;
  browserDashboardUrl?: string;
  agentBrowserAvailable?: boolean;
  wakeAvailable?: boolean;
  cdpChromeConnected?: boolean;
  realChromeSyncEnabled?: boolean;
  workspaceRoot?: string;
  pcAgents?: PcAgentInfo[];
  vaultEntries?: VaultEntryMeta[];
  agentLink?: AgentLinkStatus;
  intelligenceOverview?: IntelligenceOverview;
  multiAgent?: MultiAgentOverview;
  mcpServers?: McpServersOverview;
  macros?: MacrosOverview;
  ragStatus?: RagStatus;
  telegramStatus?: TelegramStatus;
  desktopHud?: DesktopHudStatus;
  extensionBridge?: ExtensionBridgeStatus;
  memoryFiles?: MemoryFilesOverview;
  providerStatus?: ProviderModelsStatus;
  activeInput?: string;
  activeOutput?: string;
  logs: LogEntry[];
  commands?: CommandEntry[];
  textSession?: { sessionId: string; messages: number };
  telemetry: TelemetryData;
  memories: MemoryItem[];
  cronJobs: CronJobItem[];
}

export interface ToastItem {
  id: number;
  level: "info" | "warn" | "error";
  message: string;
}
export interface ExtensionBridgeStatus {
  connected: boolean;
  version?: string;
  controlledCount?: number;
  activeTabId?: number | null;
  extensionPath?: string;
  lastSeenAt?: number | null;
}

export interface ExecutionSnapshot {
  enabled: boolean;
  error?: string;
  free_only: boolean;
  limits?: {agents: number; tasks: number};
  runs: {
    request_id: string; objective: string; status: string; created_at: number; ended_at: number | null;
    paused: boolean; error: string; decision: {execution_mode?: string; routing_reason?: string};
    resource_usage: {calls: number; reported_tokens: number; unmetered_calls: number};
    tasks: {task_id: string; assigned_agent: string; objective: string; assigned_model: string; used_model?: string; current_model?: string;
      status: string; tool: string; input: {name?: string; text?: string; from_task?: string}; dependencies: string[]; output: string;
      error: string; verification?: string; started_at: number | null; ended_at: number | null}[];
  }[];
}
