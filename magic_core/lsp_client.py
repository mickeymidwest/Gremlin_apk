"""Lightweight on-demand Language Server Protocol (LSP) client over stdio.

Designed for low idle overhead on a 32 GB desktop:
  - Never starts language servers at `magic.service` boot.
  - Spawns lazily on the first LSP tool call for a (workspace, language) pair.
  - Automatically terminates idle server subprocesses after `idle_ttl_s`
    (default 120s) plus clean shutdown on `atexit`.
  - Auto-detects installed Python (`pyright-langserver`,
    `basedpyright-langserver`, `pylsp`, `jedi-language-server`) and optional
    Kotlin (`kotlin-language-server`) binaries, degrading gracefully when none
    is installed.
  - Enforces the workspace path jail so `file://` URIs never escape the repo.
"""
from __future__ import annotations

import atexit
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any, Optional
from urllib.parse import unquote, urlparse

DEFAULT_IDLE_TTL_S = 120.0
DEFAULT_MAX_SESSIONS = 4
DEFAULT_REQUEST_TIMEOUT_S = 10.0

PYTHON_SERVERS: tuple[tuple[str, list[str]], ...] = (
    ("pyright-langserver", ["pyright-langserver", "--stdio"]),
    ("basedpyright-langserver", ["basedpyright-langserver", "--stdio"]),
    ("pylsp", ["pylsp"]),
    ("jedi-language-server", ["jedi-language-server"]),
)

KOTLIN_SERVERS: tuple[tuple[str, list[str]], ...] = (
    ("kotlin-language-server", ["kotlin-language-server"]),
)

GO_SERVERS: tuple[tuple[str, list[str]], ...] = (
    ("gopls", ["gopls", "serve"]),
)

TS_SERVERS: tuple[tuple[str, list[str]], ...] = (
    ("typescript-language-server", ["typescript-language-server", "--stdio"]),
)

RUST_SERVERS: tuple[tuple[str, list[str]], ...] = (
    ("rust-analyzer", ["rust-analyzer"]),
)

_LANG_BY_EXT = {
    ".py": "python",
    ".pyi": "python",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".go": "go",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "typescript",
    ".jsx": "typescript",
    ".rs": "rust",
}

_SEVERITY_NAMES = {
    1: "error",
    2: "warning",
    3: "info",
    4: "hint",
}


def language_for_path(path: str | Path) -> Optional[str]:
    return _LANG_BY_EXT.get(Path(path).suffix.lower())


def find_server_cmd(
    language: str,
    server_overrides: Optional[dict[str, list[str]]] = None,
) -> Optional[list[str]]:
    """Return argv to launch an LSP server for `language`, or None."""
    if server_overrides and language in server_overrides:
        cmd = list(server_overrides[language] or [])
        return cmd if cmd else None
    candidates = (
        PYTHON_SERVERS if language == "python"
        else KOTLIN_SERVERS if language == "kotlin"
        else GO_SERVERS if language == "go"
        else TS_SERVERS if language == "typescript"
        else RUST_SERVERS if language == "rust"
        else ()
    )
    for binary, argv in candidates:
        resolved = shutil.which(binary)
        if resolved:
            return [resolved, *argv[1:]]
    return None


def discover_servers(
    server_overrides: Optional[dict[str, list[str]]] = None,
) -> dict[str, list[str]]:
    """Return installed `{language: argv}` pairs in priority order."""
    found: dict[str, list[str]] = {}
    for lang in ("python", "kotlin", "go", "typescript", "rust"):
        cmd = find_server_cmd(lang, server_overrides=server_overrides)
        if cmd:
            found[lang] = cmd
    return found


def resolve_workspace_path(workspace: str | Path, path: str | Path) -> Optional[Path]:
    """Resolve `path` within `workspace`, returning None if it escapes the jail."""
    try:
        ws = Path(workspace).resolve()
        raw = str(path or "").strip()
        if not raw:
            return None
        p = Path(raw)
        cand = (p if p.is_absolute() else (ws / p)).resolve()
    except (OSError, ValueError):
        return None
    if cand == ws or ws in cand.parents:
        return cand
    return None


