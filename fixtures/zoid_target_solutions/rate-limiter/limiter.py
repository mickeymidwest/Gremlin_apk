"""Per-key limiter built on bucket.py strategies.

Limiter(factory, stale_after): each key gets its own strategy from
factory(clock). cleanup() drops keys whose LAST USE is older than
stale_after seconds and returns how many were dropped; recently used keys
are kept.
"""
import time


class Limiter:
    def __init__(self, factory, stale_after=300.0, clock=time.monotonic):
        self.factory = factory
        self.stale_after = stale_after
        self.clock = clock
        self._keys = {}          # key -> [strategy, last_used]

    def allow(self, key, cost=1):
        now = self.clock()
        entry = self._keys.get(key)
        if entry is None:
            entry = self._keys[key] = [self.factory(self.clock), now]
        entry[1] = now
        return entry[0].allow(cost)

    def cleanup(self):
        cutoff = self.clock() - self.stale_after
        stale = [k for k, (_, used) in self._keys.items() if used < cutoff]
        for k in stale:
            del self._keys[k]
        return len(stale)

    def keys(self):
        return sorted(self._keys)
