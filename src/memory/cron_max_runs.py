"""Cron job run budget — ``maxRuns`` (Run 105, OpenClaw ``maxRuns``).

OpenClaw's plugin command schedules carry a run budget in
``src/cron/plugin-command-schedule.ts`` (local clone
``~/workspace/agent-refs/openclaw``, MIT-licensed): the schedule schema
is ``maxRuns: z.number().int().min(1).max(100)``, the stored job keeps
a counter (``job.state.pluginCommandRuns``), and the launch gate
(``getPluginCommandRunBudgetError``) refuses with ``"cron: plugin
command schedule maxRuns exhausted"`` once ``count >= maxRuns`` — a
terminal schedule is then retired (``retirePluginCommandJob`` disables
it and drops its next run). OpenClaw only offers the budget to plugin
command schedules; Elora generalizes it to every cron job, so any
reminder can be told "run at most N times, then stop by itself" —
the same shape as Elora's one-shot (``once`` = a budget of 1 that the
poll consumes at claim), now with an explicit, user-settable count.

Elora's own semantics, adapted from that contract:

* ``max_runs`` is nullable: ``None`` = unlimited (the old behaviour,
  every pre-existing job stays unlimited). A supplied value must be
  an integer 1–100 — OpenClaw's range, so "remind me 3 times" and
  "run this 100 times" both work and "0 times" / "1000 times" are
  refused at creation instead of building a job that never fires or
  never stops.
* ``run_count`` counts *occurrences fired*, not trigger attempts:
  the run is spent in ``_fire_job`` when the job actually fires —
  the poll claim advances the schedule but spends nothing (Run 106),
  so an occurrence the active-hours gate skips, or one that loses
  the already-running race, never charges the budget. A manual run
  spends one run when ``mark_cron_job_fired`` consumes the job
  before firing. A retry of the same occurrence does not spend
  again — the occurrence was already spent; only its re-attempt runs.
* When the count reaches the budget the job retires in the same atomic
  write as the increment — disabled, like a spent one-shot — so it can
  never fire a (max+1)-th time. A retry of the final occurrence may
  briefly re-enable the job (Run 81: a transient failure re-enables
  for its retry); the retry's success retires it at once (Run 107),
  and a forced run on a spent job is refused by the spend itself, so
  no window is left for a (max+1)-th run.
* Lowering the budget at or below the count already run retires the
  job at update time; raising the budget above the count (or clearing
  it) on an exhausted job resumes it — a paused job is never resumed
  by a budget change, only an exhausted one is.

Nothing here touches the DB or the network, so it is unit-testable
without a store.
"""

from typing import Any, Optional

#: OpenClaw's budget range (``plugin-command-schedule.ts``): a job may
#: run at least once and at most 100 times on one budget.
MIN_RUNS = 1
MAX_RUNS = 100


def normalize_max_runs(raw: Any) -> Optional[int]:
    """Normalize an explicit run budget to an integer in 1–100.

    Accepts an int, a float (floored — ``2.9`` is 2 runs, like the
    stagger normalizer floors), or a numeric string (``"3"``) — the
    dashboard and the agent tool both pass JSON numbers, but a typed
    string is the same intent. Returns ``None`` for anything unusable:
    ``None`` itself (no explicit budget), a blank/non-numeric string,
    a bool, or a value outside 1–100. ``None`` means "unlimited" — the
    caller refuses only when a value *was* supplied but is unusable.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            numeric = int(text)
        except ValueError:
            try:
                numeric = int(float(text))
            except ValueError:
                return None
    elif isinstance(raw, (int, float)):
        numeric = int(raw)
    else:
        return None
    if numeric < MIN_RUNS or numeric > MAX_RUNS:
        return None
    return numeric


def is_exhausted(run_count: Any, max_runs: Any) -> bool:
    """True when a job with a budget has spent it.

    ``max_runs`` of ``None`` is unlimited and never exhausts; a
    non-integer count or budget fails closed to "not exhausted" here —
    the store only ever writes ints, so a bad value means a hand-edited
    row, and the poll's defensive retire handles that case by refusing
    to fire it either way.
    """
    if max_runs is None:
        return False
    if not isinstance(run_count, int) or isinstance(run_count, bool):
        return False
    if not isinstance(max_runs, int) or isinstance(max_runs, bool):
        return False
    return run_count >= max_runs
