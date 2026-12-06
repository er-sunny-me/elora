"""Lifecycle hooks (Run 71, NEW MANDATE #2 — OpenClaw internal hooks).

OpenClaw's hooks system, in Elora's own Python: HOOK.md + hook.py folders
discovered under ordered roots, family listeners first then exact
listeners in registration order, a throwing handler caught + logged
with later handlers still running, workspace hooks needing explicit
opt-in, and the eligible / enabled / loaded split. The backend wires
five events (``session:start`` / ``session:end`` / ``message:received`` /
``message:replied`` / ``wake:detected``) — this file tests the registry
pure and the wiring through a real backend on the same fake-``sounddevice``
harness as tests/test_pc_mic_wake.py (same setUpModule/tearDownModule
eviction pattern, same env-override block + session-thread join in
tearDown so no stray thread ever runs a real Gemini session).
"""
import json
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from src.intelligence.hooks import HookRegistry, _pattern_matches


# ---------------------------------------------------------------------------
# helpers: tiny hook folders in a temp dir
# ---------------------------------------------------------------------------


def _write_hook(folder, name, events, body_extra="", hook_py=None, enabled=None):
    folder.mkdir(parents=True, exist_ok=True)
    lines = ["---"]
    if name is not None:
        lines.append(f"name: {name}")
    lines.append("description: test hook")
    if events is not None:
        # Flow list by default; test_block_sequence_events_loads below
        # writes the block form by hand (Run 79: parser supports both).
        lines.append("events: [" + ", ".join(events) + "]")
    if enabled is not None:
        lines.append(f"enabled: {'true' if enabled else 'false'}")
    if body_extra:
        lines.append(body_extra)
    lines.append("---")
    lines.append("")
    lines.append("# test hook")
    (folder / "HOOK.md").write_text("\n".join(lines), encoding="utf-8")
    if hook_py is not None:
        (folder / "hook.py").write_text(hook_py, encoding="utf-8")


def _recorder(calls, name):
    def handle(event, payload):
        calls.append((name, event, dict(payload)))
        return {"seen": name}

    return handle


class TestPatternMatching(unittest.TestCase):
    def test_exact_family_and_star(self):
        self.assertTrue(_pattern_matches("session:start", "session:start"))
        self.assertFalse(_pattern_matches("session:start", "session:end"))
        self.assertTrue(_pattern_matches("session:*", "session:start"))
        self.assertTrue(_pattern_matches("session:*", "session:end"))
        self.assertFalse(_pattern_matches("session:*", "message:received"))
        self.assertTrue(_pattern_matches("*", "wake:detected"))
        self.assertFalse(_pattern_matches("message:*", "session:start"))


