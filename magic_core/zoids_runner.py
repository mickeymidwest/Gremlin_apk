"""On-demand Zoids Battle v2 runs from the phone, with magic.service kept up.

The 4:00 AM nightly (deploy/zoid-nightly.sh) stops magic.service for the
whole run via `heavy.sh --gpu`. A manual run from Settings can't do that --
the phone would lose its connection and its only Stop button -- so instead:

  1. `battle_gate` is set: /chat and /chat/stream answer with BUSY_MESSAGE,
     and the GPU backends refuse to load (`check_gpu_gate`), so nothing in
     this process can pull Gemma back onto the card mid-battle.
  2. every resident GPU model is unloaded (the caller passes `unload_gpu`).
  3. `zoid_loop.py --v2` runs as a managed subprocess in its own session,
     with MAGIC_APPROVAL_HEADLESS_DENY=1 and ZOID_SOURCE=manual.
  4. a waiter thread clears the gate the moment the subprocess exits, so
     chat works again immediately (the primary reloads lazily on next use).

Stop = SIGTERM to the battle process (zoids_v2 installs a handler that ends
the in-flight bout and writes a partial digest), then SIGKILL to the whole
process group after STOP_GRACE_S if it is stuck.

The gate is a process-local threading.Event on purpose: it must never leak
into the battle subprocess, which needs to load Gemma itself.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Optional

LIVE_STATUS_REL = Path("data") / "magic" / "zoids_live_status.json"
BUSY_MESSAGE = "Zoids battle is running — tap Stop Battle in Settings to chat"
STOP_GRACE_S = 10.0
VRAM_RELEASE_WAIT_S = 8.0
DEFAULT_CHAT_GUARD_MIN = 15.0
# Wall-clock cap for a manual run, matching the 4 AM timer's ZOID_MINUTES=90.
# Without it zoid_loop.py's own 180 min default applies, and a stuck run could
# hold the GPU (and block chat) for 3 h unless someone taps Stop.
MANUAL_MAX_WALL_MINUTES = 90.0

_battle_gate = threading.Event()


class BattleAlreadyRunning(RuntimeError):
    pass


class BattleGateActive(RuntimeError):
    """A GPU model load was refused because a Zoids battle owns the card."""


def battle_running() -> bool:
    return _battle_gate.is_set()


def check_gpu_gate() -> None:
    """Called by the GPU backends before loading weights."""
    if _battle_gate.is_set():
        raise BattleGateActive(BUSY_MESSAGE)


# --------------------------------------------------------------- live status

def live_status_path(root: str | Path) -> Path:
    return Path(root) / LIVE_STATUS_REL


def _idle_status() -> dict[str, Any]:
    return {
        "running": False, "pid": None, "source": "", "started_at": None,
        "current_bout": 0, "total_bouts": 0, "current_target": "",
        "passed": 0, "failed": 0, "stop_requested": False, "updated_at": None,
    }


def pid_alive(pid: Any) -> bool:
    try:
        p = int(pid)
    except (TypeError, ValueError):
        return False
    if p <= 0:
        return False
    try:
        os.kill(p, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_live_status(root: str | Path) -> dict[str, Any]:
    """Current live status; a `running` record whose pid is gone (crash,
    SIGKILL) is reported as not running rather than wedging the UI."""
    out = _idle_status()
    try:
        raw = json.loads(live_status_path(root).read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            out.update({k: raw[k] for k in raw if k in out or k in ("finished_at", "stopped_early")})
    except (OSError, ValueError):
        return out
    if out.get("running") and not pid_alive(out.get("pid")):
        out["running"] = False
        out["stale"] = True
    return out


def write_live_status(root: str | Path, **fields: Any) -> dict[str, Any]:
    """Merge `fields` into the live status file atomically (tmp + replace),
    so a reader -- or a SIGKILL mid-write -- never sees half a JSON object."""
    path = live_status_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    cur = _idle_status()
    try:
        prev = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(prev, dict):
            cur.update(prev)
    except (OSError, ValueError):
        pass
    cur.update(fields)
    cur["updated_at"] = time.time()
    fd, tmp = tempfile.mkstemp(prefix=".zoids_live_", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cur, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return cur


# -------------------------------------------------------- schedule + guard

def chat_guard_minutes() -> float:
    try:
        return max(0.0, float(os.environ.get("ZOID_ACTIVE_CHAT_GUARD_MIN", DEFAULT_CHAT_GUARD_MIN)))
    except ValueError:
        return DEFAULT_CHAT_GUARD_MIN


def nightly_preflight(root: str | Path, *, state_store=None, now: Optional[float] = None) -> tuple[str, str]:
    """Decide whether the 4 AM run may start, from SQLite alone (works with
    magic.service down). Returns (decision, detail); decision is one of
    `run`, `schedule_disabled`, `already_running`, `user_active`."""
    if state_store is None:
        from .state_db import get_state_db
        state_store = get_state_db(str(root))
    cur = float(time.time() if now is None else now)
    if not state_store.get_zoids_schedule_enabled():
        return "schedule_disabled", "auto schedule is OFF in Settings"
    pause = state_store.get_battles_pause(now=cur)
    if pause.get("paused"):
        return "schedule_disabled", f"paused from app ({pause.get('mode')})"
    live = read_live_status(root)
    if live.get("running"):
        return "already_running", f"{live.get('source') or 'a'} battle already running (pid {live.get('pid')})"
    last_chat = state_store.get_last_user_chat_ts()
    guard_s = chat_guard_minutes() * 60.0
    if last_chat is not None and guard_s > 0 and (cur - last_chat) < guard_s:
        return "user_active", f"last chat {int(cur - last_chat)}s ago (< {int(guard_s)}s guard)"
    return "run", "ok"


# ------------------------------------------------------------ manual runner

def _default_unload_gpu() -> None:  # pragma: no cover - server passes its own
    return None


class ManualRunner:
    """Owns at most one manual battle subprocess for this server process."""

    def __init__(
        self,
        root: str | Path,
        *,
        unload_gpu: Callable[[], None] = _default_unload_gpu,
        popen: Callable[..., Any] = subprocess.Popen,
        python: Optional[str] = None,
        vram_used_mb: Optional[Callable[[], Optional[float]]] = None,
        log_dir: Optional[Path] = None,
    ) -> None:
        self.root = Path(root)
        self._unload_gpu = unload_gpu
        self._popen = popen
        self._python = python or str(self.root / "venv" / "bin" / "python")
        if not Path(self._python).exists():
            self._python = sys.executable
        self._vram_used_mb = vram_used_mb
        self._log_dir = log_dir or (self.root / "data" / "zoid")
        self._lock = threading.Lock()
        self._proc: Any = None
        self._started_at: Optional[float] = None
        self._log_path: Optional[Path] = None
        self._waiter: Optional[threading.Thread] = None
        self._stopping = False
        self.last_exit_code: Optional[int] = None
        self.last_error: str = ""
        self.last_log: str = ""

    # -- state
    def is_running(self) -> bool:
        p = self._proc
        return p is not None and p.poll() is None

    def build_cmd(self, max_bouts: Optional[int]) -> list[str]:
        cmd = ["nice", "-n", "10", "ionice", "-c", "2", "-n", "7",
               self._python, str(self.root / "zoid_loop.py"), "--v2", "--no-commit",
               "--max-wall-minutes", f"{MANUAL_MAX_WALL_MINUTES:g}"]
        if max_bouts is not None:
            cmd += ["--max-bouts", str(int(max_bouts))]
        return cmd

    # -- start
    def start(self, *, max_bouts: Optional[int] = None) -> dict[str, Any]:
        with self._lock:
            if self.is_running():
                raise BattleAlreadyRunning("a Zoids battle is already running")
            live = read_live_status(self.root)
            if live.get("running"):
                raise BattleAlreadyRunning(
                    f"a {live.get('source') or 'nightly'} Zoids battle is already running (pid {live.get('pid')})")
            if live.get("stale") or live.get("stop_requested"):
                # Reap leftovers from a crashed / SIGKILLed / stopped run (dead
                # pid, or a stop flag that outlived its battle) so they can't
                # block or confuse this start.
                write_live_status(self.root, running=False, stop_requested=False)
            if max_bouts is not None and not (1 <= int(max_bouts) <= 50):
                raise ValueError("max_bouts must be 1..50")
            self.last_error = ""
            self.last_exit_code = None
            self._stopping = False

            _battle_gate.set()  # first: nothing may reload a GPU model from here on
            try:
                self._unload_gpu()
                self._log_dir.mkdir(parents=True, exist_ok=True)
                self._log_path = self._log_dir / f"manual-{time.strftime('%Y%m%d-%H%M%S')}.log"
                env = dict(os.environ)
                env["MAGIC_APPROVAL_HEADLESS_DENY"] = "1"
                env["ZOID_SOURCE"] = "manual"
                env["PYTHONUNBUFFERED"] = "1"
                logf = open(self._log_path, "ab")
                try:
                    self._proc = self._popen(
                        self.build_cmd(max_bouts), cwd=str(self.root), env=env,
                        stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                finally:
                    logf.close()
            except Exception as e:
                self._proc = None
                _battle_gate.clear()
                self.last_error = f"could not start battle: {type(e).__name__}: {e}"
                raise
            self._started_at = time.time()
            self.last_log = str(self._log_path)
            write_live_status(
                self.root, running=True, pid=int(self._proc.pid), source="manual",
                started_at=self._started_at, current_bout=0, total_bouts=int(max_bouts or 0),
                current_target="", passed=0, failed=0, stop_requested=False,
                stopped_early=False, finished_at=None,
            )
            proc = self._proc
            self._waiter = threading.Thread(target=self._wait_and_release, args=(proc,),
                                            daemon=True, name="zoids-manual-waiter")
            self._waiter.start()
            return {"pid": int(proc.pid), "log": str(self._log_path)}

    def _wait_and_release(self, proc: Any) -> None:
        try:
            rc = proc.wait()
        except Exception:
            rc = None
        self.last_exit_code = rc
        if rc not in (0, None) and not self._stopping:
            # Crashed / failed on its own (not via Stop): say so in /zoids/status
            # instead of silently going back to Idle.
            self.last_error = f"battle exited with code {rc}" + (
                f": {self._log_tail()}" if self._log_tail() else "") + (
                f" (log: {self.last_log})" if self.last_log else "")
        self._finalize(proc)

    def _log_tail(self) -> str:
        try:
            lines = [ln.strip() for ln in Path(self.last_log).read_text(
                encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            return lines[-1][-240:] if lines else ""
        except (OSError, TypeError):
            return ""

    def _finalize(self, proc: Any) -> None:
        with self._lock:
            if self._proc is proc:
                _battle_gate.clear()
                live = read_live_status(self.root)
                if live.get("pid") in (None, getattr(proc, "pid", None)):
                    # stop_requested only means something while a battle runs;
                    # leaving it true made the app disable Start after a Stop.
                    write_live_status(self.root, running=False, stop_requested=False,
                                      finished_at=time.time())

    # -- stop
    def stop(self, *, grace_s: float = STOP_GRACE_S) -> dict[str, Any]:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            _battle_gate.clear()
            return {"stopped": False, "detail": "no manual battle running"}
        self._stopping = True
        write_live_status(self.root, stop_requested=True)
        vram_before = self._vram_used_mb() if self._vram_used_mb else None
        killed = False
        try:
            proc.send_signal(signal.SIGTERM)  # zoids_v2's handler ends the bout cleanly
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            killed = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)  # whole group: pytest/sandbox children too
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass
        self._wait_vram_release(vram_before)
        if self._waiter is not None:
            self._waiter.join(timeout=2.0)
        self._finalize(proc)  # idempotent with the waiter
        return {"stopped": True, "killed": killed, "exit_code": proc.poll()}

    def _wait_vram_release(self, before: Optional[float]) -> None:
        """The driver frees a dead process's VRAM asynchronously; give it a
        bounded moment so the next chat's Gemma load doesn't OOM."""
        if self._vram_used_mb is None or before is None:
            return
        deadline = time.monotonic() + VRAM_RELEASE_WAIT_S
        while time.monotonic() < deadline:
            cur = self._vram_used_mb()
            if cur is None or cur < before - 1024.0 or cur < 1024.0:
                return
            time.sleep(0.5)


def status_payload(root: str | Path, *, state_store, runner: Optional[ManualRunner] = None) -> dict[str, Any]:
    """Body for GET /zoids/status (also returned by schedule/start/stop)."""
    live = read_live_status(root)
    running = bool(live.get("running")) or bool(runner and runner.is_running())
    started = live.get("started_at")
    elapsed = round(time.time() - float(started), 1) if (running and started) else None
    try:
        from .magic import zoids_v2 as _zv2
        latest = _zv2.read_latest_battle_digest(root)
        last_digest = _zv2.format_morning_digest(latest) if latest else "No Zoids battle runs recorded yet."
    except Exception:
        last_digest = ""
    pause = state_store.get_battles_pause()
    return {
        "ok": True,
        "running": running,
        "gate_active": battle_running(),
        "source": str(live.get("source") or ""),
        "pid": live.get("pid") if running else None,
        "current_bout": int(live.get("current_bout") or 0),
        "total_bouts": int(live.get("total_bouts") or 0),
        "current_target": str(live.get("current_target") or ""),
        "passed": int(live.get("passed") or 0),
        "failed": int(live.get("failed") or 0),
        "stop_requested": bool(live.get("stop_requested")) and running,
        "elapsed_s": elapsed,
        "schedule_enabled": bool(state_store.get_zoids_schedule_enabled()) and pause.get("mode") != "paused",
        "pause_mode": str(pause.get("mode") or "active"),
        "paused_until": pause.get("paused_until"),
        "last_user_chat_ts": state_store.get_last_user_chat_ts(),
        "active_chat_guard_min": chat_guard_minutes(),
        "last_digest_summary": last_digest,
        "stopped_early": bool(live.get("stopped_early")) and not running,
        "last_error": (runner.last_error if runner else "") if not running else "",
        "last_exit_code": runner.last_exit_code if runner else None,
        "last_log": runner.last_log if runner else "",
    }
