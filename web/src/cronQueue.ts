// Run 95 — per-job manual-run queue badges (OpenClaw has no such
// read at all: its queuedManualRuns map is keyed by run id with no
// per-job view and no queue position — see Run 94. Elora goes beyond
// it: the dashboard polls the queue and shows a waiting-runs badge
// on every card, so a run enqueued by the agent tool — not just the
// dashboard's own Run-now — is visible. Run 96 made the poll one
// batched GET /api/cron/queues for every job instead of one GET per
// job per sweep.)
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

// One line for a job card, or null when the job has nothing waiting.
// A firing run alone (runningRunId set, queued empty) shows nothing:
// the card's Run-now button already spins for the dashboard's own
// run, and "waiting" is the queue's whole point.
export function queueBadgeText(queue: CronManualQueue | undefined): string | null {
  const waiting = queue?.queued.length ?? 0;
  if (waiting === 0) return null;
  return `Queued · ${waiting} run${waiting === 1 ? "" : "s"} waiting`;
}

export interface QueueSweepResult {
  id: number;
  // The fresh queue for this job, or null when the sweep found
  // nothing waiting, or undefined when this job's fetch failed.
  queue: CronManualQueue | null | undefined;
}

// Merge one poll sweep into the previous badge map:
// - fresh non-empty queue replaces the old badge;
// - fresh empty queue drops the badge (the runs fired);
// - a failed fetch keeps the previous badge — a transient network
//   blip must not flicker a real queue off the card;
// - a job that left the list drops its badge (it is not in the
//   sweep at all, so it never reaches `next`).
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