class TestRegistryDispatch(unittest.TestCase):
    def setUp(self):
        self.reg = HookRegistry(dirs=[])
        self.calls = []

    def test_family_before_exact_registration_order_inside_groups(self):
        order = []
        self.reg.register("exact-a", ["session:start"], lambda e, p: order.append("exact-a"))
        self.reg.register("fam-a", ["session:*"], lambda e, p: order.append("fam-a"))
        self.reg.register("exact-b", ["session:start"], lambda e, p: order.append("exact-b"))
        self.reg.register("fam-b", ["session:*"], lambda e, p: order.append("fam-b"))
        res = self.reg.dispatch("session:start", {})
        self.assertEqual(order, ["fam-a", "fam-b", "exact-a", "exact-b"])
        self.assertEqual(res["handled"], 4)
        self.assertTrue(all(r["ok"] for r in res["results"]))

    def test_hook_matching_both_runs_once_in_family_group(self):
        order = []
        self.reg.register("both", ["session:*", "session:start"], lambda e, p: order.append("both"))
        self.reg.register("exact", ["session:start"], lambda e, p: order.append("exact"))
        self.reg.dispatch("session:start", {})
        self.assertEqual(order, ["both", "exact"])

    def test_throwing_handler_does_not_stop_later_ones(self):
        def boom(event, payload):
            raise RuntimeError("hook blew up")

        self.reg.register("boom", ["session:start"], boom)
        self.reg.register("after", ["session:start"], _recorder(self.calls, "after"))
        res = self.reg.dispatch("session:start", {"x": 1})
        self.assertEqual(res["handled"], 2)
        self.assertFalse(res["results"][0]["ok"])
        self.assertIn("RuntimeError", res["results"][0]["error"])
        self.assertTrue(res["results"][1]["ok"])
        self.assertEqual(self.calls, [("after", "session:start", {"x": 1})])
        self.assertEqual(self.reg.stats["handlerErrors"], 1)

    def test_each_handler_gets_its_own_payload_copy(self):
        def mutator(event, payload):
            payload["mutated"] = True

        seen = []
        self.reg.register("mut", ["session:start"], mutator)
        self.reg.register("see", ["session:start"], lambda e, p: seen.append(dict(p)))
        self.reg.dispatch("session:start", {"x": 1})
        self.assertEqual(seen, [{"x": 1}])

    def test_disabled_hook_never_runs_but_stays_listed(self):
        self.reg.register("off", ["session:start"], _recorder(self.calls, "off"))
        self.assertTrue(self.reg.disable("off"))
        self.assertEqual(self.reg.dispatch("session:start", {})["handled"], 0)
        self.assertEqual([h["name"] for h in self.reg.list()], ["off"])
        self.assertEqual(self.reg.list(include_disabled=False), [])
        self.assertTrue(self.reg.enable("off"))
        self.reg.dispatch("session:start", {})
        self.assertEqual(len(self.calls), 1)

    def test_enable_disable_unknown_returns_false(self):
        self.assertFalse(self.reg.enable("nope"))
        self.assertFalse(self.reg.disable("nope"))
        self.assertFalse(self.reg.unregister("nope"))

    def test_unknown_event_dispatches_to_nobody(self):
        self.reg.register("s", ["session:start"], _recorder(self.calls, "s"))
        res = self.reg.dispatch("message:received", {})
        self.assertEqual(res["handled"], 0)
        self.assertEqual(self.calls, [])

    def test_dispatch_rejects_empty_event_and_non_dict_payload(self):
        with self.assertRaises(ValueError):
            self.reg.dispatch("", {})
        with self.assertRaises(ValueError):
            self.reg.dispatch("session:start", payload="not-a-dict")

    def test_three_arg_handler_gets_context_with_log_dir(self):
        seen = {}

        def handle(event, payload, context):
            seen.update(context)
            return {"ok": True}

        reg = HookRegistry(dirs=[], log_dir="/tmp/elora-hooks-test")
        reg.register("ctx", ["session:start"], handle)
        reg.dispatch("session:start", {})
        self.assertEqual(seen.get("log_dir"), "/tmp/elora-hooks-test")

    def test_register_validates_name_events_and_arity(self):
        with self.assertRaises(ValueError):
            self.reg.register("Bad Name", ["session:start"], lambda e, p: None)
        with self.assertRaises(ValueError):
            self.reg.register("ok-name", ["not-an-event"], lambda e, p: None)
        with self.assertRaises(ValueError):
            self.reg.register("ok-name", ["session:*", "session:*"], lambda e, p: None)
        with self.assertRaises(ValueError):
            self.reg.register("ok-name", ["session:start"], lambda e: None)
        with self.assertRaises(ValueError):
            self.reg.register("ok-name", ["session:start"], "not-callable")

    def test_star_pattern_matches_everything(self):
        self.reg.register("all", ["*"], _recorder(self.calls, "all"))
        self.reg.dispatch("wake:detected", {})
        self.reg.dispatch("session:end", {})
        self.assertEqual(len(self.calls), 2)


