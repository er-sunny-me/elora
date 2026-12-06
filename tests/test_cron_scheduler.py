import logging
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.memory.cron_scheduler import PcCronScheduler  # noqa: E402
from src.memory.memory_store import MemoryVectorStore  # noqa: E402

# A "once" job in the distant past is due on the very first poll.
PAST_ONCE = "2020-01-01 00:00"


def _wait(event, timeout=5.0):
    return event.wait(timeout)


class _FakeStore:
    """Minimal store double: poll_due_jobs returns a scripted sequence."""

    def __init__(self, script):
        self.script = list(script)
        self.poll_calls = 0
        self._lock = threading.Lock()

    def poll_due_jobs(self):
        with self._lock:
            self.poll_calls += 1
            if self.script:
                item = self.script.pop(0)
                if isinstance(item, Exception):
                    raise item
                return list(item)
            return []


class TestCronScheduler(unittest.TestCase):
    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def _track(self, sched):
        self._schedulers.append(sched)
        return sched

    def _store(self, tmp):
        return MemoryVectorStore(os.path.join(tmp, "db"))

    def _past_once_job(self, store, title):
        return store.create_cron_job(title, "do it", "once", PAST_ONCE)

    # --- per-job error isolation -------------------------------------

    def test_failing_job_does_not_block_rest_of_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            self._past_once_job(store, "boom")
            self._past_once_job(store, "after-boom")
            attempted, fired = [], []
            done = threading.Event()

            def on_trigger(job):
                attempted.append(job["title"])
                if job["title"] == "boom":
                    raise RuntimeError("job exploded")
                fired.append(job["title"])
                done.set()

            sched = self._track(PcCronScheduler(store, on_trigger, poll_interval_sec=0.5))
            sched.start()
            # Both jobs are due in the same poll; the second must still fire
            # even though the first one's trigger raised.
            self.assertTrue(_wait(done), f"second job never fired; attempted={attempted}")
            self.assertIn("boom", attempted)
            self.assertIn("after-boom", attempted)
            self.assertEqual(fired, ["after-boom"])
            sched.stop()

    def test_trigger_failure_is_logged(self):
        records = []

        class _Sink(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        logger = logging.getLogger("src.memory.cron_scheduler")
        sink = _Sink()
        logger.addHandler(sink)
        logger.setLevel(logging.DEBUG)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                store = self._store(tmp)
                self._past_once_job(store, "loud-boom")
                done = threading.Event()

                def on_trigger(job):
                    done.set()
                    raise RuntimeError("kaboom")

                sched = self._track(PcCronScheduler(store, on_trigger, poll_interval_sec=0.5))
                sched.start()
                self.assertTrue(_wait(done))
                # Give the loop thread a moment to log after on_trigger raised.
                deadline = time.time() + 2.0
                while time.time() < deadline and not any(
                    "loud-boom" in r for r in records
                ):
                    time.sleep(0.05)
                sched.stop()
            self.assertTrue(
                any("loud-boom" in r for r in records),
                f"no log line for the failed job; records={records}",
            )
        finally:
            logger.removeHandler(sink)

    # --- poll failures ------------------------------------------------

    def test_poll_failure_logged_and_loop_survives(self):
        records = []

        class _Sink(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        logger = logging.getLogger("src.memory.cron_scheduler")
        sink = _Sink()
        logger.addHandler(sink)
        logger.setLevel(logging.DEBUG)
        try:
            job = {"id": 7, "title": "after-poll-crash"}
            store = _FakeStore([RuntimeError("db exploded"), [job], []])
            fired = threading.Event()

            def on_trigger(j):
                self.assertEqual(j["title"], "after-poll-crash")
                fired.set()

            sched = self._track(PcCronScheduler(store, on_trigger, poll_interval_sec=0.5))
            sched.start()
            self.assertTrue(_wait(fired), "job never fired after a poll failure")
            sched.stop()
            self.assertTrue(
                any("poll failed" in r for r in records),
                f"poll failure was not logged; records={records}",
            )
            self.assertGreaterEqual(store.poll_calls, 2)
        finally:
            logger.removeHandler(sink)

    # --- stop / start lifecycle ---------------------------------------

    def test_stop_joins_thread_and_restart_fires_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            self._past_once_job(store, "first")
            fired = []
            first_done = threading.Event()
            second_done = threading.Event()

            def on_trigger(job):
                fired.append(job["title"])
                if job["title"] == "first":
                    first_done.set()
                else:
                    second_done.set()

            sched = self._track(PcCronScheduler(store, on_trigger, poll_interval_sec=0.5))
            sched.start()
            self.assertTrue(_wait(first_done), "first job never fired")
            thread = sched._thread
            sched.stop()
            self.assertFalse(thread.is_alive(), "stop() returned while the loop thread was alive")
            self.assertIsNone(sched._thread)

            self._past_once_job(store, "second")
            sched.start()
            self.assertTrue(_wait(second_done), "job after restart never fired")
            self.assertEqual(fired, ["first", "second"])
            sched.stop()

    def test_double_start_creates_only_one_thread(self):
        store = _FakeStore([[]])
        sched = self._track(PcCronScheduler(store, lambda j: None, poll_interval_sec=0.5))
        sched.start()
        first = sched._thread
        sched.start()
        sched.start()
        self.assertIs(sched._thread, first)
        alive = [
            t for t in threading.enumerate() if t.name == "RosePcCronThread" and t.is_alive()
        ]
        self.assertEqual(len(alive), 1, f"expected 1 poll thread, found {len(alive)}")
        sched.stop()

    def test_stop_timeout_returns_while_trigger_blocked(self):
        release = threading.Event()
        entered = threading.Event()
        store = _FakeStore([[{"id": 1, "title": "blocker"}], []])
        sched = self._track(PcCronScheduler(store, lambda j: None, poll_interval_sec=0.5))

        def on_trigger(job):
            entered.set()
            release.wait(timeout=10.0)

        sched.on_trigger = on_trigger
        sched.start()
        self.assertTrue(_wait(entered), "trigger never started")
        started = time.time()
        sched.stop(timeout=0.2)
        elapsed = time.time() - started
        self.assertLess(elapsed, 2.0, f"stop() blocked {elapsed:.2f}s on a stuck trigger")
        # The thread is still alive inside the trigger, so the reference is
        # kept — and a start() now must refuse to double-start.
        self.assertIsNotNone(sched._thread)
        self.assertTrue(sched._thread.is_alive())
        before = sched._thread
        sched.start()
        self.assertIs(sched._thread, before)
        release.set()
        sched.stop(timeout=5.0)
        self.assertFalse(before.is_alive())
        self.assertIsNone(sched._thread)

    def test_stop_from_inside_trigger_does_not_deadlock(self):
        entered = threading.Event()
        store = _FakeStore([[{"id": 1, "title": "self-stop"}], []])
        sched = self._track(PcCronScheduler(store, lambda j: None, poll_interval_sec=0.5))

        def on_trigger(job):
            entered.set()
            sched.stop(timeout=5.0)  # called on the loop thread itself

        sched.on_trigger = on_trigger
        sched.start()
        self.assertTrue(_wait(entered), "trigger never started")
        deadline = time.time() + 3.0
        while sched._thread is not None and sched._thread.is_alive() and time.time() < deadline:
            time.sleep(0.05)
        self.assertFalse(
            sched._thread is not None and sched._thread.is_alive(),
            "loop thread did not exit after stop() from inside a trigger",
        )

    # --- poll-interval edge case --------------------------------------

    def test_sub_half_second_interval_does_not_busy_spin(self):
        # Without the max(1, ...) guard the sleep loop runs zero times for
        # poll_interval_sec < 0.5 and the loop busy-spins. With the guard,
        # a 1.2s window sees only a couple of polls.
        store = _FakeStore([[]])
        sched = self._track(PcCronScheduler(store, lambda j: None, poll_interval_sec=0.1))
        sched.start()
        time.sleep(1.2)
        sched.stop()
        self.assertLess(
            store.poll_calls, 20, f"poll called {store.poll_calls}x in 1.2s — busy spin?"
        )
        self.assertGreaterEqual(store.poll_calls, 2)


if __name__ == "__main__":
    unittest.main()
