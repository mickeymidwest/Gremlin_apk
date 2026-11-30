"""Lightweight pure-Python hardware vitals watcher (`magic_core/hardware_pulse.py`).

Samples box vitals every `MAGIC_PULSE_INTERVAL_S` (default 60s) in a daemon thread
with a 60-sample in-memory ring buffer (~1 hour of 1-minute history) and zero LLM
or VRAM overhead.

Raises 30-minute cooldown-gated alerts into `StateDB.record_alert` (`alert_type="hardware_pulse"`)
on real threshold breaches and provides a 1-line dynamic context stamp only when
an anomaly is active or the user asks about box performance/thermals/resources.
"""
from __future__ import annotations

from collections import deque
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Optional

from . import state_db as _state_db

DEFAULT_INTERVAL_S = 60.0
DEFAULT_COOLDOWN_S = 1800.0  # 30 minutes per anomaly key
SYSTEMD_CHECK_INTERVAL_S = 300.0  # 5 minutes
RING_BUFFER_MAXLEN = 60

_VITALS_QUERY_RE = re.compile(
    r"\b(?:cpu|gpu|ram|vram|memory|swap|disk|drive|storage|nvme|ssd"
    r"|temp|temps|temperature|thermal|thermals|hot|heat|overheating|fan|fans|spinning|pinning"
    r"|load|lag|laggy|slow|sluggish|stutter|throttl\w*|vitals|pulse|health|resources?"
    r"|utilization|usage|box\s+health|system\s+health|how(?:'s| is)\s+(?:the\s+)?(?:box|machine|system|pc|server|rig)\s+(?:running|doing))\b",
    re.I,
)


def read_cpu_temp_c() -> Optional[float]:
    """Read maximum plausible CPU package/core temperature in °C from sysfs."""
    temps: list[float] = []
    try:
        for p in Path("/sys/class/hwmon").glob("hwmon*/temp*_input"):
            try:
                raw = int(p.read_text(encoding="utf-8").strip())
                val = raw / 1000.0 if raw > 1000 else float(raw)
                if 10.0 <= val <= 125.0:
                    temps.append(val)
            except (OSError, ValueError):
                continue
    except OSError:
        pass
    try:
        for p in Path("/sys/class/thermal").glob("thermal_zone*/temp"):
            try:
                raw = int(p.read_text(encoding="utf-8").strip())
                val = raw / 1000.0 if raw > 1000 else float(raw)
                if 10.0 <= val <= 125.0:
                    temps.append(val)
            except (OSError, ValueError):
                continue
    except OSError:
        pass
    return round(max(temps), 1) if temps else None


def read_meminfo() -> dict[str, float]:
    """Parse `/proc/meminfo` for RAM and Swap metrics in MiB and GiB."""
    kv: dict[str, int] = {}
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    key = parts[0].rstrip(":")
                    try:
                        kv[key] = int(parts[1])  # KiB
                    except ValueError:
                        continue
    except OSError:
        pass
    mem_total_mib = round(kv.get("MemTotal", 0) / 1024.0, 1)
    mem_avail_mib = round(kv.get("MemAvailable", kv.get("MemFree", 0)) / 1024.0, 1)
    mem_used_mib = max(0.0, round(mem_total_mib - mem_avail_mib, 1))
    mem_used_pct = round((mem_used_mib / mem_total_mib) * 100.0, 1) if mem_total_mib > 0 else 0.0

    swap_total_mib = round(kv.get("SwapTotal", 0) / 1024.0, 1)
    swap_free_mib = round(kv.get("SwapFree", 0) / 1024.0, 1)
    swap_used_mib = max(0.0, round(swap_total_mib - swap_free_mib, 1))
    return {
        "ram_total_mib": mem_total_mib,
        "ram_avail_mib": mem_avail_mib,
        "ram_used_mib": mem_used_mib,
        "ram_total_gib": round(mem_total_mib / 1024.0, 1),
        "ram_avail_gib": round(mem_avail_mib / 1024.0, 1),
        "ram_used_gib": round(mem_used_mib / 1024.0, 1),
        "ram_used_pct": mem_used_pct,
        "swap_total_mib": swap_total_mib,
        "swap_used_mib": swap_used_mib,
    }


def read_disk_vitals() -> dict[str, Any]:
    """Read free GiB and used % on `/` and `/home`."""
    out: dict[str, Any] = {}
    for label, path in (("root", "/"), ("home", "/home")):
        try:
            u = shutil.disk_usage(path)
            used_pct = round(((u.total - u.free) / u.total) * 100.0, 1) if u.total > 0 else 0.0
            free_gib = round(u.free / (1024.0 ** 3), 1)
            out[f"{label}_used_pct"] = used_pct
            out[f"{label}_free_gib"] = free_gib
        except OSError:
            out[f"{label}_used_pct"] = 0.0
            out[f"{label}_free_gib"] = 0.0
    return out


