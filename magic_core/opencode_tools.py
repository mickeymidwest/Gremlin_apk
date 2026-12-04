"""OpenCode-style 7 core tools, workspace diagnostics hook, and native tool-calling ReAct loop.

Core tools:
  - read(path, offset=1, limit=200)
  - edit(path, old_string, new_string, replace_all=false)
  - write(path, content, overwrite=false)
  - ls(path=".")
  - glob(pattern, path=".")
  - grep(pattern, path=".")
  - bash(command, timeout=60)
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import textwrap
from pathlib import Path
from typing import Any, Callable, Optional

from . import build_lessons, builder_guardrails, diagnostics, rust_runner, theme_verify
from .backends.base import parse_tool_call_arguments, sanitize_openai_messages

SKIP_DIRS = frozenset({
    ".git",
    "node_modules",
    "__pycache__",
    "bin",
    "obj",
    "target",
    ".pytest_cache",
    ".venv",
    "venv",
})

LEAN_CODING_SYSTEM_PROMPT = (
    "You are an autonomous coding agent working in a repository worktree.\n"
    "Use the provided native tools (`read`, `edit`, `write`, `ls`, `glob`, `grep`, `bash`) cleanly:\n"
    "- Read relevant lines (`read`) before editing.\n"
    "- Prefer targeted `edit` over full-file `write` on existing files.\n"
    "- Fix any post-edit diagnostics returned by `edit`/`write` immediately.\n"
    "- Verify changes with `bash` tests before concluding."
)

OPENCODE_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": "Read a 1-indexed slice of a file with line numbers (`12: code`).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Workspace-relative file path."},
                    "offset": {"type": "integer", "description": "1-indexed starting line (default 1).", "default": 1},
                    "limit": {"type": "integer", "description": "Maximum lines to return (default 200).", "default": 200},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit",
            "description": "Replace exact `old_string` (or normalized-indent fallback) with `new_string` in an existing file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Workspace-relative file path."},
                    "old_string": {"type": "string", "description": "Text snippet to replace."},
                    "new_string": {"type": "string", "description": "Replacement text."},
                    "replace_all": {"type": "boolean", "description": "Replace all occurrences (default false).", "default": False},
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write",
            "description": "Create a new file (or explicitly overwrite when `overwrite=true`) inside the worktree.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Workspace-relative file path."},
                    "content": {"type": "string", "description": "Complete file contents."},
                    "overwrite": {"type": "boolean", "description": "Allow overwriting an existing file (default false).", "default": False},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ls",
            "description": "List files and directories inside a workspace directory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative directory path (default '.').", "default": "."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "glob",
            "description": "Find files matching a glob pattern (e.g. '**/*.py').",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Glob pattern to match against relative paths."},
                    "path": {"type": "string", "description": "Relative directory to search under (default '.').", "default": "."},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": "Search workspace files for a regex pattern and return `path:line: text` matches.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regular expression pattern."},
                    "path": {"type": "string", "description": "Relative file or directory (default '.').", "default": "."},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Run a shell command in the workspace root and return exit code + output.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to execute."},
                    "timeout": {"type": "integer", "description": "Timeout in seconds (default 60).", "default": 60},
                },
                "required": ["command"],
            },
        },
    },
]

HIVE_EXTENSION_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "spawn_scout",
            "description": "Spawn a disposable read-only sub-agent (max 4 turns) to investigate logs, traces, or callers.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task": {"type": "string", "description": "Focused read-only investigation question."},
                },
                "required": ["task"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish_task",
            "description": "Run final release gates (.magic/PLAN.md, locked tests, Funnel gates 1-3) and finish the build.",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string", "description": "Concise summary of what changed and how verified."},
                },
                "required": ["summary"],
            },
        },
    },
]

READONLY_OPENCODE_TOOLS = frozenset({"read", "ls", "glob", "grep", "bash"})


def opencode_tool_schemas(*, include_hive_controls: bool = False, readonly: bool = False) -> list[dict[str, Any]]:
    """Return OpenAI JSON tool schemas matching the requested mode."""
    if readonly:
        return [s for s in OPENCODE_TOOL_SCHEMAS if s["function"]["name"] in READONLY_OPENCODE_TOOLS]
    if include_hive_controls:
        return [*OPENCODE_TOOL_SCHEMAS, *HIVE_EXTENSION_TOOL_SCHEMAS]
    return list(OPENCODE_TOOL_SCHEMAS)


def build_lean_coding_system_prompt(
    workspace: str | Path,
    *,
    goal: str = "",
    magic_root: Optional[str | Path] = None,
    lessons_text: Optional[str] = None,
    extra_instructions: str = "",
) -> str:
    """Assemble the lean OpenCode-style coding prompt + stack-matched `lessons.md` rules."""
    parts = [LEAN_CODING_SYSTEM_PROMPT]
    if extra_instructions.strip():
        parts.append(extra_instructions.strip())
    resolved_lessons = lessons_text
    if resolved_lessons is None:
        root_hint = Path(magic_root) if magic_root else Path(__file__).resolve().parent.parent
        resolved_lessons = build_lessons.load_stack_lessons(
            root_hint, goal=goal, root=str(Path(workspace).resolve())
        )
    if resolved_lessons and resolved_lessons.strip():
        parts.append(resolved_lessons.strip())
    return "\n\n".join(parts)


def _leading_indent(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


def _common_indent(lines: list[str]) -> str:
    non_empty = [_leading_indent(ln) for ln in lines if ln.strip()]
    if not non_empty:
        return ""
    pref = non_empty[0]
    for ind in non_empty[1:]:
        while pref and not ind.startswith(pref):
            pref = pref[:-1]
    return pref


def _reindent_to_anchor(new_string: str, anchor_indent: str) -> str:
    new_lines = new_string.splitlines()
    if not new_lines:
        return new_string
    common = _common_indent(new_lines)
    out: list[str] = []
    for ln in new_lines:
        if not ln.strip():
            out.append("")
        else:
            stripped = ln[len(common):] if common and ln.startswith(common) else ln.lstrip(" \t")
            out.append(anchor_indent + stripped)
    joined = "\n".join(out)
    if new_string.endswith("\n"):
        joined += "\n"
    return joined


def _find_flexible_line_spans(orig_lines: list[str], old_lines: list[str]) -> list[tuple[int, int]]:
    """Find contiguous slices in `orig_lines` matching `old_lines` by trimmed or dedented text."""
    if not old_lines or len(old_lines) > len(orig_lines):
        return []
    old_trimmed = [ln.strip() for ln in old_lines]
    old_dedented = textwrap.dedent("\n".join(old_lines)).splitlines()

    spans: list[tuple[int, int]] = []
    n = len(old_lines)
    i = 0
    while i <= len(orig_lines) - n:
        win = orig_lines[i:i + n]
        if [ln.strip() for ln in win] == old_trimmed:
            spans.append((i, i + n))
            i += n
            continue
        if textwrap.dedent("\n".join(win)).splitlines() == old_dedented:
            spans.append((i, i + n))
            i += n
            continue
        i += 1
    return spans


def _exact_match_line_numbers(text: str, needle: str) -> list[int]:
    lines: list[int] = []
    start = 0
    while True:
        idx = text.find(needle, start)
        if idx < 0:
            break
        lines.append(text[:idx].count("\n") + 1)
        start = idx + max(1, len(needle))
    return lines


class OpenCodeToolset:
    """Executes the 7 OpenCode tools safely within a jailed workspace."""

    def __init__(
        self,
        workspace: str | Path,
        *,
        readonly: bool = False,
        protected_paths: Optional[set[str] | tuple[str, ...] | list[str]] = None,
        guard: Optional[builder_guardrails.BuilderSessionGuard] = None,
        diagnostic_providers: Optional[list[diagnostics.DiagnosticProvider]] = None,
        on_plan_updated: Optional[Callable[[str], None]] = None,
        use_rust_runner: Optional[bool] = None,
    ) -> None:
        self.root = Path(workspace).resolve()
        self.readonly = bool(readonly)
        self.protected_paths = {str(p).lstrip("./") for p in (protected_paths or ()) if str(p).strip()}
        self.guard = guard if guard is not None else builder_guardrails.BuilderSessionGuard(self.root)
        self.diagnostic_providers = diagnostic_providers
        self.on_plan_updated = on_plan_updated
        self.use_rust_runner = rust_runner.is_available() if use_rust_runner is None else bool(use_rust_runner)
        self.changed_files: set[str] = set()

    def _resolve_jail(self, raw_path: str) -> tuple[Optional[Path], str, Optional[str]]:
        raw = str(raw_path or ".").strip() or "."
        if ".." in Path(raw).parts:
            return None, "", f"Path escapes workspace root: {raw_path!r}"
        try:
            cand = (Path(raw) if Path(raw).is_absolute() else (self.root / raw)).resolve()
            rel = cand.relative_to(self.root).as_posix()
        except (OSError, ValueError):
            return None, "", f"Path escapes workspace root: {raw_path!r}"
        return cand, rel, None

    def _is_protected(self, rel: str) -> bool:
        norm = rel.lstrip("./")
        return any(fnmatch.fnmatch(norm, pat) or norm == pat for pat in self.protected_paths)

    @staticmethod
    def _should_skip(rel_parts: tuple[str, ...]) -> bool:
        return any(part in SKIP_DIRS for part in rel_parts)

    def _post_edit_diags(self, target: Path, rel: str) -> str:
        if theme_verify.is_theme_file(target):
            tv = theme_verify.verify_theme_file(target)
            if tv.get("diagnostics"):
                rows = [f"  line {d['line'] or '?'}: {d['msg']}" for d in tv["diagnostics"][:8]]
                return f"[diagnostics {rel}]\n" + "\n".join(rows)
        return diagnostics.post_edit_diagnostics(self.root, rel, providers=self.diagnostic_providers)

    def tool_read(self, args: dict[str, Any]) -> tuple[bool, str]:
        target, rel, err = self._resolve_jail(str(args.get("path") or args.get("file") or ""))
        if err or target is None:
            return False, err or "Invalid path"
        if not target.is_file():
            return False, f"File not found: {rel or args.get('path')}"
        self.guard.mark_read(rel)
        try:
            offset = max(1, int(args.get("offset") or args.get("start") or 1))
        except (TypeError, ValueError):
            offset = 1
        try:
            limit = max(1, min(1000, int(args.get("limit") or args.get("count") or 200)))
        except (TypeError, ValueError):
            limit = 200
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        total = len(lines)
        if total == 0:
            return True, f"[{rel}: empty file (0 lines)]"
        if offset > total:
            return True, f"[{rel}: offset {offset} is past end of file ({total} lines)]"
        slice_lines = lines[offset - 1: offset - 1 + limit]
        end_ln = offset + len(slice_lines) - 1
        numbered = "\n".join(f"{ln}: {txt}" for ln, txt in enumerate(slice_lines, start=offset))
        footer = f"\n[Showing lines {offset}-{end_ln} of {total}]" if end_ln < total or offset > 1 else ""
        return True, numbered + footer

    def tool_edit(self, args: dict[str, Any]) -> tuple[bool, str]:
        if self.readonly:
            return False, "BLOCKED: workspace is read-only."
        target, rel, err = self._resolve_jail(str(args.get("path") or args.get("file") or ""))
        if err or target is None:
            return False, err or "Invalid path"
        if self._is_protected(rel):
            return False, f"BLOCKED: `{rel}` is a SHA-256 locked Verifier test file and cannot be edited."
        if not target.is_file():
            return False, f"File not found for edit: {rel} (use `write` for new files)"

        old_string = args.get("old_string", args.get("search", args.get("old")))
        new_string = args.get("new_string", args.get("replace", args.get("new")))
        if old_string is None or new_string is None or str(old_string) == "":
            return False, "edit requires non-empty `old_string` and `new_string`."
        old_s = str(old_string)
        new_s = str(new_string)
        replace_all = bool(args.get("replace_all", False))
        if old_s == new_s:
            return False, "edit rejected: `old_string` and `new_string` are identical."

        original = target.read_text(encoding="utf-8", errors="replace")
        exact_count = original.count(old_s)
        strategy = "exact"

        if exact_count == 1:
            updated = original.replace(old_s, new_s, 1)
        elif exact_count > 1:
            if not replace_all:
                lns = _exact_match_line_numbers(original, old_s)
                return False, (
                    f"Ambiguous edit: `old_string` matched {exact_count} locations in `{rel}` "
                    f"(lines {', '.join(map(str, lns[:8]))}). Provide more context or set `replace_all=true`."
                )
            updated = original.replace(old_s, new_s)
        else:
            # Safe line-trimmed / indent-normalized fallback
            orig_lines = original.splitlines(keepends=True)
            old_lines = old_s.splitlines()
            spans = _find_flexible_line_spans([ln.rstrip("\r\n") for ln in orig_lines], old_lines)
            if not spans:
                return False, f"`old_string` not found in `{rel}` (even after whitespace/indentation normalization)."
            if len(spans) > 1 and not replace_all:
                line_nums = [s + 1 for s, _ in spans]
                return False, (
                    f"Ambiguous edit (trimmed fallback): matched {len(spans)} locations in `{rel}` "
                    f"(lines {', '.join(map(str, line_nums[:8]))}). Set `replace_all=true` or add context."
                )
            strategy = "trimmed_indent_fallback"
            out_parts: list[str] = []
            cursor = 0
            for start_i, end_i in (spans if replace_all else spans[:1]):
                out_parts.extend(orig_lines[cursor:start_i])
                anchor_indent = _leading_indent(orig_lines[start_i])
                reindented = _reindent_to_anchor(new_s, anchor_indent)
                if not reindented.endswith("\n") and orig_lines[end_i - 1].endswith("\n"):
                    reindented += "\n"
                out_parts.append(reindented)
                cursor = end_i
            out_parts.extend(orig_lines[cursor:])
            updated = "".join(out_parts)

        if theme_verify.is_theme_file(target):
            theme_verify.backup_theme_file(target)
        target.write_text(updated, encoding="utf-8")
        self.guard.mark_read(rel)
        self.changed_files.add(rel)
        if rel == ".magic/PLAN.md" and self.on_plan_updated:
            self.on_plan_updated(rel)

        msg = f"Edited `{rel}` ({strategy})."
        diag = self._post_edit_diags(target, rel)
        if diag:
            msg = f"{msg}\n\n{diag}"
        return True, msg

    def tool_write(self, args: dict[str, Any]) -> tuple[bool, str]:
        if self.readonly:
            return False, "BLOCKED: workspace is read-only."
        target, rel, err = self._resolve_jail(str(args.get("path") or args.get("file") or ""))
        if err or target is None:
            return False, err or "Invalid path"
        if self._is_protected(rel):
            return False, f"BLOCKED: `{rel}` is a SHA-256 locked Verifier test file and cannot be written."
        content = args.get("content", args.get("text"))
        if content is None:
            return False, "write requires `content`."
        overwrite = bool(args.get("overwrite", False))
        existed = target.exists()
        if existed and not overwrite and rel != ".magic/PLAN.md":
            return False, f"`{rel}` already exists — use `edit` for surgical changes or pass `overwrite=true`."

        target.parent.mkdir(parents=True, exist_ok=True)
        if existed and theme_verify.is_theme_file(target):
            theme_verify.backup_theme_file(target)
        text = str(content)
        target.write_text(text if not text or text.endswith("\n") else text + "\n", encoding="utf-8")
        self.guard.mark_read(rel)
        self.changed_files.add(rel)
        if rel == ".magic/PLAN.md" and self.on_plan_updated:
            self.on_plan_updated(rel)

        verb = "Overwrote" if existed else "Wrote"
        msg = f"{verb} `{rel}` ({len(text)} chars)."
        diag = self._post_edit_diags(target, rel)
        if diag:
            msg = f"{msg}\n\n{diag}"
        return True, msg

    def tool_ls(self, args: dict[str, Any]) -> tuple[bool, str]:
        target, rel, err = self._resolve_jail(str(args.get("path") or "."))
        if err or target is None:
            return False, err or "Invalid path"
        if not target.is_dir():
            return False, f"Not a directory: {rel}"
        entries: list[str] = []
        for child in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            c_rel = child.relative_to(self.root)
            if self._should_skip(c_rel.parts):
                continue
            entries.append(child.name + ("/" if child.is_dir() else ""))
            if len(entries) >= 200:
                entries.append("... [truncated]")
                break
        return True, "\n".join(entries) if entries else "(empty directory)"

    def tool_glob(self, args: dict[str, Any]) -> tuple[bool, str]:
        pattern = str(args.get("pattern") or "").strip()
        if not pattern:
            return False, "glob requires `pattern`."
        base_dir, _, err = self._resolve_jail(str(args.get("path") or "."))
        if err or base_dir is None or not base_dir.is_dir():
            return False, err or "Invalid base path"
        matches: list[str] = []
        for p in sorted(base_dir.rglob("*")):
            if not p.is_file():
                continue
            rel_root = p.relative_to(self.root)
            if self._should_skip(rel_root.parts):
                continue
            rel_base = p.relative_to(base_dir).as_posix()
            rel_str = rel_root.as_posix()
            if fnmatch.fnmatch(rel_base, pattern) or fnmatch.fnmatch(rel_str, pattern) or fnmatch.fnmatch(p.name, pattern):
                matches.append(rel_str)
                if len(matches) >= 200:
                    matches.append("... [truncated]")
                    break
        return True, "\n".join(matches) if matches else f"(no files matching {pattern!r})"

    def tool_grep(self, args: dict[str, Any]) -> tuple[bool, str]:
        pattern = str(args.get("pattern") or "")
        if not pattern:
            return False, "grep requires `pattern`."
        try:
            rx = re.compile(pattern)
        except re.error as exc:
            return False, f"Invalid regex {pattern!r}: {exc}"
        target, rel, err = self._resolve_jail(str(args.get("path") or "."))
        if err or target is None:
            return False, err or "Invalid path"

        files: list[Path] = []
        if target.is_file():
            files = [target]
        elif target.is_dir():
            for p in sorted(target.rglob("*")):
                if p.is_file() and not self._should_skip(p.relative_to(self.root).parts):
                    files.append(p)
        else:
            return False, f"Path not found: {rel}"

        hits: list[str] = []
        for fp in files:
            try:
                if fp.stat().st_size > 1024 * 1024:
                    continue
                content = fp.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            rel_f = fp.relative_to(self.root).as_posix()
            for lineno, line in enumerate(content.splitlines(), start=1):
                if rx.search(line):
                    hits.append(f"{rel_f}:{lineno}: {line.strip()[:200]}")
                    if len(hits) >= 150:
                        hits.append("... [matches capped at 150 lines]")
                        return True, "\n".join(hits)
        return True, "\n".join(hits) if hits else f"(no matches for {pattern!r})"

    def tool_bash(self, args: dict[str, Any]) -> tuple[bool, str]:
        command = str(args.get("command") or args.get("cmd") or "").strip()
        if not command:
            return False, "bash requires `command`."
        try:
            timeout = max(1, min(300, int(args.get("timeout") or 60)))
        except (TypeError, ValueError):
            timeout = 60
        from .magic.toolhost import ShellToolHost
        host = ShellToolHost(self.root, shell_timeout=timeout, readonly=self.readonly)
        res = host._t_run_shell({"cmd": command})
        return bool(res.ok), res.output

    def execute(self, name: str, args: dict[str, Any]) -> tuple[bool, str]:
        tool = (name or "").strip().lower()
        alias_map = {
            "read_file": "read",
            "view_file": "read",
            "edit_file": "edit",
            "write_file": "write",
            "list_dir": "ls",
            "run_shell": "bash",
        }
        canonical = alias_map.get(tool, tool)
        if self.readonly and canonical not in READONLY_OPENCODE_TOOLS:
            return False, f"BLOCKED: `{name}` is not allowed in read-only mode."
        if self.use_rust_runner and canonical in ("read", "edit", "write", "glob", "grep", "bash"):
            res = self._execute_via_rust(canonical, args or {})
            if res is not None:
                return res
        handlers = {
            "read": self.tool_read,
            "edit": self.tool_edit,
            "write": self.tool_write,
            "ls": self.tool_ls,
            "glob": self.tool_glob,
            "grep": self.tool_grep,
            "bash": self.tool_bash,
        }
        fn = handlers.get(canonical)
        if fn is None:
            return False, f"Unknown tool `{name}`."
        return fn(args or {})

    def _execute_via_rust(self, canonical: str, args: dict[str, Any]) -> Optional[tuple[bool, str]]:
        """Delegate core file/search/shell ops through compiled `hive-runner` binary cleanly."""
        try:
            if canonical in ("read", "edit", "write"):
                raw_path = str(args.get("path") or args.get("file") or "")
                target, rel, err = self._resolve_jail(raw_path)
                if err or target is None:
                    return False, err or "Invalid path"
                if canonical in ("edit", "write") and self._is_protected(rel):
                    return False, f"BLOCKED: `{rel}` is a SHA-256 locked Verifier test file and cannot be modified."

            if canonical == "read":
                raw_path = str(args.get("path") or args.get("file") or "")
                off = max(1, int(args.get("offset") or args.get("start") or 1))
                lim = max(1, min(1000, int(args.get("limit") or args.get("count") or 200)))
                res = rust_runner.read(self.root, raw_path, offset=off, limit=lim)
                if res.get("ok"):
                    self.guard.mark_read(raw_path)
                return bool(res.get("ok")), str(res.get("output") or res.get("error") or "")

            if canonical == "edit":
                raw_path = str(args.get("path") or args.get("file") or "")
                old_s = args.get("old_string", args.get("search", args.get("old")))
                new_s = args.get("new_string", args.get("replace", args.get("new")))
                if old_s is None or new_s is None or str(old_s) == "":
                    return False, "edit requires non-empty `old_string` and `new_string`."
                target, rel, _ = self._resolve_jail(raw_path)
                if target is not None and target.is_file() and theme_verify.is_theme_file(target):
                    theme_verify.backup_theme_file(target)
                res = rust_runner.edit(
                    self.root,
                    raw_path,
                    str(old_s),
                    str(new_s),
                    replace_all=bool(args.get("replace_all", False)),
                )
                ok = bool(res.get("ok"))
                msg = str(res.get("output") or res.get("error") or "")
                if ok and target is not None:
                    self.guard.mark_read(rel)
                    self.changed_files.add(rel)
                    if rel == ".magic/PLAN.md" and self.on_plan_updated:
                        self.on_plan_updated(rel)
                    diag = self._post_edit_diags(target, rel)
                    if diag:
                        msg = f"{msg}\n\n{diag}"
                return ok, msg

            if canonical == "write":
                raw_path = str(args.get("path") or args.get("file") or "")
                content = args.get("content", args.get("text"))
                if content is None:
                    return False, "write requires `content`."
                target, rel, _ = self._resolve_jail(raw_path)
                if target is not None and target.exists() and theme_verify.is_theme_file(target):
                    theme_verify.backup_theme_file(target)
                text = str(content)
                text_nl = text if not text or text.endswith("\n") else text + "\n"
                res = rust_runner.write(
                    self.root,
                    raw_path,
                    text_nl,
                    overwrite=bool(args.get("overwrite", False)),
                )
                ok = bool(res.get("ok"))
                msg = str(res.get("output") or res.get("error") or "")
                if ok and target is not None:
                    self.guard.mark_read(rel)
                    self.changed_files.add(rel)
                    if rel == ".magic/PLAN.md" and self.on_plan_updated:
                        self.on_plan_updated(rel)
                    diag = self._post_edit_diags(target, rel)
                    if diag:
                        msg = f"{msg}\n\n{diag}"
                return ok, msg

            if canonical == "glob":
                res = rust_runner.glob_files(
                    self.root,
                    str(args.get("pattern") or ""),
                    path=str(args.get("path") or "."),
                )
                return bool(res.get("ok")), str(res.get("output") or res.get("error") or "")

            if canonical == "grep":
                res = rust_runner.grep_files(
                    self.root,
                    str(args.get("pattern") or ""),
                    path=str(args.get("path") or "."),
                )
                return bool(res.get("ok")), str(res.get("output") or res.get("error") or "")

            if canonical == "bash":
                if self.readonly:
                    return None  # Let readonly ShellToolHost enforce bwrap / command allowlist
                command = str(args.get("command") or args.get("cmd") or "").strip()
                if not command:
                    return False, "bash requires `command`."
                timeout_s = max(1, min(300, int(args.get("timeout") or 60)))
                res = rust_runner.bash(self.root, command, timeout_secs=timeout_s)
                return bool(res.get("ok")), str(res.get("output") or res.get("error") or "")
        except rust_runner.RustRunnerNotBuiltError:
            return None
        return None


async def run_opencode_react_loop(
    router,
    model_name: str,
    workspace: str | Path,
    task: str,
    *,
    magic_root: Optional[str | Path] = None,
    lessons_text: Optional[str] = None,
    max_turns: int = 16,
    temperature: float = 0.2,
    readonly: bool = False,
    protected_paths: Optional[set[str] | tuple[str, ...] | list[str]] = None,
    diagnostic_providers: Optional[list[diagnostics.DiagnosticProvider]] = None,
) -> dict[str, Any]:
    """Single-loop native OpenAI ReAct agent over `router.route_with_tools`."""
    toolset = OpenCodeToolset(
        workspace,
        readonly=readonly,
        protected_paths=protected_paths,
        diagnostic_providers=diagnostic_providers,
    )
    sys_prompt = build_lean_coding_system_prompt(
        workspace, goal=task, magic_root=magic_root, lessons_text=lessons_text
    )
    tools = opencode_tool_schemas(readonly=readonly)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": task.strip()},
    ]
    tool_trace: list[dict[str, Any]] = []

    for turn in range(1, max(1, int(max_turns)) + 1):
        res = await router.route_with_tools(
            model_name,
            sanitize_openai_messages(messages),
            tools,
            temperature=temperature,
        )
        if not res.ok:
            return {
                "ok": False,
                "answer": "",
                "error": res.error or "model error",
                "turns": turn,
                "files_changed": sorted(toolset.changed_files),
                "tool_trace": tool_trace,
                "messages": messages,
            }

        if res.has_tool_calls:
            messages.append({
                "role": "assistant",
                "content": None if not res.text else res.text,
                "tool_calls": res.tool_calls,
            })
            for tc in res.tool_calls:
                fn_name = str((tc.get("function") or {}).get("name") or "")
                fn_args = parse_tool_call_arguments(tc)
                ok_tool, out_text = toolset.execute(fn_name, fn_args)
                tool_trace.append({
                    "turn": turn,
                    "tool": fn_name,
                    "args": fn_args,
                    "ok": ok_tool,
                    "output": out_text,
                })
                messages.append({
                    "role": "tool",
                    "tool_call_id": str(tc.get("id") or ""),
                    "name": fn_name,
                    "content": out_text,
                })
            continue

        messages.append({"role": "assistant", "content": res.text})
        return {
            "ok": True,
            "answer": res.text,
            "turns": turn,
            "files_changed": sorted(toolset.changed_files),
            "tool_trace": tool_trace,
            "messages": messages,
        }

    return {
        "ok": False,
        "answer": "",
        "error": f"ReAct loop exceeded max_turns={max_turns}",
        "turns": max_turns,
        "files_changed": sorted(toolset.changed_files),
        "tool_trace": tool_trace,
        "messages": messages,
    }
