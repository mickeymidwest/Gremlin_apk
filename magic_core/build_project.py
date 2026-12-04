"""
Lets Magic build a NEW project -- a script, an app, anything -- in its
own folder, instead of only ever editing Magic's own codebase.

Reuses self_improve.py's actual safety machinery wholesale rather than
reimplementing it: apply_patch() already git-inits an arbitrary target
directory if it isn't a repo yet, already reverts on a failed compile
check, and already commits so every build is one `git revert` away from
undone.

Two distinct modes, chosen automatically by whether the target folder
already has anything in it (see _is_bootstrap):

- BOOTSTRAP (empty folder, a brand new project): the model writes whole
  files directly, using a simple `=== FILE: path === / === END FILE ===`
  format instead of a unified diff. This exists because of a real,
  repeatedly-confirmed failure mode -- even strong models (including
  Gemini, used as this module's own teacher fallback) kept getting new-
  file diff syntax subtly wrong (missing `diff --git` headers, `@@` hunk
  line counts that don't match the actual content), and reviewers happily
  approve the broken diff anyway since they only read it conceptually.
  Writing whole files sidesteps the entire class of bug: there's no hunk
  math to get wrong.
- DIFF mode (folder already has content: a second build call on the same
  project, or self_improve.py's self-edit, which always targets
  Magic's own existing repo): a real unified diff, which is what diffs
  are actually good at -- describing a targeted change to something that
  already exists.

Every successful build is also logged to Magic's OWN learning log
(magic_root, never target_root) alongside real consults -- so
repeated requests can surface as skill candidates, not just one-off tricks.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from . import build_lessons, build_session, theme_verify
from . import learning_log as consult_mod
from . import review as review_mod
from .router import Router
from .sandbox import SecureExecutionSandbox
from .self_improve import _run, apply_patch, check_patch_applies

_BUILD_PROGRESS_SINK: contextvars.ContextVar[Optional[Callable[[dict], None]]] = contextvars.ContextVar(
    "_BUILD_PROGRESS_SINK", default=None
)


@contextlib.contextmanager
def progress_scope(callback: Optional[Callable[[dict], None]]) -> Iterator[None]:
    """Bind a stream-progress callback for the duration of a build/deploy run."""
    tok = _BUILD_PROGRESS_SINK.set(callback)
    try:
        yield
    finally:
        _BUILD_PROGRESS_SINK.reset(tok)


def _emit_progress(stage: str, label: str, detail: str = "") -> None:
    cb = _BUILD_PROGRESS_SINK.get()
    if cb is None:
        return
    try:
        cb({"stage": stage, "label": label, "detail": detail, "duration_ms": 0.0})
    except Exception:
        pass


def _default_magic_root(magic_root: Optional[str] = None) -> str:
    return str(magic_root or Path(__file__).resolve().parent.parent)


def _stack_lessons_note(root: str, goal: str, magic_root: Optional[str] = None) -> str:
    try:
        text = build_lessons.load_stack_lessons(_default_magic_root(magic_root), goal=goal, root=root)
        if text:
            return f"\n\n{text}"
    except Exception:
        pass
    return ""

BUILD_SYSTEM_PROMPT = (
    "You are a coding assistant extending an EXISTING project inside a specific folder, "
    "for a Linux/Android developer. You will be shown the goal and the folder's current "
    "contents. Respond with ONLY a valid unified diff (git-style, with ---/+++ headers and "
    "@@ hunks) that achieves the goal -- no explanation, no markdown fences, no commentary, "
    "just the raw diff. Every `@@ -a,b +c,d @@` hunk header's counts must exactly match the "
    "number of context/+/- lines that actually follow it."
)

MERGE_SYSTEM_PROMPT = (
    "You are merging several proposed unified diffs (from different AI models) that all "
    "attempt to build the same thing. Pick the best single approach, or combine the "
    "strongest parts, and output ONE final unified diff that applies cleanly. Output ONLY "
    "the diff, nothing else."
)

BOOTSTRAP_SYSTEM_PROMPT = (
    "You are a coding assistant building a brand NEW project from scratch inside an empty "
    "folder, for a Linux/Android developer. You will be shown the goal. Respond with the "
    "complete content of every file the project needs, using EXACTLY this format for each "
    "file and nothing else -- no explanation, no markdown fences around the whole response:\n\n"
    "=== FILE: relative/path/to/file ===\n"
    "<the file's complete content, verbatim -- no diff syntax, no +/- prefixes, just the "
    "real file content exactly as it should be written to disk>\n"
    "=== END FILE ===\n\n"
    "Repeat that block for every file. Keep the result runnable and complete for what was "
    "asked -- don't stub out the core logic with a placeholder or TODO. Include a short "
    "README.md describing what it is and how to run it, unless the goal is trivial enough "
    "not to need one."
)

BOOTSTRAP_MERGE_SYSTEM_PROMPT = (
    "You are merging several proposed new-project file sets (from different AI models) that "
    "all attempt to build the same thing. Pick the best single approach, or combine the "
    "strongest parts, and output ONE final file set using EXACTLY the "
    "`=== FILE: path === / === END FILE ===` format, nothing else."
)

BOOTSTRAP_REVIEW_SYSTEM_PROMPT = (
    "You are reviewing a proposed set of brand-new files for a new project, before any of "
    "it is written to disk. You will be given the goal and the full content of every "
    "proposed file. Check whether it: (1) actually achieves the stated goal, (2) is "
    "complete and runnable -- not stubbed out with placeholders or TODOs, (3) is "
    "syntactically sound for its language, and (4) doesn't include anything unrelated or "
    "unsafe. Respond with ONLY valid JSON in this exact shape, nothing else:\n"
    '{"verdict": "APPROVE", "feedback": ""}\n'
    "or\n"
    '{"verdict": "REQUEST_CHANGES", "feedback": "specific, actionable issues"}\n'
    "Be a real reviewer, not a rubber stamp -- if you're not sure it's correct, request "
    "changes rather than approve."
)

BOOTSTRAP_REVISE_SYSTEM_PROMPT = (
    "You previously proposed a set of new files for a brand new project. A reviewer has "
    "requested changes. You will be given the original goal, your current file set, and "
    "the reviewer's feedback. Respond with ONLY the corrected file set, using EXACTLY the "
    "`=== FILE: path === / === END FILE ===` format for every file -- no explanation, no "
    "markdown fences, no commentary."
)

TEACHER_PROPOSE_SYSTEM_PROMPT = (
    "You are helping an AI orchestrator's own local model learn to build software. It "
    "was unable to produce a working unified diff for the stated goal after several "
    "tries. Solve it yourself: respond with ONLY a valid unified diff (git-style) that "
    "achieves the goal -- no explanation, no markdown fences, no commentary. This becomes "
    "teaching material for the local model, so keep it clean, correct, and exactly as "
    "minimal as the goal requires."
)

BOOTSTRAP_TEACHER_SYSTEM_PROMPT = (
    "You are helping an AI orchestrator's own local model learn to build software from "
    "scratch. It was unable to produce a usable new-project file set for the stated goal "
    "after several tries. Solve it yourself, using EXACTLY this format for each file and "
    "nothing else:\n\n"
    "=== FILE: relative/path/to/file ===\n"
    "<complete file content>\n"
    "=== END FILE ===\n\n"
    "This becomes teaching material for the local model, so keep it clean, correct, "
    "complete, and exactly as minimal as the goal requires."
)

# Deliberately narrow allowlist -- this is read into a prompt, so binary
# files, vendored dependencies, and build output would just waste context
# (or, for a real binary, produce garbage). Same spirit as the Android
# app's Attachments.kt TEXT_EXTENSIONS list.
_TEXT_EXTENSIONS = {
    "txt", "md", "markdown", "csv", "tsv", "json", "xml", "yaml", "yml",
    "toml", "ini", "cfg", "conf", "sh", "bash", "zsh", "py", "kt", "kts",
    "java", "js", "ts", "tsx", "jsx", "c", "h", "cpp", "hpp", "cs",
    "csproj", "sln", "props", "targets", "rs", "go", "mod", "rb", "php",
    "sql", "html", "css", "gradle", "env.example",
}
_SPECIAL_FILENAMES = {"dockerfile", "makefile"}
_SKIP_DIRS = {".git", "__pycache__", "node_modules", "venv", ".venv", "build", "dist", "obj", ".gradle"}
_MAX_FILE_CHARS = 20_000
_MAX_TOTAL_CHARS = 120_000

# See self_improve.py's DIFF_MAX_TOKENS docstring -- even the (now
# bumped) chat-reply default is tuned for a short reply, not a real
# unified diff (or a whole file set), and the old 512-token default was
# confirmed by testing to truncate output badly.
DIFF_MAX_TOKENS = 4096


def sanitize_folder_name(name: str) -> Optional[str]:
    """Only ever a bare folder NAME, never a path -- this gets joined onto
    ~/Downloads (or an explicit --dir), so anything that could escape that
    (.., /, \\, a leading ~) is rejected rather than sanitized-by-stripping.
    Silently stripping could still leave something surprising; refusing
    is the same "ask rather than guess" rule the rest of intent.py/
    actions.py already follows for anything destructive-adjacent."""
    name = (name or "").strip()
    if not name or name in (".", ".."):
        return None
    if "/" in name or "\\" in name or name.startswith("."):
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        return None
    return name


def normalize_folder_name(name: str) -> Optional[str]:
    """Normalize a user/classifier-supplied folder name into a safe bare slug.

    Preserves already-valid `[A-Za-z0-9_-]+` names as-is; otherwise replaces
    dots, slashes, spaces, and invalid characters with `-` (lowercased), while
    still rejecting path-traversal inputs (`..` or leading `~`).
    """
    raw = (name or "").strip()
    if not raw or raw in (".", "..") or raw.startswith("~"):
        return None
    if ".." in raw.replace("\\", "/").split("/"):
        return None
    already = sanitize_folder_name(raw)
    if already:
        return already
    cleaned = re.sub(r"[./\\\s]+", "-", raw)
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", cleaned)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-_").lower()
    return sanitize_folder_name(cleaned)


_DERIVE_STOPWORDS = frozenset({
    "a", "an", "the", "create", "build", "make", "write", "me", "my",
    "new", "project", "app", "script", "for", "with", "that", "and", "to",
    "in", "on", "of", "minimal", "simple",
})


def derive_folder_name(goal: str) -> str:
    """Derive a clean `[a-zA-Z0-9_-]` folder name from a natural-language goal."""
    words = re.findall(r"[A-Za-z0-9]+", (goal or "").lower())
    chosen = [w for w in words if w not in _DERIVE_STOPWORDS] or words
    slug = "-".join(chosen[:4])[:40].strip("-_")
    return normalize_folder_name(slug) or "magic-build"


def gather_project_source(root: str) -> dict[str, str]:
    """Read whatever's already in `root` -- empty on a brand new folder,
    which is exactly the signal _is_bootstrap uses to switch modes."""
    base = Path(root)
    if not base.exists():
        return {}
    out: dict[str, str] = {}
    total = 0
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        if any(part in _SKIP_DIRS for part in path.relative_to(base).parts):
            continue
        ext = path.suffix.lstrip(".").lower()
        if ext not in _TEXT_EXTENSIONS and path.name.lower() not in _SPECIAL_FILENAMES:
            continue
        try:
            text = path.read_text(errors="ignore")
        except OSError:
            continue
        text = text[:_MAX_FILE_CHARS]
        if total + len(text) > _MAX_TOTAL_CHARS:
            break
        rel = str(path.relative_to(base))
        out[rel] = text
        total += len(text)
    return out


def _is_bootstrap(root: str) -> bool:
    return not gather_project_source(root)


def _format_source_dump(source: dict[str, str]) -> str:
    if not source:
        return "(empty folder -- this is a brand new project, create it from scratch)"
    return "\n\n".join(f"--- FILE: {path} ---\n{content}" for path, content in source.items())


_FILE_OPEN_RE = re.compile(r"^===\s*FILE:\s*(.+?)\s*===\s*$", re.MULTILINE)
_FILE_CLOSE_RE = re.compile(r"^===\s*END\s+FILE\s*===\s*$", re.MULTILINE)


def find_truncated_file_blocks(text: str) -> list[str]:
    """Return paths of `=== FILE: ... ===` blocks missing a matching `=== END FILE ===`."""
    opens = list(_FILE_OPEN_RE.finditer(text or ""))
    if not opens:
        return []
    truncated: list[str] = []
    for idx, m in enumerate(opens):
        end_bound = opens[idx + 1].start() if idx + 1 < len(opens) else len(text)
        body = (text or "")[m.end():end_bound]
        if not _FILE_CLOSE_RE.search(body):
            truncated.append(m.group(1).strip())
    return truncated


def parse_file_blocks(text: str) -> dict[str, str]:
    """Parses BOOTSTRAP_SYSTEM_PROMPT's simple delimited format -- no diff
    syntax, no hunk line-count math, nothing for a model to get subtly
    wrong the way unified-diff new-file headers kept failing in testing.
    Skips any path that tries to escape the project root (.. or a
    leading /), same 'refuse rather than sanitize' rule
    sanitize_folder_name already follows."""
    files: dict[str, str] = {}
    pattern = re.compile(r"===\s*FILE:\s*(.+?)\s*===\n(.*?)\n===\s*END FILE\s*===", re.DOTALL)
    for match in pattern.finditer(text):
        path = match.group(1).strip()
        content = match.group(2)
        if (
            not path
            or path.startswith("/")
            or ".." in Path(path).parts
            or any(part.lower() == ".git" for part in Path(path).parts)
        ):
            continue
        files[path] = content
    return files


_BUILD_DOCS_RE = re.compile(
    r"\b(api|sdk|library|framework|fastapi|flask|django|pydantic|sqlalchemy|pytest|"
    r"pygame|sqlite|retrofit|compose|jetpack|okhttp|mlkit|torch|pytorch|opencv|cuda|"
    r"ffmpeg|gradle|android|systemd|docker|kubectl|asyncio|click|typer|tkinter|qt|pyqt|pyside|"
    r"jellyfin|dotnet|csproj|golang|torbox|real-debrid)\b",
    re.I,
)
_ERR_DOCS_RE = re.compile(
    r"ImportError|ModuleNotFoundError|AttributeError|TypeError|Unresolved reference|"
    r"cannot find symbol|No module named|deprecated|unknown (?:flag|option|attribute)",
    re.I,
)


async def _gather_docs_context(goal: str, err: str = "", max_chars: int = 1800) -> str:
    """Best-effort live doc lookup for library/API goals or API compile failures."""
    if os.environ.get("MAGIC_OFFLINE") == "1":
        return ""
    g = (goal or "").strip()
    e = (err or "").strip()
    if not g:
        return ""
    try:
        from . import autoresearch as _ar
        wants = bool(
            (e and _ERR_DOCS_RE.search(e))
            or _BUILD_DOCS_RE.search(g)
            or _ar.should_search(g)
        )
        if not wants:
            return ""
        q = f"{g[:140]} {e[:120]}".strip() if e else g
        ws, wev = await _ar.gather(q, limit=3, force=True)
        if not ws or not wev:
            return ""
        return wev[:max_chars]
    except Exception:
        return ""


async def propose_project_patch(
    router: Router,
    model_names: list[str],
    goal: str,
    root: str,
    synthesizer: Optional[str] = None,
    docs_context: str = "",
) -> str:
    """Returns either a unified diff or a file-blocks text, depending on
    _is_bootstrap(root) -- root's contents don't change until a build
    actually applies, so this stays consistent for every call within one
    run_build/propose_with_retry_and_teacher invocation."""
    bootstrap = _is_bootstrap(root)
    system = BOOTSTRAP_SYSTEM_PROMPT if bootstrap else BUILD_SYSTEM_PROMPT
    merge_system = BOOTSTRAP_MERGE_SYSTEM_PROMPT if bootstrap else MERGE_SYSTEM_PROMPT
    source_dump = _format_source_dump(gather_project_source(root))
    docs_note = (
        f"\n\nLive documentation / API reference (prefer verified APIs/flags here):\n{docs_context}"
        if docs_context
        else ""
    )
    lessons_note = _stack_lessons_note(root, goal)
    prompt = f"Goal: {goal}{lessons_note}{docs_note}\n\nCurrent contents of the project folder:\n\n{source_dump}"

    if len(model_names) == 1:
        result = await router.route(model_names[0], prompt, system=system, max_tokens=DIFF_MAX_TOKENS)
        return result.text

    results = await router.broadcast(model_names, prompt, system=system, max_tokens=DIFF_MAX_TOKENS)
    proposals_text = "\n\n".join(
        f"=== Proposal from {name} ===\n{r.text if r.ok else f'[failed: {r.error}]'}"
        for name, r in results.items()
    )
    merge_prompt = f"Goal: {goal}\n\n{proposals_text}\n\nMerge into one final result."
    synth = synthesizer or model_names[0]
    merged = await router.route(synth, merge_prompt, system=merge_system, max_tokens=DIFF_MAX_TOKENS)
    return merged.text


def _proposal_is_valid(text: str, root: str, bootstrap: bool) -> tuple[bool, str]:
    """Unified success/failure check for either mode -- bootstrap mode
    needs complete (non-truncated) === FILE: ... === / === END FILE === blocks;
    diff mode needs to pass `git apply --check`."""
    if not text or not text.strip():
        return False, "empty response"
    if bootstrap:
        truncated = find_truncated_file_blocks(text)
        if truncated:
            return (
                False,
                "truncated file block(s) missing === END FILE ===: "
                + ", ".join(truncated),
            )
        files = parse_file_blocks(text)
        if not files or not any(c.strip() for c in files.values()):
            return False, "no usable === FILE: ... === blocks were found"
        return True, ""
    return check_patch_applies(text, root)


async def propose_with_retry_and_teacher(
    router: Router,
    model_names: list[str],
    goal: str,
    root: str,
    teacher_model: str,
    max_local_attempts: int = 3,
) -> tuple[str, bool]:
    """The local model is genuinely flaky at this -- confirmed by testing
    that the SAME goal sometimes gets a real, working result and
    sometimes comes back empty or structurally broken. Retries a few
    times (cheap: same model, already loaded) before falling back to
    `teacher_model` to actually solve it. Returns (result, used_teacher)
    -- used_teacher tells the caller to log this in the learning log."""
    bootstrap = _is_bootstrap(root)
    docs_context = await _gather_docs_context(goal)
    patch = ""
    last_err = ""
    for _ in range(max_local_attempts):
        patch = await propose_project_patch(router, model_names, goal, root, docs_context=docs_context)
        ok, last_err = _proposal_is_valid(patch, root, bootstrap)
        if ok:
            return patch, False
        if not docs_context and last_err:
            docs_context = await _gather_docs_context(goal, err=last_err)

    teacher_system = BOOTSTRAP_TEACHER_SYSTEM_PROMPT if bootstrap else TEACHER_PROPOSE_SYSTEM_PROMPT
    source_dump = _format_source_dump(gather_project_source(root))
    docs_note = (
        f"\n\nLive documentation / API reference:\n{docs_context}"
        if docs_context
        else ""
    )
    lessons_note = _stack_lessons_note(root, goal)
    prompt = f"Goal: {goal}{lessons_note}{docs_note}\n\nCurrent contents of the project folder:\n\n{source_dump}"
    result = await router.route(teacher_model, prompt, system=teacher_system, max_tokens=DIFF_MAX_TOKENS)
    teacher_patch = result.text if result.ok else ""

    if teacher_patch.strip():
        ok, err = _proposal_is_valid(teacher_patch, root, bootstrap)
        if not ok:
            # One corrective round rather than giving up -- feeding back
            # the exact problem is much more actionable than a generic
            # "try again", and the teacher call is the rare/expensive
            # path already, worth the extra round-trip.
            if bootstrap:
                fix_prompt = (
                    f"Goal: {goal}\n\nYour response:\n{teacher_patch}\n\n"
                    f"Problem: {err}\n\n"
                    "Fix your response to use EXACTLY the === FILE: path === / "
                    "=== END FILE === format for every file, with real, complete content "
                    "in each one."
                )
            else:
                fix_prompt = (
                    f"Goal: {goal}\n\nYour diff:\n{teacher_patch}\n\n"
                    f"git apply rejected it as structurally invalid:\n{err}\n\n"
                    "Fix the diff so it applies cleanly -- check every @@ hunk header's line "
                    "count matches the actual number of +/-/context lines that follow it."
                )
            retry = await router.route(teacher_model, fix_prompt, system=teacher_system, max_tokens=DIFF_MAX_TOKENS)
            if retry.ok and retry.text.strip():
                teacher_patch = retry.text

    return teacher_patch, True


def _log_teacher_assist(magic_root: str, goal: str, teacher_model: str, patch: str) -> None:
    """Records this goal and the teacher's working solution in the same
    learning_log.jsonl schema teacher.py's teach_from_error uses."""
    consult_mod.append_learning_log(magic_root, {
        "prompt": f"How would you build: {goal}?",
        "final_answer": patch,
        "kind": "teacher_correction",
        "teacher_model": teacher_model,
        "consulted_models": [teacher_model],
        "note": "local model couldn't produce a working result after retrying; teacher solved it directly",
    })


