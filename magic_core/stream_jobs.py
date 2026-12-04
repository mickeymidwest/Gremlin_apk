"""Persistent SSE job buffer with monotonic event IDs and Last-Event-ID replay.

Each long-running Hive / `/build` / `/deep` / `/chat/stream` job receives a
durable `job_id`. Every SSE event (`activity`, `delta`, `approval_required`,
`approval_resolved`, `done`) is assigned a monotonic integer `seq` (`id: <seq>`),
buffered in memory for immediate Condition wakeup, and persisted to SQLite via
`StateDB` so disconnected mobile clients can reconnect and replay missed events
from `Last-Event-ID`.
"""
from __future__ import annotations

import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from .state_db import StateDB

_TERMINAL_STATUSES = frozenset({"done", "error", "stopped"})


@dataclass
class BufferedEvent:
    seq: int
    event_type: str
    payload: dict[str, Any]
    created_at: float


@dataclass
class StreamJob:
    job_id: str
    kind: str
    prompt: str
    thread_id: str
    status: str = "running"
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    result: Optional[dict[str, Any]] = None
    events: list[BufferedEvent] = field(default_factory=list)
    cond: threading.Condition = field(default_factory=threading.Condition)


def format_sse_event(payload: dict[str, Any], *, event_id: Optional[int] = None) -> str:
    """Format a JSON payload as a standard SSE frame with optional `id:` line."""
    data_line = f"data: {json.dumps(payload)}\n\n"
    if event_id is not None and event_id > 0:
        return f"id: {event_id}\n{data_line}"
    return data_line


