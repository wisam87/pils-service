"""Per-IP sliding-window rate limit, held in memory.

Each worker process counts on its own, so with several workers the effective
limit is somewhat higher than the configured one.
"""

from __future__ import annotations

import threading
import time
from collections import deque

_WINDOW_SECONDS = 60.0
_MAX_TRACKED = 10_000


class RateLimiter:
    def __init__(self, per_minute: int) -> None:
        self.per_minute = per_minute
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        if self.per_minute <= 0:
            return True
        now = time.monotonic()
        with self._lock:
            if len(self._hits) > _MAX_TRACKED:
                self._hits = {k: v for k, v in self._hits.items() if v and now - v[-1] < _WINDOW_SECONDS}
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] >= _WINDOW_SECONDS:
                hits.popleft()
            if len(hits) >= self.per_minute:
                return False
            hits.append(now)
            return True
