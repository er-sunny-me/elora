import threading
import time
from typing import Any, Callable, Dict

try:
    import winsound
except Exception:
    winsound = None

from memory_store import MemoryVectorStore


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

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="RosePcCronThread")
        self._thread.start()

    def stop(self) -> None:
        self._running = False

    def _loop(self) -> None:
        while self._running:
            try:
                due = self.store.poll_due_jobs()
                for job in due:
                    if winsound is not None:
                        try:
                            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                        except Exception:
                            pass
                    self.on_trigger(job)
            except Exception:
                pass
            for _ in range(int(self.poll_interval_sec * 2)):
                if not self._running:
                    break
                time.sleep(0.5)