def uri_to_relpath(workspace: str | Path, uri: str) -> Optional[str]:
    """Convert a `file://` URI into a repo-relative POSIX path, or None if it
    points outside `workspace`."""
    if not uri or not uri.startswith("file://"):
        return None
    try:
        parsed = urlparse(uri)
        p = Path(unquote(parsed.path)).resolve()
        ws = Path(workspace).resolve()
        if p == ws or ws in p.parents:
            return p.relative_to(ws).as_posix()
    except (OSError, ValueError):
        return None
    return None


def _encode_frame(payload: dict[str, Any]) -> bytes:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
    return header + body


def _read_headers(stream) -> Optional[dict[str, str]]:
    headers: dict[str, str] = {}
    while True:
        line = stream.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            if headers:
                return headers
            continue
        decoded = line.decode("ascii", errors="replace").strip()
        if ":" in decoded:
            k, v = decoded.split(":", 1)
            headers[k.strip().lower()] = v.strip()


def _read_frame(stream) -> Optional[dict[str, Any]]:
    headers = _read_headers(stream)
    if headers is None:
        return None
    try:
        length = int(headers.get("content-length", "0"))
    except ValueError:
        return None
    if length <= 0:
        return None
    buf = b""
    while len(buf) < length:
        chunk = stream.read(length - len(buf))
        if not chunk:
            return None
        buf += chunk
    try:
        obj = json.loads(buf.decode("utf-8", errors="replace"))
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


