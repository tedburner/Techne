"""Turn-boundary watcher: refresh the ledger once a client flushes a turn.

Clients persist usage to local logs after a model call / turn finishes; there is
nothing to compute mid-stream. The watcher polls source signatures on a short
interval, runs the incremental sync only when a signature changed, and notifies
the dashboard through ``on_change``. No per-token or streaming calculation.
"""
from __future__ import annotations

import threading
from typing import Callable, Optional

from usage_sync import run_sync

MIN_INTERVAL = 0.5


class Watcher:
    """Poll source signatures cheaply; sync and notify only on real changes."""

    def __init__(self, store, interval: float = 3.0, lock=None,
                 on_change: Optional[Callable[[dict], None]] = None):
        interval = float(interval)
        if interval < MIN_INTERVAL:
            raise ValueError("interval must be >= %.1f seconds" % MIN_INTERVAL)
        self.store = store
        self.interval = interval
        self.lock = lock or threading.Lock()
        self.on_change = on_change
        self.last_stats: Optional[dict] = None
        self.last_error = ""
        self.polls = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def poll_once(self) -> dict:
        stats = run_sync(self.store, lock=self.lock)
        self.polls += 1
        self.last_stats = stats
        self.last_error = ""
        if stats.get("changed") and self.on_change:
            self.on_change(stats)
        return stats

    def start(self) -> "Watcher":
        if self._thread and self._thread.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="token-usage-watch", daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)
            self._thread = None

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.poll_once()
            except Exception as exc:  # a transient read failure must not stop watching
                self.last_error = str(exc)
