"""
Retrieve projects Magic has built (via build_project -> ~/Downloads/<name>/)
so they can be pulled down through the phone app.

A build folder is identified by a `.magic-build.json` marker that
build_project drops on a successful build -- that's what keeps this from
ever offering up ~/Downloads/gremlin itself, the robofuse stack, or any
other unrelated folder that happens to live there.

The server exposes:
    GET /builds            -> list_builds()  (metadata, no file contents)
    GET /builds/<name>     -> a .zip of that folder  (see make_zip)
"""
from __future__ import annotations

import io
import json
import re
import shutil
import time
import zipfile
from pathlib import Path
from typing import Optional

BUILDS_DIR = Path.home() / "Downloads"
MARKER = ".magic-build.json"

# Never zipped up and sent to the phone -- big, machine-specific, or noise.
_SKIP_DIRS = {".git", "venv", ".venv", "node_modules", "__pycache__",
              ".pytest_cache", ".mypy_cache", "target", "dist", "build"}
_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")

# A single build's zip is capped so a runaway/huge folder can't wedge the
# phone download or the server's memory (the zip is built in RAM).
MAX_ZIP_BYTES = 50 * 1024 * 1024


class BuildValidationError(ValueError):
    """Raised when a build id/directory fails safety or marker verification (HTTP 400)."""


class BuildNotFoundError(LookupError):
    """Raised when a syntactically valid build id does not exist among marked builds (HTTP 404)."""