def _log_as_learning_material(magic_root: str, goal: str, folder_name: str, model_names: list[str], result: dict) -> None:
    """Every successful build becomes a learning-log entry in MAGIC's
    own data/ (never the target project's), so /skill suggest can spot
    recurring requests -- this feeds getting better over time rather than being a
    one-off trick with no lasting effect."""
    summary = (
        f"Built {folder_name}/ for: {goal}\n"
        f"Files created/changed: {', '.join(result.get('files_changed') or []) or '(none)'}\n"
        f"Commit: {result.get('commit_message', '')}"
    )
    consult_mod.append_learning_log(magic_root, {
        "prompt": f"How would you build: {goal}?",
        "topic": f"building a project: {goal}",
        "consulted_models": model_names,
        "consulted_texts": {},
        "final_answer": summary,
        "taught": True,
    })


async def write_new_files(
    files: dict[str, str],
    root: str,
    goal: str,
    applied_by: str,
    run_tests: bool = False,
    test_timeout: int = 300,
    router: Optional[Router] = None,
) -> dict:
    """Bootstrap-mode equivalent of self_improve.apply_patch -- same
    git-safety contract (init if needed, compile-check every changed
    .py file, optional pytest, revert-on-failure via `git reset --hard`
    + `git clean -fd` since nothing is committed until everything
    passes), just writing files directly to disk instead of applying a
    diff. Used when the target folder was empty (there was nothing to
    diff against anyway) and the proposal came back as file blocks."""
    root_path = Path(root).resolve()
    root = str(root_path)

    if not (root_path / ".git").exists():
        _run(["git", "init"], root)
        _run(["git", "add", "-A"], root)
        _run(["git", "commit", "-m", "baseline before build"], root)
    _run(["git", "config", "user.email", "magic@localhost"], root)
    _run(["git", "config", "user.name", "Magic"], root)

    if not files:
        return {"applied": False, "reason": "no files to write"}

    # Pre-validate all target paths before writing any file (never write into .git/)
    for rel_path in files:
        if any(part.lower() == ".git" for part in Path(rel_path).parts):
            return {"applied": False, "reason": f"refused -- path targets .git directory: {rel_path}"}
        cand = (root_path / rel_path).resolve()
        try:
            rel_resolved = cand.relative_to(root_path)
        except ValueError:
            continue
        if any(part.lower() == ".git" for part in rel_resolved.parts):
            return {"applied": False, "reason": f"refused -- path targets .git directory: {rel_path}"}

    written = []
    for rel_path, content in files.items():
        # Defence in depth: never write outside the project folder, whatever
        # the caller passed. parse_file_blocks already drops absolute/".."/.git
        # paths, but this file-writer must not trust that on its own.
        full_path = (root_path / rel_path).resolve()
        if full_path == root_path:   # "." / "" -> the folder itself, not a file
            continue
        try:
            rel_resolved = full_path.relative_to(root_path)
        except ValueError:
            continue
        if any(part.lower() == ".git" for part in rel_resolved.parts):
            continue
        full_path.parent.mkdir(parents=True, exist_ok=True)
        if full_path.is_file() and theme_verify.is_theme_file(full_path):
            theme_verify.backup_theme_file(full_path)
        full_path.write_text(content)
        # A shebang means this is meant to be run directly (./script),
        # not just sourced/interpreted explicitly -- confirmed by
        # testing that a real generated script silently couldn't be run
        # the way its own README told you to (`./hello.sh` -> permission
        # denied) until this was added.
        if content.startswith("#!"):
            full_path.chmod(full_path.stat().st_mode | 0o111)
        written.append(rel_path)

    _run(["git", "add", "-A"], root)

    def _revert():
        _run(["git", "reset", "--hard", "HEAD"], root)
        _run(["git", "clean", "-fd"], root)

    for rel_path in written:
        if rel_path.endswith(".py"):
            compile_check = subprocess.run(
                ["python3", "-m", "py_compile", rel_path], cwd=root,
                capture_output=True, text=True,
            )
            if compile_check.returncode != 0:
                _revert()
                return {
                    "applied": False,
                    "reason": f"reverted -- {rel_path} failed to compile:\n{compile_check.stderr}",
                }

    # for the task receipt (receipt.py): exit 5 = zero tests, not a pass
    checks = {"compiled": [p for p in written if p.endswith(".py")],
              "tests": "not_run", "test_summary": ""}
    if run_tests:
        sandbox = SecureExecutionSandbox(root, timeout_seconds=test_timeout)
        pytest_cmd = f"{shlex.quote(sys.executable)} -m pytest"
        test_run = await sandbox.run_safe_command(pytest_cmd)
        if test_run.timed_out:
            _revert()
            return {"applied": False, "reason": f"reverted -- test suite did not finish within {test_timeout}s"}
        if test_run.exit_code not in (0, 5):
            _revert()
            return {"applied": False, "reason": f"reverted -- test suite failed:\n{test_run.stdout}\n{test_run.stderr}"}
        from .receipt import pytest_summary
        checks["tests"] = "none" if test_run.exit_code == 5 else "passed"
        checks["test_summary"] = pytest_summary(test_run.stdout)

    commit_msg = f"build ({applied_by}): {goal}"
    commit = _run(["git", "commit", "-m", commit_msg], root)
    if commit.returncode != 0:
        return {
            "applied": True, "committed": False, "commit_message": commit_msg,
            "files_changed": written,
            "warning": f"files written but commit failed: {commit.stderr}",
            "checks": checks,
        }
    return {"applied": True, "committed": True, "commit_message": commit_msg, "files_changed": written,
            "checks": checks}


