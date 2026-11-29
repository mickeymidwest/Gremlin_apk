"""Out-of-band runtime cancellation, process-group tracking, and /override end.

Thread-safe and lock-free with respect to chat/LLM/VRAM locks so an emergency
``/override end`` or ``POST /override/end`` fires instantaneously even while a
turn or subprocess is wedged.
"""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from typing import Any, Callable, Optional

_LOCK = threading.RLock()
cancel_event = threading.Event()
_RUN_EPOCH = 0

# pid -> (proc, label, pgid)
_PROCESSES: dict[int, tuple[Any, str, Optional[int]]] = {}
# id(obj) -> (task_or_future, label)
_TASKS: dict[int, tuple[Any, str]] = {}


class CancelledError(RuntimeError):
    """Raised when an active loop or subprocess is aborted via /override end."""


def current_epoch() -> int:
    with _LOCK:
        return _RUN_EPOCH


def begin_turn() -> int:
    """Clear active cancel latch for a new turn and return the active epoch."""
    with _LOCK:
        cancel_event.clear()
        return _RUN_EPOCH


def reset_cancel() -> int:
    """Clear the cancel latch cleanly and return the current epoch."""
    with _LOCK:
        cancel_event.clear()
        return _RUN_EPOCH


def is_cancelled(epoch: Optional[int] = None) -> bool:
    """True if global cancel is latched or `epoch` predates the latest abort."""
    if cancel_event.is_set():
        return True
    if epoch is not None:
        with _LOCK:
            return epoch < _RUN_EPOCH
    return False


def _safe_pgid(pid: int) -> Optional[int]:
    try:
        pgid = os.getpgid(pid)
        my_pgid = os.getpgid(0)
        if pgid > 0 and pgid != my_pgid and pgid != os.getpid():
            return pgid
    except OSError:
        pass
    return None


def register_process(proc: Any, label: str = "") -> None:
    """Register a Popen / asyncio Process so /override end can kill its PGID."""
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return
    pgid = _safe_pgid(pid)
    with _LOCK:
        _PROCESSES[pid] = (proc, str(label or f"pid:{pid}"), pgid)


def unregister_process(proc: Any) -> None:
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int):
        return
    with _LOCK:
        _PROCESSES.pop(pid, None)


def register_task(task_or_future: Any, label: str = "") -> None:
    if task_or_future is None:
        return
    with _LOCK:
        _TASKS[id(task_or_future)] = (task_or_future, str(label or "task"))


def unregister_task(task_or_future: Any) -> None:
    if task_or_future is None:
        return
    with _LOCK:
        _TASKS.pop(id(task_or_future), None)


def _proc_alive(proc: Any, pid: int) -> bool:
    poll_fn = getattr(proc, "poll", None)
    if callable(poll_fn):
        try:
            return poll_fn() is None
        except Exception:
            pass
    rc = getattr(proc, "returncode", None)
    if rc is not None:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _signal_target(proc: Any, pid: int, pgid: Optional[int], sig: int) -> bool:
    """Send `sig` to the child's process group (never self), falling back to proc."""
    my_pgid = None
    try:
        my_pgid = os.getpgid(0)
    except OSError:
        pass
    if pgid and pgid > 0 and pgid != my_pgid and pgid != os.getpid():
        try:
            os.killpg(pgid, sig)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        except OSError:
            pass
    try:
        if sig == signal.SIGKILL and callable(getattr(proc, "kill", None)):
            proc.kill()
            return True
        if sig == signal.SIGTERM and callable(getattr(proc, "terminate", None)):
            proc.terminate()
            return True
        os.kill(pid, sig)
        return True
    except (ProcessLookupError, OSError):
        return False


