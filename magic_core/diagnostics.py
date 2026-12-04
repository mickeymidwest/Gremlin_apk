"""Deterministic code diagnostics -- the LSP-lite surface Magic was missing.

A coding harness like OpenCode gives the model LSP diagnostics WITHOUT asking
the LLM: syntax errors, undefined names, type problems, caught by a real
checker, not guessed. For a weak local model that is the biggest single uplift
-- it stops the model shipping code that doesn't even parse, and it feeds back
the exact `file:line: message` instead of a noisy test dump.

This is the pragmatic version for a box that has python + node: per-language
syntax checking (the highest-frequency failure), using the best tool present
and falling back to the stdlib. It PREFERS a richer linter when installed
(ruff/pyflakes for Python, tsc for TS, shellcheck for shell) so it gets better
automatically, and degrades to 'no checker for this language' rather than
lying. No LLM call; never raises into the caller.
"""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional, Protocol

_TIMEOUT = 20


def _py(path: str, source: str) -> list:
    """Python: ruff -> pyflakes -> stdlib compile (syntax only), best available."""
    if shutil.which("ruff"):
        d = _run(["ruff", "check", "--output-format", "concise", path])
        if d is not None:
            return d
    try:
        import pyflakes.api, pyflakes.reporter  # noqa
        import io as _io
        out, err = _io.StringIO(), _io.StringIO()
        rep = pyflakes.reporter.Reporter(out, err)
        pyflakes.api.check(source, path, rep)
        lines = [l for l in (out.getvalue() + err.getvalue()).splitlines() if l.strip()]
        return [_parse_colon_line(l) for l in lines]
    except Exception:
        pass
    # stdlib floor: a full compile catches every SyntaxError with line + msg
    try:
        compile(source, path, "exec")
        return []
    except SyntaxError as e:
        return [{"line": e.lineno, "msg": f"{type(e).__name__}: {e.msg}"}]


def _node(path: str, source: str) -> Optional[list]:
    if not shutil.which("node"):
        return None
    d = _run(["node", "--check", path])
    return d if d is not None else []


def _bash(path: str, source: str) -> Optional[list]:
    if shutil.which("shellcheck"):
        d = _run(["shellcheck", "-f", "gcc", path])
        if d is not None:
            return d
    if shutil.which("bash"):
        d = _run(["bash", "-n", path])
        return d if d is not None else []
    return None


def _json(path: str, source: str) -> list:
    try:
        json.loads(source)
        return []
    except json.JSONDecodeError as e:
        return [{"line": e.lineno, "msg": f"JSON: {e.msg}"}]


def _yaml(path: str, source: str) -> Optional[list]:
    try:
        import yaml
    except Exception:
        return None
    try:
        yaml.safe_load(source)
        return []
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        line = (mark.line + 1) if mark else None
        return [{"line": line, "msg": f"YAML: {getattr(e, 'problem', str(e))}"}]


def _xml(path: str, source: str) -> list:
    if Path(path).name.lower() == "branding.xml" or "<customcss" in source.lower():
        from . import theme_verify
        res = theme_verify.verify_branding_xml_text(source, base_dir=Path(path).parent)
        return res["diagnostics"]
    import xml.etree.ElementTree as ET
    try:
        ET.fromstring(source)
        return []
    except ET.ParseError as e:
        line = e.position[0] if getattr(e, "position", None) else None
        return [{"line": line, "msg": f"XML: {e}"}]


def _css(path: str, source: str) -> list:
    from . import theme_verify
    res = theme_verify.verify_css_text(source, base_dir=Path(path).parent)
    return res["diagnostics"]


_BY_EXT = {
    ".py": _py,
    ".js": _node, ".mjs": _node, ".cjs": _node,
    ".sh": _bash, ".bash": _bash,
    ".json": _json,
    ".yaml": _yaml, ".yml": _yaml,
    ".xml": _xml, ".csproj": _xml, ".props": _xml, ".targets": _xml,
    ".css": _css,
}


