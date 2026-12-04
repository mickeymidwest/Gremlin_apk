"""Lightweight Jellyfin & CSS theme verification, backup, and safe inspection.

Provides:
- XML validation (`xml.etree.ElementTree.parse`) for Jellyfin `branding.xml` and
  `<CustomCss>` extraction.
- Balanced CSS brace (`{` / `}`) checking ignoring quoted strings and comments.
- `@import` URL validation (rejecting empty, missing local files, or unreachable
  HTTP/HTTPS URLs).
- Pre-edit `.bak` backup creation (`branding.xml.bak`, `<name>.css.bak`) and
  one-command rollback reporting.
- Read-only validation for safe Jellyfin container theme inspection commands
  (`docker inspect` and read-only `docker exec <container> grep ... /jellyfin/jellyfin-web/...`).
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Optional

_SKIP_DIRS = frozenset({
    ".git",
    "node_modules",
    "venv",
    ".venv",
    "bin",
    "obj",
    "build",
    "target",
    "__pycache__",
})

_CSS_COMMENT_RE = re.compile(r"/\*[\s\S]*?\*/")
_CSS_IMPORT_RE = re.compile(
    r"""@import\s+(?:url\(\s*(?:"([^"]*)"|'([^']*)'|([^)\s"']*))\s*\)|"([^"]*)"|'([^']*)')""",
    re.IGNORECASE,
)
_CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_SAFE_PIPE_FILTERS = frozenset({"sort", "uniq", "head", "tail", "wc", "grep", "egrep", "fgrep"})
_JELLYFIN_WEB_PREFIX = "/jellyfin/jellyfin-web/"


def is_theme_file(path: str | Path) -> bool:
    """Return True if `path` is `branding.xml` or a `.css` stylesheet."""
    p = Path(path)
    name_low = p.name.lower()
    return name_low == "branding.xml" or name_low.endswith(".css")


def backup_theme_file(path: str | Path) -> Optional[Path]:
    """Copy existing theme file to `<name>.bak` (e.g. `branding.xml.bak`)."""
    p = Path(path)
    if not p.is_file() or not is_theme_file(p):
        return None
    bak = p.with_name(f"{p.name}.bak")
    shutil.copy2(p, bak)
    return bak


def format_rollback_command(target: str | Path, backup: str | Path) -> str:
    """Return a single-command `cp` rollback string for `backup` -> `target`."""
    return f"cp {shlex.quote(str(backup))} {shlex.quote(str(target))}"


def check_css_braces(css_text: str) -> list[dict[str, Any]]:
    """Verify CSS braces `{` and `}` balance outside comments and quoted strings."""
    diags: list[dict[str, Any]] = []
    open_stack: list[int] = []
    i = 0
    n = len(css_text)
    line = 1
    in_string: Optional[str] = None
    in_comment = False
    comment_start_line = 1

    while i < n:
        ch = css_text[i]
        nxt = css_text[i + 1] if i + 1 < n else ""

        if ch == "\n":
            line += 1
            if in_string is not None:
                in_string = None
            i += 1
            continue

        if in_comment:
            if ch == "*" and nxt == "/":
                in_comment = False
                i += 2
                continue
            i += 1
            continue

        if in_string is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == in_string:
                in_string = None
            i += 1
            continue

        if ch == "/" and nxt == "*":
            in_comment = True
            comment_start_line = line
            i += 2
            continue

        if ch in ('"', "'"):
            in_string = ch
            i += 1
            continue

        if ch == "{":
            open_stack.append(line)
        elif ch == "}":
            if not open_stack:
                diags.append({"line": line, "msg": "unbalanced CSS braces: unexpected '}'"})
                return diags
            open_stack.pop()
        i += 1

    if in_comment:
        diags.append({"line": comment_start_line, "msg": "unclosed CSS comment '/*'"})
    if open_stack:
        diags.append({
            "line": open_stack[-1],
            "msg": f"unbalanced CSS braces: {len(open_stack)} unclosed '{{'",
        })
    return diags


def _strip_comments_keep_lines(css_text: str) -> str:
    def _repl(match: re.Match[str]) -> str:
        return "".join("\n" if c == "\n" else " " for c in match.group(0))

    return _CSS_COMMENT_RE.sub(_repl, css_text)


def extract_css_imports(css_text: str) -> list[tuple[int, str]]:
    """Return `(1-based line, url)` tuples for all `@import` rules outside comments."""
    cleaned = _strip_comments_keep_lines(css_text)
    out: list[tuple[int, str]] = []
    for m in _CSS_IMPORT_RE.finditer(cleaned):
        raw = next((g for g in m.groups() if g is not None), "")
        line_num = cleaned.count("\n", 0, m.start()) + 1
        out.append((line_num, raw.strip()))
    return out


def check_url_reachable(url: str, *, timeout: float = 2.5) -> tuple[bool, str]:
    """Return `(True, '')` if an HTTP/HTTPS URL responds with status < 400."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return False, "invalid URL"

    headers = {"User-Agent": "MagicThemeVerify/1.0"}
    for method in ("HEAD", "GET"):
        req = urllib.request.Request(url, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                if status < 400:
                    return True, ""
                return False, f"HTTP {status}"
        except urllib.error.HTTPError as e:
            if method == "HEAD" and e.code == 405:
                continue
            return False, f"HTTP {e.code}"
        except (urllib.error.URLError, ValueError, OSError, TimeoutError) as e:
            return False, str(getattr(e, "reason", e) or e)
    return False, "unreachable"


def check_css_imports(
    css_text: str,
    *,
    base_dir: Optional[Path] = None,
    check_remote: bool = True,
    timeout: float = 2.5,
) -> list[dict[str, Any]]:
    """Validate every `@import` target in `css_text` is non-empty and reachable."""
    diags: list[dict[str, Any]] = []
    for line_num, raw_url in extract_css_imports(css_text):
        url = raw_url.strip()
        if not url:
            diags.append({"line": line_num, "msg": "broken @import: empty URL"})
            continue

        low = url.lower()
        if low.startswith(("http://", "https://")):
            if check_remote:
                ok, reason = check_url_reachable(url, timeout=timeout)
                if not ok:
                    diags.append({
                        "line": line_num,
                        "msg": f"unreachable @import URL {url!r} ({reason})",
                    })
            continue

        if low.startswith("data:"):
            if not low.startswith("data:text/css") or "," not in url:
                diags.append({"line": line_num, "msg": f"broken @import data URI {url!r}"})
            continue

        if "://" in url or low.startswith(("javascript:", "ftp:")):
            diags.append({"line": line_num, "msg": f"broken @import URL {url!r}"})
            continue

        clean_rel = url.split("?", 1)[0].split("#", 1)[0].strip()
        if not clean_rel:
            diags.append({"line": line_num, "msg": f"broken @import URL {url!r}"})
            continue

        cand = Path(clean_rel)
        if cand.is_absolute():
            if not cand.is_file():
                diags.append({"line": line_num, "msg": f"broken @import: file not found {url!r}"})
        elif base_dir is not None:
            resolved = (base_dir / cand).resolve()
            if not resolved.is_file():
                diags.append({"line": line_num, "msg": f"broken @import: file not found {url!r}"})
    return diags


def verify_css_text(
    css_text: str,
    *,
    base_dir: Optional[Path] = None,
    check_remote: bool = True,
    timeout: float = 2.5,
) -> dict[str, Any]:
    """Verify balanced CSS braces and reachable `@import` URLs in `css_text`."""
    imports = extract_css_imports(css_text)
    diags = check_css_braces(css_text) + check_css_imports(
        css_text, base_dir=base_dir, check_remote=check_remote, timeout=timeout
    )
    return {
        "ok": len(diags) == 0,
        "diagnostics": diags,
        "errors": [d["msg"] for d in diags],
        "imports_checked": len(imports),
    }


def _find_custom_css_element(root: ET.Element) -> Optional[ET.Element]:
    for elem in root.iter():
        tag_name = elem.tag.split("}")[-1].lower()
        if tag_name == "customcss":
            return elem
    return None


def verify_branding_xml_text(
    xml_text: str,
    *,
    base_dir: Optional[Path] = None,
    check_remote: bool = True,
    timeout: float = 2.5,
) -> dict[str, Any]:
    """Parse XML text and validate any `<CustomCss>` payload inside it."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        line = e.position[0] if getattr(e, "position", None) else None
        msg = f"invalid XML in branding.xml: {e}"
        return {
            "ok": False,
            "diagnostics": [{"line": line, "msg": msg}],
            "errors": [msg],
            "custom_css_present": False,
        }

    elem = _find_custom_css_element(root)
    if elem is None or not (elem.text or "").strip():
        return {
            "ok": True,
            "diagnostics": [],
            "errors": [],
            "custom_css_present": elem is not None,
        }

    css_res = verify_css_text(
        elem.text or "",
        base_dir=base_dir,
        check_remote=check_remote,
        timeout=timeout,
    )
    return {
        "ok": css_res["ok"],
        "diagnostics": css_res["diagnostics"],
        "errors": css_res["errors"],
        "custom_css_present": True,
    }


def verify_theme_file(
    path: str | Path,
    *,
    check_remote: bool = True,
    timeout: float = 2.5,
    backup_path: Optional[str | Path] = None,
) -> dict[str, Any]:
    """Verify a `branding.xml` (via `ElementTree.parse`) or `.css` file on disk."""
    p = Path(path)
    if not p.is_file():
        msg = f"no such theme file: {path}"
        return {
            "ok": False,
            "path": str(p),
            "kind": "unknown",
            "diagnostics": [{"line": None, "msg": msg}],
            "errors": [msg],
            "backup_path": None,
            "rollback_command": None,
        }

    bak: Optional[Path] = Path(backup_path) if backup_path else None
    if bak is None:
        cand_bak = p.with_name(f"{p.name}.bak")
        if cand_bak.is_file():
            bak = cand_bak
    rollback_cmd = format_rollback_command(p, bak) if bak is not None else None

    if p.name.lower() == "branding.xml":
        try:
            tree = ET.parse(str(p))
            root = tree.getroot()
        except ET.ParseError as e:
            line = e.position[0] if getattr(e, "position", None) else None
            msg = f"invalid XML in {p.name}: {e}"
            return {
                "ok": False,
                "path": str(p),
                "kind": "branding_xml",
                "diagnostics": [{"line": line, "msg": msg}],
                "errors": [msg],
                "backup_path": str(bak) if bak else None,
                "rollback_command": rollback_cmd,
            }

        elem = _find_custom_css_element(root)
        css_text = (elem.text or "") if elem is not None else ""
        if css_text.strip():
            css_res = verify_css_text(
                css_text,
                base_dir=p.parent,
                check_remote=check_remote,
                timeout=timeout,
            )
            diags = css_res["diagnostics"]
            errs = css_res["errors"]
        else:
            diags = []
            errs = []
        return {
            "ok": len(diags) == 0,
            "path": str(p),
            "kind": "branding_xml",
            "diagnostics": diags,
            "errors": errs,
            "backup_path": str(bak) if bak else None,
            "rollback_command": rollback_cmd,
        }

    css_raw = p.read_text(encoding="utf-8", errors="replace")
    css_res = verify_css_text(
        css_raw,
        base_dir=p.parent,
        check_remote=check_remote,
        timeout=timeout,
    )
    return {
        "ok": css_res["ok"],
        "path": str(p),
        "kind": "css",
        "diagnostics": css_res["diagnostics"],
        "errors": css_res["errors"],
        "backup_path": str(bak) if bak else None,
        "rollback_command": rollback_cmd,
    }


def find_theme_files(root: str | Path, files: Optional[list[str]] = None) -> list[Path]:
    """Return sorted `branding.xml` and `*.css` paths inside `root`."""
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        return []
    if files:
        selected: list[Path] = []
        seen: set[Path] = set()
        for raw in files:
            p = Path(raw)
            cand = p.resolve() if p.is_absolute() else (root_path / p).resolve()
            try:
                rel = cand.relative_to(root_path)
            except ValueError:
                continue
            if any(part in _SKIP_DIRS for part in rel.parts):
                continue
            if cand.is_file() and is_theme_file(cand) and cand not in seen:
                seen.add(cand)
                selected.append(cand)
        return sorted(selected)

    found: list[Path] = []
    for cand in sorted(root_path.rglob("*")):
        if not cand.is_file():
            continue
        try:
            rel = cand.relative_to(root_path)
        except ValueError:
            continue
        if any(part in _SKIP_DIRS for part in rel.parts):
            continue
        if is_theme_file(cand):
            found.append(cand)
    return found


def verify_theme_tree(
    root: str | Path,
    files: Optional[list[str]] = None,
    *,
    check_remote: bool = True,
    timeout: float = 2.5,
    backup_paths: Optional[dict[str, str]] = None,
    print_backup: bool = True,
) -> dict[str, Any]:
    """Verify all `branding.xml` and `.css` files in `root` (or `files`).

    Returns a Gate/verify_project-compatible result dict including backup paths
    and one-command rollback instructions.
    """
    root_path = Path(root).resolve()
    targets = find_theme_files(root_path, files=files)
    if not targets:
        return {
            "stack": "css",
            "command": "theme_verify (no branding.xml or .css files)",
            "exit_code": 0,
            "passed": True,
            "stdout": "",
            "stderr": "",
            "artifact": str(root_path),
            "checked_files": [],
            "backup_paths": [],
            "rollback_commands": [],
        }

    checked: list[str] = []
    out_lines: list[str] = []
    err_lines: list[str] = []
    backups: list[str] = []
    rollbacks: list[str] = []

    for p in targets:
        try:
            rel = p.relative_to(root_path).as_posix()
        except ValueError:
            rel = str(p)
        explicit_bak = (backup_paths or {}).get(rel) or (backup_paths or {}).get(str(p))
        res = verify_theme_file(
            p,
            check_remote=check_remote,
            timeout=timeout,
            backup_path=explicit_bak,
        )
        checked.append(rel)
        if res.get("backup_path"):
            bak_str = str(res["backup_path"])
            rb_cmd = str(res.get("rollback_command") or format_rollback_command(p, bak_str))
            backups.append(bak_str)
            rollbacks.append(rb_cmd)
            msg = f"Backup: {bak_str} (rollback: {rb_cmd})"
            out_lines.append(msg)
            if print_backup:
                print(f"[theme_verify] {msg}")
        if res["ok"]:
            out_lines.append(f"OK: {rel} ({res['kind']})")
        else:
            for e in res["errors"]:
                err_lines.append(f"{rel}: {e}")

    passed = len(err_lines) == 0
    return {
        "stack": "css",
        "command": f"theme_verify ({len(checked)} file(s))",
        "exit_code": 0 if passed else 1,
        "passed": passed,
        "stdout": "\n".join(out_lines),
        "stderr": "\n".join(err_lines),
        "artifact": str(root_path) if passed else None,
        "checked_files": checked,
        "backup_paths": backups,
        "rollback_commands": rollbacks,
    }


def is_safe_jellyfin_web_grep_tokens(seg: list[str]) -> bool:
    """Return True iff `seg` is a strictly read-only `docker exec <container> grep ... /jellyfin/jellyfin-web/...`.

    Blocks arbitrary `docker exec` (e.g. `ls`, `sh`, `rm`, `-u root`, `--privileged`,
    `-exec`, or paths outside `/jellyfin/jellyfin-web/`).
    """
    if len(seg) < 5:
        return False
    if os.path.basename(seg[0]).lower() != "docker" or seg[1].lower() != "exec":
        return False

    idx = 2
    # Only allow benign docker exec flags if any; reject user/privileged overrides
    while idx < len(seg) and seg[idx].startswith("-"):
        flag = seg[idx]
        if flag in ("-i", "--interactive", "-t", "--tty"):
            idx += 1
            continue
        return False

    if idx >= len(seg):
        return False
    container = seg[idx]
    if not _CONTAINER_NAME_RE.match(container):
        return False
    idx += 1

    if idx >= len(seg):
        return False
    inner_cmd = os.path.basename(seg[idx]).lower()
    if inner_cmd not in ("grep", "egrep", "fgrep"):
        return False
    idx += 1

    # Require at least one pattern and at least one /jellyfin/jellyfin-web/ target path
    saw_target = False
    expect_pattern_arg = False
    saw_pattern = False
    for tok in seg[idx:]:
        if expect_pattern_arg:
            saw_pattern = True
            expect_pattern_arg = False
            continue
        if tok in ("-e", "--regexp", "-m", "--max-count", "-A", "-B", "-C"):
            if tok in ("-e", "--regexp"):
                expect_pattern_arg = True
            else:
                expect_pattern_arg = True  # numeric arg consumed safely
            continue
        if tok.startswith("-"):
            # Reject file-reading flags like -f/--file or recursive device traps
            if tok in ("-f", "--file") or tok.startswith("--file="):
                return False
            continue
        if not saw_pattern and not tok.startswith("/"):
            saw_pattern = True
            continue
        # Must target /jellyfin/jellyfin-web/ cleanly without path traversal
        norm = tok.replace("\\", "/")
        if ".." in norm.split("/") or not norm.startswith(_JELLYFIN_WEB_PREFIX):
            return False
        saw_target = True

    return saw_pattern and saw_target and not expect_pattern_arg


def is_safe_theme_inspect_command(cmd: str) -> bool:
    """Return True if `cmd` is a safe read-only Jellyfin theme inspection pipeline."""
    raw = (cmd or "").strip()
    if not raw or re.search(r"[><`]|(?:\$\()|(?:&&|\|\||;)", raw):
        return False
    try:
        lex = shlex.shlex(raw, posix=True, punctuation_chars="|")
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return False

    segments: list[list[str]] = [[]]
    for tok in tokens:
        if tok == "|":
            if not segments[-1]:
                return False
            segments.append([])
        else:
            segments[-1].append(tok)
    if not segments or not segments[0]:
        return False

    first = segments[0]
    base = os.path.basename(first[0]).lower()
    if base != "docker" or len(first) < 3:
        return False
    sub = first[1].lower()
    if sub == "inspect":
        if not any(_CONTAINER_NAME_RE.match(t) for t in first[2:] if not t.startswith("-")):
            return False
    elif sub == "exec":
        if not is_safe_jellyfin_web_grep_tokens(first):
            return False
    else:
        return False

    for pipe_seg in segments[1:]:
        if not pipe_seg:
            return False
        pbase = os.path.basename(pipe_seg[0]).lower()
        if pbase not in _SAFE_PIPE_FILTERS:
            return False
    return True
