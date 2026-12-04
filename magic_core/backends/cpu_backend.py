"""A chat backend that runs a GGUF on the CPU in a CUDA-isolated subprocess
(zero VRAM), so it runs CONCURRENTLY with the GPU primary -- an offload helper
for cheap, frequent calls (intent classify, grounding, a 2nd plan draft)
instead of the swap a second GPU model would need. Mirrors embed.py's proven
subprocess pattern. Never raises -- a dead worker returns an error result.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from .base import ModelBackend, ModelInfo, GenerationResult

# Cap how many CPU model workers stay resident at once. Each holds its GGUF
# in RAM. The hive loads a specialist's model on demand and evicts the
# least-recently-used unpinned worker past the cap.
#   * hard pin (`pin: true`, the tiny 1.5B classifier): never evicted.
#   * soft pin (`pin_min_ram_gb: N` and MemTotal >= N GB, the 4B Hive worker on
#     the 31GiB box): survives LRU/cap eviction, but the low-RAM safety floor
#     and /deep's RAM pause (_evict_all_nonpinned) still evict it.
# On the old ~8GB box (cap 2) nothing is soft-pinned, so nothing changes there.
LARGE_RAM_GB = 24


def total_ram_gb() -> Optional[float]:
    try:
        with open("/proc/meminfo") as _f:
            for _line in _f:
                if _line.startswith("MemTotal:"):
                    return int(_line.split()[1]) / (1024 * 1024)
    except Exception:
        pass
    return None


def _default_max_resident() -> int:
    # >=24GB RAM: 3 CPU workers (pinned 1.5B + soft-pinned 4B + 1 dynamic slot
    # for the coder / CPU cast voice); 2 on an ~8GB box to avoid OOM.
    _gb = total_ram_gb()
    if _gb is None:
        return 2
    return 3 if _gb >= LARGE_RAM_GB else 2


_MAX_RESIDENT = int(os.environ.get("MAGIC_CPU_MAX_RESIDENT", str(_default_max_resident())))
_RESIDENT: list = []
_RESIDENT_LOCK = threading.Lock()


def _avail_mb():
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except Exception:
        return None
    return None


def _evict_all_nonpinned(exclude=None):
    with _RESIDENT_LOCK:
        for b in list(_RESIDENT):
            if b is exclude or getattr(b, "_pinned", False):
                continue
            if b._lock.acquire(blocking=False):
                try:
                    try:
                        _RESIDENT.remove(b)
                    except ValueError:
                        pass
                    try:
                        b._stop()
                    except Exception:
                        pass
                finally:
                    b._lock.release()

_READY_TIMEOUT = 240.0   # CPU load of a 4B is slow the first time
_GEN_TIMEOUT = 180.0


def _readline_t(stream, timeout: float):
    """(line or None, reader thread). On a timeout the thread is still blocked in
    readline() and will consume exactly the next line the worker writes -- the
    timed-out request's late reply -- which keeps the 1-request/1-line protocol
    in sync without killing the worker."""
    box: list = []

    def _read():
        try:
            box.append(stream.readline())
        except Exception:
            box.append(None)

    t = threading.Thread(target=_read, daemon=True)
    t.start()
    t.join(timeout=timeout)
    if t.is_alive():
        return None, t
    return (box[0] if box else None), t


def _readline(stream, timeout: float) -> Optional[str]:
    """Blocking readline with a hard deadline via a worker thread."""
    return _readline_t(stream, timeout)[0]


# Background CPU lane limits (Hive workers: no explicit n_threads in models.yaml).
# llama-cpp defaults n_threads_batch to cpu_count(), so a 4B prefill grabbed all
# 8 threads of the i3-10100 and starved Gemma 4's CPU-offloaded experts. Pin
# background workers to the LAST N logical CPUs at a lower priority so the
# foreground MoE keeps the cores. Workers with an explicit n_threads (e.g. the
# private-mode CPU cast voice) are foreground voices and are left alone.
def _bg_cpu_count() -> int:
    try:
        return max(0, int(os.environ.get("MAGIC_CPU_BG_CPUS", "2")))
    except ValueError:
        return 2


def _bg_nice() -> int:
    try:
        return max(0, min(19, int(os.environ.get("MAGIC_CPU_BG_NICE", "10"))))
    except ValueError:
        return 10


def _bg_cpuset() -> Optional[set]:
    n = _bg_cpu_count()
    try:
        cpus = sorted(os.sched_getaffinity(0))
    except Exception:
        return None
    if n <= 0 or n >= len(cpus):
        return None
    return set(cpus[-n:])


def _apply_bg_limits(pid: int) -> dict:
    """Affinity + nice for every thread of `pid` (threads spawned later inherit
    from the main thread). Best-effort; returns what was applied."""
    applied: dict = {}
    cpus = _bg_cpuset()
    nice = _bg_nice()
    try:
        tids = [int(t) for t in os.listdir(f"/proc/{pid}/task")]
    except Exception:
        tids = [pid]
    for tid in tids:
        if cpus:
            try:
                os.sched_setaffinity(tid, cpus)
                applied["cpus"] = sorted(cpus)
            except Exception:
                pass
        if nice:
            try:
                os.setpriority(os.PRIO_PROCESS, tid, nice)
                applied["nice"] = nice
            except Exception:
                pass
    return applied


class CpuChatBackend(ModelBackend):
    def __init__(self, info: ModelInfo, model_path: str, n_ctx: int = 8192,
                 pinned: bool = False, soft_pinned: bool = False):
        super().__init__(info)
        self._model_path = model_path
        self._n_ctx = n_ctx
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._pinned = pinned
        self._soft_pinned = soft_pinned   # LRU-exempt only; low-RAM floor still evicts
        self._last_used = 0.0
        # A pinned/soft-pinned worker is never torn down on a request timeout:
        # the blocked reader of the late reply is parked here and drained first.
        self._stale_reader: Optional[threading.Thread] = None
        self._stale_since = 0.0
        self._bg_limits: dict = {}

    def _register_resident(self) -> None:
        """Mark this worker resident and evict LRU non-pinned ones past the
        cap, so several CPU specialist models never OOM the box."""
        with _RESIDENT_LOCK:
            if self not in _RESIDENT:
                _RESIDENT.append(self)
            while len(_RESIDENT) > _MAX_RESIDENT:
                victims = sorted((b for b in _RESIDENT
                                  if b is not self and not b._pinned
                                  and not getattr(b, "_soft_pinned", False)),
                                 key=lambda b: b._last_used)
                # only evict a worker that is NOT mid-request: if we can grab
                # its lock it's idle; if every candidate is busy, stay over-cap
                # rather than kill an active generation.
                v = None
                for cand in victims:
                    if cand._lock.acquire(blocking=False):
                        v = cand
                        break
                if v is None:
                    break
                try:
                    try:
                        _RESIDENT.remove(v)
                    except ValueError:
                        pass
                    try:
                        v._stop()   # frees its RAM
                    except Exception:
                        pass
                finally:
                    v._lock.release()

    def _forget_resident(self) -> None:
        with _RESIDENT_LOCK:
            try:
                _RESIDENT.remove(self)
            except ValueError:
                pass

    @property
    def is_cpu(self) -> bool:
        return True

    def _keeps_resident(self) -> bool:
        return bool(getattr(self, "_pinned", False) or getattr(self, "_soft_pinned", False))

    def _drain_stale(self, wait_s: float) -> bool:
        """True when no timed-out reply is still pending on the pipe."""
        t = getattr(self, "_stale_reader", None)
        if t is None:
            return True
        if t.is_alive():
            t.join(timeout=max(0.0, wait_s))
        if t.is_alive():
            if time.monotonic() - self._stale_since > _GEN_TIMEOUT:
                self._stop()            # genuinely hung -- only now tear it down
                return True
            return False
        self._stale_reader = None
        return True

    def _ensure(self, ready_timeout: float = _READY_TIMEOUT) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            if not self._drain_stale(ready_timeout):
                return False            # still finishing a timed-out request
            if self._proc is not None and self._proc.poll() is None:
                self._last_used = time.monotonic()
                return True
        env = dict(os.environ)
        env["CUDA_VISIBLE_DEVICES"] = ""   # the whole point: zero VRAM
        # Spawn as `-m` from the repo root (like the embed worker) so the repo
        # root -- not magic_core/ -- is on sys.path; otherwise magic_core/
        # inspect.py shadows the stdlib `inspect` that llama_cpp needs.
        repo_root = str(Path(__file__).resolve().parent.parent.parent)
        try:
            if not getattr(self, "_pinned", False):
                _av = _avail_mb()
                _min_ram = (os.environ.get("MAGIC_CPU_MIN_RAM_MB")
                            or os.environ.get("GREMLIN_CPU_MIN_RAM_MB", "2200"))
                if _av is not None and _av < int(_min_ram):
                    _evict_all_nonpinned(exclude=self)  # CALIBRATION §1: don't swap-thrash
            cmd = [sys.executable, "-m", "magic_core._cpu_chat_worker",
                   self._model_path, str(self._n_ctx)]
            nthreads = getattr(self.info, "n_threads", None)
            if nthreads:
                cmd.append(str(int(nthreads)))
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, bufsize=1, env=env, cwd=repo_root)
        except Exception:
            self._proc = None
            return False
        ready = _readline(self._proc.stdout, ready_timeout)
        if (ready or "").strip() != "READY":
            self._stop()
            return False
        self._last_used = time.monotonic()
        self._register_resident()
        if not getattr(self.info, "n_threads", None):
            self._bg_limits = _apply_bg_limits(self._proc.pid)
        return True

    def _stop(self) -> None:
        p, self._proc = self._proc, None
        self._stale_reader = None
        if p is None:
            return
        try:
            if p.stdin:
                p.stdin.close()
        except Exception:
            pass
        try:
            p.terminate()
            p.wait(timeout=3)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass

    def _request(self, req: dict, timeout: Optional[float] = None) -> dict:
        deadline = (time.monotonic() + float(timeout)) if timeout is not None else None
        if deadline is not None:
            wait_s = max(0.0, deadline - time.monotonic())
            if not self._lock.acquire(timeout=wait_s):
                return {"error": "cpu worker timed out (busy)"}
        else:
            self._lock.acquire()
        try:
            self._last_used = time.monotonic()
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return {"error": "cpu worker timed out"}
            cold = not (self._proc is not None and self._proc.poll() is None)
            # A cold model load is NOT part of the request budget: load with the
            # full READY timeout, then start the request clock. (Counting the
            # load killed a slow-loading 4B mid-load and reloaded it every time.)
            if cold:
                ready_timeout = _READY_TIMEOUT
            elif deadline is not None:
                ready_timeout = min(_READY_TIMEOUT, max(0.0, deadline - time.monotonic()))
            else:
                ready_timeout = _READY_TIMEOUT
            if not self._ensure(ready_timeout=ready_timeout):
                return {"error": "cpu worker unavailable"}
            if cold and timeout is not None:
                deadline = time.monotonic() + float(timeout)
            if deadline is not None:
                gen_timeout = deadline - time.monotonic()
                if gen_timeout <= 0:
                    return {"error": "cpu worker timed out"}
            else:
                gen_timeout = _GEN_TIMEOUT
            try:
                self._proc.stdin.write(json.dumps(req) + "\n")
                self._proc.stdin.flush()
            except Exception as e:
                self._stop()
                return {"error": str(e)}
            line, reader = _readline_t(self._proc.stdout, gen_timeout)
            if line is None:
                if self._keeps_resident() and reader.is_alive() and self._proc.poll() is None:
                    # Fail THIS request cleanly; keep the resident process. The
                    # parked reader swallows its late reply before the next use.
                    self._stale_reader = reader
                    self._stale_since = time.monotonic()
                    return {"error": "cpu worker timed out"}
                self._stop()
                return {"error": "cpu worker timed out"}
            try:
                return json.loads(line)
            except Exception:
                return {"error": "bad worker response"}
        finally:
            self._lock.release()

    async def generate(self, prompt, system=None, max_tokens=1536,
                       temperature=0.7, grammar=None, history=None,
                       timeout: Optional[float] = None) -> GenerationResult:
        import asyncio
        req = {"prompt": prompt, "system": system, "max_tokens": max_tokens,
               "temperature": temperature, "history": history or []}
        # Grammar crosses the pipe as a SPEC (compiled grammars can't serialize):
        # a JSON-schema dict or a raw GBNF string; the worker compiles it. A
        # pre-compiled LlamaGrammar is dropped (unconstrained -- still safe).
        if isinstance(grammar, dict):
            req["grammar_schema"] = grammar
        elif isinstance(grammar, str):
            req["grammar_gbnf"] = grammar
        t0 = time.monotonic()
        res = await asyncio.to_thread(self._request, req, timeout)
        if "error" in res:
            return GenerationResult(model=self.info.name, text="", error=res["error"])
        return GenerationResult(model=self.info.name, text=res.get("text", ""),
                                meta={"device": "cpu", "secs": round(time.monotonic() - t0, 1)})

    async def generate_stream(self, prompt, system=None, max_tokens=1536,
                              temperature=0.7, grammar=None, history=None,
                              timeout: Optional[float] = None):
        """Stream token deltas from the CUDA-isolated CPU worker live over SSE."""
        import asyncio
        loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue()
        stop_ev = threading.Event()
        _DONE = object()
        req = {
            "prompt": prompt,
            "system": system,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "history": history or [],
            "stream": True,
        }
        if isinstance(grammar, dict):
            req["grammar_schema"] = grammar
        elif isinstance(grammar, str):
            req["grammar_gbnf"] = grammar

        def _stream_run():
            deadline = (time.monotonic() + float(timeout)) if timeout is not None else None
            if deadline is not None:
                wait_s = max(0.0, deadline - time.monotonic())
                if not self._lock.acquire(timeout=wait_s):
                    loop.call_soon_threadsafe(q.put_nowait, RuntimeError("cpu worker timed out (busy)"))
                    loop.call_soon_threadsafe(q.put_nowait, _DONE)
                    return
            else:
                self._lock.acquire()
            completed_clean = False
            try:
                self._last_used = time.monotonic()
                rem_ready = min(_READY_TIMEOUT, max(0.1, deadline - time.monotonic())) if deadline else _READY_TIMEOUT
                if not self._ensure(ready_timeout=rem_ready):
                    loop.call_soon_threadsafe(q.put_nowait, RuntimeError("cpu worker unavailable"))
                    return
                self._proc.stdin.write(json.dumps(req) + "\n")
                self._proc.stdin.flush()
                while not stop_ev.is_set():
                    gen_timeout = max(0.1, deadline - time.monotonic()) if deadline else _GEN_TIMEOUT
                    line = _readline(self._proc.stdout, gen_timeout)
                    if line is None:
                        self._stop()
                        loop.call_soon_threadsafe(q.put_nowait, RuntimeError("cpu worker timed out"))
                        return
                    try:
                        msg = json.loads(line)
                    except Exception:
                        loop.call_soon_threadsafe(q.put_nowait, RuntimeError("bad worker response"))
                        return
                    if "error" in msg:
                        loop.call_soon_threadsafe(q.put_nowait, RuntimeError(msg["error"]))
                        return
                    if msg.get("delta"):
                        loop.call_soon_threadsafe(q.put_nowait, str(msg["delta"]))
                    if msg.get("done"):
                        completed_clean = True
                        return
            except Exception as e:
                loop.call_soon_threadsafe(q.put_nowait, e)
            finally:
                if not completed_clean and stop_ev.is_set():
                    self._stop()  # discard remaining unread stream lines if caller aborted mid-turn
                self._lock.release()
                loop.call_soon_threadsafe(q.put_nowait, _DONE)

        fut = loop.run_in_executor(None, _stream_run)
        try:
            while True:
                item = await q.get()
                if item is _DONE:
                    break
                if isinstance(item, BaseException):
                    raise item
                yield item
        finally:
            stop_ev.set()
            try:
                await fut
            except Exception:
                pass

    def _warmup_locked(self) -> None:
        with self._lock:
            self._ensure()

    def _unload_locked(self) -> None:
        with self._lock:
            self._stop()

    async def warmup(self) -> None:
        import asyncio
        await asyncio.to_thread(self._warmup_locked)

    async def unload(self) -> None:
        import asyncio
        await asyncio.to_thread(self._unload_locked)
        self._forget_resident()
