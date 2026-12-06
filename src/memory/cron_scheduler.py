import logging
import threading
import time
from typing import Any, Callable, Dict, Optional

try:
    import winsound
except Exception:
    winsound = None

from src.memory.memory_store import MemoryVectorStore

logger = logging.getLogger(__name__)


class PcCronScheduler:
    def __init__(
        self,
        store: MemoryVectorStore,
        on_trigger: Callable[[Dict[str, Any]], None],
        poll_interval_sec: float = 5.0,
    ):
        self.store = store
        self.on_trigger = on_trigger
        self.poll_interval_sec = poll_interval_sec
        self._running = False
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()

    def start(self) -> None:
        with self._lifecycle_lock:
            self._start_locked()

    def _start_locked(self) -> None:
        if self._running:
            return
        # A previous thread may still be finishing (stop() timed out while
        # a trigger was running). Never run two poll loops at once — that
        # would fire the same due job twice.
        if self._thread is not None and self._thread.is_alive():
            logger.warning("cron scheduler start() ignored: previous thread still running")
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="RosePcCronThread")
        self._thread.start()

    def stop(self, timeout: Optional[float] = 5.0) -> None:
        """Stop polling and wait for the loop thread to finish.

        Waits up to ``timeout`` seconds (default 5s); ``None`` waits
        forever. If the wait times out because a trigger is still running,
        the thread reference is kept so a later ``start()`` refuses to
        double-start — the old thread exits on its own once the trigger
        returns and the loop sees ``_running`` is False.
        """
        with self._lifecycle_lock:
            self._running = False
            thread = self._thread
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout)
                if not thread.is_alive():
                    self._thread = None

    def _loop(self) -> None:
        while self._running:
            try:
                due = self.store.poll_due_jobs()
            except Exception:
                # Poll failures must be visible: a store error used to be
                # swallowed silently and the scheduler looked dead.
                logger.exception("cron scheduler poll failed")
                due = []
            for job in due:
                # No _running check here on purpose: the batch was already
                # polled and marked run/disabled by the store, so stopping
                # mid-batch must not drop the remaining jobs.
                try:
                    if winsound is not None:
                        try:
                            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                        except Exception:
                            pass
                    self.on_trigger(job)
                except Exception:
                    # One crashing job must not kill the rest of the batch:
                    # poll_due_jobs() already marked every due job as
                    # run/disabled, so a skipped job here is lost forever.
                    logger.exception(
                        "cron job trigger failed (job id=%s title=%r)",
                        job.get("id"),
                        job.get("title"),
                    )
            # Sleep in 0.5s slices so stop() is noticed quickly. At least
            # one slice: a sub-0.5s poll interval used to sleep zero times
            # and busy-spin the loop.
            for _ in range(max(1, int(self.poll_interval_sec * 2))):
                if not self._running:
                    break
                time.sleep(0.5)