def run_cancellable(
    cmd: Any,
    *,
    cwd: Optional[str] = None,
    env: Optional[dict[str, str]] = None,
    input: Optional[str] = None,
    text: bool = True,
    timeout: Optional[float] = None,
    label: str = "",
    shell: bool = False,
    preexec_fn: Optional[Callable[[], Any]] = None,
) -> subprocess.CompletedProcess:
    """Run a subprocess in its own session/PGID with live cancellation checks."""
    epoch = current_epoch()
    if is_cancelled(epoch):
        raise CancelledError("Aborted by /override end.")

    popen_kw: dict[str, Any] = {
        "cwd": cwd,
        "env": env,
        "shell": shell,
        "stdin": subprocess.PIPE if input is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": text,
    }
    if preexec_fn is not None:
        popen_kw["preexec_fn"] = preexec_fn
    else:
        popen_kw["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kw)
    register_process(proc, label or (cmd if isinstance(cmd, str) else " ".join(str(c) for c in cmd[:3])))
    pgid = _safe_pgid(proc.pid)

    t0 = time.monotonic()
    in_pending = input
    try:
        while True:
            if is_cancelled(epoch):
                _signal_target(proc, proc.pid, pgid, signal.SIGTERM)
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    _signal_target(proc, proc.pid, pgid, signal.SIGKILL)
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
                raise CancelledError("Aborted by /override end.")

            remaining: Optional[float] = 0.1
            if timeout is not None:
                elapsed = time.monotonic() - t0
                if elapsed >= timeout:
                    _signal_target(proc, proc.pid, pgid, signal.SIGKILL)
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
                    raise subprocess.TimeoutExpired(cmd, timeout)
                remaining = min(0.1, max(0.01, timeout - elapsed))

            try:
                out, err = proc.communicate(input=in_pending, timeout=remaining)
                return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
            except subprocess.TimeoutExpired:
                in_pending = None  # already flushed or waiting
                continue
    finally:
        unregister_process(proc)


def trigger_override_end(reason: str = "user /override end", *, grace_s: float = 1.5) -> dict[str, Any]:
    """Out-of-band kill switch: latch cancel, terminate tracked PGIDs, cancel tasks,
    and auto-deny pending HITL approvals cleanly."""
    global _RUN_EPOCH
    with _LOCK:
        _RUN_EPOCH += 1
        new_epoch = _RUN_EPOCH
        cancel_event.set()
        tracked_procs = list(_PROCESSES.items())
        tracked_tasks = list(_TASKS.items())

    cancelled_tasks = 0
    for _, (task_obj, _) in tracked_tasks:
        cancel_fn = getattr(task_obj, "cancel", None)
        if callable(cancel_fn):
            try:
                if cancel_fn():
                    cancelled_tasks += 1
            except Exception:
                pass

    # Cancel any Futures tracked in job_control cleanly without touching magic.service itself.
    try:
        from . import job_control as _jc
        with _jc._lock:
            jc_items = list(_jc._running.items())
        for fut, _ in jc_items:
            try:
                if fut.cancel():
                    cancelled_tasks += 1
            except Exception:
                pass
    except Exception:
        pass

    killed_processes: list[str] = []
    sent_pids: list[tuple[int, Any, str, Optional[int]]] = []
    for pid, (proc, label, pgid) in tracked_procs:
        if _proc_alive(proc, pid):
            eff_pgid = pgid or _safe_pgid(pid)
            _signal_target(proc, pid, eff_pgid, signal.SIGTERM)
            sent_pids.append((pid, proc, label, eff_pgid))

    if sent_pids:
        deadline = time.monotonic() + max(0.05, float(grace_s))
        while time.monotonic() < deadline:
            if not any(_proc_alive(proc, pid) for pid, proc, _, _ in sent_pids):
                break
            time.sleep(0.05)
        for pid, proc, label, eff_pgid in sent_pids:
            if _proc_alive(proc, pid):
                _signal_target(proc, pid, eff_pgid, signal.SIGKILL)
            try:
                if callable(getattr(proc, "wait", None)) and isinstance(proc, subprocess.Popen):
                    proc.wait(timeout=0.3)
            except Exception:
                pass
            killed_processes.append(f"{label} (pid {pid})")
            with _LOCK:
                _PROCESSES.pop(pid, None)

    cleared_approvals = 0
    try:
        from . import approvals as _approvals
        for ap in _approvals.list_pending():
            aid = ap.get("approval_id")
            if aid and _approvals.resolve(str(aid), "deny", note=reason) is not None:
                cleared_approvals += 1
    except Exception:
        pass

    return {
        "ok": True,
        "reason": reason,
        "epoch": new_epoch,
        "killed_processes": killed_processes,
        "cancelled_tasks": cancelled_tasks,
        "cleared_approvals": cleared_approvals,
    }