_MAX_BUILD_FIX_RETRIES = 3


def _safe_write_files_to_root(files: dict[str, str], root: str) -> list[str]:
    """Write parsed file blocks strictly confined inside `root`, skipping `.git`."""
    root_path = Path(root).resolve()
    written: list[str] = []
    for rel_path, content in files.items():
        if any(part.lower() == ".git" for part in Path(rel_path).parts):
            continue
        full_path = (root_path / rel_path).resolve()
        if full_path == root_path:
            continue
        try:
            rel_resolved = full_path.relative_to(root_path)
        except ValueError:
            continue
        if any(part.lower() == ".git" for part in rel_resolved.parts):
            continue
        full_path.parent.mkdir(parents=True, exist_ok=True)
        if full_path.is_file() and theme_verify.is_theme_file(full_path):
            theme_verify.backup_theme_file(full_path)
        full_path.write_text(content)
        if content.startswith("#!"):
            full_path.chmod(full_path.stat().st_mode | 0o111)
        written.append(rel_path)
    return written


def _run_subprocess(cmd: list[str], cwd: str, timeout: int, extra_env: Optional[dict[str, str]] = None) -> tuple[int, str, str]:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    try:
        proc = subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        err = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        return 124, out, (err + f"\nCommand timed out after {timeout}s").strip()
    except OSError as e:
        return 127, "", str(e)


_RUNTIME_LOG_ERROR_RE = re.compile(
    r"(?:\b(?:ERR|FTL)\b|Exception|BadImageFormatException|Malfunctioned)",
    re.IGNORECASE,
)


def _is_valid_runtime_dll(path: Path, root_path: Optional[Path] = None) -> bool:
    """Reject reference/intermediate assemblies in obj/ or ref/ directories."""
    try:
        rel_parts = [x.lower() for x in (path.relative_to(root_path).parts if root_path else path.parts)]
    except ValueError:
        rel_parts = [x.lower() for x in path.parts]
    if "obj" in rel_parts or "ref" in rel_parts or ".git" in rel_parts:
        return False
    return "bin" in rel_parts


def _find_dotnet_artifact(root_path: Path, csprojs: list[Path]) -> Optional[str]:
    stems = {p.stem.lower() for p in csprojs}
    dlls = [
        p for p in sorted(root_path.rglob("*.dll"))
        if _is_valid_runtime_dll(p, root_path)
    ]
    for p in dlls:
        if "release" in [x.lower() for x in p.parts] and p.stem.lower() in stems:
            return str(p)
    for p in dlls:
        if "release" in [x.lower() for x in p.parts]:
            return str(p)
    for p in dlls:
        if p.stem.lower() in stems:
            return str(p)
    return str(dlls[0]) if dlls else None


def select_dotnet_artifact(root: str) -> Optional[str]:
    """Select the compiled .NET runtime DLL in `root`, strictly excluding obj/ and ref/."""
    root_path = Path(root)
    if not root_path.is_dir():
        return None
    csprojs = [
        p for p in sorted(root_path.rglob("*.csproj"))
        if not any(part in _SKIP_DIRS for part in p.relative_to(root_path).parts)
    ]
    return _find_dotnet_artifact(root_path, csprojs)


def _workspace_search_roots(magic_root: Optional[str]) -> list[Path]:
    roots: list[Path] = []
    if magic_root:
        cfg = Path(magic_root) / "data" / "workspace_roots.json"
        if cfg.is_file():
            try:
                data = json.loads(cfg.read_text(encoding="utf-8", errors="ignore"))
                for raw in data.get("roots") or []:
                    p = Path(str(raw)).expanduser()
                    if p.is_dir():
                        roots.append(p)
            except Exception:
                pass
    default_stack = Path.home() / "robofuse-stack"
    if default_stack.is_dir() and default_stack not in roots:
        roots.append(default_stack)
    return roots


def _looks_like_jellyfin_plugin(root_path: Path, goal: str = "") -> bool:
    if "jellyfin" in (goal or "").lower() and any(root_path.rglob("*.csproj")):
        return True
    for p in root_path.rglob("*.csproj"):
        try:
            txt = p.read_text(encoding="utf-8", errors="ignore")
            if "Jellyfin." in txt or "MediaBrowser." in txt:
                return True
        except Exception:
            pass
    return False


def _find_jellyfin_plugin_dir(root_path: Path, magic_root: Optional[str]) -> Optional[Path]:
    csprojs = sorted(root_path.rglob("*.csproj"))
    candidates = {root_path.name.lower()}
    for c in csprojs:
        candidates.add(c.stem.lower())
        candidates.add(c.stem.split(".")[-1].lower())
    candidates.add(root_path.name.lower().replace("jellyfin-", ""))

    for ws_root in _workspace_search_roots(magic_root):
        for rel in ("config/jellyfin/plugins", "jellyfin/plugins", "plugins"):
            pdir = ws_root / rel
            if not pdir.is_dir():
                continue
            for sub in sorted(pdir.iterdir()):
                if not sub.is_dir():
                    continue
                sub_low = sub.name.lower()
                if any(cand and (cand == sub_low or sub_low in cand or cand in sub_low) for cand in candidates):
                    return sub
    return None


