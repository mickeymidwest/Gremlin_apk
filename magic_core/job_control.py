"""Tracks jobs the server is running so /admin/abort can really stop them."""
from __future__ import annotations

import asyncio
import threading
from concurrent.futures import Future

import psutil

_GRACE_SECONDS = 3.0

# Killing these mid-run can do real damage (a half-finished pacman leaves the
# package database locked), and root-owned ones can't be signalled anyway.
PROTECTED = {"pacman", "snapper", "sudo", "systemctl"}

_GONE = (psutil.NoSuchProcess, psutil.AccessDenied)

_lock = threading.Lock()
_running: dict[Future, str] = {}


class JobAborted(Exception):
    """Raised to the request that was waiting on an aborted job."""


def submit(coro, loop: asyncio.AbstractEventLoop, label: str) -> Future:
    """Schedules coro and registers it as one step, so abort() can't run
    between the two and miss a job that has already started."""
    with _lock:
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        _running[future] = label
    return future


def untrack(future: Future) -> None:
    with _lock:
        _running.pop(future, None)


def _children() -> list:
    """This process's live descendants. Single enumeration point so tests can
    stub it and never touch unrelated processes."""
    try:
        return psutil.Process().children(recursive=True)
    except _GONE:
        return []


def _proc_label(proc) -> str:
    try:
        name = proc.name()
    except _GONE:
        name = "unknown"
    pid = getattr(proc, "pid", None)
    return f"{name} (pid {pid})" if pid is not None else str(name)


def _residual_children(attempted: list) -> list[str]:
    """Return labels for child processes still running after abort() —
    both PROTECTED processes that were intentionally spared and any
    stoppable children that survived SIGTERM/SIGKILL."""
    residual: list[str] = []
    seen_pids: set[int] = set()
    current = _children()
    for proc in current:
        try:
            name = proc.name()
            pid = getattr(proc, "pid", None)
            running = proc.is_running() if callable(getattr(proc, "is_running", None)) else True
            if not running:
                continue
            if name in PROTECTED:
                residual.append(_proc_label(proc))
                if pid is not None:
                    seen_pids.add(pid)
        except _GONE:
            pass
    for proc in attempted:
        try:
            pid = getattr(proc, "pid", None)
            if pid is not None and pid in seen_pids:
                continue
            if callable(getattr(proc, "is_running", None)) and proc.is_running():
                residual.append(_proc_label(proc))
                if pid is not None:
                    seen_pids.add(pid)
        except _GONE:
            pass
    return residual


def abort() -> dict:
    """Cancels every tracked job, then stops this process's child processes
    except PROTECTED ones. The order matters: a job blocked on a subprocess
    only sees the cancel once that subprocess is gone."""
    with _lock:
        jobs = list(_running.items())
    cancelled = [label for future, label in jobs if future.cancel()]

    children = _stoppable_children()
    for proc in children:
        try:
            proc.terminate()
        except _GONE:
            pass
    _, alive = psutil.wait_procs(children, timeout=_GRACE_SECONDS)
    for proc in alive:
        try:
            proc.kill()
        except _GONE:
            pass
    still_running = _residual_children(children)
    note = (
        f"still running: {', '.join(still_running)}"
        if still_running
        else "all tracked jobs and stoppable child processes stopped"
    )
    return {
        "cancelled": cancelled,
        "processes_stopped": len(children),
        "still_running": still_running,
        "note": note,
    }


def _stoppable_children() -> list:
    stoppable = []
    for proc in _children():
        try:
            if proc.name() not in PROTECTED:
                stoppable.append(proc)
        except _GONE:
            pass
    return stoppable
