"""Thin Python bridge to the Rust `hive-runner` sandbox & tool binary (`rust/hive-runner`)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Optional

_REPO_ROOT = Path(__file__).resolve().parent.parent


class RustRunnerNotBuiltError(RuntimeError):
    """Raised when `hive-runner` has not been compiled yet."""


def find_binary(repo_root: Optional[str | Path] = None) -> Optional[Path]:
    """Locate the compiled `hive-runner` binary (`release` preferred, then `debug`)."""
    env_bin = (os.environ.get("MAGIC_HIVE_RUNNER_BIN") or "").strip()
    if env_bin:
        p = Path(env_bin)
        if p.is_file() and os.access(p, os.X_OK):
            return p
    root = Path(repo_root).resolve() if repo_root else _REPO_ROOT
    for profile in ("release", "debug"):
        cand = root / "rust" / "hive-runner" / "target" / profile / "hive-runner"
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    return None


def is_available(repo_root: Optional[str | Path] = None) -> bool:
    return find_binary(repo_root) is not None


def run_action(
    worktree_root: str | Path,
    action: str,
    *,
    timeout: int = 120,
    repo_root: Optional[str | Path] = None,
    binary_path: Optional[str | Path] = None,
    **params: Any,
) -> dict[str, Any]:
    """Invoke `hive-runner` with one JSON request on stdin and parse structured JSON stdout."""
    payload: dict[str, Any] = {
        "worktree_root": str(Path(worktree_root)),
        "action": str(action).strip().lower(),
    }
    for k, v in params.items():
        if v is not None:
            payload[k] = v
    return _run_raw_payload(payload, timeout=timeout, repo_root=repo_root, binary_path=binary_path)


def read(worktree_root: str | Path, path: str, *, offset: int = 1, limit: int = 200, **kw) -> dict[str, Any]:
    return run_action(worktree_root, "read", path=path, offset=offset, limit=limit, **kw)


def edit(
    worktree_root: str | Path,
    path: str,
    old_string: str,
    new_string: str,
    *,
    replace_all: bool = False,
    **kw,
) -> dict[str, Any]:
    return run_action(
        worktree_root,
        "edit",
        path=path,
        old_string=old_string,
        new_string=new_string,
        replace_all=bool(replace_all),
        **kw,
    )


def write(
    worktree_root: str | Path,
    path: str,
    content: str,
    *,
    overwrite: bool = False,
    **kw,
) -> dict[str, Any]:
    return run_action(worktree_root, "write", path=path, content=content, overwrite=bool(overwrite), **kw)


def glob_files(
    worktree_root: str | Path,
    pattern: str,
    *,
    path: str = ".",
    max_results: int = 200,
    **kw,
) -> dict[str, Any]:
    return run_action(worktree_root, "glob", pattern=pattern, path=path, max_results=max_results, **kw)


def grep_files(
    worktree_root: str | Path,
    pattern: str,
    *,
    path: str = ".",
    max_matches: int = 150,
    **kw,
) -> dict[str, Any]:
    return run_action(worktree_root, "grep", pattern=pattern, path=path, max_matches=max_matches, **kw)


def bash(
    worktree_root: str | Path,
    command: str,
    *,
    timeout_secs: int = 60,
    **kw,
) -> dict[str, Any]:
    return run_action(
        worktree_root,
        "bash",
        command=command,
        timeout_secs=timeout_secs,
        timeout=max(15, int(timeout_secs) + 10),
        **kw,
    )


def lock_hash(worktree_root: str | Path, paths: list[str], **kw) -> dict[str, Any]:
    return run_action(worktree_root, "lock_hash", paths=list(paths), **kw)


def verify_hash(worktree_root: str | Path, hashes: dict[str, str], **kw) -> dict[str, Any]:
    return run_action(worktree_root, "verify_hash", hashes=dict(hashes), **kw)


def worktree_create(repo_root: str | Path, worktree_path: str | Path, branch_name: str, **kw) -> dict[str, Any]:
    git_root = str(repo_root)
    payload: dict[str, Any] = {
        "worktree_root": git_root,
        "action": "worktree_create",
        "repo_root": git_root,
        "worktree_path": str(worktree_path),
        "branch_name": branch_name,
    }
    return _run_raw_payload(payload, **kw)


def worktree_rollback(repo_root: str | Path, worktree_path: str | Path, branch_name: str, **kw) -> dict[str, Any]:
    git_root = str(repo_root)
    payload: dict[str, Any] = {
        "worktree_root": git_root,
        "action": "worktree_rollback",
        "repo_root": git_root,
        "worktree_path": str(worktree_path),
        "branch_name": branch_name,
    }
    return _run_raw_payload(payload, **kw)


def _run_raw_payload(
    payload: dict[str, Any],
    *,
    timeout: int = 120,
    repo_root: Optional[str | Path] = None,
    binary_path: Optional[str | Path] = None,
) -> dict[str, Any]:
    bin_p = Path(binary_path) if binary_path else find_binary(repo_root)
    if bin_p is None or not bin_p.is_file():
        raise RustRunnerNotBuiltError(
            "Rust `hive-runner` binary is not built yet. Build it via: "
            "cd rust/hive-runner && cargo build --release"
        )
    proc = subprocess.run(
        [str(bin_p)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=max(5, int(timeout)),
    )
    raw_out = (proc.stdout or "").strip()
    if raw_out:
        try:
            parsed = json.loads(raw_out.splitlines()[-1])
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    err_txt = (proc.stderr or raw_out or f"hive-runner exited {proc.returncode}").strip()
    return {"ok": False, "output": err_txt, "error": err_txt, "data": None}