def read_gpu_vitals(timeout_s: float = 2.0) -> dict[str, Any]:
    """Query GPU VRAM, temp, and utilization via `nvidia-smi` with 2s timeout."""
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.used,memory.total,temperature.gpu,utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "nvidia-smi failed").strip().splitlines()
            return {
                "vram_used_mib": None,
                "vram_total_mib": None,
                "gpu_temp_c": None,
                "gpu_util_pct": None,
                "gpu_error": err[0][:160] if err else f"rc={proc.returncode}",
            }
        first = (proc.stdout or "").strip().splitlines()
        if not first:
            return {
                "vram_used_mib": None,
                "vram_total_mib": None,
                "gpu_temp_c": None,
                "gpu_util_pct": None,
                "gpu_error": "empty output",
            }
        cols = [c.strip() for c in first[0].split(",")]
        def _num(idx: int) -> Optional[float]:
            if idx >= len(cols):
                return None
            try:
                return round(float(cols[idx]), 1)
            except ValueError:
                return None
        return {
            "vram_used_mib": _num(0),
            "vram_total_mib": _num(1),
            "gpu_temp_c": _num(2),
            "gpu_util_pct": _num(3),
            "gpu_error": None,
        }
    except Exception as exc:
        return {
            "vram_used_mib": None,
            "vram_total_mib": None,
            "gpu_temp_c": None,
            "gpu_util_pct": None,
            "gpu_error": f"{type(exc).__name__}: {exc}"[:160],
        }


def read_failed_user_units(timeout_s: float = 2.0) -> tuple[int, list[str]]:
    """Count failed `systemd --user` units."""
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "--failed", "--no-legend", "--plain"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode != 0:
            return 0, []
        units: list[str] = []
        for ln in (proc.stdout or "").splitlines():
            parts = ln.strip().split()
            if parts and parts[0].endswith((".service", ".timer", ".socket", ".target")):
                units.append(parts[0])
        return len(units), units[:8]
    except Exception:
        return 0, []


