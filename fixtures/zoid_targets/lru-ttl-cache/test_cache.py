import threading

from cache import LRUTTLCache


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_get_refreshes_recency_so_lru_not_fifo_is_evicted():
    c = LRUTTLCache(2, ttl=100, clock=Clock())
    c.set("a", 1)
    c.set("b", 2)
    assert c.get("a") == 1        # a is now most recent
    c.set("c", 3)                 # must evict b
    assert c.get("b") is None
    assert c.get("a") == 1 and c.get("c") == 3


def test_overwrite_keeps_single_entry_and_refreshes():
    c = LRUTTLCache(2, ttl=100, clock=Clock())
    c.set("a", 1)
    c.set("b", 2)
    c.set("a", 10)
    c.set("c", 3)                 # b is LRU now
    assert c.get("a") == 10 and c.get("b") is None


def test_exactly_at_expiry_is_expired():
    clk = Clock()
    c = LRUTTLCache(4, ttl=5, clock=clk)
    c.set("k", "v")
    clk.t += 4.999
    assert c.get("k") == "v"
    clk.t += 0.001                # now == expiry
    assert c.get("k") is None


def test_per_entry_ttl_override_including_zero():
    clk = Clock()
    c = LRUTTLCache(4, ttl=60, clock=clk)
    c.set("short", 1, ttl=1)
    c.set("now", 2, ttl=0)        # ttl=0 -> already expired, not "use default"
    clk.t += 2
    assert c.get("short") is None and c.get("now") is None


def test_len_counts_only_live_entries():
    clk = Clock()
    c = LRUTTLCache(10, ttl=5, clock=clk)
    for i in range(4):
        c.set(i, i)
    clk.t += 3
    c.set("fresh", 1)
    clk.t += 3
    assert len(c) == 1


def test_hit_miss_counters():
    c = LRUTTLCache(2, ttl=10, clock=Clock())
    c.set("a", 1)
    c.get("a")
    c.get("zz")
    assert (c.hits, c.misses) == (1, 1)


def test_thread_safe_under_contention():
    c = LRUTTLCache(64, ttl=1e9)
    errs = []

    def w(n):
        try:
            for i in range(300):
                c.set((n, i % 80), i)
                c.get((n, (i * 7) % 80))
        except Exception as e:  # pragma: no cover
            errs.append(e)

    ts = [threading.Thread(target=w, args=(n,)) for n in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs and len(c) <= 64