def detect_deploy_target(
    root: str,
    goal: str = "",
    magic_root: Optional[str] = None,
) -> Optional[dict]:
    """Detect deployment config from `.magic-deploy.json` or Jellyfin plugin mounts."""
    root_path = Path(root)
    cfg_path = root_path / ".magic-deploy.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(cfg, dict) and (cfg.get("container") or cfg.get("target_dir")):
                out = dict(cfg)
                out.setdefault("wait_seconds", 9.0)
                return out
        except Exception:
            pass

    if root_path.is_dir() and _looks_like_jellyfin_plugin(root_path, goal):
        plugin_dir = _find_jellyfin_plugin_dir(root_path, magic_root)
        if plugin_dir is not None:
            return {
                "type": "jellyfin_plugin",
                "container": "jellyfin",
                "target_dir": str(plugin_dir),
                "clear_meta_json": True,
                "wait_seconds": 9.0,
            }
    return None


def scan_docker_logs(container: str, *, tail: int = 80, timeout: int = 20) -> dict:
    """Read `docker logs --tail N <container>` and check for runtime errors."""
    cmd = ["docker", "logs", "--tail", str(tail), container]
    rc, out, err = _run_subprocess(cmd, os.getcwd(), timeout=timeout)
    combined = "\n".join(part for part in (out.strip(), err.strip()) if part).strip()
    if rc != 0:
        return {
            "command": f"docker logs --tail {tail} {container}",
            "exit_code": rc,
            "passed": False,
            "error_lines": [combined or f"docker logs failed with exit {rc}"],
            "log_output": combined[-3000:],
        }
    lines = combined.splitlines()
    error_lines = [ln for ln in lines if _RUNTIME_LOG_ERROR_RE.search(ln)]
    return {
        "command": f"docker logs --tail {tail} {container}",
        "exit_code": 0,
        "passed": len(error_lines) == 0,
        "error_lines": error_lines,
        "log_output": "\n".join(lines[-80:])[-3000:],
    }


def deploy_and_verify(
    target_root: str,
    artifact_path: Optional[str],
    deploy_cfg: dict,
    *,
    tail: int = 80,
) -> dict:
    """Copy verified runtime artifact to target mount, restart Docker container, wait, and check logs."""
    root_path = Path(target_root)
    selected: Optional[Path] = Path(artifact_path) if artifact_path else None
    if selected is None or not selected.is_file() or (selected.suffix.lower() == ".dll" and not _is_valid_runtime_dll(selected, root_path)):
        fallback = select_dotnet_artifact(target_root)
        selected = Path(fallback) if fallback else None

    if selected is None or not selected.is_file():
        return {
            "deployed": False,
            "passed": False,
            "command": "deploy_artifact",
            "exit_code": 1,
            "error_lines": ["No valid runtime artifact found (obj/ and ref/ paths are excluded)."],
            "log_output": "",
            "artifact_path": None,
            "target_dir": deploy_cfg.get("target_dir"),
            "container": deploy_cfg.get("container"),
            "removed_meta_json": False,
        }

    if selected.suffix.lower() == ".dll" and not _is_valid_runtime_dll(selected, root_path):
        return {
            "deployed": False,
            "passed": False,
            "command": "deploy_artifact",
            "exit_code": 1,
            "error_lines": [f"Refusing non-runtime assembly path: {selected}"],
            "log_output": "",
            "artifact_path": str(selected),
            "target_dir": deploy_cfg.get("target_dir"),
            "container": deploy_cfg.get("container"),
            "removed_meta_json": False,
        }

    target_dir_raw = str(deploy_cfg.get("target_dir") or "").strip()
    removed_meta = False
    copied_to: Optional[str] = None
    if target_dir_raw:
        target_dir = Path(target_dir_raw)
        target_dir.mkdir(parents=True, exist_ok=True)
        dest = target_dir / selected.name
        shutil.copy2(selected, dest)
        copied_to = str(dest)
        clear_meta = bool(deploy_cfg.get("clear_meta_json") or deploy_cfg.get("type") == "jellyfin_plugin")
        if clear_meta:
            meta_file = target_dir / "meta.json"
            if meta_file.is_file():
                meta_file.unlink()
                removed_meta = True

    container = str(deploy_cfg.get("container") or "").strip()
    if not container:
        return {
            "deployed": True,
            "passed": True,
            "command": f"copy -> {copied_to or target_dir_raw}",
            "exit_code": 0,
            "error_lines": [],
            "log_output": "",
            "artifact_path": str(selected),
            "copied_to": copied_to,
            "target_dir": target_dir_raw or None,
            "container": None,
            "removed_meta_json": removed_meta,
        }

    rc, r_out, r_err = _run_subprocess(["docker", "restart", container], target_root, timeout=45)
    if rc != 0:
        msg = (r_err or r_out or f"docker restart {container} failed ({rc})").strip()
        return {
            "deployed": True,
            "passed": False,
            "command": f"docker restart {container}",
            "exit_code": rc,
            "error_lines": [msg],
            "log_output": msg,
            "artifact_path": str(selected),
            "copied_to": copied_to,
            "target_dir": target_dir_raw or None,
            "container": container,
            "removed_meta_json": removed_meta,
        }

    wait_s = float(deploy_cfg.get("wait_seconds", 9.0) or 0.0)
    if wait_s > 0:
        time.sleep(wait_s)

    logs = scan_docker_logs(container, tail=tail)
    return {
        "deployed": True,
        "passed": bool(logs.get("passed")),
        "command": logs.get("command", f"docker logs --tail {tail} {container}"),
        "exit_code": int(logs.get("exit_code", 0)),
        "error_lines": list(logs.get("error_lines") or []),
        "log_output": str(logs.get("log_output") or ""),
        "artifact_path": str(selected),
        "copied_to": copied_to,
        "target_dir": target_dir_raw or None,
        "container": container,
        "removed_meta_json": removed_meta,
    }


def _walk_project_files(root_path: Path, *, suffix: str = "") -> list[Path]:
    return [
        p for p in sorted(root_path.rglob(f"*{suffix}" if suffix else "*"))
        if p.is_file() and not any(part in _SKIP_DIRS for part in p.relative_to(root_path).parts)
    ]


def detect_project_stack(root: str) -> str:
    """Detect primary language/build stack for `root` (`dotnet`, `go`, `rust`, `cpp`, `c`, `node`, `python`)."""
    root_path = Path(root)
    if not root_path.is_dir():
        return "unknown"
    files = _walk_project_files(root_path)
    names_low = {p.name.lower() for p in files}
    exts_low = {p.suffix.lower() for p in files}

    if ".csproj" in exts_low:
        return "dotnet"
    if "go.mod" in names_low or ".go" in exts_low:
        return "go"
    if "cargo.toml" in names_low or ".rs" in exts_low:
        return "rust"
    if "cmakelists.txt" in names_low or "makefile" in names_low or (exts_low & {".c", ".cpp", ".cc", ".cxx"}):
        if exts_low & {".cpp", ".cc", ".cxx", ".hpp"}:
            return "cpp"
        return "c"
    if (root_path / "package.json").is_file():
        return "node"
    if (
        ".py" in exts_low
        or "pyproject.toml" in names_low
        or "requirements.txt" in names_low
    ):
        return "python"
    if ".css" in exts_low or "branding.xml" in names_low:
        return "css"
    return "unknown"


def _verify_dotnet(root_path: Path, csprojs: list[Path], timeout: int) -> dict:
    dotnet_bin = shutil.which("dotnet")
    cmd_str = "dotnet build -c Release"
    rc, out, err = (-1, "", "dotnet not found")
    if dotnet_bin:
        rc, out, err = _run_subprocess([dotnet_bin, "build", "-c", "Release"], str(root_path), timeout)
    combined = f"{out}\n{err}"
    needs_docker = (
        not dotnet_bin
        or (
            rc != 0
            and any(tok in combined for tok in ("NETSDK1045", "was not found", "No .NET SDKs were found"))
        )
    )
    if needs_docker and shutil.which("docker"):
        docker_cmd = [
            "docker", "run", "--rm",
            "-v", f"{root_path}:/src", "-w", "/src",
            "mcr.microsoft.com/dotnet/sdk:9.0",
            "dotnet", "build", "-c", "Release",
        ]
        cmd_str = " ".join(shlex.quote(c) for c in docker_cmd)
        rc, out, err = _run_subprocess(docker_cmd, str(root_path), max(timeout, 240))
    artifact = _find_dotnet_artifact(root_path, csprojs) if rc == 0 else None
    return {
        "stack": "dotnet",
        "command": cmd_str,
        "exit_code": rc,
        "passed": rc == 0,
        "stdout": out,
        "stderr": err,
        "artifact": artifact,
    }


def _verify_go(root_path: Path, timeout: int) -> dict:
    go_bin = shutil.which("go")
    if not go_bin:
        return {
            "stack": "go",
            "command": "go build ./... && go test ./...",
            "exit_code": 127,
            "passed": False,
            "stdout": "",
            "stderr": "go not installed",
            "artifact": None,
        }
    rc_b, out_b, err_b = _run_subprocess([go_bin, "build", "./..."], str(root_path), timeout)
    outs = [out_b] if out_b else []
    errs = [err_b] if err_b else []
    if rc_b != 0:
        return {
            "stack": "go",
            "command": "go build ./... && go test ./...",
            "exit_code": rc_b,
            "passed": False,
            "stdout": "\n".join(outs),
            "stderr": "\n".join(errs),
            "artifact": None,
        }
    rc_t, out_t, err_t = _run_subprocess([go_bin, "test", "./..."], str(root_path), timeout)
    if out_t:
        outs.append(out_t)
    if err_t:
        errs.append(err_t)
    return {
        "stack": "go",
        "command": "go build ./... && go test ./...",
        "exit_code": rc_t,
        "passed": rc_t == 0,
        "stdout": "\n".join(outs),
        "stderr": "\n".join(errs),
        "artifact": str(root_path) if rc_t == 0 else None,
    }


