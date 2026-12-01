"""Request pacing for the MFP API.

Two budgets matter (see config.json "limits"):
  * order requests (create / close / cancel / exit edits): a minimum gap between requests,
    a per-minute cap and a per-hour cap;
  * authenticated GET requests: a per-minute cap (20 sandbox, 45 live by default).

A 429 answer carries Retry-After; `penalize()` blocks the limiter for that long.
The limiter takes a clock function so tests can drive time by hand.
"""
from __future__ import annotations

import collections
import threading
import time
from typing import Callable, Optional


class RateLimiter:
    def __init__(self, name: str, min_interval: float = 0.0, per_minute: Optional[int] = None,
                 per_hour: Optional[int] = None, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.name = name
        self.min_interval = float(min_interval or 0.0)
        self.per_minute = per_minute
        self.per_hour = per_hour
        self.clock = clock
        self.sleep = sleep
        self._stamps: collections.deque = collections.deque()  # request times, last hour
        self._blocked_until = 0.0
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        horizon = 3600.0 if self.per_hour else 60.0
        while self._stamps and now - self._stamps[0] >= horizon:
            self._stamps.popleft()

    def wait_time(self, now: Optional[float] = None) -> float:
        """Seconds until one more request is allowed (0 = now)."""
        now = self.clock() if now is None else now
        self._prune(now)
        waits = [0.0, self._blocked_until - now]
        if self._stamps and self.min_interval:
            waits.append(self._stamps[-1] + self.min_interval - now)
        if self.per_minute:
            recent = [t for t in self._stamps if now - t < 60.0]
            if len(recent) >= self.per_minute:
                waits.append(recent[-self.per_minute] + 60.0 - now)
        if self.per_hour and len(self._stamps) >= self.per_hour:
            waits.append(self._stamps[-self.per_hour] + 3600.0 - now)
        return max(waits)

    def try_acquire(self, now: Optional[float] = None) -> bool:
        with self._lock:
            now = self.clock() if now is None else now
            if self.wait_time(now) > 0:
                return False
            self._stamps.append(now)
            return True

    def acquire(self, max_wait: Optional[float] = None) -> bool:
        """Block until a slot is free. Returns False if it would wait longer than max_wait."""
        while True:
            with self._lock:
                now = self.clock()
                w = self.wait_time(now)
                if w <= 0:
                    self._stamps.append(now)
                    return True
            if max_wait is not None and w > max_wait:
                return False
            self.sleep(min(w, 1.0) if w > 0 else 0.01)

    def penalize(self, seconds: float) -> None:
        """Server said 429 / Retry-After: hold every request for `seconds`."""
        with self._lock:
            self._blocked_until = max(self._blocked_until, self.clock() + max(0.0, float(seconds)))

    def count_last_minute(self, now: Optional[float] = None) -> int:
        now = self.clock() if now is None else now
        return sum(1 for t in self._stamps if now - t < 60.0)
