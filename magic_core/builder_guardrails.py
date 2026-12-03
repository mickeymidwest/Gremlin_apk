"""Pre-edit 'slow-study' Builder guardrails:
  1. Per-session `read_files` tracking + real worktree directory grounding.
  2. Deterministic target-path, parent-dir, and local-import validation (Python/Go/JS/TS/C#/Rust).
  3. Surgical-only diffs on existing files (ban full-file dumps, require anchored hunks,
     block >40% deletions unless `allow_large_delete=true`).
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

TREE_SKIP_DIRS = frozenset({
    ".git",
    "node_modules",
    "bin",
    "obj",
    "__pycache__",
    "target",
    ".pytest_cache",
})

_LARGE_DELETE_RATIO = 0.40

_DIFF_HEADER_RE = re.compile(r"^(?:diff --git\s+a/(.+?)\s+b/(.+)|---\s+(?:a/)?([^\t\r\n]+))$")
_HUNK_HDR_RE = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@")
_JS_IMPORT_RE = re.compile(
    r"""(?:import\s+(?:[^'"]*\s+from\s+)?|export\s+[^'"]*\s+from\s+|require\s*\()\s*['"](\.\.?/[^'"]+)['"]"""
)
_RUST_MOD_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_]\w*)\s*;", re.M)
_RUST_CRATE_RE = re.compile(r"\buse\s+crate::([A-Za-z_]\w*)")
_CS_PROJREF_RE = re.compile(r'<ProjectReference\s+[^>]*Include="([^"]+)"', re.I)
_CS_USING_RE = re.compile(r"^\s*using\s+([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+)\s*;", re.M)
_GO_IMPORT_STR_RE = re.compile(r'"([^"]+)"')
_GO_MOD_LINE_RE = re.compile(r"^\s*module\s+(\S+)", re.M)


@dataclass
class GuardResult:
    ok: bool
    reason: str = ""
    details: Optional[dict[str, Any]] = None


def build_worktree_listing(root: str | Path, *, max_entries: int = 250) -> str:
    """Return sorted relative directory/file listing excluding noisy build/VCS artifacts."""
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        return "(empty directory)"
    dirs: list[str] = []
    files: list[str] = []
    for p in sorted(root_path.rglob("*")):
        try:
            rel = p.relative_to(root_path)
        except ValueError:
            continue
        if any(part in TREE_SKIP_DIRS for part in rel.parts):
            continue
        posix = rel.as_posix()
        if p.is_dir():
            dirs.append(posix + "/")
        elif p.is_file():
            files.append(posix)
        if len(dirs) + len(files) >= max_entries:
            break
    rows = dirs + files
    if not rows:
        return "(empty worktree)"
    clipped = "\n".join(rows[:max_entries])
    if len(rows) >= max_entries:
        clipped += "\n... (listing truncated)"
    return clipped


def _parse_go_module(root: Path) -> str:
    gm = root / "go.mod"
    if not gm.is_file():
        return ""
    m = _GO_MOD_LINE_RE.search(gm.read_text(encoding="utf-8", errors="ignore"))
    return m.group(1).strip() if m else ""


def validate_local_imports(
    root: str | Path,
    rel_path: str,
    code_text: str,
) -> GuardResult:
    """Verify newly referenced relative/local imports exist on disk before writing."""
    root_path = Path(root).resolve()
    rel = Path(rel_path)
    file_dir = (root_path / rel).parent
    suffix = rel.suffix.lower()

    if suffix == ".py":
        try:
            tree = ast.parse(code_text)
        except SyntaxError:
            # Syntax checker reports syntax errors cleanly; don't double-report here
            tree = None
        top_dirs = {
            p.name for p in root_path.iterdir()
            if p.is_dir() and p.name not in TREE_SKIP_DIRS and not p.name.startswith(".")
        } if root_path.is_dir() else set()
        if tree is not None:
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if node.level > 0:
                        anchor = file_dir
                        for _ in range(node.level - 1):
                            anchor = anchor.parent
                        if mod:
                            parts = mod.split(".")
                            cand_file = anchor.joinpath(*parts).with_suffix(".py")
                            cand_pkg = anchor.joinpath(*parts) / "__init__.py"
                            if not cand_file.is_file() and not cand_pkg.is_file():
                                exp = f"{Path(*parts).as_posix()}.py"
                                return GuardResult(False, f"BLOCKED: Missing local import '.{'*' * 0}{mod}' (expected {cand_file.relative_to(root_path) if root_path in cand_file.parents else exp})")
                        else:
                            for alias in node.names:
                                if alias.name == "*":
                                    continue
                                cand_file = anchor / f"{alias.name}.py"
                                cand_pkg = anchor / alias.name / "__init__.py"
                                if not cand_file.is_file() and not cand_pkg.is_file():
                                    return GuardResult(False, f"BLOCKED: Missing local import 'from . import {alias.name}' (not found under {anchor})")
                    elif mod:
                        parts = mod.split(".")
                        if parts[0] in top_dirs:
                            cand_file = root_path.joinpath(*parts).with_suffix(".py")
                            cand_pkg = root_path.joinpath(*parts) / "__init__.py"
                            if not cand_file.is_file() and not cand_pkg.is_file():
                                return GuardResult(
                                    False,
                                    f"BLOCKED: Missing local import '{mod}' (expected {cand_file.relative_to(root_path).as_posix()} or package __init__.py)",
                                )
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        parts = alias.name.split(".")
                        if len(parts) > 1 and parts[0] in top_dirs:
                            cand_file = root_path.joinpath(*parts).with_suffix(".py")
                            cand_pkg = root_path.joinpath(*parts) / "__init__.py"
                            if not cand_file.is_file() and not cand_pkg.is_file():
                                return GuardResult(
                                    False,
                                    f"BLOCKED: Missing local import '{alias.name}' (expected {cand_file.relative_to(root_path).as_posix()})",
                                )

    elif suffix in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
        exts = ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
        for m in _JS_IMPORT_RE.finditer(code_text):
            spec = m.group(1)
            base = (file_dir / spec).resolve()
            found = False
            for ext in exts:
                if Path(f"{base}{ext}").is_file():
                    found = True
                    break
            if not found and base.is_dir():
                for ext in (".ts", ".tsx", ".js", ".jsx", ".mjs"):
                    if (base / f"index{ext}").is_file():
                        found = True
                        break
            if not found:
                return GuardResult(False, f"BLOCKED: Missing local import '{spec}' (resolved path {(file_dir / spec).as_posix()} does not exist)")

    elif suffix == ".go":
        mod_name = _parse_go_module(root_path)
        for m in re.finditer(r'(?:import\s*\((.*?)\)|import\s+(?:\w+\s+)?"([^"]+)")', code_text, re.S):
            block = m.group(1) or f'"{m.group(2)}"'
            for sm in _GO_IMPORT_STR_RE.finditer(block):
                pkg = sm.group(1).strip()
                sub_dir: Optional[Path] = None
                if pkg.startswith("./") or pkg.startswith("../"):
                    sub_dir = (file_dir / pkg).resolve()
                elif mod_name and (pkg == mod_name or pkg.startswith(mod_name + "/")):
                    rel_pkg = pkg[len(mod_name):].lstrip("/")
                    sub_dir = root_path / rel_pkg if rel_pkg else root_path
                if sub_dir is not None:
                    has_go = sub_dir.is_dir() and any(
                        p.is_file() and p.suffix == ".go" for p in sub_dir.iterdir()
                    )
                    if not has_go:
                        return GuardResult(False, f"BLOCKED: Missing local Go package '{pkg}' (directory {sub_dir} has no .go files)")

    elif suffix == ".rs":
        for m in _RUST_MOD_RE.finditer(code_text):
            mod_name = m.group(1)
            if not ((file_dir / f"{mod_name}.rs").is_file() or (file_dir / mod_name / "mod.rs").is_file()):
                return GuardResult(False, f"BLOCKED: Missing Rust module 'mod {mod_name};' (expected {mod_name}.rs or {mod_name}/mod.rs)")
        src_dir = root_path / "src"
        if src_dir.is_dir():
            for m in _RUST_CRATE_RE.finditer(code_text):
                seg = m.group(1)
                if seg in ("self", "super"):
                    continue
                if not ((src_dir / f"{seg}.rs").is_file() or (src_dir / seg / "mod.rs").is_file()):
                    return GuardResult(False, f"BLOCKED: Missing Rust crate module 'crate::{seg}' (expected src/{seg}.rs or src/{seg}/mod.rs)")

    elif suffix in (".cs", ".csproj"):
        if suffix == ".csproj":
            for m in _CS_PROJREF_RE.finditer(code_text):
                inc = m.group(1).replace("\\", "/")
                ref_p = (file_dir / inc).resolve()
                if not ref_p.is_file():
                    return GuardResult(False, f"BLOCKED: Missing C# ProjectReference '{inc}' ({ref_p})")
        else:
            top_dirs = {
                p.name for p in root_path.iterdir()
                if p.is_dir() and p.name not in TREE_SKIP_DIRS and not p.name.startswith(".")
            } if root_path.is_dir() else set()
            for m in _CS_USING_RE.finditer(code_text):
                parts = m.group(1).split(".")
                if parts[0] in top_dirs and len(parts) >= 2:
                    sub_dir = root_path.joinpath(*parts)
                    sub_cs = root_path.joinpath(*parts).with_suffix(".cs")
                    if not sub_dir.is_dir() and not sub_cs.is_file():
                        return GuardResult(False, f"BLOCKED: Missing local C# namespace/type '{m.group(1)}'")

    return GuardResult(True)


class BuilderSessionGuard:
    """Stateful per-task pre-edit guardrail tracker."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        self.read_files: set[str] = set()

    def reset(self, new_root: Optional[str | Path] = None) -> None:
        if new_root is not None:
            self.root = Path(new_root).resolve()
        self.read_files.clear()

    def normalize_rel(self, path_str: str) -> Optional[str]:
        raw = (path_str or "").strip()
        if not raw:
            return None
        try:
            p = Path(raw)
            resolved = p.resolve() if p.is_absolute() else (self.root / p).resolve()
            rel = resolved.relative_to(self.root)
            return rel.as_posix()
        except (OSError, ValueError, RuntimeError):
            return None

    def mark_read(self, path_str: str) -> Optional[str]:
        rel = self.normalize_rel(path_str)
        if rel:
            self.read_files.add(rel)
        return rel

    def tree_listing(self, *, max_entries: int = 250) -> str:
        return build_worktree_listing(self.root, max_entries=max_entries)

    def validate_target_path(self, path_str: str, *, create_new: bool = False) -> tuple[GuardResult, Optional[Path], str]:
        raw = (path_str or "").strip()
        if not raw or ".." in Path(raw).parts:
            return GuardResult(False, f"BLOCKED: Invalid or escaping path {path_str!r}."), None, ""
        rel = self.normalize_rel(raw)
        if rel is None:
            return GuardResult(False, f"BLOCKED: Path {path_str!r} escapes worktree root."), None, ""
        target = self.root / rel
        if not target.exists():
            if not create_new:
                return (
                    GuardResult(
                        False,
                        f"BLOCKED: Target file '{rel}' does not exist (pass create_new=true inside an existing parent directory to create a new file).",
                    ),
                    target,
                    rel,
                )
            if not target.parent.is_dir():
                return (
                    GuardResult(
                        False,
                        f"BLOCKED: Parent directory '{target.parent.relative_to(self.root).as_posix()}' does not exist for create_new=true '{rel}'.",
                    ),
                    target,
                    rel,
                )
        return GuardResult(True), target, rel

    def check_read_before_write(self, path_str: str) -> GuardResult:
        rel = self.normalize_rel(path_str)
        if rel is None:
            return GuardResult(False, f"BLOCKED: Path {path_str!r} escapes worktree root.")
        target = self.root / rel
        if target.exists() and rel not in self.read_files:
            return GuardResult(False, f"BLOCKED: Read {rel} before editing it.")
        return GuardResult(True)

    @staticmethod
    def check_deletion_budget(
        rel: str,
        original_text: str,
        deleted_line_count: int,
        *,
        added_line_count: int = 0,
        allow_large_delete: bool = False,
    ) -> GuardResult:
        if allow_large_delete:
            return GuardResult(True)
        total_lines = len(original_text.splitlines())
        if total_lines <= 0:
            return GuardResult(True)
        # For tiny snippets (< 5 lines), count net deletions so a 1-line fix isn't penalized as >40% wipe
        eff_deleted = (
            max(0, deleted_line_count - added_line_count)
            if total_lines < 5
            else deleted_line_count
        )
        ratio = eff_deleted / total_lines
        if ratio > _LARGE_DELETE_RATIO:
            pct = int(round(ratio * 100))
            return GuardResult(
                False,
                f"BLOCKED: Edit deletes {eff_deleted}/{total_lines} lines ({pct}%) of existing {rel} "
                f"(>40% limit) without allow_large_delete=true.",
            )
        return GuardResult(True)

    def validate_full_write(
        self,
        path_str: str,
        content: str,
        *,
        create_new: bool = False,
    ) -> GuardResult:
        """Validate creating a brand-new file; bans full-file overwrites on existing files."""
        res, target, rel = self.validate_target_path(path_str, create_new=create_new)
        if not res.ok:
            return res
        assert target is not None
        if target.exists():
            return GuardResult(
                False,
                f"BLOCKED: Full-file overwrite is banned on existing file '{rel}'; use anchored search/replace or unified diff hunks.",
            )
        return validate_local_imports(self.root, rel, content)

    def validate_anchored_edit(
        self,
        path_str: str,
        original_text: str,
        updated_text: str,
        deleted_lines: int,
        *,
        added_lines: int = 0,
        allow_large_delete: bool = False,
    ) -> GuardResult:
        """Run all 3 slow-study checks on a proposed edit to an existing file."""
        r1 = self.check_read_before_write(path_str)
        if not r1.ok:
            return r1
        rel = self.normalize_rel(path_str) or path_str
        r2 = validate_local_imports(self.root, rel, updated_text)
        if not r2.ok:
            return r2
        r3 = self.check_deletion_budget(
            rel,
            original_text,
            deleted_lines,
            added_line_count=added_lines,
            allow_large_delete=allow_large_delete,
        )
        if not r3.ok:
            return r3
        return GuardResult(True)


# ---------------------------------------------------------------------- Unified diff parser/applier


def parse_unified_diff_per_file(diff_text: str) -> list[dict[str, Any]]:
    """Parse a git-style unified diff into per-file hunk records cleanly."""
    lines = (diff_text or "").splitlines(keepends=True)
    files: list[dict[str, Any]] = []
    cur: Optional[dict[str, Any]] = None
    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("diff --git "):
            parts = ln.strip().split()
            b_path = parts[3][2:] if len(parts) >= 4 and parts[3].startswith("b/") else ""
            a_path = parts[2][2:] if len(parts) >= 4 and parts[2].startswith("a/") else ""
            cur = {"a_path": a_path, "b_path": b_path, "hunks": [], "is_new": False}
            files.append(cur)
            i += 1
            continue
        if ln.startswith("--- "):
            raw_a = ln[4:].strip().split("\t")[0]
            if cur is None or (cur["hunks"] or cur.get("_saw_plus")):
                cur = {"a_path": "", "b_path": "", "hunks": [], "is_new": False}
                files.append(cur)
            if raw_a == "/dev/null":
                cur["is_new"] = True
                cur["a_path"] = "/dev/null"
            else:
                cur["a_path"] = raw_a[2:] if raw_a.startswith("a/") else raw_a
            i += 1
            continue
        if ln.startswith("+++ ") and cur is not None:
            raw_b = ln[4:].strip().split("\t")[0]
            cur["b_path"] = raw_b[2:] if raw_b.startswith("b/") else raw_b
            cur["_saw_plus"] = True
            i += 1
            continue
        m = _HUNK_HDR_RE.match(ln)
        if m and cur is not None:
            old_start = int(m.group(1))
            hunk_lines: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].startswith(("diff --git ", "--- ", "@@ ")):
                if lines[i].startswith((" ", "+", "-", "\\")):
                    hunk_lines.append(lines[i])
                    i += 1
                else:
                    break
            cur["hunks"].append({"old_start": old_start, "lines": hunk_lines})
            continue
        i += 1
    return [f for f in files if f.get("b_path") and f["b_path"] != "/dev/null" and f.get("hunks")]


def apply_unified_diff_guarded(
    guard: BuilderSessionGuard,
    diff_text: str,
    *,
    allow_large_delete: bool = False,
    create_new: bool = False,
) -> tuple[bool, list[str], str]:
    """Validate and apply a unified diff strictly through all 3 Builder guardrails."""
    entries = parse_unified_diff_per_file(diff_text)
    if not entries:
        return False, [], "BLOCKED: Diff has no anchored @@ hunks."

    planned_writes: list[tuple[Path, str, str]] = []
    for entry in entries:
        rel_target = entry["b_path"]
        is_new = bool(entry.get("is_new"))
        p_res, target_p, rel = guard.validate_target_path(rel_target, create_new=(is_new or create_new))
        if not p_res.ok or target_p is None:
            return False, [], p_res.reason

        if not is_new and target_p.is_file():
            r_res = guard.check_read_before_write(rel)
            if not r_res.ok:
                return False, [], r_res.reason
            orig_text = target_p.read_text(encoding="utf-8", errors="replace")
            orig_lines = orig_text.splitlines(keepends=True)
        elif is_new or create_new:
            if target_p.exists():
                return False, [], f"BLOCKED: Full-file create diff targeted existing file '{rel}'."
            orig_text = ""
            orig_lines = []
        else:
            return False, [], f"BLOCKED: Target file '{rel}' does not exist."

        out_lines = list(orig_lines)
        offset = 0
        deleted_total = 0
        added_total = 0
        for h in entry["hunks"]:
            old_block = [hl[1:] for hl in h["lines"] if hl.startswith((" ", "-"))]
            new_block = [hl[1:] for hl in h["lines"] if hl.startswith((" ", "+"))]
            deleted_total += sum(1 for hl in h["lines"] if hl.startswith("-"))
            added_total += sum(1 for hl in h["lines"] if hl.startswith("+"))

            idx = max(0, h["old_start"] - 1 + offset)
            matched_idx: Optional[int] = None
            if not old_block:
                matched_idx = min(idx, len(out_lines))
            else:
                def _eq_at(pos: int) -> bool:
                    if pos < 0 or pos + len(old_block) > len(out_lines):
                        return False
                    return [ln.rstrip("\r\n") for ln in out_lines[pos:pos + len(old_block)]] == [
                        ln.rstrip("\r\n") for ln in old_block
                    ]

                if _eq_at(idx):
                    matched_idx = idx
                else:
                    for probe in range(0, len(out_lines) - len(old_block) + 1):
                        if _eq_at(probe):
                            matched_idx = probe
                            break
            if matched_idx is None:
                return False, [], f"BLOCKED: Hunk @@ -{h['old_start']} in {rel} failed to anchor to current file content."
            out_lines[matched_idx:matched_idx + len(old_block)] = new_block
            offset += len(new_block) - len(old_block)

        updated_text = "".join(out_lines)
        if target_p.exists():
            chk = guard.validate_anchored_edit(
                rel,
                orig_text,
                updated_text,
                deleted_total,
                added_lines=added_total,
                allow_large_delete=allow_large_delete,
            )
            if not chk.ok:
                return False, [], chk.reason
        else:
            imp_chk = validate_local_imports(guard.root, rel, updated_text)
            if not imp_chk.ok:
                return False, [], imp_chk.reason

        planned_writes.append((target_p, updated_text, rel))

    written: list[str] = []
    for target_p, updated_text, rel in planned_writes:
        target_p.parent.mkdir(parents=True, exist_ok=True)
        target_p.write_text(updated_text, encoding="utf-8")
        written.append(rel)
    return True, written, ""
