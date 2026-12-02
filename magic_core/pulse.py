"""Proactive zero-LLM hardware & port PulseMonitor.

Samples lightweight Linux procfs/sysfs counters + cached nvidia-smi every 15s
into a bounded 20-sample (~5 min) ring buffer:
  - /proc/stat      (CPU iowait %)
  - /proc/diskstats (spinning HDD busy / io_ticks %)
  - /proc/meminfo   (RAM & swap usage)
  - /sys/class/thermal (CPU / package thermal zones)
  - nvidia-smi      (cached GPU temp & VRAM used/total)
  - /proc/net/tcp{,6} (listening TCP ports vs baseline)

Emits deduplicated, cooldown-governed threshold alerts, exposes `GET /pulse`,
and prepends unacknowledged alerts once to the next `/chat` or `/do` reply.
"""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Optional

DEFAULT_INTERVAL_S = 15.0
RING_BUFFER_SIZE = 20
DEFAULT_COOLDOWN_S = 300.0
DEFAULT_NVIDIA_TTL_S = 15.0
DEFAULT_BASELINE_PORTS = frozenset({8765})

_PHYS_DISK_RE = re.compile(r"^(?:sd[a-z]+|hd[a-z]+|vd[a-z]+|nvme\d+n\d+)$")


@dataclass
class PulseThresholds:
    iowait_pct: float = 35.0
    disk_busy_pct: float = 85.0
    cpu_temp_c: float = 85.0
    gpu_temp_c: float = 83.0
    swap_growth_mb: float = 256.0
    cooldown_s: float = DEFAULT_COOLDOWN_S


@dataclass
class PulseSample:
    timestamp: float
    iowait_pct: float = 0.0
    disk_busy_pct: float = 0.0
    mem_total_mb: float = 0.0
    mem_available_mb: float = 0.0
    swap_total_mb: float = 0.0
    swap_used_mb: float = 0.0
    cpu_temp_c: Optional[float] = None
    gpu_temp_c: Optional[float] = None
    vram_used_mb: Optional[float] = None
    vram_total_mb: Optional[float] = None
    listening_ports: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PulseAlert:
    id: str
    key: str
    kind: str
    severity: str
    message: str
    created_at: float
    last_seen_at: float
    count: int = 1
    acknowledged: bool = False
    acknowledged_at: Optional[float] = None
    value: Any = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def read_proc_stat(path: str | Path = "/proc/stat") -> Optional[tuple[int, int]]:
    """Return (total_jiffies, iowait_jiffies) from `/proc/stat`, or None."""
    try:
        for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("cpu "):
                parts = [int(x) for x in line.split()[1:] if x.isdigit()]
                if len(parts) >= 5:
                    total = sum(parts)
                    iowait = parts[4]
                    return total, iowait
                break
    except (OSError, ValueError):
        pass
    return None


def read_proc_meminfo(path: str | Path = "/proc/meminfo") -> dict[str, float]:
    """Return memory & swap stats in MiB from `/proc/meminfo`."""
    raw_kb: dict[str, float] = {}
    try:
        for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
            if ":" not in line:
                continue
            k, rest = line.split(":", 1)
            toks = rest.strip().split()
            if toks:
                try:
                    raw_kb[k.strip()] = float(toks[0])
                except ValueError:
                    continue
    except OSError:
        return {
            "mem_total_mb": 0.0,
            "mem_available_mb": 0.0,
            "swap_total_mb": 0.0,
            "swap_used_mb": 0.0,
        }
    mem_total = raw_kb.get("MemTotal", 0.0) / 1024.0
    mem_avail = raw_kb.get("MemAvailable", raw_kb.get("MemFree", 0.0)) / 1024.0
    swap_total = raw_kb.get("SwapTotal", 0.0) / 1024.0
    swap_free = raw_kb.get("SwapFree", swap_total * 1024.0) / 1024.0
    swap_used = max(0.0, swap_total - swap_free)
    return {
        "mem_total_mb": round(mem_total, 1),
        "mem_available_mb": round(mem_avail, 1),
        "swap_total_mb": round(swap_total, 1),
        "swap_used_mb": round(swap_used, 1),
    }


def read_proc_diskstats(path: str | Path = "/proc/diskstats") -> dict[str, int]:
    """Return `{device: io_ticks_ms}` for physical disks from `/proc/diskstats`."""
    out: dict[str, int] = {}
    try:
        for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split()
            if len(parts) < 13:
                continue
            dev = parts[2]
            if not _PHYS_DISK_RE.match(dev):
                continue
            try:
                out[dev] = int(parts[12])
            except ValueError:
                continue
    except OSError:
        pass
    return out


