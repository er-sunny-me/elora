// Run 100 — stagger field helpers for the cron edit form (OpenClaw
// cron `staggerMs`, Run 84 ported the engine, Run 88 the update
// endpoint, Run 90 the edit UI — but the edit form never had a
// stagger field, so a top-of-hour job's window could only be changed
// by delete + recreate; limitation (43)).
//
// OpenClaw's own semantics, from the local clone
// (`~/workspace/agent-refs/openclaw`, MIT-licensed):
// `src/cron/stagger.ts` — `normalizeCronStaggerMs` preserves 0 as
// "run exactly on schedule", floors negatives to 0, and rejects
// non-numeric values; `DEFAULT_TOP_OF_HOUR_STAGGER_MS` is 5 minutes;
// `resolveCronStaggerMs` prefers an explicit value over the default.
// Elora's backend mirrors this in `src/memory/cron_stagger.py`
// (`normalize_stagger_ms`, default 5 min) plus Elora's own guard:
// a window over 1 hour is refused as a probable seconds-vs-ms
// mistake (`MAX_STAGGER_MS`). This module is the dashboard half of
// the same contract, in minutes because a human types "5", not
// "300000" — the API client still sends milliseconds.
//
// This module is pure (no React, no DOM) so the parse/format rules
// can be unit-tested with plain node; the component only wires the
// input around them (same pattern as `cronQueue.ts`, Run 95).

// The default anti-thundering-herd window, in minutes —
// OpenClaw's DEFAULT_TOP_OF_HOUR_STAGGER_MS (5 * 60 * 1000).
export const DEFAULT_STAGGER_MINUTES = 5;

// A stagger window is meant to spread jobs across minutes, not
// hours — matches the backend's MAX_STAGGER_MS of 1 hour
// (`src/memory/cron_stagger.py`).
export const MAX_STAGGER_MINUTES = 60;

const MS_PER_MINUTE = 60 * 1000;

// One line for a job card, or the placeholder text for the edit
// input. `null`/`undefined` means "no explicit stagger" — the
// default window applies to top-of-hour schedules (Run 84).
export function formatStaggerLabel(staggerMs: number | null | undefined): string {
  if (staggerMs === null || staggerMs === undefined) {
    return `default (${DEFAULT_STAGGER_MINUTES} min)`;
  }
  if (staggerMs === 0) {
    return "exact";
  }
  return `${formatMinutes(staggerMs / MS_PER_MINUTE)} min`;
}

// The edit input is prefilled from the stored value: blank means
// "default", "0" means exact, otherwise the window in minutes.
// Minutes print with at most 2 decimals, trailing zeros trimmed
// ("5", "1.5", "0.5") — a stored value finer than a hundredth of a
// minute rounds for display only; the save path compares the input
// string against this prefill, so an untouched field never rewrites
// the stored value.
export function staggerInputValue(staggerMs: number | null | undefined): string {
  if (staggerMs === null || staggerMs === undefined) {
    return "";
  }
  if (staggerMs === 0) {
    return "0";
  }
  return formatMinutes(staggerMs / MS_PER_MINUTE);
}

function formatMinutes(minutes: number): string {
  // toFixed(2) then strip trailing zeros: 5 -> "5", 1.5 -> "1.5",
  // 0.0166… -> "0.02". Never exponential, never "-0".
  const rounded = Math.round(minutes * 100) / 100;
  return String(rounded);
}

// Parse what the user typed in the edit form's stagger input.
// Blank -> null ("clear to default", the backend's PUT null); a
// plain non-negative number of minutes, 0 to 60, -> milliseconds
// (floored, so "2.5" is 150000ms exactly like the backend's float
// handling). Anything else is refused with a message the toast can
// show as-is — the save never sends a value the backend would
// reject, so a bad stagger can never fail the whole patch.
export function parseStaggerMinutes(
  text: string,
): { ok: true; staggerMs: number | null } | { ok: false; error: string } {
  const trimmed = text.trim();
  if (trimmed === "") {
    return { ok: true, staggerMs: null };
  }
  // Plain decimal only: no hex ("0x10"), no exponent ("1e3"), no
  // sign, no unit suffix ("5min") — Number() would accept the first
  // three and silently change the meaning.
  if (!/^(?:\d+(?:\.\d*)?|\.\d+)$/.test(trimmed)) {
    return {
      ok: false,
      error: "Stagger must be a number of minutes from 0 to 60 (blank = default).",
    };
  }
  const minutes = Number(trimmed);
  if (!Number.isFinite(minutes) || minutes < 0 || minutes > MAX_STAGGER_MINUTES) {
    return {
      ok: false,
      error: "Stagger must be a number of minutes from 0 to 60 (blank = default).",
    };
  }
  return { ok: true, staggerMs: Math.floor(minutes * MS_PER_MINUTE) };
}

// Parse the create form's stagger input into the payload field.
// Same rules as parseStaggerMinutes, but blank means "omit the key"
// (a new job has nothing to clear — the backend default applies),
// while an explicit value, including 0 = exact, is sent. The
// component spreads the returned field only when present, so a
// blank create input never sends staggerMs at all.
export function createStaggerMs(
  text: string,
): { ok: true; staggerMs?: number } | { ok: false; error: string } {
  const parsed = parseStaggerMinutes(text);
  if (!parsed.ok) {
    return parsed;
  }
  if (parsed.staggerMs === null) {
    return { ok: true };
  }
  return { ok: true, staggerMs: parsed.staggerMs };
}
