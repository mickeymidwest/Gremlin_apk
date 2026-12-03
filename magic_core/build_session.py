"""Persistent build session state so phone/chat follow-ups stay in context.

Stores per-conversation active project directory, modified files, last compiler
output, last deploy target/output, and last container logs both in memory and in
`<magic_root>/data/build_sessions.json`.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Optional

_LOCK = threading.Lock()
_SESSIONS: dict[tuple[str, str], dict[str, Any]] = {}
_SESSION_TTL_SECONDS = 24 * 3600.0


def _mem_key(magic_root: str, key: str) -> tuple[str, str]:
    return (str(magic_root), key)

_REDEPLOY_RE = re.compile(
    r"^\s*(?:please\s+)?(?:redeploy|deploy\s+again|deploy\s+it|restart\s+and\s+deploy|push\s+to\s+jellyfin)(?:\s+(?:it|that|this|now))?[\s.!]*$",
    re.IGNORECASE,
)
_LOGS_RE = re.compile(
    r"^\s*(?:please\s+)?(?:check\s+(?:the\s+)?(?:docker\s+|jellyfin\s+|build\s+)?logs?|show\s+(?:the\s+)?logs?|logs)(?:\s+(?:again|now))?[\s.!]*$",
    re.IGNORECASE,
)
_FIX_RE = re.compile(
    r"^\s*(?:please\s+)?(?:fix\s+(?:that|it|this|the\s+(?:error|errors|bug|issue|build|compile))|try\s+fixing\s+(?:that|it))(?:[\s,]+now)?[\s.!]*$",
    re.IGNORECASE,
)


def _store_path(magic_root: str) -> Path:
    return Path(magic_root) / "data" / "build_sessions.json"


def _load_disk(magic_root: str) -> dict[str, dict[str, Any]]:
    path = _store_path(magic_root)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_disk(magic_root: str, all_sessions: dict[str, dict[str, Any]]) -> None:
    path = _store_path(magic_root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(all_sessions, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def record_build_session(
    magic_root: str,
    conversation_key: str,
    *,
    project_dir: str,
    goal: str = "",
    stack: str = "",
    files_modified: Optional[list[str]] = None,
    last_compiler_output: str = "",
    last_deploy_output: str = "",
    last_log_output: str = "",
    artifact_path: Optional[str] = None,
    deploy_target: Optional[dict[str, Any]] = None,
    model_names: Optional[list[str]] = None,
    worktree_path: Optional[str] = None,
    locked_test_hashes: Optional[dict[str, str]] = None,
    attempt_history: Optional[list[dict[str, Any]]] = None,
    error_signatures: Optional[list[str]] = None,
    lessons_applied: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Persist active build session context in memory and on disk."""
    key = str(conversation_key or "default").strip() or "default"
    with _LOCK:
        disk = _load_disk(magic_root)
        mk = _mem_key(magic_root, key)
        prev = disk.get(key) or _SESSIONS.get(mk) or {}
        entry = {
            "conversation_key": key,
            "project_dir": str(project_dir),
            "goal": goal or str(prev.get("goal") or ""),
            "stack": stack or str(prev.get("stack") or ""),
            "files_modified": list(files_modified if files_modified is not None else (prev.get("files_modified") or [])),
            "last_compiler_output": last_compiler_output if last_compiler_output else str(prev.get("last_compiler_output") or ""),
            "last_deploy_output": last_deploy_output if last_deploy_output else str(prev.get("last_deploy_output") or ""),
            "last_log_output": last_log_output if last_log_output else str(prev.get("last_log_output") or ""),
            "artifact_path": artifact_path if artifact_path is not None else prev.get("artifact_path"),
            "deploy_target": deploy_target if deploy_target is not None else prev.get("deploy_target"),
            "model_names": list(model_names if model_names is not None else (prev.get("model_names") or [])),
            "worktree_path": worktree_path if worktree_path is not None else prev.get("worktree_path"),
            "locked_test_hashes": dict(locked_test_hashes if locked_test_hashes is not None else (prev.get("locked_test_hashes") or {})),
            "attempt_history": list(attempt_history if attempt_history is not None else (prev.get("attempt_history") or [])),
            "error_signatures": list(error_signatures if error_signatures is not None else (prev.get("error_signatures") or [])),
            "lessons_applied": list(lessons_applied if lessons_applied is not None else (prev.get("lessons_applied") or [])),
            "updated_at": time.time(),
        }
        _SESSIONS[mk] = entry
        disk[key] = entry
        _save_disk(magic_root, disk)
        return dict(entry)


def get_build_session(magic_root: str, conversation_key: str = "default") -> Optional[dict[str, Any]]:
    """Return active non-expired build session for `conversation_key` (or None)."""
    key = str(conversation_key or "default").strip() or "default"
    now = time.time()
    with _LOCK:
        disk = _load_disk(magic_root)
        mk = _mem_key(magic_root, key)
        entry = _SESSIONS.get(mk) or disk.get(key)
        if not entry and key != "default":
            entry = _SESSIONS.get(_mem_key(magic_root, "default")) or disk.get("default")
        if not isinstance(entry, dict):
            return None
        updated = float(entry.get("updated_at") or 0.0)
        if updated and (now - updated) > _SESSION_TTL_SECONDS:
            return None
        pdir = str(entry.get("project_dir") or "").strip()
        if not pdir or not Path(pdir).is_dir():
            return None
        _SESSIONS[mk] = dict(entry)
        return dict(entry)


def clear_build_session(magic_root: str, conversation_key: str = "default") -> None:
    key = str(conversation_key or "default").strip() or "default"
    with _LOCK:
        _SESSIONS.pop(_mem_key(magic_root, key), None)
        disk = _load_disk(magic_root)
        if key in disk:
            disk.pop(key, None)
            _save_disk(magic_root, disk)


def detect_followup_action(message: str) -> Optional[str]:
    """Identify short app follow-ups (`redeploy`, `logs`, `fix`) against an active build session."""
    msg = (message or "").strip()
    if not msg or "?" in msg:
        return None
    if _REDEPLOY_RE.fullmatch(msg):
        return "redeploy"
    if _LOGS_RE.fullmatch(msg):
        return "logs"
    if _FIX_RE.fullmatch(msg):
        return "fix"
    return None