def read_cpu_temp(thermal_root: str | Path = "/sys/class/thermal") -> Optional[float]:
    """Return max thermal zone temperature in °C from `/sys/class/thermal`, or None."""
    root = Path(thermal_root)
    if not root.is_dir():
        return None
    temps: list[float] = []
    try:
        for zp in sorted(root.glob("thermal_zone*/temp")):
            try:
                raw = float(zp.read_text(encoding="utf-8", errors="replace").strip())
            except (OSError, ValueError):
                continue
            c = raw / 1000.0 if raw > 200.0 else raw
            if 0.0 < c < 150.0:
                temps.append(c)
    except OSError:
        return None
    return round(max(temps), 1) if temps else None


def read_listening_ports(
    paths: tuple[str | Path, ...] = ("/proc/net/tcp", "/proc/net/tcp6"),
) -> list[int]:
    """Return sorted unique TCP listening ports from `/proc/net/tcp{,6}`."""
    ports: set[int] = set()
    for p in paths:
        try:
            lines = Path(p).read_text(encoding="utf-8", errors="replace").splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            cols = line.split()
            if len(cols) < 4 or cols[3] != "0A":  # 0A == TCP_LISTEN
                continue
            local = cols[1]
            if ":" not in local:
                continue
            _, hex_port = local.rsplit(":", 1)
            try:
                port = int(hex_port, 16)
            except ValueError:
                continue
            if 0 < port <= 65535:
                ports.add(port)
    return sorted(ports)


def query_nvidia_smi() -> dict[str, Optional[float]]:
    """Query `nvidia-smi` for GPU temp and VRAM used/total (MiB). Never raises."""
    if not shutil.which("nvidia-smi"):
        return {"gpu_temp_c": None, "vram_used_mb": None, "vram_total_mb": None}
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=temperature.gpu,memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return {"gpu_temp_c": None, "vram_used_mb": None, "vram_total_mb": None}
        first = proc.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in first.split(",")]
        if len(parts) < 3:
            return {"gpu_temp_c": None, "vram_used_mb": None, "vram_total_mb": None}

        def _num(s: str) -> Optional[float]:
            try:
                return float(s)
            except ValueError:
                return None

        return {
            "gpu_temp_c": _num(parts[0]),
            "vram_used_mb": _num(parts[1]),
            "vram_total_mb": _num(parts[2]),
        }
    except (OSError, subprocess.TimeoutExpired):
        return {"gpu_temp_c": None, "vram_used_mb": None, "vram_total_mb": None}