def _run(cmd: list) -> Optional[list]:
    """Run a checker; parse its `file:line: msg` output. None if it couldn't
    run; [] if it ran clean; a list of diagnostics otherwise."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=_TIMEOUT,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode == 0:
        return []
    out = (r.stdout or "") + (r.stderr or "")
    diags = [_parse_colon_line(l) for l in out.splitlines() if l.strip()]
    return diags or [{"line": None, "msg": out.strip()[:200]}]


def _parse_colon_line(line: str) -> dict:
    """`path:line:col: message` -> {line, msg}. Falls back to the whole line."""
    parts = line.split(":", 3)
    if len(parts) >= 3 and parts[1].strip().isdigit():
        return {"line": int(parts[1]), "msg": parts[-1].strip()}
    return {"line": None, "msg": line.strip()}


def check_source(source: str, lang_ext: str) -> dict:
    """Diagnose a snippet. lang_ext is a suffix like '.py'. Returns
    {ok, lang, checker_ran, diagnostics:[{line,msg}]}."""
    ext = lang_ext if lang_ext.startswith(".") else "." + lang_ext
    fn = _BY_EXT.get(ext.lower())
    if fn is None:
        return {"ok": True, "lang": ext, "checker_ran": False, "diagnostics": []}
    import tempfile
    _tmp = None
    try:
        _fd, _tmp = tempfile.mkstemp(suffix=ext)
        with os.fdopen(_fd, "w") as _f:
            _f.write(source)
        diags = fn(_tmp, source)
    except Exception:
        diags = None
    finally:
        if _tmp:
            try:
                os.unlink(_tmp)
            except OSError:
                pass
    if diags is None:
        return {"ok": True, "lang": ext, "checker_ran": False, "diagnostics": []}
    return {"ok": len(diags) == 0, "lang": ext, "checker_ran": True, "diagnostics": diags}


def check_file(path: str) -> dict:
    """Diagnose a file on disk. Same shape as check_source, plus 'path'."""
    p = Path(path)
    if not p.exists() or p.is_dir():
        return {"ok": False, "lang": p.suffix, "checker_ran": False,
                "diagnostics": [{"line": None, "msg": f"no such file: {path}"}], "path": str(p)}
    ext = p.suffix.lower()
    fn = _BY_EXT.get(ext)
    if fn is None:
        return {"ok": True, "lang": ext, "checker_ran": False, "diagnostics": [], "path": str(p)}
    try:
        source = p.read_text(encoding="utf-8", errors="replace")
        diags = fn(str(p), source)
    except Exception:
        diags = None
    if diags is None:
        return {"ok": True, "lang": ext, "checker_ran": False, "diagnostics": [], "path": str(p)}
    return {"ok": len(diags) == 0, "lang": ext, "checker_ran": True,
            "diagnostics": diags, "path": str(p)}


def summary(result: dict, *, max_lines: int = 12) -> str:
    """One readable block of the diagnostics, for a tool answer or feedback."""
    if not result.get("checker_ran"):
        return ""   # nothing to say -- unknown language or no checker
    diags = result.get("diagnostics", [])
    if not diags:
        return "no problems found."
    rows = []
    for d in diags[:max_lines]:
        loc = f"line {d['line']}" if d.get("line") else "?"
        rows.append(f"  {loc}: {d['msg']}")
    if len(diags) > max_lines:
        rows.append(f"  ... ({len(diags) - max_lines} more)")
    return "problems found:\n" + "\n".join(rows)


# ---------------------------------------------------------------------------
# Workspace-scoped post-edit diagnostic providers (LSP + fast checkers)
# ---------------------------------------------------------------------------

class DiagnosticProvider(Protocol):
    """Interface for pluggable post-edit diagnostic checkers (LSP or CLI)."""

    def check(self, workspace: Path, rel_path: str) -> str:
        ...


def _resolve_in_workspace(workspace: str | Path, path: str | Path) -> Optional[tuple[Path, Path, str]]:
    try:
        ws = Path(workspace).resolve()
        raw = str(path or "").strip()
        if not raw:
            return None
        p = Path(raw)
        cand = (p if p.is_absolute() else (ws / p)).resolve()
        if cand != ws and ws not in cand.parents:
            return None
        if not cand.is_file():
            return None
        return ws, cand, cand.relative_to(ws).as_posix()
    except (OSError, ValueError):
        return None


def _line_belongs_to_workspace_target(line: str, ws: Path, target: Path, rel: str) -> bool:
    """Strictly keep only diagnostic lines targeting `rel` inside `ws` (never outside paths)."""
    stripped = (line or "").strip()
    if not stripped:
        return False
    # Reject explicit absolute paths outside workspace
    abs_m = re.match(r"^(/[^\s:(]+)", stripped)
    if abs_m:
        try:
            p = Path(abs_m.group(1)).resolve()
            if p != ws and ws not in p.parents:
                return False
            return p == target
        except OSError:
            return False
    norm_rel = rel.lstrip("./")
    if norm_rel in stripped or target.name in stripped:
        return True
    return False


def _filter_scoped_lines(raw_text: str, ws: Path, target: Path, rel: str, *, max_lines: int = 10) -> list[str]:
    hits: list[str] = []
    for raw_ln in (raw_text or "").splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if _line_belongs_to_workspace_target(ln, ws, target, rel):
            hits.append(ln)
        if len(hits) >= max_lines:
            break
    return hits


class LspDiagnosticProvider:
    """Delegates to the persistent on-demand LspManager session if available."""

    def check(self, workspace: Path, rel_path: str) -> str:
        try:
            from . import lsp_client
            return lsp_client.get_lsp_manager().post_edit_diagnostics(workspace, rel_path)
        except Exception:
            return ""


class WorkspaceFastCheckerProvider:
    """Fast single-file / worktree-scoped checker fallback (pyright/ruff/py_compile, go vet, tsc, cargo)."""

    def _run_scoped(self, cmd: list[str], cwd: Path, timeout: int = 12) -> tuple[int, str]:
        try:
            r = subprocess.run(
                cmd, cwd=str(cwd), capture_output=True, text=True,
                timeout=timeout, stdin=subprocess.DEVNULL,
            )
            return r.returncode, ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
        except (OSError, subprocess.SubprocessError):
            return 0, ""

    def _check_python(self, ws: Path, target: Path, rel: str) -> list[str]:
        lines_out: list[str] = []
        source = target.read_text(encoding="utf-8", errors="replace")
        try:
            compile(source, rel, "exec")
        except SyntaxError as e:
            lines_out.append(f"  line {e.lineno or 1}: SyntaxError: {e.msg}")
            return lines_out

        if shutil.which("pyright"):
            rc, raw = self._run_scoped(["pyright", "--outputjson", rel], ws, timeout=15)
            if raw:
                try:
                    data = json.loads(raw)
                    for d in data.get("generalDiagnostics") or []:
                        f_str = str(d.get("file") or "")
                        resolved = _resolve_in_workspace(ws, f_str)
                        if resolved is None or resolved[2] != rel:
                            continue
                        sev = str(d.get("severity") or "error").lower()
                        if sev not in ("error", "warning"):
                            continue
                        ln = int(((d.get("range") or {}).get("start") or {}).get("line") or 0) + 1
                        msg = " ".join(str(d.get("message") or "").split())
                        lines_out.append(f"  line {ln} [{sev}]: {msg}")
                        if len(lines_out) >= 10:
                            return lines_out
                    return lines_out
                except ValueError:
                    pass

        for linter_cmd in (
            (["ruff", "check", "--output-format", "concise", rel] if shutil.which("ruff") else None),
            (["flake8", rel] if shutil.which("flake8") else None),
        ):
            if not linter_cmd:
                continue
            rc, raw = self._run_scoped(linter_cmd, ws, timeout=10)
            if rc != 0 and raw:
                for hit in _filter_scoped_lines(raw, ws, target, rel):
                    lines_out.append(f"  {hit}")
                return lines_out
            return lines_out

        # Fallback: py_compile check cleanly
        rc, raw = self._run_scoped([sys.executable, "-m", "py_compile", rel], ws, timeout=10)
        if rc != 0 and raw:
            for ln in raw.splitlines()[:6]:
                if ln.strip():
                    lines_out.append(f"  {ln.strip()}")
        return lines_out

    def _check_go(self, ws: Path, target: Path, rel: str) -> list[str]:
        if not shutil.which("go"):
            return []
        pkg_dir = target.parent if (ws / "go.mod").is_file() else target.parent
        rc, raw = self._run_scoped(["go", "vet", "."], pkg_dir, timeout=15)
        if rc == 0 or not raw:
            return []
        return [f"  {h}" for h in _filter_scoped_lines(raw, ws, target, rel)]

    def _check_ts(self, ws: Path, target: Path, rel: str) -> list[str]:
        if shutil.which("tsc") and (ws / "tsconfig.json").is_file():
            rc, raw = self._run_scoped(["tsc", "--noEmit", "--pretty", "false"], ws, timeout=18)
            if rc != 0 and raw:
                return [f"  {h}" for h in _filter_scoped_lines(raw, ws, target, rel)]
            return []
        if target.suffix.lower() in (".js", ".mjs", ".cjs") and shutil.which("node"):
            rc, raw = self._run_scoped(["node", "--check", rel], ws, timeout=10)
            if rc != 0 and raw:
                return [f"  {h}" for h in raw.splitlines()[:6] if h.strip()]
        return []

    def _check_rust(self, ws: Path, target: Path, rel: str) -> list[str]:
        if not shutil.which("cargo") or not (ws / "Cargo.toml").is_file():
            return []
        rc, raw = self._run_scoped(["cargo", "check", "--message-format=short"], ws, timeout=25)
        if rc == 0 or not raw:
            return []
        return [f"  {h}" for h in _filter_scoped_lines(raw, ws, target, rel)]

    def check(self, workspace: Path, rel_path: str) -> str:
        resolved = _resolve_in_workspace(workspace, rel_path)
        if resolved is None:
            return ""
        ws, target, rel = resolved
        ext = target.suffix.lower()
        items: list[str] = []
        if ext in (".py", ".pyi"):
            items = self._check_python(ws, target, rel)
        elif ext == ".go":
            items = self._check_go(ws, target, rel)
        elif ext in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
            items = self._check_ts(ws, target, rel)
        elif ext == ".rs":
            items = self._check_rust(ws, target, rel)
        else:
            cf = check_file(str(target))
            if not cf.get("ok") and cf.get("diagnostics"):
                items = [
                    f"  line {d['line'] or '?'}: {d['msg']}"
                    for d in cf["diagnostics"][:8]
                ]
        if not items:
            return ""
        return f"[diagnostics {rel}]\n" + "\n".join(items[:10])


def post_edit_diagnostics(
    workspace: str | Path,
    path: str | Path,
    *,
    providers: Optional[list[DiagnosticProvider]] = None,
) -> str:
    """Run workspace-scoped post-edit diagnostics on `path` via LSP first, then fast checkers."""
    resolved = _resolve_in_workspace(workspace, path)
    if resolved is None:
        return ""
    ws, _target, rel = resolved
    chain: list[DiagnosticProvider] = (
        list(providers)
        if providers is not None
        else [LspDiagnosticProvider(), WorkspaceFastCheckerProvider()]
    )
    for prov in chain:
        try:
            out = (prov.check(ws, rel) or "").strip()
            if out:
                return out
        except Exception:
            continue
    return ""