class LspSession:
    """Single active JSON-RPC 2.0 stdio session for one (workspace, language)."""

    def __init__(self, workspace: Path, language: str, cmd: list[str]):
        self.workspace = workspace.resolve()
        self.language = language
        self.cmd = list(cmd)
        self.last_used = time.monotonic()
        self._closed = False
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._diag_cond = threading.Condition(self._state_lock)
        self._next_id = 0
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self._doc_versions: dict[str, int] = {}
        self._doc_texts: dict[str, str] = {}
        self._diagnostics: dict[str, tuple[int, list[dict[str, Any]]]] = {}
        self._diag_gen = 0
        self._capabilities: dict[str, Any] = {}

        self._proc = subprocess.Popen(
            self.cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(self.workspace),
            start_new_session=True,
        )
        self._reader = threading.Thread(
            target=self._reader_loop, daemon=True,
            name=f"magic-lsp-read-{language}",
        )
        self._stderr_drainer = threading.Thread(
            target=self._drain_stderr, daemon=True,
            name=f"magic-lsp-err-{language}",
        )
        self._reader.start()
        self._stderr_drainer.start()

    @property
    def alive(self) -> bool:
        return (not self._closed) and (self._proc.poll() is None)

    def touch(self) -> None:
        self.last_used = time.monotonic()

    def _drain_stderr(self) -> None:
        try:
            err = self._proc.stderr
            if err is None:
                return
            while not self._closed:
                line = err.readline()
                if not line:
                    break
        except Exception:
            pass

    def _send(self, msg: dict[str, Any]) -> None:
        if self._closed or self._proc.stdin is None:
            raise RuntimeError("LSP session closed")
        frame = _encode_frame(msg)
        with self._write_lock:
            self._proc.stdin.write(frame)
            self._proc.stdin.flush()

    def _handle_server_request(self, msg: dict[str, Any]) -> None:
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        result: Any = None
        if method == "workspace/configuration":
            items = (msg.get("params") or {}).get("items") or []
            result = [{} for _ in items]
        try:
            self._send({"jsonrpc": "2.0", "id": req_id, "result": result})
        except Exception:
            pass

    def _reader_loop(self) -> None:
        out = self._proc.stdout
        if out is None:
            return
        try:
            while not self._closed:
                msg = _read_frame(out)
                if msg is None:
                    break
                if "id" in msg and "method" not in msg:
                    rid = msg["id"]
                    with self._state_lock:
                        waiter = self._pending.pop(rid, None)
                    if waiter is not None:
                        ev, box = waiter
                        box["msg"] = msg
                        ev.set()
                elif "id" in msg and "method" in msg:
                    self._handle_server_request(msg)
                elif msg.get("method") == "textDocument/publishDiagnostics":
                    params = msg.get("params") or {}
                    uri = str(params.get("uri") or "")
                    diags = list(params.get("diagnostics") or [])
                    if uri:
                        with self._diag_cond:
                            self._diag_gen += 1
                            self._diagnostics[uri] = (self._diag_gen, diags)
                            self._diag_cond.notify_all()
        except Exception:
            pass
        finally:
            with self._diag_cond:
                for ev, box in list(self._pending.values()):
                    box.setdefault("msg", {"error": {"message": "LSP stream closed"}})
                    ev.set()
                self._pending.clear()
                self._diag_cond.notify_all()

    def request(self, method: str, params: Any, *, timeout: float = DEFAULT_REQUEST_TIMEOUT_S) -> Any:
        self.touch()
        if not self.alive:
            raise RuntimeError("LSP server is not running")
        ev = threading.Event()
        box: dict[str, Any] = {}
        with self._state_lock:
            self._next_id += 1
            rid = self._next_id
            self._pending[rid] = (ev, box)
        try:
            self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        except Exception:
            with self._state_lock:
                self._pending.pop(rid, None)
            raise
        if not ev.wait(timeout):
            with self._state_lock:
                self._pending.pop(rid, None)
            raise TimeoutError(f"LSP request {method!r} timed out after {timeout:.1f}s")
        self.touch()
        resp = box.get("msg") or {}
        if "error" in resp and resp["error"] is not None:
            err = resp["error"]
            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise RuntimeError(f"LSP error on {method}: {msg}")
        return resp.get("result")

    def notify(self, method: str, params: Any) -> None:
        self.touch()
        if not self.alive:
            return
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def initialize(self, *, timeout: float = DEFAULT_REQUEST_TIMEOUT_S) -> None:
        root_uri = self.workspace.as_uri()
        res = self.request(
            "initialize",
            {
                "processId": os.getpid(),
                "rootUri": root_uri,
                "rootPath": str(self.workspace),
                "workspaceFolders": [{"uri": root_uri, "name": self.workspace.name}],
                "capabilities": {
                    "textDocument": {
                        "synchronization": {"dynamicRegistration": False, "didSave": True},
                        "definition": {"dynamicRegistration": False, "linkSupport": True},
                        "references": {"dynamicRegistration": False},
                        "publishDiagnostics": {"relatedInformation": False},
                    },
                    "workspace": {"workspaceFolders": True},
                },
            },
            timeout=timeout,
        )
        if isinstance(res, dict):
            self._capabilities = res.get("capabilities") or {}
        self.notify("initialized", {})

    def sync_file(self, path: Path, text: Optional[str] = None) -> tuple[str, int]:
        """Ensure `path` is opened/updated in the server; return (uri, prior_diag_gen)."""
        resolved = path.resolve()
        uri = resolved.as_uri()
        content = text if text is not None else resolved.read_text(encoding="utf-8", errors="replace")
        with self._state_lock:
            prior_gen = (self._diagnostics.get(uri) or (0, []))[0]
        prev_ver = self._doc_versions.get(uri)
        if prev_ver is None:
            self._doc_versions[uri] = 1
            self._doc_texts[uri] = content
            self.notify(
                "textDocument/didOpen",
                {
                    "textDocument": {
                        "uri": uri,
                        "languageId": self.language,
                        "version": 1,
                        "text": content,
                    }
                },
            )
        elif self._doc_texts.get(uri) != content:
            ver = prev_ver + 1
            self._doc_versions[uri] = ver
            self._doc_texts[uri] = content
            self.notify(
                "textDocument/didChange",
                {
                    "textDocument": {"uri": uri, "version": ver},
                    "contentChanges": [{"text": content}],
                },
            )
        return uri, prior_gen

    def wait_diagnostics(
        self, uri: str, *, prior_gen: int, wait_s: float = 1.5
    ) -> list[dict[str, Any]]:
        deadline = time.monotonic() + max(0.0, wait_s)
        with self._diag_cond:
            while True:
                cur_gen, diags = self._diagnostics.get(uri, (0, []))
                if cur_gen > prior_gen or not self.alive:
                    return list(diags)
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return list(diags)
                self._diag_cond.wait(timeout=rem)

    def close(self) -> None:
        if self._closed:
            return
        try:
            if self._proc.poll() is None:
                try:
                    self.request("shutdown", None, timeout=0.5)
                except Exception:
                    pass
                try:
                    self.notify("exit", None)
                except Exception:
                    pass
        finally:
            self._closed = True
            for stream in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            if self._proc.poll() is None:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=1.0)
                except Exception:
                    try:
                        self._proc.kill()
                        self._proc.wait(timeout=1.0)
                    except Exception:
                        pass


