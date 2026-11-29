import os
import signal
import sys
import time

from reaper import run


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:   # a zombie is dead for our purposes
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return False


def test_normal_and_nonzero_exit():
    r = run([sys.executable, "-c", "print('hi'); import sys; sys.exit(3)"], timeout=10)
    assert (r.returncode, r.stdout.strip(), r.timed_out, r.killed) == (3, "hi", False, False)


def test_timeout_keeps_partial_output():
    r = run([sys.executable, "-u", "-c", "print('ready'); import time; time.sleep(30)"], timeout=0.6, grace=0.5)
    assert r.timed_out and "ready" in r.stdout
    assert r.returncode == -signal.SIGTERM


def test_grandchildren_are_reaped(tmp_path):
    pidfile = tmp_path / "gc.pid"
    # the grandchild and the exec'd child both keep off the stdout pipe, so only a
    # group kill (not a pipe EOF) can end the grandchild
    script = f"sleep 30 >/dev/null 2>&1 & echo $! > '{pidfile}'; exec sleep 30 >/dev/null 2>&1"
    t0 = time.monotonic()
    r = run(["bash", "-c", script], timeout=0.6, grace=0.5)
    assert r.timed_out and time.monotonic() - t0 < 5
    gc = int(pidfile.read_text())
    try:
        time.sleep(0.1)
        assert not alive(gc), "grandchild survived"
    finally:
        try:
            os.kill(gc, signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_sigterm_ignored_escalates_to_sigkill():
    code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('armed', flush=True); time.sleep(30)"
    t0 = time.monotonic()
    r = run([sys.executable, "-c", code], timeout=0.6, grace=0.4)
    assert r.timed_out and r.killed and r.returncode == -signal.SIGKILL
    assert "armed" in r.stdout and time.monotonic() - t0 < 5
