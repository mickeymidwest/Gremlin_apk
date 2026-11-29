"""Priority job scheduler with exponential retry backoff and a dedup window.

* Lower priority number runs first; equal priorities run FIFO (submit order).
* submit(name) is refused (returns False) while that job is pending, or if
  the same name was submitted less than `dedup_window` seconds ago.
* fail(name) re-queues the job with backoff = min(max_backoff,
  base_backoff * 2 ** (attempts - 1)) -- 1s, 2s, 4s, ... capped.
* next_ready() returns (and removes) the best job whose not_before <= now,
  or None. A backing-off job never blocks a ready one behind it.
"""
import heapq
import itertools
import time


class Scheduler:
    def __init__(self, clock=time.monotonic, base_backoff=1.0, max_backoff=60.0, dedup_window=5.0):
        self.clock = clock
        self.base_backoff = base_backoff
        self.max_backoff = max_backoff
        self.dedup_window = dedup_window
        self._heap = []
        self._seq = itertools.count()
        self._pending = {}          # name -> (priority, not_before)
        self._attempts = {}
        self._last_submit = {}

    def submit(self, name, priority=0):
        now = self.clock()
        if name in self._pending:
            return False
        last = self._last_submit.get(name)
        if last is not None and now - last < self.dedup_window:
            return False
        self._last_submit[name] = now
        self._push(name, priority, now)
        return True

    def _push(self, name, priority, not_before):
        self._pending[name] = (priority, not_before)
        heapq.heappush(self._heap, (priority, next(self._seq), name))

    def next_ready(self):
        now = self.clock()
        deferred = []
        found = None
        while self._heap:
            prio, seq, name = heapq.heappop(self._heap)
            if self._pending.get(name, (None,))[0] != prio:
                continue            # stale heap entry
            if self._pending[name][1] <= now:
                found = name
                break
            deferred.append((prio, seq, name))
        for item in deferred:
            heapq.heappush(self._heap, item)
        if found is not None:
            del self._pending[found]
        return found

    def backoff_for(self, attempts):
        return min(self.max_backoff, self.base_backoff * 2 ** (attempts - 1))

    def fail(self, name, priority=0):
        n = self._attempts.get(name, 0) + 1
        self._attempts[name] = n
        delay = self.backoff_for(n)
        self._push(name, priority, self.clock() + delay)
        return delay

    def succeed(self, name):
        self._attempts.pop(name, None)

    def pending(self):
        return sorted(self._pending)
