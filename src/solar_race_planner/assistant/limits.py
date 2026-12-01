"""Caps on model calls from the assistant: per client per minute, and for the whole API per day.

Counts are kept in memory, per process: they reset on restart, and each worker has its own. Behind
a proxy every client may share one address, which makes the per-client cap a shared one.
"""

import threading
import time
from collections import defaultdict, deque


class RateLimiter:
    def __init__(self, per_minute: int, per_day: int, clock=time.monotonic):
        self.per_minute, self.per_day, self.clock = per_minute, per_day, clock
        self.recent: dict[str, deque[float]] = defaultdict(deque)
        self.today: deque[float] = deque()
        self.lock = threading.Lock()

    def check(self, client: str) -> str | None:
        """Count one live question for `client`; returns why it is refused, or None if allowed."""
        now = self.clock()
        with self.lock:
            for times, window in ((self.recent[client], 60), (self.today, 86_400)):
                while times and now - times[0] >= window:
                    times.popleft()
            if len(self.recent[client]) >= self.per_minute:
                return f"Limit of {self.per_minute} questions a minute reached: canned answers only."
            if len(self.today) >= self.per_day:
                return f"Daily limit of {self.per_day} questions reached: canned answers only."
            self.recent[client].append(now)
            self.today.append(now)
            for key in [k for k, v in self.recent.items() if not v]:  # forget idle clients
                del self.recent[key]
            return None