def source_info(source_dir: Optional[str]) -> dict:
    """Which code a build came from: git commit, branch, and whether there
    were uncommitted changes. {} when it isn't a git checkout."""
    import subprocess
    if not source_dir:
        return {}

    def git(*args):
        r = subprocess.run(["git", "-C", str(source_dir), *args], capture_output=True,
                           text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else None
    try:
        commit = git("rev-parse", "HEAD")
        if not commit:
            return {}
        dirty = git("status", "--porcelain", "--untracked-files=no")
        return {"commit": commit, "branch": git("rev-parse", "--abbrev-ref", "HEAD") or "",
                "dirty": bool(dirty)}
    except (OSError, subprocess.SubprocessError):
        return {}


def write_marker(target_root: str, goal: str, models: list[str], files_changed: list[str],
                 source_dir: Optional[str] = None, version: str = "") -> None:
    """Called after a successful build. source_dir is the checkout the build
    came from (defaults to the build folder itself, which build_project
    keeps as its own git repo); version is e.g. an APK's versionName."""
    path = Path(target_root) / MARKER
    payload = {
        "goal": goal,
        "created": time.time(),
        "models": models,
        "files_changed": files_changed or [],
        "source": source_info(source_dir or target_root),
        "version": version or "",
    }
    try:
        path.write_text(json.dumps(payload, indent=2))
    except OSError:
        pass  # a missing marker just means this build won't be listed; not fatal


def _dir_stats(root: Path) -> tuple[int, int]:
    """(total_bytes, file_count) for what make_zip would actually include."""
    total = count = 0
    for p in root.rglob("*"):
        if any(part in _SKIP_DIRS for part in p.relative_to(root).parts):
            continue
        if p.is_file():
            try:
                total += p.stat().st_size
                count += 1
            except OSError:
                pass
    return total, count


def _resolve(name: str, builds_root: Optional[Path] = None) -> Optional[Path]:
    """A validated build folder for `name`, or None. Rejects anything
    that isn't a bare name, isn't directly under `builds_root`, is a symlink,
    or has no marker -- so this can never be walked out to an arbitrary path."""
    base = builds_root if builds_root is not None else BUILDS_DIR
    if not _NAME_RE.match(name or ""):
        return None
    candidate = base / name
    if candidate.is_symlink():
        return None
    root = candidate.resolve()
    base_resolved = base.resolve()
    if root.parent != base_resolved or not root.is_dir():
        return None
    marker = root / MARKER
    if not marker.is_file() or marker.is_symlink():
        return None
    return root


def _validate_deletable_build_dir(target_dir: Path, builds_root: Path) -> Path:
    """Centralized fail-closed safety guard before any `shutil.rmtree` call.

    - Rejects symlinks (`target_dir` or `builds_root` or `.magic-build.json`).
    - Canonicalizes with `.resolve()` and verifies `resolved_target` is a direct
      subdirectory strictly inside `resolved_root` (`is_relative_to` and `!=`).
    - Verifies `.magic-build.json` exists as a regular file and parses as a JSON
      object (`dict`), so unmarked personal directories in `~/Downloads` can NEVER
      be modified or deleted.
    """
    if target_dir is None or builds_root is None:
        raise BuildValidationError("missing build directory or builds root")
    if builds_root.is_symlink():
        raise BuildValidationError("builds root cannot be a symlink")
    if target_dir.is_symlink():
        raise BuildValidationError(f"refusing to delete symlink build directory: {target_dir.name}")
    resolved_root = builds_root.resolve()
    try:
        resolved_target = target_dir.resolve(strict=True)
    except OSError as exc:
        raise BuildValidationError(f"build directory could not be resolved: {exc}") from exc

    if not resolved_target.is_relative_to(resolved_root) or resolved_target == resolved_root:
        raise BuildValidationError("target directory escapes builds root")
    if resolved_target.parent != resolved_root:
        raise BuildValidationError("target directory must be a direct child of builds root")
    if not _NAME_RE.match(resolved_target.name):
        raise BuildValidationError(f"invalid build directory name: {resolved_target.name!r}")
    if not resolved_target.is_dir():
        raise BuildValidationError("target path is not a directory")

    marker = resolved_target / MARKER
    if marker.is_symlink() or not marker.is_file():
        raise BuildValidationError(f"refusing to delete unmarked directory (missing {MARKER})")
    try:
        parsed = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BuildValidationError(f"refusing to delete directory with invalid {MARKER}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise BuildValidationError(f"refusing to delete directory: {MARKER} is not a JSON object")
    return resolved_target


def _disk_tree_bytes(root: Path) -> int:
    """Actual total bytes on disk inside `root` (without following symlinks)."""
    total = 0
    for p in root.rglob("*"):
        try:
            if not p.is_symlink() and p.is_file():
                total += p.stat().st_size
        except OSError:
            continue
    return total


def list_builds(builds_root: Optional[Path] = None) -> list[dict]:
    """Every valid `.magic-build.json`-marked build folder under `builds_root`, newest first."""
    base = builds_root if builds_root is not None else BUILDS_DIR
    out = []
    if not base.is_dir() or base.is_symlink():
        return out
    for child in base.iterdir():
        if child.is_symlink() or not child.is_dir():
            continue
        if not _NAME_RE.match(child.name):
            continue
        marker = child / MARKER
        if marker.is_symlink() or not marker.is_file():
            continue
        try:
            meta = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        size, files = _dir_stats(child)
        single = _single_payload_file(child)
        out.append({
            "id": child.name,
            "name": child.name,
            "goal": meta.get("goal", ""),
            "created": meta.get("created"),
            "models": meta.get("models", []),
            "version": meta.get("version", ""),
            "source_commit": (meta.get("source") or {}).get("commit", "")[:12],
            "source_dirty": bool((meta.get("source") or {}).get("dirty")),
            "size_bytes": size,
            "file_count": files,
            "too_big": size > MAX_ZIP_BYTES,
            # if the build is exactly one real file (an .apk, a script),
            # the phone can pull it raw and skip the unzip -- name it so
            # the app knows to offer "install" / save it with the right
            # extension instead of a .zip.
            "single_file": single.name if single else "",
        })
    out.sort(key=lambda b: b.get("created") or 0, reverse=True)
    return out


def delete_build(build_id: str, builds_root: Optional[Path] = None) -> dict:
    """Safely delete a single marked build by `build_id` (never accepting raw paths)."""
    base = builds_root if builds_root is not None else BUILDS_DIR
    raw_id = (build_id or "").strip()
    if not raw_id or not _NAME_RE.match(raw_id):
        raise BuildValidationError(f"invalid build id: {build_id!r}")

    candidate = base / raw_id
    if candidate.is_symlink():
        raise BuildValidationError(f"refusing to delete symlink: {raw_id!r}")
    if candidate.exists():
        # Distinguish unmarked/corrupt folders (400 refusal) from unknown build IDs (404)
        _validate_deletable_build_dir(candidate, base)

    discovered = list_builds(builds_root=base)
    match = next((b for b in discovered if b["name"] == raw_id), None)
    if match is None:
        raise BuildNotFoundError(f"no build named {raw_id!r}")

    resolved_target = _validate_deletable_build_dir(base / match["name"], base)
    freed = _disk_tree_bytes(resolved_target)
    shutil.rmtree(resolved_target)
    remaining_list = list_builds(builds_root=base)
    return {
        "ok": True,
        "deleted": [raw_id],
        "deleted_count": 1,
        "freed_bytes": int(freed),
        "remaining": len(remaining_list),
        "builds": remaining_list,
    }


def clear_builds(keep_latest: bool = False, builds_root: Optional[Path] = None) -> dict:
    """Delete marked build folders under `builds_root`.

    - `keep_latest=False`: deletes all valid `.magic-build.json`-marked builds.
    - `keep_latest=True`: keeps the single newest versioned build (preferring a
      versioned folder like `magic-4-76` over the duplicate `magic-apk` alias when
      both carry the same latest build, or keeping `discovered[0]` otherwise) and
      deletes all older marked build directories.
    - Unmarked personal folders/files in `builds_root` are NEVER touched.
    """
    base = builds_root if builds_root is not None else BUILDS_DIR
    discovered = list_builds(builds_root=base)
    if not discovered:
        return {
            "ok": True,
            "deleted": [],
            "deleted_count": 0,
            "freed_bytes": 0,
            "remaining": 0,
            "builds": [],
        }

    keep_names: set[str] = set()
    if keep_latest:
        newest = discovered[0]
        # If the top timestamp entry is the `magic-apk` alias and there is a
        # matching versioned build (same version or created within 60s with same size),
        # keep the versioned build as the single latest entry so the version label
        # stays clear in Desktop Builds while freeing the duplicate 32 MB copy.
        if newest["name"] == "magic-apk" and len(discovered) > 1:
            non_alias = [b for b in discovered if b["name"] != "magic-apk"]
            if non_alias:
                cand = non_alias[0]
                same_ver = bool(newest.get("version")) and newest.get("version") == cand.get("version")
                close_ts = abs(float(newest.get("created") or 0) - float(cand.get("created") or 0)) <= 120.0
                same_size = newest.get("size_bytes") == cand.get("size_bytes")
                newest = cand if (same_ver or (close_ts and same_size)) else newest
        keep_names.add(newest["name"])

    deleted: list[str] = []
    freed_total = 0
    for item in discovered:
        bname = item["name"]
        if bname in keep_names:
            continue
        resolved_target = _validate_deletable_build_dir(base / bname, base)
        freed_total += _disk_tree_bytes(resolved_target)
        shutil.rmtree(resolved_target)
        deleted.append(bname)

    remaining_list = list_builds(builds_root=base)
    return {
        "ok": True,
        "deleted": deleted,
        "deleted_count": len(deleted),
        "freed_bytes": int(freed_total),
        "remaining": len(remaining_list),
        "builds": remaining_list,
    }


def _single_payload_file(root: Path) -> Optional[Path]:
    """The one real file in a build folder (ignoring the marker and any
    _SKIP_DIRS), or None if there are zero or several."""
    hits = []
    for p in root.rglob("*"):
        rel = p.relative_to(root)
        if p.name == MARKER or any(part in _SKIP_DIRS for part in rel.parts):
            continue
        if p.is_file():
            hits.append(p)
            if len(hits) > 1:
                return None
    return hits[0] if hits else None


_MIME = {
    ".apk": "application/vnd.android.package-archive",
    ".zip": "application/zip",
    ".py": "text/x-python",
    ".txt": "text/plain",
    ".json": "application/json",
    ".sh": "text/x-shellscript",
}


def read_single_file(name: str) -> Optional[tuple[bytes, str, str]]:
    """(bytes, download_filename, mimetype) for a build that is exactly
    one file -- the phone pulls this raw so an .apk is installable
    straight off, no unzip. None if `name` doesn't resolve or isn't a
    single-file build. Raises ValueError if that file is over the cap."""
    root = _resolve(name)
    if root is None:
        return None
    f = _single_payload_file(root)
    if f is None:
        return None
    size = f.stat().st_size
    if size > MAX_ZIP_BYTES:
        raise ValueError(f"{f.name} is {size // 1024 // 1024} MB, over the {MAX_ZIP_BYTES // 1024 // 1024} MB limit")
    mime = _MIME.get(f.suffix.lower(), "application/octet-stream")
    return f.read_bytes(), f.name, mime


def make_zip(name: str) -> Optional[tuple[bytes, str]]:
    """(zip_bytes, download_filename) for a build, or None if `name`
    doesn't resolve to a real build folder. Raises ValueError if the
    folder is over MAX_ZIP_BYTES."""
    root = _resolve(name)
    if root is None:
        return None

    size, _ = _dir_stats(root)
    if size > MAX_ZIP_BYTES:
        raise ValueError(f"{name} is {size // 1024 // 1024} MB, over the {MAX_ZIP_BYTES // 1024 // 1024} MB limit")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(root.rglob("*")):
            rel = p.relative_to(root)
            if any(part in _SKIP_DIRS for part in rel.parts):
                continue
            if p.is_file():
                zf.write(p, arcname=str(Path(name) / rel))
    return buf.getvalue(), f"{name}.zip"
