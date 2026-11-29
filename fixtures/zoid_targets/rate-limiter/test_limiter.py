from bucket import SlidingWindow, TokenBucket
from limiter import Limiter


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def test_bucket_burst_then_refill_rate():
    clk = Clock()
    b = TokenBucket(rate=2, capacity=3, clock=clk)
    assert [b.allow() for _ in range(4)] == [True, True, True, False]
    clk.t += 0.5                       # +1 token
    assert b.allow() and not b.allow()


def test_bucket_never_exceeds_capacity_after_idle():
    clk = Clock()
    b = TokenBucket(rate=10, capacity=3, clock=clk)
    clk.t += 60
    assert sum(b.allow() for _ in range(10)) == 3


def test_bucket_refill_not_double_counted():
    clk = Clock()
    b = TokenBucket(rate=1, capacity=5, clock=clk)
    for _ in range(5):
        b.allow()
    clk.t += 1
    assert b.allow()
    assert not b.allow()               # the same elapsed second can't be spent twice


def test_sliding_window_boundary():
    clk = Clock()
    w = SlidingWindow(limit=2, window=10, clock=clk)
    assert w.allow() and w.allow() and not w.allow()
    clk.t += 9.999
    assert not w.allow()
    clk.t += 0.001                     # first events are now exactly 10s old
    assert w.allow()


def test_per_key_isolation_and_stale_cleanup():
    clk = Clock()
    lim = Limiter(lambda c: TokenBucket(1, 1, clock=c), stale_after=30, clock=clk)
    assert lim.allow("a") and not lim.allow("a")
    assert lim.allow("b")
    clk.t += 20
    lim.allow("b")                     # b used recently
    clk.t += 15                        # a idle 35s, b idle 15s
    assert lim.cleanup() == 1
    assert lim.keys() == ["b"]
