// Run 95 — per-job manual-run queue badges (OpenClaw has no such
// read at all: its queuedManualRuns map is keyed by run id with no
// per-job view and no queue position — see Run 94. Elora goes beyond
// it: the dashboard polls the queue and shows a badge on every card
// whose manual runs are firing or waiting, so a run enqueued by the
// agent tool — not just the dashboard's own Run-now — is visible.
// Run 96 made the poll one batched GET /api/cron/queues for every
// job instead of one GET per job per sweep; Run 98 extended the badge
// to a firing run with nothing behind it (before, only waiting runs
// showed — a firing agent-enqueued run was invisible).
//
// This module is pure (no React, no DOM) so the badge text and the
// sweep merge can be unit-tested with plain node; the component only
// wires the polling loop around them.
import type { CronManualQueue } from "./types";

// How often the panel re-reads every job's queue. Five seconds is
// the deliberate trade-off: fast enough that a badge appears while
// the owner is still looking at the card, slow enough that a dozen
// jobs cost one tiny local GET. Run 96 made that one GET batched
// (GET /api/cron/queues) — before it, the same sweep cost one GET
// per job.
export const QUEUE_BADGE_POLL_MS = 5000;

// One line for a job card, or null when the job has nothing going on.
// Waiting runs win: "Queued · N run(s) waiting" — waiting is the
// queue's whole point. A firing run with nothing behind it says
// "Running…" (Run 98 — Run 95 limitation (74)): a run the agent tool
// enqueued was invisible while it fired, because the batched read
// only listed jobs with waiting runs. The dashboard's own firing run
// is the one exception — its Run-now button already spins, so
// `ownRunFiring` hides the badge rather than saying the same thing
// twice (same rule as the queue note winning over the badge).
export function queueBadgeText(queue: CronManualQueue | undefined, ownRunFiring = false): string | null {
  const waiting = queue?.queued.length ?? 0;
  if (waiting > 0) {
    return `Queued · ${waiting} run${waiting === 1 ? "" : "s"} waiting`;
  }
  if (queue?.runningRunId && !ownRunFiring) {
    return "Running…";
  }
  return null;
}

export interface QueueSweepResult {
  id: number;
  // The fresh queue for this job, or null when the sweep found
  // nothing waiting, or undefined when this job's fetch failed.
  queue: CronManualQueue | null | undefined;
}

// Merge one poll sweep into the previous badge map:
// - a fresh queue (waiting runs, a firing run, or both) replaces
//   the old badge;
// - a job missing from the sweep drops its badge (its runs fired,
//   or the job left the list — it is not in the sweep at all, so it
//   never reaches `next`);
// - a failed fetch keeps the previous badge — a transient network
//   blip must not flicker a real queue off the card.
export function mergeQueueBadges(
  prev: Record<number, CronManualQueue>,
  results: QueueSweepResult[],
): Record<number, CronManualQueue> {
  const next: Record<number, CronManualQueue> = {};
  for (const { id, queue } of results) {
    if (queue === undefined) {
      if (prev[id]) next[id] = prev[id];
    } else if (queue !== null) {
      next[id] = queue;
    }
  }
  return next;
}
