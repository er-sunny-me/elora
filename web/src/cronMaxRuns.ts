// Run 105 — maxRuns helpers for the cron create/edit forms (OpenClaw
// cron `maxRuns`, Run 105 ported the engine + endpoints — a job fires
// at most this many times, then disables itself).
//
// OpenClaw's own semantics, from the local clone
// (`~/workspace/agent-refs/openclaw`, MIT-licensed):
// `src/cron/plugin-command-schedule.ts` — the schedule schema is
// `maxRuns: z.number().int().min(1).max(100)`, the stored job keeps a
// run counter, and the launch gate refuses with "maxRuns exhausted"
// once the count reaches the budget, retiring the job (disabled, no
// next run). Elora's backend mirrors this in
// `src/memory/cron_max_runs.py` (`normalize_max_runs`, 1–100) and
// generalizes it from plugin command schedules to every cron job.
// This module is the dashboard half of the same contract: a plain
// whole number the user types, 1–100, blank = unlimited.
//
// This module is pure (no React, no DOM) so the parse/format rules
// can be unit-tested with plain node; the component only wires the
// input around them (same pattern as `cronStagger.ts`, Run 100).

// OpenClaw's budget range (`plugin-command-schedule.ts`): a job may
// run at least once and at most 100 times on one budget.
export const MIN_RUNS = 1;
export const MAX_RUNS = 100;

// One line for a job card, only when a budget is set: "Runs 2/5"
// while it still has runs left, "Completed · 5/5 runs" once the
// budget is spent (the job is disabled by then — the line says why
// it stopped, not just that it is paused).
export function formatMaxRunsLabel(
  maxRuns: number | null | undefined,
  runCount: number | null | undefined,
): string {
  const spent = runCount ?? 0;
  if (maxRuns === null || maxRuns === undefined) {
    return `Runs ${spent}`;
  }
  if (spent >= maxRuns) {
    return `Completed · ${spent}/${maxRuns} runs`;
  }
  return `Runs ${spent}/${maxRuns}`;
}

// The edit input is prefilled from the stored budget: blank means
// "unlimited", otherwise the whole number. Compared as a string on
// save, so an untouched field never rewrites the stored value.
export function maxRunsInputValue(maxRuns: number | null | undefined): string {
  if (maxRuns === null || maxRuns === undefined) {
    return "";
  }
  return String(maxRuns);
}

// Parse what the user typed in the edit form's max-runs input.
// Blank -> null ("clear to unlimited", the backend's PUT null); a
// plain whole number, 1 to 100, -> that budget. Anything else is
// refused with a message the toast can show as-is — the save never
// sends a value the backend would reject, so a bad budget can never
// fail the whole patch.
export function parseMaxRuns(
  text: string,
): { ok: true; maxRuns: number | null } | { ok: false; error: string } {
  const trimmed = text.trim();
  if (trimmed === "") {
    return { ok: true, maxRuns: null };
  }
  // Plain digits only: no sign, no decimal, no exponent ("1e2"), no
  // unit suffix ("5x") — Number() would accept some of those and
  // silently change the meaning.
  if (!/^\d+$/.test(trimmed)) {
    return {
      ok: false,
      error: "Max runs must be a whole number from 1 to 100 (blank = unlimited).",
    };
  }
  const runs = Number(trimmed);
  if (!Number.isSafeInteger(runs) || runs < MIN_RUNS || runs > MAX_RUNS) {
    return {
      ok: false,
      error: "Max runs must be a whole number from 1 to 100 (blank = unlimited).",
    };
  }
  return { ok: true, maxRuns: runs };
}

// Parse the create form's max-runs input into the payload field.
// Same rules as parseMaxRuns, but blank means "omit the key" (a new
// job has nothing to clear — the backend default, unlimited,
// applies), while an explicit value is sent. The component spreads
// the returned field only when present, so a blank create input
// never sends maxRuns at all.
export function createMaxRuns(
  text: string,
): { ok: true; maxRuns?: number } | { ok: false; error: string } {
  const parsed = parseMaxRuns(text);
  if (!parsed.ok) {
    return parsed;
  }
  if (parsed.maxRuns === null) {
    return { ok: true };
  }
  return { ok: true, maxRuns: parsed.maxRuns };
}