class LspManager:
    """Lazy, idle-evicting manager of on-demand LSP sessions."""

    def __init__(
        self,
        *,
        idle_ttl_s: float = DEFAULT_IDLE_TTL_S,
        max_sessions: int = DEFAULT_MAX_SESSIONS,
        server_overrides: Optional[dict[str, list[str]]] = None,
    ):
        self.idle_ttl_s = float(idle_ttl_s)
        self.max_sessions = max(1, int(max_sessions))
        self._server_overrides = dict(server_overrides) if server_overrides else None
        self._lock = threading.RLock()
        self._sessions: dict[tuple[str, str], LspSession] = {}
        self._reaper_stop = threading.Event()
        self._reaper_thread: Optional[threading.Thread] = None

    def available_servers(self) -> dict[str, list[str]]:
        return discover_servers(self._server_overrides)

    def has_server_for(self, path: str | Path) -> bool:
        lang = language_for_path(path)
        if not lang:
            return False
        return find_server_cmd(lang, server_overrides=self._server_overrides) is not None

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for s in self._sessions.values() if s.alive)

    def _ensure_reaper(self) -> None:
        if self._reaper_thread is not None and self._reaper_thread.is_alive():
            return
        self._reaper_stop.clear()
        poll_s = min(15.0, max(0.05, self.idle_ttl_s / 2.0))

        def _reap_loop():
            while not self._reaper_stop.wait(poll_s):
                self.evict_idle()
                with self._lock:
                    if not self._sessions:
                        break

        self._reaper_thread = threading.Thread(
            target=_reap_loop, daemon=True, name="magic-lsp-reaper"
        )
        self._reaper_thread.start()

    def evict_idle(self, now: Optional[float] = None) -> int:
        """Terminate and remove sessions idle longer than `idle_ttl_s` (or dead)."""
        cur = float(now if now is not None else time.monotonic())
        to_close: list[LspSession] = []
        with self._lock:
            for key in list(self._sessions.keys()):
                sess = self._sessions[key]
                if (not sess.alive) or ((cur - sess.last_used) >= self.idle_ttl_s):
                    to_close.append(self._sessions.pop(key))
        for sess in to_close:
            sess.close()
        return len(to_close)

    def shutdown(self) -> None:
        """Close all active LSP sessions and stop the reaper thread."""
        self._reaper_stop.set()
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for sess in sessions:
            sess.close()
        t = self._reaper_thread
        if t is not None and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=1.0)

    def _get_session(
        self, workspace: Path, language: str, *, timeout: float = DEFAULT_REQUEST_TIMEOUT_S
    ) -> tuple[Optional[LspSession], Optional[str]]:
        cmd = find_server_cmd(language, server_overrides=self._server_overrides)
        if not cmd:
            return None, f"no LSP server installed for {language}"
        key = (str(workspace.resolve()), language)
        self.evict_idle()
        with self._lock:
            sess = self._sessions.get(key)
            if sess is not None and sess.alive:
                sess.touch()
                return sess, None
            if sess is not None:
                self._sessions.pop(key, None)
                sess.close()
            # Evict LRU session if at capacity
            while len(self._sessions) >= self.max_sessions:
                oldest_k = min(self._sessions, key=lambda k: self._sessions[k].last_used)
                old = self._sessions.pop(oldest_k)
                old.close()
            try:
                sess = LspSession(workspace, language, cmd)
                sess.initialize(timeout=timeout)
            except Exception as e:
                try:
                    sess.close()  # type: ignore[possibly-undefined]
                except Exception:
                    pass
                return None, f"LSP startup failed for {language}: {e}"
            self._sessions[key] = sess
            self._ensure_reaper()
            return sess, None

    def _prepare(
        self,
        workspace: str | Path,
        path: str | Path,
        *,
        timeout: float = DEFAULT_REQUEST_TIMEOUT_S,
    ) -> tuple[Optional[Path], Optional[Path], Optional[LspSession], Optional[str]]:
        ws = Path(workspace).resolve()
        target = resolve_workspace_path(ws, path)
        if target is None:
            return None, None, None, "path escapes the repo root"
        if not target.is_file():
            return None, None, None, f"no such file: {path}"
        lang = language_for_path(target)
        if not lang:
            return None, None, None, f"unsupported file type for LSP: {target.suffix or '(none)'}"
        sess, err = self._get_session(ws, lang, timeout=timeout)
        if sess is None:
            return None, None, None, err or "LSP unavailable"
        return ws, target, sess, None

    def definition(
        self,
        workspace: str | Path,
        path: str | Path,
        line: int,
        character: int,
        *,
        timeout: float = DEFAULT_REQUEST_TIMEOUT_S,
    ) -> dict[str, Any]:
        ws, target, sess, err = self._prepare(workspace, path, timeout=timeout)
        if err or ws is None or target is None or sess is None:
            return {"ok": False, "locations": [], "text": err or "LSP unavailable"}
        uri, _ = sess.sync_file(target)
        pos = {"line": max(0, int(line) - 1), "character": max(0, int(character) - 1)}
        try:
            raw = sess.request(
                "textDocument/definition",
                {"textDocument": {"uri": uri}, "position": pos},
                timeout=timeout,
            )
        except Exception as e:
            return {"ok": False, "locations": [], "text": f"lsp_definition failed: {e}"}

        items = raw if isinstance(raw, list) else ([raw] if isinstance(raw, dict) else [])
        locs: list[dict[str, Any]] = []
        snippets: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            loc_uri = str(item.get("targetUri") or item.get("uri") or "")
            rng = item.get("targetSelectionRange") or item.get("targetRange") or item.get("range") or {}
            rel = uri_to_relpath(ws, loc_uri)
            if not rel:
                continue  # ignore locations outside the workspace jail
            start_ln = int(((rng.get("start") or {}).get("line")) or 0) + 1
            end_ln = int(((rng.get("end") or {}).get("line")) or (start_ln - 1)) + 1
            dest = ws / rel
            snippet_lines: list[str] = []
            try:
                src_lines = dest.read_text(encoding="utf-8", errors="replace").splitlines()
                s_idx = max(1, start_ln - 1)
                e_idx = min(len(src_lines), max(end_ln + 3, start_ln + 5))
                snippet_lines = [f"{ln}: {src_lines[ln - 1]}" for ln in range(s_idx, e_idx + 1)]
            except OSError:
                pass
            locs.append({"path": rel, "start_line": start_ln, "end_line": end_ln})
            header = f"=== {rel} [{start_ln}-{end_ln}] ==="
            snippets.append(header + ("\n" + "\n".join(snippet_lines) if snippet_lines else ""))
            if len(locs) >= 5:
                break

        if not locs:
            return {"ok": True, "locations": [], "text": "(no definition found in workspace)"}
        return {"ok": True, "locations": locs, "text": "\n\n".join(snippets)}

    def references(
        self,
        workspace: str | Path,
        path: str | Path,
        line: int,
        character: int,
        *,
        limit: int = 20,
        include_declaration: bool = True,
        timeout: float = DEFAULT_REQUEST_TIMEOUT_S,
    ) -> dict[str, Any]:
        ws, target, sess, err = self._prepare(workspace, path, timeout=timeout)
        if err or ws is None or target is None or sess is None:
            return {"ok": False, "references": [], "text": err or "LSP unavailable"}
        uri, _ = sess.sync_file(target)
        pos = {"line": max(0, int(line) - 1), "character": max(0, int(character) - 1)}
        try:
            raw = sess.request(
                "textDocument/references",
                {
                    "textDocument": {"uri": uri},
                    "position": pos,
                    "context": {"includeDeclaration": bool(include_declaration)},
                },
                timeout=timeout,
            )
        except Exception as e:
            return {"ok": False, "references": [], "text": f"lsp_references failed: {e}"}

        cap = max(1, min(100, int(limit)))
        items = raw if isinstance(raw, list) else []
        refs: list[dict[str, Any]] = []
        seen: set[tuple[str, int]] = set()
        file_cache: dict[Path, list[str]] = {}
        rows: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            rel = uri_to_relpath(ws, str(item.get("uri") or ""))
            if not rel:
                continue
            rng = item.get("range") or {}
            ln = int(((rng.get("start") or {}).get("line")) or 0) + 1
            col = int(((rng.get("start") or {}).get("character")) or 0) + 1
            if (rel, ln) in seen:
                continue
            seen.add((rel, ln))
            fp = ws / rel
            if fp not in file_cache:
                try:
                    file_cache[fp] = fp.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    file_cache[fp] = []
            lines = file_cache[fp]
            preview = lines[ln - 1].strip()[:120] if 1 <= ln <= len(lines) else ""
            refs.append({"path": rel, "line": ln, "col": col, "preview": preview})
            rows.append(f"{rel}:{ln}: {preview}".rstrip())
            if len(refs) >= cap:
                break

        if not refs:
            return {"ok": True, "references": [], "text": "(no references found in workspace)"}
        return {"ok": True, "references": refs, "text": "\n".join(rows)}

    def diagnostics(
        self,
        workspace: str | Path,
        path: str | Path,
        *,
        text: Optional[str] = None,
        wait_s: float = 1.5,
        timeout: float = DEFAULT_REQUEST_TIMEOUT_S,
    ) -> dict[str, Any]:
        ws, target, sess, err = self._prepare(workspace, path, timeout=timeout)
        if err or ws is None or target is None or sess is None:
            return {"ok": False, "diagnostics": [], "errors": 0, "warnings": 0,
                    "text": err or "LSP unavailable"}
        uri, prior_gen = sess.sync_file(target, text=text)
        raw_diags = sess.wait_diagnostics(uri, prior_gen=prior_gen, wait_s=wait_s)
        if not raw_diags and isinstance(sess._capabilities.get("diagnosticProvider"), dict):
            try:
                pulled = sess.request(
                    "textDocument/diagnostic",
                    {"textDocument": {"uri": uri}},
                    timeout=min(timeout, 3.0),
                )
                if isinstance(pulled, dict):
                    raw_diags = list(pulled.get("items") or [])
            except Exception:
                pass

        rel = target.relative_to(ws).as_posix()
        parsed: list[dict[str, Any]] = []
        n_err = n_warn = 0
        rows: list[str] = []
        for d in raw_diags:
            if not isinstance(d, dict):
                continue
            sev_num = int(d.get("severity") or 1)
            sev = _SEVERITY_NAMES.get(sev_num, "error")
            if sev == "error":
                n_err += 1
            elif sev == "warning":
                n_warn += 1
            rng = d.get("range") or {}
            start = rng.get("start") or {}
            ln = int(start.get("line") or 0) + 1
            col = int(start.get("character") or 0) + 1
            msg = " ".join(str(d.get("message") or "").split())
            parsed.append({"line": ln, "col": col, "severity": sev, "message": msg})
            rows.append(f"{rel}:{ln}:{col}: [{sev}] {msg}")

        text_out = "\n".join(rows[:20]) if rows else f"{rel}: no LSP errors or warnings."
        if len(rows) > 20:
            text_out += f"\n... ({len(rows) - 20} more)"
        return {
            "ok": True,
            "diagnostics": parsed,
            "errors": n_err,
            "warnings": n_warn,
            "text": text_out,
        }

    def post_edit_diagnostics(
        self,
        workspace: str | Path,
        path: str | Path,
        *,
        wait_s: float = 0.6,
    ) -> str:
        """Compact post-edit error/warning summary for `.py` files when an LSP
        server is installed. Returns '' when unavailable, clean, or failing."""
        try:
            if not self.has_server_for(path):
                return ""
            res = self.diagnostics(workspace, path, wait_s=wait_s, timeout=4.0)
            if not res.get("ok"):
                return ""
            items = [d for d in (res.get("diagnostics") or []) if d.get("severity") in ("error", "warning")]
            if not items:
                return ""
            rel = str(path)
            lines = [f"  line {d['line']}:{d['col']} [{d['severity']}] {d['message']}" for d in items[:8]]
            if len(items) > 8:
                lines.append(f"  ... ({len(items) - 8} more)")
            return f"[lsp {rel}]\n" + "\n".join(lines)
        except Exception:
            return ""


_DEFAULT_MANAGER_LOCK = threading.Lock()
_DEFAULT_MANAGER: Optional[LspManager] = None


def get_lsp_manager() -> LspManager:
    global _DEFAULT_MANAGER
    with _DEFAULT_MANAGER_LOCK:
        if _DEFAULT_MANAGER is None:
            _DEFAULT_MANAGER = LspManager()
        return _DEFAULT_MANAGER


def reset_lsp_manager() -> None:
    global _DEFAULT_MANAGER
    with _DEFAULT_MANAGER_LOCK:
        if _DEFAULT_MANAGER is not None:
            _DEFAULT_MANAGER.shutdown()
        _DEFAULT_MANAGER = None


def _atexit_shutdown() -> None:
    try:
        reset_lsp_manager()
    except Exception:
        pass


atexit.register(_atexit_shutdown)