def _verify_rust(root_path: Path, timeout: int) -> dict:
    cargo_bin = shutil.which("cargo")
    if not cargo_bin:
        return {
            "stack": "rust",
            "command": "cargo build && cargo test",
            "exit_code": 127,
            "passed": False,
            "stdout": "",
            "stderr": "cargo not installed",
            "artifact": None,
        }
    rc_b, out_b, err_b = _run_subprocess([cargo_bin, "build"], str(root_path), max(timeout, 240))
    outs = [out_b] if out_b else []
    errs = [err_b] if err_b else []
    if rc_b != 0:
        return {
            "stack": "rust",
            "command": "cargo build && cargo test",
            "exit_code": rc_b,
            "passed": False,
            "stdout": "\n".join(outs),
            "stderr": "\n".join(errs),
            "artifact": None,
        }
    rc_t, out_t, err_t = _run_subprocess([cargo_bin, "test"], str(root_path), max(timeout, 240))
    if out_t:
        outs.append(out_t)
    if err_t:
        errs.append(err_t)
    target_dir = root_path / "target" / "debug"
    return {
        "stack": "rust",
        "command": "cargo build && cargo test",
        "exit_code": rc_t,
        "passed": rc_t == 0,
        "stdout": "\n".join(outs),
        "stderr": "\n".join(errs),
        "artifact": str(target_dir) if (rc_t == 0 and target_dir.is_dir()) else (str(root_path) if rc_t == 0 else None),
    }


def _find_built_test_binary(search_dirs: list[Path]) -> Optional[Path]:
    candidates: list[Path] = []
    for d in search_dirs:
        if not d.is_dir():
            continue
        for p in sorted(d.rglob("*")):
            if not p.is_file() or ".git" in p.parts:
                continue
            if os.access(p, os.X_OK) and not p.suffix:
                candidates.append(p)
    for p in candidates:
        if "test" in p.name.lower():
            return p
    return candidates[0] if candidates else None


def _verify_c_cpp(root_path: Path, stack: str, timeout: int) -> dict:
    outs: list[str] = []
    errs: list[str] = []
    run_timeout = min(timeout, 20)

    if (root_path / "CMakeLists.txt").is_file():
        cmake_bin = shutil.which("cmake")
        if not cmake_bin:
            return {
                "stack": stack,
                "command": "cmake -S . -B build && cmake --build build",
                "exit_code": 127,
                "passed": False,
                "stdout": "",
                "stderr": "cmake not installed",
                "artifact": None,
            }
        rc_cfg, out_c, err_c = _run_subprocess([cmake_bin, "-S", ".", "-B", "build"], str(root_path), timeout)
        if out_c:
            outs.append(out_c)
        if err_c:
            errs.append(err_c)
        if rc_cfg != 0:
            return {
                "stack": stack,
                "command": "cmake -S . -B build && cmake --build build",
                "exit_code": rc_cfg,
                "passed": False,
                "stdout": "\n".join(outs),
                "stderr": "\n".join(errs),
                "artifact": None,
            }
        rc_b, out_b, err_b = _run_subprocess([cmake_bin, "--build", "build"], str(root_path), timeout)
        if out_b:
            outs.append(out_b)
        if err_b:
            errs.append(err_b)
        if rc_b != 0:
            return {
                "stack": stack,
                "command": "cmake --build build",
                "exit_code": rc_b,
                "passed": False,
                "stdout": "\n".join(outs),
                "stderr": "\n".join(errs),
                "artifact": None,
            }
        build_dir = root_path / "build"
        ctest_bin = shutil.which("ctest")
        if (build_dir / "CTestTestfile.cmake").is_file() and ctest_bin:
            rc_t, out_t, err_t = _run_subprocess(
                [ctest_bin, "--test-dir", "build", "--output-on-failure"], str(root_path), run_timeout
            )
            if out_t:
                outs.append(out_t)
            if err_t:
                errs.append(err_t)
            return {
                "stack": stack,
                "command": "cmake --build build && ctest --test-dir build",
                "exit_code": rc_t,
                "passed": rc_t == 0,
                "stdout": "\n".join(outs),
                "stderr": "\n".join(errs),
                "artifact": str(build_dir) if rc_t == 0 else None,
            }
        test_bin = _find_built_test_binary([build_dir])
        if test_bin:
            rc_r, out_r, err_r = _run_subprocess([str(test_bin)], str(root_path), run_timeout)
            if out_r:
                outs.append(out_r)
            if err_r:
                errs.append(err_r)
            return {
                "stack": stack,
                "command": f"cmake --build build && {test_bin.name}",
                "exit_code": rc_r,
                "passed": rc_r == 0,
                "stdout": "\n".join(outs),
                "stderr": "\n".join(errs),
                "artifact": str(test_bin) if rc_r == 0 else None,
            }
        return {
            "stack": stack,
            "command": "cmake -S . -B build && cmake --build build",
            "exit_code": 0,
            "passed": True,
            "stdout": "\n".join(outs),
            "stderr": "\n".join(errs),
            "artifact": str(build_dir),
        }

    makefile = (root_path / "Makefile") if (root_path / "Makefile").is_file() else (root_path / "makefile")
    if makefile.is_file():
        make_bin = shutil.which("make")
        if not make_bin:
            return {
                "stack": stack,
                "command": "make",
                "exit_code": 127,
                "passed": False,
                "stdout": "",
                "stderr": "make not installed",
                "artifact": None,
            }
        rc_m, out_m, err_m = _run_subprocess([make_bin], str(root_path), timeout)
        if out_m:
            outs.append(out_m)
        if err_m:
            errs.append(err_m)
        if rc_m != 0:
            return {
                "stack": stack,
                "command": "make",
                "exit_code": rc_m,
                "passed": False,
                "stdout": "\n".join(outs),
                "stderr": "\n".join(errs),
                "artifact": None,
            }
        rc_dry, _, _ = _run_subprocess([make_bin, "-n", "test"], str(root_path), 10)
        if rc_dry == 0:
            rc_t, out_t, err_t = _run_subprocess([make_bin, "test"], str(root_path), run_timeout)
            if out_t:
                outs.append(out_t)
            if err_t:
                errs.append(err_t)
            return {
                "stack": stack,
                "command": "make && make test",
                "exit_code": rc_t,
                "passed": rc_t == 0,
                "stdout": "\n".join(outs),
                "stderr": "\n".join(errs),
                "artifact": str(root_path) if rc_t == 0 else None,
            }
        test_bin = _find_built_test_binary([root_path, root_path / "build"])
        if test_bin:
            rc_r, out_r, err_r = _run_subprocess([str(test_bin)], str(root_path), run_timeout)
            if out_r:
                outs.append(out_r)
            if err_r:
                errs.append(err_r)
            return {
                "stack": stack,
                "command": f"make && ./{test_bin.relative_to(root_path)}",
                "exit_code": rc_r,
                "passed": rc_r == 0,
                "stdout": "\n".join(outs),
                "stderr": "\n".join(errs),
                "artifact": str(test_bin) if rc_r == 0 else None,
            }
        return {
            "stack": stack,
            "command": "make",
            "exit_code": 0,
            "passed": True,
            "stdout": "\n".join(outs),
            "stderr": "\n".join(errs),
            "artifact": str(root_path),
        }

    # Direct gcc / g++ build + test binary execution
    cpp_srcs = [p for suf in (".cpp", ".cc", ".cxx") for p in _walk_project_files(root_path, suffix=suf)]
    c_srcs = _walk_project_files(root_path, suffix=".c")
    srcs = cpp_srcs + c_srcs
    compiler_name = "g++" if cpp_srcs else "gcc"
    compiler_bin = shutil.which(compiler_name) or shutil.which("clang++" if cpp_srcs else "clang")
    if not compiler_bin:
        return {
            "stack": stack,
            "command": f"{compiler_name} ...",
            "exit_code": 127,
            "passed": False,
            "stdout": "",
            "stderr": f"{compiler_name} not installed",
            "artifact": None,
        }
    out_dir = root_path / "build"
    out_dir.mkdir(parents=True, exist_ok=True)
    bin_path = out_dir / "test_runner"
    rel_srcs = [str(p.relative_to(root_path)) for p in srcs]
    compile_cmd = [compiler_bin, "-Wall", "-Wextra", *rel_srcs, "-o", str(bin_path)]
    cmd_label = f"{Path(compiler_bin).name} {' '.join(rel_srcs)} -o build/test_runner && ./build/test_runner"
    rc_c, out_c, err_c = _run_subprocess(compile_cmd, str(root_path), timeout)
    if out_c:
        outs.append(out_c)
    if err_c:
        errs.append(err_c)
    if rc_c != 0:
        return {
            "stack": stack,
            "command": cmd_label,
            "exit_code": rc_c,
            "passed": False,
            "stdout": "\n".join(outs),
            "stderr": "\n".join(errs),
            "artifact": None,
        }
    rc_r, out_r, err_r = _run_subprocess([str(bin_path)], str(root_path), run_timeout)
    if out_r:
        outs.append(out_r)
    if err_r:
        errs.append(err_r)
    return {
        "stack": stack,
        "command": cmd_label,
        "exit_code": rc_r,
        "passed": rc_r == 0,
        "stdout": "\n".join(outs),
        "stderr": "\n".join(errs),
        "artifact": str(bin_path) if rc_r == 0 else None,
    }


