"""Single-key rate limiting strategies (injectable clock).

TokenBucket(rate, capacity): starts full; refills `rate` tokens/second up to
`capacity` (never more -- no unbounded burst after idling); allow(cost)
spends `cost` tokens if available.

SlidingWindow(limit, window): at most `limit` events in any window of
`window` seconds; an event exactly `window` seconds old has left the window.
"""
import time
from collections import deque


class TokenBucket:
    def __init__(self, rate, capacity, clock=time.monotonic):
        self.rate = float(rate)
        self.capacity = float(capacity)
        self.clock = clock
        self.tokens = float(capacity)
        self.last = clock()

    def _refill(self):
        now = self.clock()
        self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.rate)
        self.last = now

    def allow(self, cost=1):
        self._refill()
        if self.tokens >= cost:
            self.tokens -= cost
            return True
        return False


class SlidingWindow:
    def __init__(self, limit, window, clock=time.monotonic):
        self.limit = int(limit)
        self.window = float(window)
        self.clock = clock
        self.events = deque()

    def allow(self, cost=1):
        now = self.clock()
        while self.events and self.events[0] <= now - self.window:
            self.events.popleft()
        if len(self.events) + cost > self.limit:
            return False
        self.events.extend([now] * cost)
        return True