def evaluate_anomalies(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Evaluate threshold rules against a pulse snapshot.

    Thresholds:
      - CPU temp >= 85°C
      - 5m load average > 1.75 * cpu_cores
      - RAM available < 2.0 GiB (2048 MiB)
      - Swap usage grows by >= 512 MiB within 5 minutes
      - Disk usage >= 90% on / or /home
      - GPU temp >= 83°C
      - Failed systemd --user unit detected
    """
    anomalies: list[dict[str, Any]] = []
    cpu_temp = snapshot.get("cpu_temp_c")
    if cpu_temp is not None and float(cpu_temp) >= 85.0:
        anomalies.append({
            "key": "cpu_temp_high",
            "severity": "high",
            "title": f"CPU temperature high ({cpu_temp:.1f}°C >= 85°C)",
            "value": float(cpu_temp),
        })

    cores = max(1, int(snapshot.get("cpu_cores") or (os.cpu_count() or 1)))
    load_5m = float(snapshot.get("load_5m") or 0.0)
    load_limit = round(1.75 * cores, 2)
    if load_5m > load_limit:
        anomalies.append({
            "key": "cpu_load_high",
            "severity": "medium",
            "title": f"5m CPU load high ({load_5m:.2f} > {load_limit:.2f} on {cores} cores)",
            "value": load_5m,
        })

    ram_avail_mib = snapshot.get("ram_avail_mib")
    if ram_avail_mib is not None and float(ram_avail_mib) < 2048.0:
        avail_gib = round(float(ram_avail_mib) / 1024.0, 2)
        anomalies.append({
            "key": "ram_low",
            "severity": "high",
            "title": f"Low available RAM ({avail_gib:.2f} GiB < 2.0 GiB)",
            "value": float(ram_avail_mib),
        })

    swap_delta = float(snapshot.get("swap_delta_5m_mib") or 0.0)
    if swap_delta >= 512.0:
        anomalies.append({
            "key": "swap_growth_spike",
            "severity": "medium",
            "title": f"Swap usage grew by {swap_delta:.0f} MiB in 5 minutes",
            "value": swap_delta,
        })

    root_pct = float(snapshot.get("root_used_pct") or 0.0)
    home_pct = float(snapshot.get("home_used_pct") or 0.0)
    if max(root_pct, home_pct) >= 90.0:
        which = "/" if root_pct >= home_pct else "/home"
        pct = max(root_pct, home_pct)
        anomalies.append({
            "key": "disk_high",
            "severity": "high",
            "title": f"Disk usage critical on {which} ({pct:.1f}% >= 90%)",
            "value": pct,
        })

    gpu_temp = snapshot.get("gpu_temp_c")
    if gpu_temp is not None and float(gpu_temp) >= 83.0:
        anomalies.append({
            "key": "gpu_temp_high",
            "severity": "high",
            "title": f"GPU temperature high ({gpu_temp:.1f}°C >= 83°C)",
            "value": float(gpu_temp),
        })

    failed_cnt = int(snapshot.get("failed_user_units_count") or 0)
    if failed_cnt > 0:
        units = snapshot.get("failed_user_units") or []
        unit_str = ", ".join(str(u) for u in units[:4]) if units else f"{failed_cnt} unit(s)"
        anomalies.append({
            "key": "systemd_user_failed",
            "severity": "medium",
            "title": f"Failed user systemd unit(s): {unit_str}",
            "value": failed_cnt,
        })

    return anomalies


def format_pulse_stamp(snapshot: Optional[dict[str, Any]]) -> str:
    """Format a compact 1-line `[Hardware Pulse: ...]` stamp for dynamic context."""
    if not snapshot:
        return ""
    cpu_temp = snapshot.get("cpu_temp_c")
    cpu_temp_s = f"{float(cpu_temp):.0f}°C " if cpu_temp is not None else ""
    load_1m = float(snapshot.get("load_1m") or 0.0)
    cores = int(snapshot.get("cpu_cores") or (os.cpu_count() or 1))
    cpu_part = f"CPU {cpu_temp_s}load {load_1m:.2f} ({cores}c)"

    ram_used = float(snapshot.get("ram_used_gib") or 0.0)
    ram_tot = float(snapshot.get("ram_total_gib") or 0.0)
    ram_pct = float(snapshot.get("ram_used_pct") or 0.0)
    ram_part = f"RAM {ram_used:.1f}/{ram_tot:.1f} GiB ({ram_pct:.0f}%)"

    swap_mib = float(snapshot.get("swap_used_mib") or 0.0)
    swap_part = f"Swap {swap_mib:.0f} MiB"

    gpu_temp = snapshot.get("gpu_temp_c")
    vram_u = snapshot.get("vram_used_mib")
    vram_t = snapshot.get("vram_total_mib")
    if vram_u is not None and vram_t is not None:
        gt_s = f"{float(gpu_temp):.0f}°C " if gpu_temp is not None else ""
        gpu_part = f"GPU {gt_s}{float(vram_u):.0f}/{float(vram_t):.0f} MiB"
    elif snapshot.get("gpu_error"):
        gpu_part = "GPU telemetry unavailable"
    else:
        gpu_part = "GPU n/a"

    root_pct = float(snapshot.get("root_used_pct") or 0.0)
    disk_part = f"Disk / {root_pct:.0f}%"

    anoms = snapshot.get("active_anomalies") or []
    if anoms:
        anom_str = ", ".join(
            str(a.get("key") if isinstance(a, dict) else a)
            for a in anoms
        )
    else:
        anom_str = "none"
    return f"[Hardware Pulse: {cpu_part} | {ram_part} | {swap_part} | {gpu_part} | {disk_part} | anomalies: {anom_str}]"


def should_inject_pulse(message: str, snapshot: Optional[dict[str, Any]]) -> bool:
    """True ONLY when an anomaly is currently active OR the user asks about
    system performance, slowness, lag, heat, fans, CPU, RAM, VRAM, swap, disk,
    or box health."""
    if not snapshot:
        return False
    if snapshot.get("active_anomalies"):
        return True
    return bool(_VITALS_QUERY_RE.search(message or ""))


class HardwarePulseWatcher:
    """Background daemon sampling hardware vitals into a 60-sample ring buffer."""

    def __init__(
        self,
        project_root: Optional[str | Path] = None,
        *,
        interval_s: Optional[float] = None,
        cooldown_s: float = DEFAULT_COOLDOWN_S,
        collector_fn: Optional[Callable[[], dict[str, Any]]] = None,
    ) -> None:
        self._root = Path(project_root) if project_root else _state_db.DEFAULT_ROOT
        env_iv = os.environ.get("MAGIC_PULSE_INTERVAL_S")
        self._interval_s = float(interval_s if interval_s is not None else (env_iv or DEFAULT_INTERVAL_S))
        self._cooldown_s = float(cooldown_s)
        self._collector_fn = collector_fn
        self._samples: deque[dict[str, Any]] = deque(maxlen=RING_BUFFER_MAXLEN)
        self._last_alert_ts: dict[str, float] = {}
        self._last_systemd_ts: float = 0.0
        self._cached_failed_units: tuple[int, list[str]] = (0, [])
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _collect_raw(self, now: float) -> dict[str, Any]:
        if self._collector_fn is not None:
            return dict(self._collector_fn())
        try:
            l1, l5, l15 = os.getloadavg()
        except OSError:
            l1, l5, l15 = 0.0, 0.0, 0.0
        cores = os.cpu_count() or 1
        cpu_temp = read_cpu_temp_c()
        mem = read_meminfo()
        disk = read_disk_vitals()
        gpu = read_gpu_vitals(timeout_s=2.0)

        if (now - self._last_systemd_ts) >= SYSTEMD_CHECK_INTERVAL_S or not self._samples:
            self._cached_failed_units = read_failed_user_units(timeout_s=2.0)
            self._last_systemd_ts = now
        failed_cnt, failed_units = self._cached_failed_units

        return {
            "ts": now,
            "cpu_cores": int(cores),
            "load_1m": round(float(l1), 2),
            "load_5m": round(float(l5), 2),
            "load_15m": round(float(l15), 2),
            "cpu_temp_c": cpu_temp,
            **mem,
            **disk,
            **gpu,
            "failed_user_units_count": int(failed_cnt),
            "failed_user_units": list(failed_units),
        }

    def sample_once(self, *, now_ts: Optional[float] = None) -> dict[str, Any]:
        """Collect one vitals sample, evaluate anomalies, record cooldown-gated
        alerts in `sec_alerts`, and append to the 60-sample ring buffer."""
        now = float(now_ts if now_ts is not None else time.time())
        snap = self._collect_raw(now)
        snap.setdefault("ts", now)
        with self._lock:
            # Compute 5-minute swap delta against the oldest sample within ~5 minutes
            baseline_swap = snap.get("swap_used_mib") or 0.0
            for old in reversed(self._samples):
                age = now - float(old.get("ts") or now)
                baseline_swap = float(old.get("swap_used_mib") or 0.0)
                if age >= 240.0:
                    break
            cur_swap = float(snap.get("swap_used_mib") or 0.0)
            snap.setdefault("swap_delta_5m_mib", round(max(0.0, cur_swap - baseline_swap), 1))

            anomalies = evaluate_anomalies(snap)
            snap["active_anomalies"] = [a["key"] for a in anomalies]
            snap["anomaly_details"] = anomalies
            snap["healthy"] = len(anomalies) == 0
            self._samples.append(snap)

            db = None
            for anom in anomalies:
                key = str(anom["key"])
                last_fired = self._last_alert_ts.get(key)
                if last_fired is not None and (now - last_fired) < self._cooldown_s:
                    continue
                self._last_alert_ts[key] = now
                try:
                    if db is None:
                        db = _state_db.get_state_db(self._root)
                    db.add_alert(
                        alert_type="hardware_pulse",
                        severity=str(anom.get("severity") or "medium"),
                        title=str(anom.get("title") or key),
                        detail={"anomaly_key": key, "value": anom.get("value"), "snapshot": snap},
                        created_at=now,
                    )
                except Exception:
                    pass
        return snap

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            if not self._samples:
                try:
                    self.sample_once()
                except Exception:
                    pass
            self._thread = threading.Thread(
                target=self._loop,
                name="magic-hardware-pulse",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(timeout=max(1.0, self._interval_s)):
            try:
                self.sample_once()
            except Exception:
                pass

    def latest(self) -> Optional[dict[str, Any]]:
        with self._lock:
            if not self._samples:
                try:
                    return self.sample_once()
                except Exception:
                    return None
            return dict(self._samples[-1])

    def status_summary(self) -> dict[str, Any]:
        """Payload for `GET /status` `"hardware_pulse"`."""
        with self._lock:
            snap = dict(self._samples[-1]) if self._samples else None
            count = len(self._samples)
        if snap is None:
            try:
                snap = self.sample_once()
                with self._lock:
                    count = len(self._samples)
            except Exception:
                snap = None
        anoms = list((snap or {}).get("active_anomalies") or [])
        return {
            "healthy": len(anoms) == 0,
            "active_anomalies": anoms,
            "samples_buffered": count,
            "latest": snap,
        }


_WATCHER_LOCK = threading.Lock()
_WATCHER: Optional[HardwarePulseWatcher] = None


def get_pulse_watcher(project_root: Optional[str | Path] = None) -> HardwarePulseWatcher:
    global _WATCHER
    with _WATCHER_LOCK:
        if _WATCHER is None:
            _WATCHER = HardwarePulseWatcher(project_root=project_root)
        return _WATCHER