class TestAsyncDispatch(unittest.TestCase):
    """Bounded fire-and-forget dispatch (Run 74 — OpenClaw's
    ``fire-and-forget.ts``: bounded concurrency, bounded queue, and a
    timeout that only logs)."""

    def setUp(self):
        self.reg = HookRegistry(dirs=[])
        self.calls = []

    def tearDown(self):
        # Never leave a worker thread running a test hook after the
        # test ends — drain first so a slow hook cannot leak into the
        # next test.
        self.reg.wait_async(timeout=5)

    def test_dispatch_async_returns_without_waiting_for_slow_hook(self):
        started = threading.Event()
        finished = threading.Event()

        def slow(event, payload):
            started.set()
            time.sleep(0.6)
            finished.set()

        self.reg.register("slow", ["session:start"], slow)
        t0 = time.monotonic()
        res = self.reg.dispatch_async("session:start", {})
        elapsed = time.monotonic() - t0
        self.assertEqual(res, {"event": "session:start", "queued": 1, "dropped": 0, "accepted": True})
        # The call returned while the handler was still sleeping.
        self.assertLess(elapsed, 0.3, f"dispatch_async blocked for {elapsed:.2f}s")
        self.assertTrue(started.wait(timeout=3))
        self.assertFalse(finished.is_set())
        self.assertTrue(self.reg.wait_async(timeout=3))
        self.assertTrue(finished.is_set())

    def test_family_runs_before_exact_with_one_worker(self):
        order = []
        reg = HookRegistry(dirs=[], max_async_concurrency=1)
        reg.register("exact-a", ["session:start"], lambda e, p: order.append("exact-a"))
        reg.register("fam-a", ["session:*"], lambda e, p: order.append("fam-a"))
        reg.register("exact-b", ["session:start"], lambda e, p: order.append("exact-b"))
        res = reg.dispatch_async("session:start", {})
        self.assertEqual(res["queued"], 3)
        self.assertTrue(reg.wait_async(timeout=3))
        self.assertEqual(order, ["fam-a", "exact-a", "exact-b"])

    def test_throwing_handler_does_not_stop_later_handlers(self):
        def boom(event, payload):
            raise RuntimeError("hook blew up")

        self.reg.register("boom", ["session:start"], boom)
        self.reg.register("rec", ["session:start"], _recorder(self.calls, "rec"))
        res = self.reg.dispatch_async("session:start", {})
        self.assertEqual(res["queued"], 2)
        self.assertTrue(self.reg.wait_async(timeout=3))
        self.assertEqual(self.calls, [("rec", "session:start", {})])
        self.assertEqual(self.reg.stats["asyncHandlerErrors"], 1)

    def test_timeout_is_informational_and_handler_still_finishes(self):
        finished = threading.Event()

        def slow(event, payload):
            time.sleep(0.5)
            finished.set()

        self.reg.register("slow", ["session:start"], slow)
        with self.assertLogs("src.intelligence.hooks", level="WARNING") as logs:
            self.reg.dispatch_async("session:start", {}, timeout_ms=100)
            self.assertTrue(self.reg.wait_async(timeout=3))
        self.assertTrue(finished.is_set())
        joined = "\n".join(logs.output)
        self.assertIn("timed out after 100ms", joined)
        # No double report: the handler finished cleanly, so no
        # "failed on event" line follows the timeout.
        self.assertNotIn("failed on event", joined)
        self.assertEqual(self.reg.stats["asyncTimeouts"], 1)

    def test_timeout_then_raise_logs_only_the_timeout(self):
        def slow_boom(event, payload):
            time.sleep(0.4)
            raise RuntimeError("late failure")

        self.reg.register("slow-boom", ["session:start"], slow_boom)
        with self.assertLogs("src.intelligence.hooks", level="WARNING") as logs:
            self.reg.dispatch_async("session:start", {}, timeout_ms=100)
            self.assertTrue(self.reg.wait_async(timeout=3))
        joined = "\n".join(logs.output)
        self.assertIn("timed out after 100ms", joined)
        self.assertNotIn("failed on event", joined)
        self.assertEqual(self.reg.stats["asyncTimeouts"], 1)
        self.assertEqual(self.reg.stats["asyncHandlerErrors"], 1)

    def test_queue_full_drops_instead_of_blocking(self):
        reg = HookRegistry(dirs=[], max_async_concurrency=1, max_async_queue=1)
        started = threading.Event()
        release = threading.Event()

        def blocker(event, payload):
            started.set()
            release.wait(timeout=5)

        # The blocker runs on its own event so the queue is empty when
        # the three session hooks are dispatched into it.
        reg.register("blocker", ["wake:detected"], blocker)
        reg.register("first", ["session:start"], _recorder(self.calls, "first"))
        reg.register("second", ["session:start"], _recorder(self.calls, "second"))
        reg.register("third", ["session:start"], _recorder(self.calls, "third"))
        res = reg.dispatch_async("wake:detected", {})
        self.assertEqual(res["queued"], 1)
        self.assertTrue(started.wait(timeout=3))
        # One worker is busy, one slot is queued: the other two drop.
        res = reg.dispatch_async("session:start", {})
        self.assertEqual(res, {"event": "session:start", "queued": 1, "dropped": 2, "accepted": False})
        self.assertEqual(reg.stats["asyncDropped"], 2)
        release.set()
        self.assertTrue(reg.wait_async(timeout=3))
        self.assertEqual([c[0] for c in self.calls], ["first"])

    def test_wait_async_false_on_timeout_then_true_after_release(self):
        release = threading.Event()

        def blocker(event, payload):
            release.wait(timeout=5)

        self.reg.register("blocker", ["session:start"], blocker)
        self.reg.dispatch_async("session:start", {})
        self.assertFalse(self.reg.wait_async(timeout=0.1))
        release.set()
        self.assertTrue(self.reg.wait_async(timeout=3))

    def test_dispatch_async_validates_event_and_payload(self):
        with self.assertRaises(ValueError):
            self.reg.dispatch_async("", {})
        with self.assertRaises(ValueError):
            self.reg.dispatch_async("session:start", payload="not-a-dict")

    def test_payload_copy_isolation(self):
        seen = []

        def mutator(event, payload):
            payload["x"] = "rewritten"

        def watcher(event, payload):
            seen.append(dict(payload))

        reg = HookRegistry(dirs=[], max_async_concurrency=1)
        reg.register("mutator", ["session:start"], mutator)
        reg.register("watcher", ["session:start"], watcher)
        reg.dispatch_async("session:start", {"x": "original"})
        self.assertTrue(reg.wait_async(timeout=3))
        self.assertEqual(seen, [{"x": "original"}])

    def test_disabled_and_ineligible_hooks_never_run_async(self):
        self.reg.register("off", ["session:start"], _recorder(self.calls, "off"))
        self.reg.register("gated", ["session:start"], _recorder(self.calls, "gated"))
        self.reg.disable("off")
        self.reg.hooks["gated"].eligible = False
        res = self.reg.dispatch_async("session:start", {})
        self.assertEqual(res["queued"], 0)
        self.assertTrue(self.reg.wait_async(timeout=3))
        self.assertEqual(self.calls, [])

    def test_no_matching_hooks_returns_empty_accepted(self):
        res = self.reg.dispatch_async("session:start", {})
        self.assertEqual(res, {"event": "session:start", "queued": 0, "dropped": 0, "accepted": True})
        self.assertEqual(self.reg.stats["asyncDispatches"], 1)

    def test_invalid_timeout_falls_back_to_default(self):
        finished = threading.Event()

        def slow(event, payload):
            time.sleep(0.3)
            finished.set()

        self.reg.register("slow", ["session:start"], slow)
        # Zero, negative, non-int and oversized timeouts all fall back
        # to the registry default (2000ms) — no timeout fires, no raise.
        for bad in (0, -5, "fast", 2**40):
            res = self.reg.dispatch_async("session:start", {}, timeout_ms=bad)
            self.assertEqual(res["queued"], 1)
        self.assertTrue(self.reg.wait_async(timeout=3))
        self.assertTrue(finished.is_set())
        self.assertEqual(self.reg.stats["asyncTimeouts"], 0)

    def test_stats_track_async_work(self):
        self.reg.register("rec", ["session:start"], _recorder(self.calls, "rec"))
        self.reg.dispatch_async("session:start", {})
        self.reg.dispatch_async("wake:detected", {})
        self.assertTrue(self.reg.wait_async(timeout=3))
        stats = self.reg.get_stats()
        self.assertEqual(stats["asyncDispatches"], 2)
        self.assertEqual(stats["asyncQueued"], 1)
        self.assertEqual(stats["asyncDropped"], 0)
        self.assertEqual(stats["asyncTimeouts"], 0)
        self.assertEqual(stats["asyncHandlerErrors"], 0)

    def test_constructor_bounds_fall_back_to_defaults(self):
        reg = HookRegistry(
            dirs=[], max_async_concurrency=0, max_async_queue=-1, async_timeout_ms="x"
        )
        self.assertEqual(reg.max_async_concurrency, 16)
        self.assertEqual(reg.max_async_queue, 256)
        self.assertEqual(reg.async_timeout_ms, 2000)

    def test_wait_async_true_with_no_jobs(self):
        self.assertTrue(self.reg.wait_async(timeout=1))


class TestRegistryDiscovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.reg = HookRegistry(dirs=[str(self.root)])

    def tearDown(self):
        self.tmp.cleanup()

    def _discover(self):
        # The tmp root is a *workspace* root, so its hooks need explicit
        # opt-in (the OpenClaw rule) — opt in every hook this test wrote.
        # test_workspace_hook_needs_opt_in uses the raw registry instead.
        opted = sorted(
            {p.parent.name for p in self.root.rglob("HOOK.md")})
        self.reg = HookRegistry(dirs=[str(self.root)], workspace_opt_in=opted)
        return self.reg.discover()

    def test_valid_hook_loads_and_dispatches(self):
        _write_hook(
            self.root / "logger-one",
            "logger-one",
            ["session:start"],
            hook_py="def handle(event, payload):\n    return {'logged': event}\n",
        )
        self._discover()
        self.assertEqual(self.reg.errors, {})
        self.assertEqual([h["name"] for h in self.reg.list()], ["logger-one"])
        res = self.reg.dispatch("session:start", {})
        self.assertEqual(res["results"][0]["result"], {"logged": "session:start"})

    def test_block_sequence_events_load_and_dispatch(self):
        # The form real OpenClaw HOOK.md files use — before Run 79 the
        # shared parser rejected the `- ` lines and this hook never loaded.
        folder = self.root / "block-events"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "HOOK.md").write_text(
            "---\nname: block-events\ndescription: test hook\n"
            "events:\n  - session:start\n  - message:replied\n---\n\n# test hook\n",
            encoding="utf-8",
        )
        (folder / "hook.py").write_text(
            "def handle(event, payload):\n    return {'seen': event}\n",
            encoding="utf-8",
        )
        self._discover()
        self.assertEqual(self.reg.errors, {})
        self.assertEqual([h["name"] for h in self.reg.list()], ["block-events"])
        res = self.reg.dispatch("session:start", {})
        self.assertEqual(res["results"][0]["result"], {"seen": "session:start"})
        res = self.reg.dispatch("message:replied", {})
        self.assertEqual(res["results"][0]["result"], {"seen": "message:replied"})

    def test_invalid_frontmatter_skipped_and_keyed_by_dir_name(self):
        (self.root / "bad-one").mkdir()
        (self.root / "bad-one" / "HOOK.md").write_text("no frontmatter here\n", encoding="utf-8")
        (self.root / "bad-one" / "hook.py").write_text("def handle(e, p): pass\n", encoding="utf-8")
        _write_hook(self.root / "good-one", "good-one", ["session:end"],
                    hook_py="def handle(e, p): return 1\n")
        self._discover()
        self.assertIn("bad-one", self.reg.errors)
        self.assertEqual([h["name"] for h in self.reg.list()], ["good-one"])

    def test_missing_hook_py_is_an_error(self):
        _write_hook(self.root / "no-code", "no-code", ["session:start"], hook_py=None)
        self._discover()
        self.assertIn("no-code", self.reg.errors)
        self.assertIn("hook.py", self.reg.errors["no-code"])

    def test_hook_without_handle_is_an_error(self):
        _write_hook(self.root / "no-handle", "no-handle", ["session:start"],
                    hook_py="X = 1\n")
        self._discover()
        self.assertIn("no-handle", self.reg.errors)

    def test_hook_with_bad_arity_is_an_error(self):
        _write_hook(self.root / "bad-arity", "bad-arity", ["session:start"],
                    hook_py="def handle(event):\n    pass\n")
        self._discover()
        self.assertIn("bad-arity", self.reg.errors)

    def test_hook_import_failure_is_an_error_not_a_crash(self):
        _write_hook(self.root / "boom-import", "boom-import", ["session:start"],
                    hook_py="raise RuntimeError('import blew up')\n")
        _write_hook(self.root / "fine", "fine", ["session:start"],
                    hook_py="def handle(e, p): return 'ok'\n")
        self._discover()
        self.assertIn("boom-import", self.reg.errors)
        self.assertIn("RuntimeError", self.reg.errors["boom-import"])
        self.assertEqual(self.reg.dispatch("session:start", {})["handled"], 1)

    def test_invalid_name_falls_back_to_dir_name_only_when_slug(self):
        # A directory named like a slug is the OpenClaw name fallback.
        _write_hook(self.root / "dir-named", None, ["session:start"],
                    hook_py="def handle(e, p): return 1\n")
        self._discover()
        self.assertEqual([h["name"] for h in self.reg.list()], ["dir-named"])
        self.assertEqual(self.reg.errors, {})

    def test_missing_description_is_an_error(self):
        folder = self.root / "no-desc"
        folder.mkdir()
        (folder / "HOOK.md").write_text(
            "---\nname: no-desc\nevents: [session:start]\n---\n", encoding="utf-8")
        (folder / "hook.py").write_text("def handle(e, p): pass\n", encoding="utf-8")
        self._discover()
        self.assertIn("no-desc", self.reg.errors)

    def test_unknown_event_is_an_error(self):
        _write_hook(self.root / "typo", "typo", ["sesssion:start"],
                    hook_py="def handle(e, p): pass\n")
        self._discover()
        self.assertIn("typo", self.reg.errors)
        self.assertIn("unknown event", self.reg.errors["typo"])

    def test_workspace_hook_needs_opt_in(self):
        _write_hook(self.root / "ws-hook", "ws-hook", ["session:start"],
                    hook_py="def handle(e, p): return 1\n")
        self.reg.discover()
        self.assertEqual(self.reg.list(), [])
        self.assertEqual(len(self.reg.skipped), 1)
        self.assertEqual(self.reg.skipped[0][0], "ws-hook")
        # Opted in by name, it loads.
        reg2 = HookRegistry(dirs=[str(self.root)], workspace_opt_in=["ws-hook"])
        reg2.discover()
        self.assertEqual([h["name"] for h in reg2.list()], ["ws-hook"])
        self.assertEqual(reg2.skipped, [])

    def test_first_root_wins_on_name_collision(self):
        with tempfile.TemporaryDirectory() as other_tmp:
            other = Path(other_tmp)
            _write_hook(self.root / "dup", "dup", ["session:start"],
                        hook_py="def handle(e, p): return 'first'\n")
            _write_hook(other / "dup", "dup", ["session:end"],
                        hook_py="def handle(e, p): return 'second'\n")
            reg = HookRegistry(dirs=[str(self.root), str(other)], workspace_opt_in=["dup"])
            reg.discover()
            self.assertEqual(len(reg.collisions), 1)
            self.assertEqual(reg.hooks["dup"].events, ("session:start",))
            self.assertEqual(reg.dispatch("session:start", {})["results"][0]["result"], "first")

    def test_missing_root_is_recorded_not_an_error(self):
        reg = HookRegistry(dirs=[str(self.root / "does-not-exist")])
        reg.discover()
        self.assertEqual(reg.missing_dirs, [str(self.root / "does-not-exist")])
        self.assertEqual(reg.errors, {})

    def test_hidden_dirs_and_node_modules_skipped(self):
        _write_hook(self.root / ".hidden" / "h", "h", ["session:start"],
                    hook_py="def handle(e, p): return 1\n")
        _write_hook(self.root / "node_modules" / "n", "n", ["session:start"],
                    hook_py="def handle(e, p): return 1\n")
        self._discover()
        self.assertEqual(self.reg.list(), [])

    def test_grouped_discovery_stops_below_hook_dir(self):
        _write_hook(self.root / "outer", "outer", ["session:start"],
                    hook_py="def handle(e, p): return 'outer'\n")
        _write_hook(self.root / "outer" / "inner", "inner", ["session:start"],
                    hook_py="def handle(e, p): return 'inner'\n")
        self._discover()
        self.assertEqual([h["name"] for h in self.reg.list()], ["outer"])

    def test_gating_os_filter_keeps_hook_listed_but_never_runs(self):
        _write_hook(
            self.root / "mac-only", "mac-only", ["session:start"],
            body_extra='metadata:\n  openclaw:\n    os: [darwin]',
            hook_py="def handle(e, p): return 1\n",
        )
        self._discover()
        hooks = self.reg.list()
        self.assertEqual(len(hooks), 1)
        self.assertFalse(hooks[0]["eligible"])
        self.assertEqual(self.reg.dispatch("session:start", {})["handled"], 0)

    def test_gating_missing_binary_keeps_hook_listed_but_never_runs(self):
        _write_hook(
            self.root / "needs-bin", "needs-bin", ["session:start"],
            body_extra='metadata:\n  openclaw:\n    requires:\n      bins: [definitely-not-a-real-binary-xyz]',
            hook_py="def handle(e, p): return 1\n",
        )
        self._discover()
        self.assertFalse(self.reg.list()[0]["eligible"])
        self.assertEqual(self.reg.dispatch("session:start", {})["handled"], 0)

    def test_gating_always_bypasses_requires_not_os(self):
        _write_hook(
            self.root / "always-bin", "always-bin", ["session:start"],
            body_extra='metadata:\n  openclaw:\n    always: true\n    requires:\n      bins: [definitely-not-a-real-binary-xyz]',
            hook_py="def handle(e, p): return 1\n",
        )
        _write_hook(
            self.root / "always-os", "always-os", ["session:start"],
            body_extra='metadata:\n  openclaw:\n    always: true\n    os: [darwin]',
            hook_py="def handle(e, p): return 1\n",
        )
        self._discover()
        by_name = {h["name"]: h for h in self.reg.list()}
        self.assertTrue(by_name["always-bin"]["eligible"])
        self.assertFalse(by_name["always-os"]["eligible"])

    def test_frontmatter_enabled_false_loads_disabled(self):
        _write_hook(self.root / "starts-off", "starts-off", ["session:start"],
                    enabled=False, hook_py="def handle(e, p): return 1\n")
        self._discover()
        self.assertFalse(self.reg.list()[0]["enabled"])
        self.assertEqual(self.reg.dispatch("session:start", {})["handled"], 0)

    def test_refresh_reloads_changed_hook(self):
        folder = self.root / "changing"
        _write_hook(folder, "changing", ["session:start"],
                    hook_py="def handle(e, p): return 'v1'\n")
        self._discover()
        self.assertEqual(self.reg.dispatch("session:start", {})["results"][0]["result"], "v1")
        (folder / "hook.py").write_text("def handle(e, p): return 'v2'\n", encoding="utf-8")
        self.reg.refresh()
        self.assertEqual(self.reg.dispatch("session:start", {})["results"][0]["result"], "v2")