class StreamJobManager:
    """In-memory pub/sub + SQLite-backed event log for resumable SSE jobs."""

    def __init__(self, project_root: str | Path) -> None:
        self.project_root = Path(project_root)
        self._db = StateDB(project_root=self.project_root)
        self._lock = threading.RLock()
        self._jobs: dict[str, StreamJob] = {}

    def _new_job_id(self, prefix: str = "job") -> str:
        clean = "".join(c for c in prefix.lower() if c.isalnum() or c in ("-", "_")) or "job"
        return f"{clean}-{int(time.time())}-{secrets.token_hex(4)}"

    def create_job(
        self,
        kind: str,
        *,
        prompt: str = "",
        thread_id: str = "",
        job_id: Optional[str] = None,
    ) -> StreamJob:
        """Create and persist a new resumable streaming job."""
        now = time.time()
        jid = (job_id or "").strip() or self._new_job_id(kind)
        job = StreamJob(
            job_id=jid,
            kind=kind,
            prompt=prompt,
            thread_id=thread_id,
            status="running",
            created_at=now,
            updated_at=now,
        )
        with self._lock:
            self._jobs[jid] = job
        try:
            with self._db._write_tx() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO stream_jobs
                        (job_id, kind, prompt, thread_id, status, result_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 'running', NULL, ?, ?)
                    """,
                    (jid, kind, prompt[:2000], thread_id, now, now),
                )
        except Exception:
            pass
        return job

    def append_event(self, job_id: str, event_type: str, payload: dict[str, Any]) -> int:
        """Append a buffered event to `job_id`, persist it, and wake live listeners."""
        now = time.time()
        job = self._ensure_loaded(job_id)
        if job is None:
            return 0
        with job.cond:
            seq = (job.events[-1].seq + 1) if job.events else 1
            body = dict(payload)
            body.setdefault("type", event_type)
            body["job_id"] = job_id
            body["event_id"] = seq
            ev = BufferedEvent(seq=seq, event_type=event_type, payload=body, created_at=now)
            job.events.append(ev)
            job.updated_at = now
            job.cond.notify_all()
        try:
            raw_json = json.dumps(body)
            with self._db._write_tx() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO stream_job_events
                        (job_id, seq, event_type, payload_json, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (job_id, seq, event_type, raw_json, now),
                )
                conn.execute(
                    "UPDATE stream_jobs SET updated_at = ? WHERE job_id = ?",
                    (now, job_id),
                )
        except Exception:
            pass
        return seq

    def finish_job(
        self,
        job_id: str,
        result_payload: dict[str, Any],
        *,
        status: str = "done",
    ) -> int:
        """Append the terminal `done` event, mark job finished, and notify subscribers."""
        final_status = status if status in _TERMINAL_STATUSES else "done"
        now = time.time()
        job = self._ensure_loaded(job_id)
        if job is None:
            return 0
        with job.cond:
            seq = (job.events[-1].seq + 1) if job.events else 1
            body = dict(result_payload)
            body["type"] = "done"
            body["job_id"] = job_id
            body["event_id"] = seq
            ev = BufferedEvent(seq=seq, event_type="done", payload=body, created_at=now)
            job.events.append(ev)
            job.status = final_status
            job.result = dict(body)
            job.updated_at = now
            job.cond.notify_all()
        try:
            raw_ev = json.dumps(body)
            with self._db._write_tx() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO stream_job_events
                        (job_id, seq, event_type, payload_json, created_at)
                    VALUES (?, ?, 'done', ?, ?)
                    """,
                    (job_id, seq, raw_ev, now),
                )
                conn.execute(
                    """
                    UPDATE stream_jobs
                    SET status = ?, result_json = ?, updated_at = ?
                    WHERE job_id = ?
                    """,
                    (final_status, raw_ev, now, job_id),
                )
        except Exception:
            pass
        return seq

    def _ensure_loaded(self, job_id: str) -> Optional[StreamJob]:
        with self._lock:
            existing = self._jobs.get(job_id)
            if existing is not None:
                return existing
        try:
            with self._db._read_conn() as conn:
                row = conn.execute(
                    """
                    SELECT job_id, kind, prompt, thread_id, status, result_json, created_at, updated_at
                    FROM stream_jobs WHERE job_id = ?
                    """,
                    (job_id,),
                ).fetchone()
                if row is None:
                    return None
                ev_rows = conn.execute(
                    """
                    SELECT seq, event_type, payload_json, created_at
                    FROM stream_job_events WHERE job_id = ? ORDER BY seq ASC
                    """,
                    (job_id,),
                ).fetchall()
        except Exception:
            return None

        events: list[BufferedEvent] = []
        for seq, ev_type, raw_json, created_at in ev_rows:
            try:
                parsed = json.loads(raw_json)
            except ValueError:
                continue
            events.append(
                BufferedEvent(
                    seq=int(seq),
                    event_type=str(ev_type),
                    payload=parsed,
                    created_at=float(created_at),
                )
            )
        result_obj = None
        if row[5]:
            try:
                result_obj = json.loads(row[5])
            except ValueError:
                result_obj = None
        loaded = StreamJob(
            job_id=str(row[0]),
            kind=str(row[1]),
            prompt=str(row[2] or ""),
            thread_id=str(row[3] or ""),
            status=str(row[4] or "running"),
            result=result_obj,
            created_at=float(row[6]),
            updated_at=float(row[7]),
            events=events,
        )
        with self._lock:
            return self._jobs.setdefault(job_id, loaded)

    def get_job(self, job_id: str) -> Optional[dict[str, Any]]:
        job = self._ensure_loaded(job_id)
        if job is None:
            return None
        with job.cond:
            return {
                "job_id": job.job_id,
                "kind": job.kind,
                "prompt": job.prompt,
                "thread_id": job.thread_id,
                "status": job.status,
                "last_event_id": job.events[-1].seq if job.events else 0,
                "events_count": len(job.events),
                "created_at": job.created_at,
                "updated_at": job.updated_at,
                "result": dict(job.result) if job.result is not None else None,
            }

    def get_events_since(self, job_id: str, last_event_id: int = 0) -> list[dict[str, Any]]:
        job = self._ensure_loaded(job_id)
        if job is None:
            return []
        cutoff = max(0, int(last_event_id))
        with job.cond:
            return [
                {"seq": ev.seq, "event_type": ev.event_type, "payload": dict(ev.payload)}
                for ev in job.events
                if ev.seq > cutoff
            ]

    def stream_sse(
        self,
        job_id: str,
        *,
        last_event_id: int = 0,
        keepalive_fn: Optional[Callable[[], float]] = None,
        max_idle_windows: int = 180,
    ) -> Iterator[str]:
        """Yield SSE frames for `job_id` starting after `last_event_id` with keepalive pings."""
        job = self._ensure_loaded(job_id)
        if job is None:
            yield format_sse_event(
                {"type": "done", "answer": f"Unknown job {job_id!r}.", "action": "job", "action_ok": False, "ok": False}
            )
            return

        cursor = max(0, int(last_event_id))
        idle_windows = 0
        while True:
            pending: list[BufferedEvent] = []
            terminal = False
            with job.cond:
                pending = [ev for ev in job.events if ev.seq > cursor]
                terminal = job.status in _TERMINAL_STATUSES
                if not pending and not terminal:
                    interval = max(0.01, float(keepalive_fn())) if keepalive_fn else 10.0
                    notified = job.cond.wait(timeout=interval)
                    pending = [ev for ev in job.events if ev.seq > cursor]
                    terminal = job.status in _TERMINAL_STATUSES
                    if not pending and not terminal and not notified:
                        idle_windows += 1
                        if idle_windows >= max_idle_windows:
                            break
                        yield ": keepalive\n\n"
                        continue
                    if not pending and not terminal:
                        # Spurious wakeup or timeout race -> re-check loop cleanly
                        idle_windows += 1
                        if idle_windows >= max_idle_windows:
                            break
                        yield ": keepalive\n\n"
                        continue

            if pending:
                idle_windows = 0
                for ev in pending:
                    cursor = ev.seq
                    yield format_sse_event(ev.payload, event_id=ev.seq)
                continue

            if terminal:
                break


_MANAGERS_LOCK = threading.Lock()
_MANAGERS: dict[str, StreamJobManager] = {}


def get_job_manager(project_root: str | Path) -> StreamJobManager:
    key = str(Path(project_root).resolve())
    with _MANAGERS_LOCK:
        mgr = _MANAGERS.get(key)
        if mgr is None:
            mgr = StreamJobManager(key)
            _MANAGERS[key] = mgr
        return mgr