def _verify_node(root_path: Path, timeout: int) -> Optional[dict]:
    pkg_json = root_path / "package.json"
    if not pkg_json.is_file():
        return None
    try:
        pkg_data = json.loads(pkg_json.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        pkg_data = {}
    scripts = pkg_data.get("scripts") if isinstance(pkg_data, dict) else None
    if not (isinstance(scripts, dict) and scripts.get("build")):
        return None
    npm_bin = shutil.which("npm")
    if not npm_bin:
        return {
            "stack": "node",
            "command": "npm run build",
            "exit_code": 127,
            "passed": False,
            "stdout": "",
            "stderr": "npm not installed",
            "artifact": None,
        }
    rc, out, err = _run_subprocess([npm_bin, "run", "build"], str(root_path), timeout)
    artifact = None
    if rc == 0:
        for sub in ("dist", "build"):
            if (root_path / sub).is_dir():
                artifact = str(root_path / sub)
                break
    return {
        "stack": "node",
        "command": "npm run build",
        "exit_code": rc,
        "passed": rc == 0,
        "stdout": out,
        "stderr": err,
        "artifact": artifact,
    }


def _verify_python(root_path: Path, py_files: list[Path], timeout: int) -> dict:
    rel_pys = [str(p.relative_to(root_path)) for p in py_files]
    out_all: list[str] = []
    err_all: list[str] = []
    cmd_parts: list[str] = []

    if rel_pys:
        py_cmd = [sys.executable, "-m", "py_compile", *rel_pys]
        cmd_parts.append(f"{Path(sys.executable).name} -m py_compile ({len(rel_pys)} file(s))")
        rc, out, err = _run_subprocess(py_cmd, str(root_path), timeout)
        if out:
            out_all.append(out)
        if err:
            err_all.append(err)
        if rc != 0:
            return {
                "stack": "python",
                "command": " && ".join(cmd_parts),
                "exit_code": rc,
                "passed": False,
                "stdout": "\n".join(out_all),
                "stderr": "\n".join(err_all),
                "artifact": None,
            }

        ruff_bin = shutil.which("ruff")
        if ruff_bin:
            rc_rf, out_rf, err_rf = _run_subprocess(
                [ruff_bin, "check", "--select", "E9,F63,F7,F82", *rel_pys],
                str(root_path),
                min(timeout, 30),
            )
            cmd_parts.append("ruff check")
            if out_rf:
                out_all.append(out_rf)
            if err_rf:
                err_all.append(err_rf)
            if rc_rf != 0:
                return {
                    "stack": "python",
                    "command": " && ".join(cmd_parts),
                    "exit_code": rc_rf,
                    "passed": False,
                    "stdout": "\n".join(out_all),
                    "stderr": "\n".join(err_all),
                    "artifact": None,
                }

    test_files = [
        p for p in py_files
        if p.name.startswith("test_") or p.name.endswith("_test.py") or "tests" in p.relative_to(root_path).parts
    ]
    if test_files:
        pytest_cmd = [sys.executable, "-m", "pytest", "-q"]
        cmd_parts.append("pytest -q")
        rc, out, err = _run_subprocess(pytest_cmd, str(root_path), timeout, extra_env={"PYTHONPATH": str(root_path)})
        if out:
            out_all.append(out)
        if err:
            err_all.append(err)
        return {
            "stack": "python",
            "command": " && ".join(cmd_parts),
            "exit_code": rc,
            "passed": rc == 0,
            "stdout": "\n".join(out_all),
            "stderr": "\n".join(err_all),
            "artifact": str(root_path) if rc == 0 else None,
        }

    # Smoke-run an explicit `__main__` entrypoint when no pytest files exist
    entry_candidates = [
        p for p in py_files
        if p.name in ("main.py", "app.py", "__main__.py") or len(py_files) == 1
    ]
    for ep in entry_candidates:
        try:
            txt = ep.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if 'if __name__ == "__main__"' in txt or "if __name__ == '__main__'" in txt:
            rel_ep = str(ep.relative_to(root_path))
            cmd_parts.append(f"{Path(sys.executable).name} {rel_ep}")
            rc, out, err = _run_subprocess(
                [sys.executable, rel_ep], str(root_path), min(timeout, 10), extra_env={"PYTHONPATH": str(root_path)}
            )
            if out:
                out_all.append(out)
            if err:
                err_all.append(err)
            return {
                "stack": "python",
                "command": " && ".join(cmd_parts),
                "exit_code": rc,
                "passed": rc == 0,
                "stdout": "\n".join(out_all),
                "stderr": "\n".join(err_all),
                "artifact": str(root_path) if rc == 0 else None,
            }

    return {
        "stack": "python",
        "command": " && ".join(cmd_parts) if cmd_parts else "(none)",
        "exit_code": 0,
        "passed": True,
        "stdout": "\n".join(out_all),
        "stderr": "\n".join(err_all),
        "artifact": str(root_path),
    }


def _verify_and_deploy(
    root: str,
    written: Optional[list[str]],
    deploy_cfg: Optional[dict],
) -> dict:
    """Run stack-aware compile/test verification, then deploy + runtime log verification if configured."""
    stack = detect_project_stack(root)
    _emit_progress("verify", f"Verifying {stack} build & tests", Path(root).name)
    verify = verify_project(root, written)
    if not verify.get("passed"):
        _emit_progress(
            "verify",
            f"{verify.get('stack') or stack} verification failed (exit {verify.get('exit_code')})",
            str(verify.get("command") or ""),
        )
        return verify
    if not deploy_cfg:
        return verify
    label_target = deploy_cfg.get("container") or deploy_cfg.get("target_dir") or "target"
    _emit_progress("deploy", f"Deploying & verifying {label_target}", str(verify.get("artifact") or ""))
    deploy_res = deploy_and_verify(root, verify.get("artifact"), deploy_cfg)
    verify = dict(verify)
    verify["deploy"] = deploy_res
    if deploy_res.get("artifact_path"):
        verify["artifact"] = deploy_res["artifact_path"]
    if not deploy_res.get("passed", True):
        err_lines = "\n".join(deploy_res.get("error_lines") or []).strip()
        verify["passed"] = False
        verify["phase"] = "runtime"
        verify["command"] = deploy_res.get("command") or verify.get("command")
        verify["exit_code"] = int(deploy_res.get("exit_code") or 1)
        verify["stderr"] = err_lines or deploy_res.get("log_output") or "runtime verification failed"
        verify["stdout"] = deploy_res.get("log_output") or ""
        _emit_progress("deploy", f"{label_target} runtime logs reported errors", str(verify["command"]))
    else:
        verify["phase"] = "runtime_ok"
    return verify


def _verify_primary_project(
    root_path: Path,
    timeout: int = 180,
) -> dict:
    csprojs = _walk_project_files(root_path, suffix=".csproj")
    if csprojs:
        return _verify_dotnet(root_path, csprojs, timeout)

    if (root_path / "go.mod").is_file() or _walk_project_files(root_path, suffix=".go"):
        return _verify_go(root_path, timeout)

    if (root_path / "Cargo.toml").is_file() or _walk_project_files(root_path, suffix=".rs"):
        return _verify_rust(root_path, timeout)

    stack = detect_project_stack(str(root_path))
    if stack in ("c", "cpp"):
        return _verify_c_cpp(root_path, stack, timeout)

    node_res = _verify_node(root_path, timeout)
    if node_res is not None:
        return node_res

    py_files = _walk_project_files(root_path, suffix=".py")
    if (
        py_files
        or (root_path / "pyproject.toml").is_file()
        or (root_path / "requirements.txt").is_file()
    ):
        return _verify_python(root_path, py_files, timeout)

    return {
        "stack": stack,
        "command": "(none)",
        "exit_code": 0,
        "passed": True,
        "stdout": "",
        "stderr": "",
        "artifact": None,
    }


def verify_project(
    root: str,
    written: Optional[list[str]] = None,
    *,
    timeout: int = 180,
) -> dict:
    """Auto-detect project stack in `root` and run real build + test verification.

    Returns {stack, command, exit_code, passed, stdout, stderr, artifact}.
    """
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        return {
            "stack": "unknown",
            "command": "(none)",
            "exit_code": 0,
            "passed": True,
            "stdout": "",
            "stderr": "",
            "artifact": None,
        }

    stack = detect_project_stack(str(root_path))
    theme_files = theme_verify.find_theme_files(root_path, files=written)
    if stack == "css":
        return theme_verify.verify_theme_tree(root_path, files=written)

    res = _verify_primary_project(root_path, timeout=timeout)
    if res.get("passed") and theme_files:
        tres = theme_verify.verify_theme_tree(root_path, files=written)
        if not tres.get("passed"):
            return {
                **res,
                "passed": False,
                "exit_code": 1,
                "command": f"{res.get('command')} && {tres.get('command')}",
                "stdout": "\n".join(p for p in (res.get("stdout"), tres.get("stdout")) if p),
                "stderr": "\n".join(p for p in (res.get("stderr"), tres.get("stderr")) if p),
                "backup_paths": tres.get("backup_paths") or [],
            }
        if tres.get("stdout"):
            res["stdout"] = "\n".join(p for p in (res.get("stdout"), tres.get("stdout")) if p)
        if tres.get("backup_paths"):
            res["backup_paths"] = tres["backup_paths"]
    return res


async def _complete_truncated_patch(
    router: Router,
    model_names: list[str],
    goal: str,
    patch: str,
    teacher_model: str,
) -> str:
    """Retry/complete any truncated `=== FILE: ... ===` blocks before writing to disk."""
    current = patch
    for attempt in range(2):
        truncated = find_truncated_file_blocks(current)
        if not truncated:
            return current
        if router is None:
            break
        existing_complete = parse_file_blocks(current)
        model = model_names[0] if attempt == 0 and model_names else (teacher_model or (model_names[0] if model_names else ""))
        if not model:
            break
        prompt = (
            f"Goal: {goal}\n\n"
            f"Your previous output truncated before closing `=== END FILE ===` for: {', '.join(truncated)}.\n"
            "Output ONLY the COMPLETE file(s) listed above (or all needed files) using EXACTLY "
            "`=== FILE: path ===` followed by the complete contents and `=== END FILE ===`:\n\n"
            f"{current[-4000:]}"
        )
        res = await router.route(model, prompt, system=BOOTSTRAP_REVISE_SYSTEM_PROMPT, max_tokens=DIFF_MAX_TOKENS)
        if not res.ok or not (res.text or "").strip():
            continue
        new_files = parse_file_blocks(res.text)
        merged = dict(existing_complete)
        merged.update(new_files)
        if merged and not find_truncated_file_blocks(res.text):
            return "\n\n".join(
                f"=== FILE: {p} ===\n{c}\n=== END FILE ==="
                for p, c in merged.items()
            )
        current = res.text
    return current


async def _run_fix_loop(
    *,
    router: Router,
    magic_root: str,
    target_root: str,
    goal: str,
    model_names: list[str],
    teacher_model: str,
    applied_by: str,
    result: dict,
    verify: dict,
    effective_deploy: Optional[dict],
    fallback_patch: str = "",
) -> tuple[dict, int, str]:
    """Shared self-fix loop for compile/test and Docker/runtime verification failures."""
    fix_attempts = 0
    last_compiler_out = ""
    while not verify.get("passed", True) and fix_attempts < _MAX_BUILD_FIX_RETRIES and router is not None:
        fix_attempts += 1
        phase = verify.get("phase") or "build"
        _emit_progress(
            "build",
            f"Fixing {phase} failure (attempt {fix_attempts}/{_MAX_BUILD_FIX_RETRIES})",
            str(verify.get("command") or ""),
        )
        err_text = (verify.get("stderr") or "") + ("\n" + verify.get("stdout") if verify.get("stdout") else "")
        err_clip = err_text.strip()[-4000:]
        if phase != "runtime":
            last_compiler_out = err_clip
        src_map = gather_project_source(target_root)
        if not src_map and fallback_patch:
            src_map = parse_file_blocks(fallback_patch)
        source_dump = _format_source_dump(src_map)
        lessons_note = _stack_lessons_note(target_root, goal, magic_root=magic_root)
        phase_hint = (
            "Runtime/Docker startup log verification reported errors after deployment:\n"
            if phase == "runtime"
            else f"Build/check command `{verify.get('command')}` failed with exit code {verify.get('exit_code')}:\n"
        )
        fix_prompt = (
            f"Goal: {goal}{lessons_note}\n\n"
            f"{phase_hint}{err_clip}\n\n"
            f"Current files in {target_root}:\n\n{source_dump}\n\n"
            "Fix ALL compiler/test/runtime errors and return the COMPLETE corrected file(s) using "
            "`=== FILE: relative/path ===` ... `=== END FILE ===`."
        )
        fixer_model = model_names[0] if (fix_attempts <= 2 or not teacher_model) and model_names else teacher_model
        fix_res = await router.route(
            fixer_model, fix_prompt, system=BOOTSTRAP_REVISE_SYSTEM_PROMPT, max_tokens=DIFF_MAX_TOKENS,
        )
        if (not fix_res.ok or not (fix_res.text or "").strip()) and teacher_model and teacher_model != fixer_model:
            fix_res = await router.route(
                teacher_model, fix_prompt, system=BOOTSTRAP_REVISE_SYSTEM_PROMPT, max_tokens=DIFF_MAX_TOKENS,
            )
        if not fix_res.ok or not (fix_res.text or "").strip():
            break
        patched_text = await _complete_truncated_patch(
            router, model_names, goal, fix_res.text, teacher_model,
        )
        if find_truncated_file_blocks(patched_text):
            continue
        patched_files = parse_file_blocks(patched_text)
        if not patched_files:
            continue
        if not Path(target_root, ".git").exists():
            _run(["git", "init"], target_root)
            _run(["git", "config", "user.email", "magic@localhost"], target_root)
            _run(["git", "config", "user.name", "Magic"], target_root)
        merged_files = dict(src_map)
        merged_files.update(patched_files)
        written_now = _safe_write_files_to_root(merged_files, target_root)
        if not written_now:
            continue
        result["files_changed"] = sorted(set(result.get("files_changed") or []) | set(written_now))
        verify = await asyncio.to_thread(_verify_and_deploy, target_root, result["files_changed"], effective_deploy)
        if verify.get("passed"):
            _run(["git", "add", "-A"], target_root)
            cmsg = result.get("commit_message") or f"build ({applied_by}): {goal}"
            commit = _run(["git", "commit", "-m", cmsg], target_root)
            result["applied"] = True
            result["committed"] = (commit.returncode == 0) or bool(result.get("committed"))
            result["commit_message"] = cmsg
            result.pop("reason", None)
            break
    return verify, fix_attempts, last_compiler_out


def _record_session_safe(
    magic_root: str,
    conversation_key: Optional[str],
    *,
    project_dir: str,
    goal: str = "",
    result: Optional[dict] = None,
    verify: Optional[dict] = None,
    effective_deploy: Optional[dict] = None,
    model_names: Optional[list[str]] = None,
    last_compiler_out: str = "",
) -> None:
    res = result or {}
    ver = verify or {}
    dep = ver.get("deploy") or {}
    deploy_summary = ""
    if dep:
        deploy_summary = (
            f"container={dep.get('container')} target={dep.get('target_dir')} passed={dep.get('passed')}"
        )
    try:
        build_session.record_build_session(
            magic_root,
            conversation_key or "default",
            project_dir=project_dir,
            goal=goal,
            stack=str(ver.get("stack") or detect_project_stack(project_dir)),
            files_modified=res.get("files_changed") or [],
            last_compiler_output=last_compiler_out or (res.get("verify_output") or "" if ver.get("phase") != "runtime" else ""),
            last_deploy_output=deploy_summary,
            last_log_output=str(dep.get("log_output") or res.get("log_output") or res.get("deploy_error") or ""),
            artifact_path=res.get("artifact_path") or dep.get("artifact_path"),
            deploy_target=effective_deploy,
            model_names=model_names,
        )
    except Exception:
        pass


async def run_build(
    router: Router,
    magic_root: str,
    target_root: str,
    goal: str,
    model_names: list[str],
    reviewer_a: str = "gemini",
    reviewer_b: str = "gemini",
    run_tests: bool = False,
    allow_consult_override: bool = False,
    consult_models: Optional[list[str]] = None,
    patch: Optional[str] = None,
    teacher_model: str = "gemini",
    used_teacher: bool = False,
    skip_review: bool = False,
    use_build_loop: Optional[bool] = None,
    deploy_target: Optional[dict] = None,
    conversation_key: Optional[str] = None,
    adversarial: Optional[bool] = None,
) -> dict:
    """Same propose -> two-reviewer gate -> apply pipeline as
    self_improve.run_self_edit, retargeted at an arbitrary new project
    folder instead of Magic's own repo. `target_root` is created if it
    doesn't exist yet.

    Bootstrap vs diff mode is decided once, up front, by whether
    target_root already has anything in it -- see _is_bootstrap. A
    second build call against the same (now non-empty) folder
    automatically falls into diff mode, same as any other edit.

    The local model(s) do the actual proposing first, retried a few
    times if it fails -- `teacher_model` only steps in if they still
    can't produce anything usable, and that hand-off is logged as
    teaching material (see _log_teacher_assist) rather than becoming a
    permanent crutch.

    `skip_review` (mickey, 2026-09-13): build_project only ever writes
    to a throwaway ~/Downloads/<name>/ folder, its own revertible git
    repo -- low stakes, unlike self_improve.run_self_edit rewriting
    Magic's own live source, which keeps the review gate always on.
    When True, the proposed patch is applied directly with no reviewer
    calls at all (not even a rubber-stamp) -- faster, and doesn't burn
    a review round on something mickey's fine deciding himself."""
    from . import self_improve as _si_mod
    if _si_mod.is_magic_self_repo(target_root) and _si_mod.current_branch(target_root) == "main":
        return {
            "applied": False,
            "reason": "refusing to modify Magic repo directly on branch 'main' -- use self-edit on an isolated git branch or worktree",
        }

    if adversarial is True and patch is None:
        from . import adversarial_gate
        return await adversarial_gate.run_adversarial_build(
            router,
            magic_root,
            target_root,
            goal,
            model_names,
            deploy_target=deploy_target,
            conversation_key=conversation_key,
        )

    from . import build_loop
    loop_on = build_loop.enabled() if use_build_loop is None else bool(use_build_loop)
    if loop_on and patch is None:
        return await build_loop.run_project_build_loop(
            router,
            magic_root,
            target_root,
            goal,
            model_names,
            reviewer_a=reviewer_a,
            reviewer_b=reviewer_b,
            run_tests=run_tests,
            teacher_model=teacher_model,
            skip_review=skip_review,
        )

    Path(target_root).mkdir(parents=True, exist_ok=True)
    bootstrap = _is_bootstrap(target_root)

    if patch is None:
        patch, used_teacher = await propose_with_retry_and_teacher(
            router, model_names, goal, target_root, teacher_model,
        )

    # Free the proposer(s)' VRAM before the review gate starts -- see
    # review.py's _unload_if_local docstring for the confirmed failure
    # mode this avoids (a local reviewer's own load failing outright
    # because a local proposer was still resident).
    for name in model_names:
        try:
            backend = router.registry.get(name)
            if backend.info.kind in ("local_gguf", "local_vlm"):
                await backend.unload()
        except Exception:
            pass

    if skip_review:
        outcome = review_mod.ReviewOutcome(approved=True, patch=patch, rounds_used=0, history=[])
        review_history: list[dict] = []
        applied_by = f"{','.join(model_names)} (review skipped)"
    else:
        fixer = model_names[0]
        review_system = BOOTSTRAP_REVIEW_SYSTEM_PROMPT if bootstrap else review_mod.REVIEW_SYSTEM_PROMPT
        revise_system = BOOTSTRAP_REVISE_SYSTEM_PROMPT if bootstrap else review_mod.REVISE_SYSTEM_PROMPT
        outcome = await review_mod.review_and_revise(
            router, patch, goal, reviewer_a=reviewer_a, reviewer_b=reviewer_b, fixer=fixer,
            review_system=review_system, revise_system=revise_system,
        )
        review_history = [
            {"reviewer": r.reviewer, "approved": r.approved, "feedback": r.feedback}
            for r in outcome.history
        ]
        applied_by = f"{','.join(model_names)} (reviewed by {reviewer_a},{reviewer_b})"

    if not outcome.approved:
        if not (allow_consult_override and consult_models):
            return {
                "applied": False, "reason": outcome.reason,
                "patch": outcome.patch, "review_history": review_history,
            }
        override_outcome = await review_mod.consult_consensus_check(
            router, outcome.patch, goal, consult_models,
        )
        if not override_outcome.approved:
            return {
                "applied": False, "reason": override_outcome.reason,
                "patch": override_outcome.patch, "review_history": review_history,
            }
        outcome = override_outcome
        applied_by = f"{','.join(model_names)} (consult-consensus override)"

    if bootstrap:
        outcome.patch = await _complete_truncated_patch(
            router, model_names, goal, outcome.patch, teacher_model,
        )
        trunc_after = find_truncated_file_blocks(outcome.patch)
        if trunc_after:
            return {
                "applied": False,
                "reason": (
                    "truncated output -- missing === END FILE === for: "
                    + ", ".join(trunc_after)
                ),
                "review_history": review_history,
                "used_teacher": used_teacher,
            }
        files = parse_file_blocks(outcome.patch)
        result = await write_new_files(
            files, target_root, goal, applied_by=applied_by, run_tests=run_tests, router=router,
        )
    else:
        result = await apply_patch(
            outcome.patch, target_root, goal, applied_by=applied_by, run_tests=run_tests, router=router,
        )
    result["review_history"] = review_history
    result["used_teacher"] = used_teacher

    # Real compile/test + runtime deploy/log verify + self-fix loop
    # (skipped cleanly when tests mock write_new_files and no files exist on disk).
    fix_attempts = 0
    verify: dict = {"command": "(none)", "exit_code": 0, "passed": True, "stdout": "", "stderr": "", "artifact": None}
    has_disk_files = any(
        p.is_file() and not any(part in _SKIP_DIRS for part in p.relative_to(Path(target_root)).parts)
        for p in Path(target_root).rglob("*")
    ) if Path(target_root).is_dir() else False
    effective_deploy = (
        deploy_target
        if deploy_target is not None
        else (detect_deploy_target(target_root, goal=goal, magic_root=magic_root) if has_disk_files else None)
    )

    if result.get("applied") and has_disk_files:
        verify = await asyncio.to_thread(_verify_and_deploy, target_root, result.get("files_changed"), effective_deploy)
    elif not result.get("applied") and (bootstrap or has_disk_files) and router is not None:
        # e.g. write_new_files/apply_patch failed -- capture error for repair loop
        verify = {
            "command": "py_compile / pytest" if bootstrap else "apply_patch",
            "exit_code": 1,
            "passed": False,
            "stdout": "",
            "stderr": str(result.get("reason") or "build failed"),
            "artifact": None,
        }

    verify, fix_attempts, last_compiler_out = await _run_fix_loop(
        router=router,
        magic_root=magic_root,
        target_root=target_root,
        goal=goal,
        model_names=model_names,
        teacher_model=teacher_model,
        applied_by=applied_by,
        result=result,
        verify=verify,
        effective_deploy=effective_deploy,
        fallback_patch=outcome.patch if bootstrap else "",
    )

    deploy_res = verify.get("deploy") or {}
    result["verify_stack"] = verify.get("stack") or (detect_project_stack(target_root) if has_disk_files else "unknown")
    result["verify_command"] = verify.get("command", "(none)")
    result["verify_exit_code"] = verify.get("exit_code", 0)
    result["verify_passed"] = bool(verify.get("passed", True))
    result["artifact_path"] = verify.get("artifact") or deploy_res.get("artifact_path")
    result["fix_attempts"] = fix_attempts
    result["verify_output"] = ((verify.get("stderr") or "") + "\n" + (verify.get("stdout") or "")).strip()[:1500]
    result["deploy_target"] = effective_deploy
    result["deployed"] = bool(deploy_res.get("deployed", False))
    result["deploy_passed"] = bool(deploy_res.get("passed", True)) if deploy_res else True
    result["log_output"] = str(deploy_res.get("log_output") or "")
    result["deploy_error"] = "\n".join(deploy_res.get("error_lines") or []).strip()

    if not result["verify_passed"]:
        result["applied"] = False
        result["reason"] = (
            f"build verification failed after {fix_attempts} fix attempt(s) "
            f"(`{result['verify_command']}` exited {result['verify_exit_code']}):\n"
            f"{result['verify_output']}"
        )

    if has_disk_files or result.get("files_changed") or deploy_res:
        _record_session_safe(
            magic_root,
            conversation_key,
            project_dir=target_root,
            goal=goal,
            result=result,
            verify=verify,
            effective_deploy=effective_deploy,
            model_names=model_names,
            last_compiler_out=last_compiler_out,
        )

    if result.get("applied") and result.get("committed"):
        _log_as_learning_material(magic_root, goal, Path(target_root).name, model_names, result)
        # Marker that makes this folder retrievable through the phone app
        # (GET /builds, GET /builds/<name>) and tells builds.py this is a
        # Magic build and not some unrelated ~/Downloads folder.
        try:
            from . import builds as builds_mod
            builds_mod.write_marker(target_root, goal, model_names, result.get("files_changed") or [])
        except Exception:
            pass
        if used_teacher:
            _log_teacher_assist(magic_root, goal, teacher_model, outcome.patch)

    return result


async def run_build_followup(
    action: str,
    *,
    router: Router,
    magic_root: str,
    conversation_key: str = "default",
    message: str = "",
    model_names: Optional[list[str]] = None,
    teacher_model: str = "gemini",
) -> dict:
    """Execute app-first follow-up actions (`redeploy`, `logs`, `fix`) on the active build session."""
    sess = build_session.get_build_session(magic_root, conversation_key)
    if not sess:
        return {
            "ok": False,
            "action": f"build_{action}",
            "answer": "No active build session found. Start a build first.",
        }

    project_dir = str(sess.get("project_dir") or "").strip()
    if not project_dir or not Path(project_dir).is_dir():
        return {
            "ok": False,
            "action": f"build_{action}",
            "answer": f"Active project folder no longer exists: {project_dir}",
        }

    deploy_cfg = sess.get("deploy_target") or detect_deploy_target(
        project_dir, goal=sess.get("goal") or "", magic_root=magic_root
    )
    sess_models = list(model_names or sess.get("model_names") or [])

    if action == "logs":
        container = str((deploy_cfg or {}).get("container") or "").strip()
        if not container:
            last_log = str(sess.get("last_log_output") or sess.get("last_compiler_output") or "").strip()
            if last_log:
                return {
                    "ok": True,
                    "action": "build_logs",
                    "project_dir": project_dir,
                    "answer": f"Last recorded build/runtime output for `{Path(project_dir).name}`:\n{last_log}",
                }
            return {
                "ok": False,
                "action": "build_logs",
                "project_dir": project_dir,
                "answer": f"No Docker container configured or detected for `{project_dir}`.",
            }
        _emit_progress("deploy", f"Checking docker logs for {container}", project_dir)
        logs = await asyncio.to_thread(scan_docker_logs, container, tail=80)
        build_session.record_build_session(
            magic_root,
            conversation_key,
            project_dir=project_dir,
            last_log_output=logs.get("log_output") or "",
            deploy_target=deploy_cfg,
        )
        errs = logs.get("error_lines") or []
        status = "clean (no runtime errors detected)" if logs.get("passed") else f"{len(errs)} error line(s) detected"
        body = "\n".join(errs[:15]) if errs else (logs.get("log_output") or "(no recent log output)")
        return {
            "ok": bool(logs.get("passed")),
            "action": "build_logs",
            "project_dir": project_dir,
            "container": container,
            "error_lines": errs,
            "log_output": logs.get("log_output") or "",
            "answer": f"Logs for `{container}` ({status}):\n{body[:2500]}",
        }

    if action == "redeploy":
        if not deploy_cfg:
            return {
                "ok": False,
                "action": "build_redeploy",
                "project_dir": project_dir,
                "answer": f"No deploy target configured or detected for `{project_dir}`.",
            }
        _emit_progress("deploy", f"Redeploying {Path(project_dir).name}", str(deploy_cfg.get("container") or ""))
        artifact = sess.get("artifact_path")
        if not artifact or not Path(artifact).is_file() or (
            Path(artifact).suffix.lower() == ".dll" and not _is_valid_runtime_dll(Path(artifact), Path(project_dir))
        ):
            artifact = select_dotnet_artifact(project_dir)
        if not artifact:
            v = await asyncio.to_thread(verify_project, project_dir, sess.get("files_modified"))
            if not v.get("passed"):
                return {
                    "ok": False,
                    "action": "build_redeploy",
                    "project_dir": project_dir,
                    "answer": f"Rebuild before redeploy failed:\n{(v.get('stderr') or v.get('stdout') or '')[:2000]}",
                }
            artifact = v.get("artifact")
        dep = await asyncio.to_thread(deploy_and_verify, project_dir, artifact, deploy_cfg)
        build_session.record_build_session(
            magic_root,
            conversation_key,
            project_dir=project_dir,
            last_deploy_output=f"container={dep.get('container')} target={dep.get('target_dir')} passed={dep.get('passed')}",
            last_log_output=dep.get("log_output") or "",
            artifact_path=dep.get("artifact_path"),
            deploy_target=deploy_cfg,
        )
        if dep.get("passed"):
            meta_note = " (cleared stale meta.json)" if dep.get("removed_meta_json") else ""
            return {
                "ok": True,
                "action": "build_redeploy",
                "project_dir": project_dir,
                "deploy": dep,
                "answer": (
                    f"Redeployed `{Path(dep.get('artifact_path') or '').name}`"
                    f" -> `{dep.get('target_dir') or dep.get('container')}`{meta_note}; "
                    f"container `{dep.get('container')}` logs are clean."
                ),
            }
        err_txt = "\n".join(dep.get("error_lines") or []) or dep.get("log_output") or "deploy failed"
        return {
            "ok": False,
            "action": "build_redeploy",
            "project_dir": project_dir,
            "deploy": dep,
            "answer": f"Redeploy hit runtime errors in `{dep.get('container')}`:\n{err_txt[:2500]}",
        }

    if action == "fix":
        if not sess_models:
            return {
                "ok": False,
                "action": "build_fix",
                "project_dir": project_dir,
                "answer": "No coding model is configured to run a fix pass.",
            }
        live_logs = ""
        if deploy_cfg and deploy_cfg.get("container"):
            scan = await asyncio.to_thread(scan_docker_logs, str(deploy_cfg["container"]), tail=80)
            if scan.get("error_lines") or scan.get("log_output"):
                live_logs = "\n".join(scan.get("error_lines") or []) or str(scan.get("log_output") or "")
        diag = "\n\n".join(
            part for part in (
                f"User follow-up request: {message.strip()}" if message.strip() else "",
                f"Compiler output:\n{sess.get('last_compiler_output')}" if sess.get("last_compiler_output") else "",
                f"Runtime/Docker logs:\n{live_logs or sess.get('last_log_output')}" if (live_logs or sess.get("last_log_output")) else "",
            )
            if part
        )
        goal = str(sess.get("goal") or Path(project_dir).name)
        is_runtime = bool(live_logs or (deploy_cfg and sess.get("last_log_output") and not sess.get("last_compiler_output")))
        init_verify = {
            "command": f"docker logs --tail 80 {deploy_cfg.get('container')}" if (is_runtime and deploy_cfg) else "followup_fix",
            "exit_code": 1,
            "passed": False,
            "phase": "runtime" if is_runtime else "build",
            "stderr": diag or message.strip() or "Fix requested",
            "stdout": "",
            "artifact": sess.get("artifact_path"),
        }
        fix_result: dict = {"applied": False, "files_changed": list(sess.get("files_modified") or [])}
        verify, fix_attempts, last_compiler_out = await _run_fix_loop(
            router=router,
            magic_root=magic_root,
            target_root=project_dir,
            goal=goal,
            model_names=sess_models,
            teacher_model=teacher_model,
            applied_by=",".join(sess_models) + " (followup fix)",
            result=fix_result,
            verify=init_verify,
            effective_deploy=deploy_cfg,
        )
        dep = verify.get("deploy") or {}
        fix_result["verify_output"] = ((verify.get("stderr") or "") + "\n" + (verify.get("stdout") or "")).strip()[:1500]
        fix_result["artifact_path"] = verify.get("artifact") or dep.get("artifact_path") or sess.get("artifact_path")
        _record_session_safe(
            magic_root,
            conversation_key,
            project_dir=project_dir,
            goal=goal,
            result=fix_result,
            verify=verify,
            effective_deploy=deploy_cfg,
            model_names=sess_models,
            last_compiler_out=last_compiler_out,
        )
        if verify.get("passed"):
            dep_note = f"; deployed to `{deploy_cfg.get('container')}` cleanly" if dep.get("deployed") else ""
            return {
                "ok": True,
                "action": "build_fix",
                "project_dir": project_dir,
                "answer": (
                    f"Fixed `{Path(project_dir).name}` (attempts={fix_attempts})"
                    f"{dep_note}.\nFiles: {fix_result.get('files_changed')}"
                ),
            }
        return {
            "ok": False,
            "action": "build_fix",
            "project_dir": project_dir,
            "answer": f"Couldn't finish the fix in `{Path(project_dir).name}`:\n{fix_result.get('verify_output')}",
        }

    return {"ok": False, "action": "build_followup", "answer": f"Unknown follow-up action: {action}"}