class TestBundledSessionLogger(unittest.TestCase):
    def test_session_logger_discovers_and_logs_lengths_not_bodies(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = HookRegistry(log_dir=tmp)  # default dirs: bundled hooks/
            reg.discover()
            names = [h["name"] for h in reg.list()]
            self.assertIn("session-logger", names, reg.errors)
            reg.dispatch("session:start", {"mode": "voice", "owner": "dashboard"})
            reg.dispatch("message:received", {"text": "SECRET-SENTENCE-12345", "mode": "mercury"})
            reg.dispatch("message:replied", {"reply": "SECRET-REPLY-67890", "mode": "mercury"})
            lines = (Path(tmp) / "hooks.jsonl").read_text(encoding="utf-8").strip().split("\n")
            self.assertEqual(len(lines), 3)
            entries = [json.loads(line) for line in lines]
            self.assertEqual([e["event"] for e in entries],
                             ["session:start", "message:received", "message:replied"])
            blob = "\n".join(lines)
            self.assertNotIn("SECRET-SENTENCE-12345", blob)
            self.assertNotIn("SECRET-REPLY-67890", blob)
            self.assertEqual(entries[1]["textLength"], len("SECRET-SENTENCE-12345"))
            self.assertEqual(entries[2]["replyLength"], len("SECRET-REPLY-67890"))

    def test_session_logger_skips_cleanly_without_log_dir(self):
        # The real bundled hook, loaded from the repo, with no context:
        from src.intelligence.hooks import _default_hook_dirs
        reg2 = HookRegistry(dirs=_default_hook_dirs(), log_dir=None)
        reg2.discover()
        res = reg2.dispatch("session:start", {"mode": "voice"})
        self.assertEqual(res["results"][0]["result"], {"skipped": "no log_dir in hook context"})


# ---------------------------------------------------------------------------
# fake sounddevice harness (copied pattern from test_pc_mic_wake.py)
# ---------------------------------------------------------------------------


class _FakeInputStream:
    def __init__(self, device=None, samplerate=16000, channels=1,
                 dtype="int16", blocksize=960, callback=None, **kwargs):
        self.callback = callback
        self.started = False
        self.stopped = False
        self.closed = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def read(self, frames):
        return np.zeros((frames, 1), dtype=np.int16), False


class _FakeOutputStream:
    def __init__(self, device=None, samplerate=24000, channels=1,
                 dtype="int16", blocksize=1024, latency="high",
                 callback=None, **kwargs):
        self.callback = callback
        self.started = False
        self.stopped = False
        self.closed = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True

    def drain(self, frames):
        out = np.zeros((frames, 1), dtype=np.int16)
        if self.callback is not None:
            self.callback(out, frames, None, None)
        return out[:, 0].copy()


_FAKE_DEVICES = [
    {"name": "Microphone Array", "hostapi": 0, "default_samplerate": 48000,
     "max_input_channels": 1, "max_output_channels": 0},
    {"name": "Speakers", "hostapi": 0, "default_samplerate": 48000,
     "max_input_channels": 0, "max_output_channels": 2},
]


def _install_fake_sounddevice():
    stub = types.ModuleType("sounddevice")
    stub.query_hostapis = lambda: [
        {"name": "Windows WASAPI", "default_input_device": 0,
         "default_output_device": 1}
    ]
    stub.query_devices = lambda: list(_FAKE_DEVICES)
    stub.InputStream = _FakeInputStream
    stub.OutputStream = _FakeOutputStream
    sys.modules["sounddevice"] = stub
    return stub


def setUpModule():
    for name in ("src.app", "src.voice.audio_engine", "app", "audio_engine"):
        sys.modules.pop(name, None)
    _install_fake_sounddevice()


def tearDownModule():
    for name in ("src.app", "src.voice.audio_engine", "app", "audio_engine", "sounddevice"):
        sys.modules.pop(name, None)


class _FakeWakeDetector:
    def __init__(self):
        self.trigger = None
        self.threshold = 0.45
        self.mode = "both"
        self.confirm_ramp = 0.15
        self.multi_align = True
        self.reset_calls = 0

    def feed_pcm16k(self, pcm):
        return None

    def reset(self):
        self.reset_calls += 1

    def is_available(self):
        return True

    def set_multi_align(self, enabled):
        self.multi_align = enabled


class TestBackendHookWiring(unittest.TestCase):
    """The backend fires the five lifecycle events at the right moments,
    and a failing hook never breaks a session or a reply."""

    def setUp(self):
        self._env_patch = patch("src.voice.gemini_live.get_env_overrides", return_value={})
        self._env_patch.start()
        self._app_env_patch = patch("src.app.get_env_overrides", return_value={})
        self._app_env_patch.start()
        from src.app import RosePcBackend

        self.backend = RosePcBackend(http_port=18787, ws_port=18788)
        self.b = self.backend
        self.b._refresh_env_settings = lambda: None  # keep test api key
        self.b.settings.api_key = "test-key"
        self.broadcasts = []
        self.b._broadcast = lambda msg: self.broadcasts.append(msg)
        self.b._broadcast_state = lambda: self.broadcasts.append({"type": "state"})
        self.b._append_log = lambda who, text, kind="chat": None
        self.b.wake_detector = _FakeWakeDetector()

        class _FakeWsClient:
            def __init__(self, client_id):
                self.id = client_id

        self.client = _FakeWsClient("c1")
        self.b._ws_clients.add(self.client)

        async def _noop_run(*args, **kwargs):
            return None

        self._run_patch = patch.object(self.b.live_client, "run_session", _noop_run)
        self._run_patch.start()

        # Recording registry replaces the boot-discovered one (so no
        # test ever writes into the repo's logs/).
        self.tmp = tempfile.TemporaryDirectory()
        self.events = []
        self.reg = HookRegistry(dirs=[], log_dir=self.tmp.name)
        for ev in ("session:start", "session:end", "message:received",
                   "message:replied", "wake:detected"):
            self.reg.register(
                "rec-" + ev.replace(":", "-"), [ev],
                lambda e, p, _ev=ev: self.events.append((e, dict(p))),
            )
        self.b.hooks = self.reg

    def tearDown(self):
        try:
            self.backend.stop_all()
        except Exception:
            pass
        thread = self.b._session_thread
        if thread is not None:
            thread.join(timeout=5)
        self._run_patch.stop()
        self._env_patch.stop()
        self._app_env_patch.stop()
        self.tmp.cleanup()

    def _wait_until(self, cond, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cond():
                return True
            time.sleep(0.02)
        return bool(cond())

    def test_session_start_and_end_fire(self):
        res = self.b.start_session("c1")
        self.assertTrue(res["ok"], res)
        self.assertIn(("session:start", {"mode": "voice", "owner": "dashboard"}), self.events)
        res = self.b.stop_session()
        self.assertTrue(res["ok"], res)
        self.assertIn(("session:end", {"mode": "voice"}), self.events)

    def test_failing_hook_does_not_break_session_start(self):
        def boom(event, payload):
            raise RuntimeError("hook blew up")

        self.reg.register("boom", ["session:start"], boom)
        res = self.b.start_session("c1")
        self.assertTrue(res["ok"], res)
        self.assertTrue(any(e == "session:start" for e, _ in self.events))

    def test_dispatch_itself_raising_does_not_break_session_start(self):
        with patch.object(self.reg, "dispatch", side_effect=RuntimeError("registry blew up")):
            res = self.b.start_session("c1")
        self.assertTrue(res["ok"], res)

    def test_wake_trigger_fires_wake_detected_then_session_start(self):
        self.b._on_wake_trigger({"word": "Hey Rose", "score": 0.9})
        kinds = [e for e, _ in self.events]
        self.assertIn("wake:detected", kinds)
        self.assertIn("session:start", kinds)
        self.assertLess(kinds.index("wake:detected"), kinds.index("session:start"))
        wake = [p for e, p in self.events if e == "wake:detected"][0]
        self.assertEqual(wake, {"trigger": "Hey Rose", "source": "pc-mic"})

    def test_list_hooks_reports_bundled_hook(self):
        from src.intelligence.hooks import _default_hook_dirs

        self.b.hooks = HookRegistry(dirs=_default_hook_dirs(), log_dir=self.tmp.name)
        self.b.hooks.discover()
        out = self.b.list_hooks()
        self.assertTrue(out["ok"])
        self.assertIn("session-logger", [h["name"] for h in out["hooks"]])
        self.assertEqual(out["errors"], {})

    def test_message_received_fires_on_send_text(self):
        self.b.settings.use_inception_for_non_voice = True
        self.b.settings.inception_api_key = ""
        res = self.b.send_text("hello rose")
        self.assertFalse(res["ok"])  # no key, but the event still fired
        self.assertIn(
            ("message:received", {"text": "hello rose", "mode": "mercury"}), self.events)

    def test_message_replied_fires_on_mercury_reply(self):
        self.b.settings.use_inception_for_non_voice = True
        self.b.settings.inception_api_key = "test-key"
        self.b.settings.non_voice_provider = "mercury"
        # The patch must stay up until the background thread calls
        # run_task — a `with` block would unpatch before the thread runs.
        patcher = patch.object(
            self.b.inception_client, "run_task", return_value="Mercury says hi"
        )
        patcher.start()
        try:
            res = self.b.send_text("hello rose")
            self.assertTrue(res["ok"], res)
            self.assertTrue(
                self._wait_until(
                    lambda: any(e == "message:replied" for e, _ in self.events)),
                self.events,
            )
        finally:
            patcher.stop()
        replied = [p for e, p in self.events if e == "message:replied"][0]
        self.assertEqual(replied, {"reply": "Mercury says hi", "mode": "mercury"})

    def test_slow_message_replied_hook_does_not_delay_the_reply_task(self):
        """Run 74: message:replied runs on the bounded fire-and-forget
        path, so a slow hook cannot hold the Mercury thread — the task
        is marked answered while the hook is still sleeping."""
        self.b.settings.use_inception_for_non_voice = True
        self.b.settings.inception_api_key = "test-key"
        self.b.settings.non_voice_provider = "mercury"
        hook_done = threading.Event()

        def slow_hook(event, payload):
            time.sleep(1.0)
            hook_done.set()

        self.reg.register("slow-replied", ["message:replied"], slow_hook)
        # The workspace DB is shared across tests in this class, so
        # only a task created by *this* send counts as the proof.
        before = {t["id"] for t in self.b.memory_store.list_tasks()}
        # The patch must stay up until the background thread calls
        # run_task — a `with` block would unpatch before the thread runs.
        patcher = patch.object(
            self.b.inception_client, "run_task", return_value="Mercury says hi"
        )
        patcher.start()
        try:
            res = self.b.send_text("hello rose")
            self.assertTrue(res["ok"], res)
            self.assertTrue(
                self._wait_until(
                    lambda: any(
                        t["id"] not in before and t.get("state") == "answered"
                        for t in self.b.memory_store.list_tasks()
                    ),
                    timeout=5,
                ),
                self.b.memory_store.list_tasks(),
            )
            self.assertFalse(hook_done.is_set())
            self.assertTrue(self.reg.wait_async(timeout=3))
            self.assertTrue(hook_done.is_set())
        finally:
            patcher.stop()


    def test_message_replied_fires_on_provider_reply(self):
        self.b.settings.non_voice_provider = "opencode"
        patcher = patch.object(
            self.b.intelligence.orchestrator, "run_subtask",
            return_value={"ok": True, "provider": "opencode",
                          "result": {"text": "provider says hi"}},
        )
        patcher.start()
        try:
            res = self.b.send_text("hello rose")
            self.assertTrue(res["ok"], res)
            self.assertTrue(
                self._wait_until(
                    lambda: any(e == "message:replied" for e, _ in self.events)),
                self.events,
            )
        finally:
            patcher.stop()
        replied = [p for e, p in self.events if e == "message:replied"][0]
        self.assertEqual(replied, {"reply": "provider says hi", "mode": "opencode"})


if __name__ == "__main__":
    unittest.main()
