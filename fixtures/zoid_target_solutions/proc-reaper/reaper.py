"""Run a subprocess with a timeout and clean up the WHOLE process tree.

run(cmd, timeout, grace=1.0) -> Result
  * the child starts in its own session/process group;
  * on timeout: SIGTERM the whole group, wait up to `grace` seconds, then
    SIGKILL the group (killed=True) -- grandchildren must not survive;
  * whatever the process printed before being stopped is returned (partial
    stdout/stderr), never discarded; run() itself never raises on timeout.
"""
import os
import signal
import subprocess
from dataclasses import dataclass


@dataclass
class Result:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool
    killed: bool


def _signal_group(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass


def run(cmd, timeout, grace=1.0, cwd=None):
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=True, cwd=cwd)
    try:
        out, err = proc.communicate(timeout=timeout)
        return Result(proc.returncode, out, err, False, False)
    except subprocess.TimeoutExpired:
        pass
    _signal_group(proc, signal.SIGTERM)
    killed = False
    try:
        out, err = proc.communicate(timeout=grace)
    except subprocess.TimeoutExpired:
        _signal_group(proc, signal.SIGKILL)
        killed = True
        out, err = proc.communicate()
    return Result(proc.returncode, out or "", err or "", True, killed)
