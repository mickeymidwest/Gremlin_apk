"""LRU cache with per-entry TTL, an injectable monotonic clock, and a lock.

* get() of a live key marks it most-recently-used.
* An entry is expired once clock() >= its expiry time (exactly-at-expiry is
  already expired) and is dropped on access.
* When over capacity, the LEAST recently used entry is evicted.
* len() counts only live entries.
"""
import threading
import time
from collections import OrderedDict


class LRUTTLCache:
    def __init__(self, capacity, ttl, clock=time.monotonic):
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self.capacity = capacity
        self.ttl = ttl
        self.clock = clock
        self._d = OrderedDict()
        self._lock = threading.RLock()
        self.hits = 0
        self.misses = 0

    def _expired(self, exp):
        return self.clock() >= exp

    def get(self, key, default=None):
        with self._lock:
            item = self._d.get(key)
            if item is None:
                self.misses += 1
                return default
            value, exp = item
            if self._expired(exp):
                del self._d[key]
                self.misses += 1
                return default
            self._d.move_to_end(key)
            self.hits += 1
            return value

    def set(self, key, value, ttl=None):
        with self._lock:
            life = self.ttl if ttl is None else ttl
            if key in self._d:
                self._d.move_to_end(key)
            self._d[key] = (value, self.clock() + life)
            while len(self._d) > self.capacity:
                self._d.popitem(last=False)

    def purge(self):
        with self._lock:
            dead = [k for k, (_, exp) in self._d.items() if self._expired(exp)]
            for k in dead:
                del self._d[k]
            return len(dead)

    def __len__(self):
        with self._lock:
            self.purge()
            return len(self._d)