class PulseMonitor:
    """Zero-LLM background hardware monitor with a 20-sample ring buffer and
    deduplicated threshold alerts."""

    def __init__(
        self,
        *,
        interval_s: float = DEFAULT_INTERVAL_S,
        max_samples: int = RING_BUFFER_SIZE,
        thresholds: Optional[PulseThresholds] = None,
        nvidia_ttl_s: float = DEFAULT_NVIDIA_TTL_S,
        proc_stat_path: str | Path = "/proc/stat",
        proc_meminfo_path: str | Path = "/proc/meminfo",
        proc_diskstats_path: str | Path = "/proc/diskstats",
        thermal_root: str | Path = "/sys/class/thermal",
        proc_net_paths: tuple[str | Path, ...] = ("/proc/net/tcp", "/proc/net/tcp6"),
        nvidia_fn: Optional[Callable[[], dict[str, Optional[float]]]] = None,
    ):
        self.interval_s = float(interval_s)
        self.max_samples = max(1, int(max_samples))
        self.thresholds = thresholds or PulseThresholds()
        self.nvidia_ttl_s = float(nvidia_ttl_s)

        self._proc_stat_path = proc_stat_path
        self._proc_meminfo_path = proc_meminfo_path
        self._proc_diskstats_path = proc_diskstats_path
        self._thermal_root = thermal_root
        self._proc_net_paths = proc_net_paths
        self._nvidia_fn = nvidia_fn or query_nvidia_smi

        self._lock = threading.RLock()
        self._samples: deque[PulseSample] = deque(maxlen=self.max_samples)
        self._alerts: list[PulseAlert] = []
        self._alert_seq = 0
        self._prev_cpu: Optional[tuple[int, int]] = None
        self._prev_disks: Optional[tuple[float, dict[str, int]]] = None
        self._baseline_ports: Optional[set[int]] = None
        self._gpu_cache: tuple[float, dict[str, Optional[float]]] = (0.0, {
            "gpu_temp_c": None, "vram_used_mb": None, "vram_total_mb": None
        })

        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _read_gpu_cached(self, now: float) -> dict[str, Optional[float]]:
        ts, data = self._gpu_cache
        if ts > 0.0 and (now - ts) < self.nvidia_ttl_s:
            return dict(data)
        fresh = dict(self._nvidia_fn() or {})
        self._gpu_cache = (now, fresh)
        return fresh

    def set_port_baseline(self, ports: list[int] | set[int]) -> None:
        with self._lock:
            self._baseline_ports = set(int(p) for p in ports)

    def _emit_alert(
        self,
        key: str,
        kind: str,
        severity: str,
        message: str,
        value: Any,
        now: float,
    ) -> Optional[PulseAlert]:
        cooldown = float(self.thresholds.cooldown_s)
        for existing in reversed(self._alerts):
            if existing.key != key:
                continue
            if not existing.acknowledged or (now - existing.last_seen_at) < cooldown:
                existing.last_seen_at = now
                existing.count += 1
                existing.message = message
                existing.severity = severity
                existing.value = value
                return None
            break

        self._alert_seq += 1
        alert = PulseAlert(
            id=f"pulse-{self._alert_seq}",
            key=key,
            kind=kind,
            severity=severity,
            message=message,
            created_at=now,
            last_seen_at=now,
            count=1,
            acknowledged=False,
            value=value,
        )
        self._alerts.append(alert)
        if len(self._alerts) > 50:
            self._alerts = self._alerts[-50:]
        return alert

    def sample_once(self, now: Optional[float] = None) -> PulseSample:
        """Collect one sample, update ring buffer, and evaluate thresholds."""
        ts = float(now if now is not None else time.time())
        cpu_now = read_proc_stat(self._proc_stat_path)
        mem = read_proc_meminfo(self._proc_meminfo_path)
        disks_now = read_proc_diskstats(self._proc_diskstats_path)
        cpu_temp = read_cpu_temp(self._thermal_root)
        ports = read_listening_ports(self._proc_net_paths)

        with self._lock:
            gpu = self._read_gpu_cached(ts)
            iowait_pct = 0.0
            if cpu_now is not None and self._prev_cpu is not None:
                dtot = cpu_now[0] - self._prev_cpu[0]
                diow = cpu_now[1] - self._prev_cpu[1]
                if dtot > 0 and diow >= 0:
                    iowait_pct = round(min(100.0, 100.0 * diow / dtot), 1)
            if cpu_now is not None:
                self._prev_cpu = cpu_now

            disk_busy_pct = 0.0
            if disks_now and self._prev_disks is not None:
                prev_ts, prev_map = self._prev_disks
                dt_ms = max(1.0, (ts - prev_ts) * 1000.0)
                deltas = [
                    max(0, disks_now[d] - prev_map[d])
                    for d in disks_now
                    if d in prev_map
                ]
                if deltas and ts > prev_ts:
                    disk_busy_pct = round(min(100.0, 100.0 * max(deltas) / dt_ms), 1)
            if disks_now:
                self._prev_disks = (ts, disks_now)

            sample = PulseSample(
                timestamp=ts,
                iowait_pct=iowait_pct,
                disk_busy_pct=disk_busy_pct,
                mem_total_mb=mem["mem_total_mb"],
                mem_available_mb=mem["mem_available_mb"],
                swap_total_mb=mem["swap_total_mb"],
                swap_used_mb=mem["swap_used_mb"],
                cpu_temp_c=cpu_temp,
                gpu_temp_c=gpu.get("gpu_temp_c"),
                vram_used_mb=gpu.get("vram_used_mb"),
                vram_total_mb=gpu.get("vram_total_mb"),
                listening_ports=ports,
            )
            self._samples.append(sample)
            self._evaluate_thresholds(sample, ts)
            return sample

    def _evaluate_thresholds(self, sample: PulseSample, now: float) -> None:
        thr = self.thresholds
        if sample.iowait_pct >= thr.iowait_pct or sample.disk_busy_pct >= thr.disk_busy_pct:
            self._emit_alert(
                "high_disk_iowait",
                "high_disk_iowait",
                "warning",
                f"High disk I/O pressure (CPU iowait {sample.iowait_pct:.1f}%, disk busy {sample.disk_busy_pct:.1f}%)",
                {"iowait_pct": sample.iowait_pct, "disk_busy_pct": sample.disk_busy_pct},
                now,
            )

        if sample.cpu_temp_c is not None and sample.cpu_temp_c >= thr.cpu_temp_c:
            self._emit_alert(
                "high_cpu_temp",
                "high_cpu_temp",
                "warning",
                f"High CPU temperature ({sample.cpu_temp_c:.1f}°C >= {thr.cpu_temp_c:.0f}°C)",
                sample.cpu_temp_c,
                now,
            )

        if sample.gpu_temp_c is not None and sample.gpu_temp_c >= thr.gpu_temp_c:
            self._emit_alert(
                "high_gpu_temp",
                "high_gpu_temp",
                "warning",
                f"High GPU temperature ({sample.gpu_temp_c:.1f}°C >= {thr.gpu_temp_c:.0f}°C)",
                sample.gpu_temp_c,
                now,
            )

        if len(self._samples) >= 2:
            min_swap = min(s.swap_used_mb for s in self._samples)
            growth = round(sample.swap_used_mb - min_swap, 1)
            if growth >= thr.swap_growth_mb:
                self._emit_alert(
                    "rapid_swap_growth",
                    "rapid_swap_growth",
                    "warning",
                    f"Rapid swap growth (+{growth:.0f} MiB in recent window; {sample.swap_used_mb:.0f} MiB used)",
                    growth,
                    now,
                )

        port_set = set(sample.listening_ports)
        if self._baseline_ports is None:
            if port_set:
                self._baseline_ports = port_set | DEFAULT_BASELINE_PORTS
        else:
            new_ports = sorted(port_set - self._baseline_ports)
            if new_ports:
                ports_str = ", ".join(str(p) for p in new_ports[:8])
                self._emit_alert(
                    f"listening_port_delta:{ports_str}",
                    "listening_port_delta",
                    "warning",
                    f"New listening port(s) opened vs baseline: {ports_str}",
                    new_ports,
                    now,
                )

    def unacknowledged_alerts(self) -> list[dict[str, Any]]:
        with self._lock:
            return [a.to_dict() for a in self._alerts if not a.acknowledged]

    def acknowledge(self, alert_id: Optional[str] = None) -> int:
        now = time.time()
        count = 0
        with self._lock:
            for a in self._alerts:
                if a.acknowledged:
                    continue
                if alert_id is None or a.id == alert_id:
                    a.acknowledged = True
                    a.acknowledged_at = now
                    count += 1
        return count

    def consume_chat_prefix(self, *, ack: bool = True) -> str:
        """Format unacknowledged active alerts as a concise prefix for the next
        `/chat` or `/do` reply, marking them acknowledged once surfaced."""
        with self._lock:
            pending = [a for a in self._alerts if not a.acknowledged]
            if not pending:
                return ""
            lines = [f"[System Pulse Alert] {a.message}" for a in pending[:4]]
            if ack:
                now = time.time()
                for a in pending:
                    a.acknowledged = True
                    a.acknowledged_at = now
            return "\n".join(lines) + "\n\n"

    def status(self) -> dict[str, Any]:
        with self._lock:
            samples = [s.to_dict() for s in self._samples]
            alerts = [a.to_dict() for a in self._alerts]
            unacked = [a for a in alerts if not a["acknowledged"]]
            return {
                "ok": True,
                "running": self.running,
                "interval_s": self.interval_s,
                "max_samples": self.max_samples,
                "sample_count": len(samples),
                "latest": samples[-1] if samples else None,
                "samples": samples,
                "alerts": alerts,
                "unacknowledged": unacked,
                "baseline_ports": sorted(self._baseline_ports) if self._baseline_ports is not None else [],
            }

    def start(self) -> None:
        with self._lock:
            if self.running:
                return
            self._stop_ev.clear()

            def _loop():
                while not self._stop_ev.is_set():
                    try:
                        self.sample_once()
                    except Exception:
                        pass
                    if self._stop_ev.wait(self.interval_s):
                        break

            self._thread = threading.Thread(
                target=_loop, daemon=True, name="magic-pulse-monitor"
            )
            self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_ev.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)


_DEFAULT_MONITOR_LOCK = threading.Lock()
_DEFAULT_MONITOR: Optional[PulseMonitor] = None


def get_pulse_monitor() -> PulseMonitor:
    global _DEFAULT_MONITOR
    with _DEFAULT_MONITOR_LOCK:
        if _DEFAULT_MONITOR is None:
            _DEFAULT_MONITOR = PulseMonitor()
        return _DEFAULT_MONITOR


def reset_pulse_monitor() -> None:
    global _DEFAULT_MONITOR
    with _DEFAULT_MONITOR_LOCK:
        if _DEFAULT_MONITOR is not None:
            _DEFAULT_MONITOR.stop()
        _DEFAULT_MONITOR = None
