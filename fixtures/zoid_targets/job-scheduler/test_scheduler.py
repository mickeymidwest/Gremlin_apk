from scheduler import Scheduler


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_lower_priority_number_runs_first_then_fifo():
    s = Scheduler(clock=Clock(), dedup_window=0)
    s.submit("zeta", 5)
    s.submit("alpha", 1)
    s.submit("mid-b", 3)
    s.submit("mid-a", 3)
    assert [s.next_ready() for _ in range(4)] == ["alpha", "mid-b", "mid-a", "zeta"]
    assert s.next_ready() is None


def test_backoff_is_exponential_from_base_and_capped():
    s = Scheduler(clock=Clock(), base_backoff=1.0, max_backoff=10.0, dedup_window=0)
    assert [s.backoff_for(n) for n in (1, 2, 3, 4, 5, 6)] == [1.0, 2.0, 4.0, 8.0, 10.0, 10.0]


def test_failed_job_waits_out_backoff_without_blocking_others():
    clk = Clock()
    s = Scheduler(clock=clk, base_backoff=2.0, dedup_window=0)
    s.submit("flaky", 0)
    assert s.next_ready() == "flaky"
    assert s.fail("flaky") == 2.0
    s.submit("other", 9)
    assert s.next_ready() == "other"    # flaky (better prio) is still backing off
    assert s.next_ready() is None
    clk.t = 2.0
    assert s.next_ready() == "flaky"


def test_success_resets_attempts():
    s = Scheduler(clock=Clock(), dedup_window=0)
    s.fail("j")
    s.fail("j")
    s.next_ready()
    s.succeed("j")
    assert s.fail("j") == 1.0


def test_dedup_refuses_pending_and_recent_resubmits():
    clk = Clock()
    s = Scheduler(clock=clk, dedup_window=5.0)
    assert s.submit("sync") is True
    assert s.submit("sync") is False           # pending
    assert s.next_ready() == "sync"
    clk.t = 4.9
    assert s.submit("sync") is False           # inside the window
    clk.t = 5.0
    assert s.submit("sync") is True            # window elapsed
    assert s.pending() == ["sync"]
