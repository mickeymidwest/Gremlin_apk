"""Offline tests for on-demand JSON-RPC stdio LSP client + ShellToolHost integration."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import psutil
import pytest

from magic_core import lsp_client
from magic_core.magic.battle import run_battle
from magic_core.magic.model import ScriptedModel
from magic_core.magic.toolhost import ShellToolHost, ToolCall
from magic_core.magic.types import Task

_MOCK_SERVER_CODE = r'''
import json
import sys
from pathlib import Path
from urllib.parse import urlparse, unquote

def read_msg():
    headers = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            if headers:
                break
            continue
        s = line.decode("ascii", errors="replace").strip()
        if ":" in s:
            k, v = s.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    n = int(headers.get("content-length", "0"))
    if n <= 0:
        return None
    body = sys.stdin.buffer.read(n)
    return json.loads(body.decode("utf-8"))

def send_msg(obj):
    data = json.dumps(obj).encode("utf-8")
    sys.stdout.buffer.write(f"Content-Length: {len(data)}\r\n\r\n".encode("ascii") + data)
    sys.stdout.buffer.flush()

root_uri = ""
docs = {}
received_positions = []

while True:
    msg = read_msg()
    if msg is None:
        break
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        root_uri = params.get("rootUri", "")
        send_msg({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "capabilities": {
                    "textDocumentSync": 1,
                    "definitionProvider": True,
                    "referencesProvider": True,
                }
            },
        })
    elif method == "textDocument/didOpen":
        td = params["textDocument"]
        docs[td["uri"]] = td["text"]
        diags = []
        for idx, ln in enumerate(td["text"].splitlines()):
            if "BAD_SYMBOL" in ln:
                col = ln.index("BAD_SYMBOL")
                diags.append({
                    "range": {"start": {"line": idx, "character": col}, "end": {"line": idx, "character": col + 10}},
                    "severity": 1,
                    "message": "Undefined name BAD_SYMBOL",
                })
        send_msg({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics", "params": {"uri": td["uri"], "diagnostics": diags}})
    elif method == "textDocument/didChange":
        uri = params["textDocument"]["uri"]
        text = params["contentChanges"][-1]["text"]
        docs[uri] = text
        diags = []
        for idx, ln in enumerate(text.splitlines()):
            if "BAD_SYMBOL" in ln:
                col = ln.index("BAD_SYMBOL")
                diags.append({
                    "range": {"start": {"line": idx, "character": col}, "end": {"line": idx, "character": col + 10}},
                    "severity": 2,
                    "message": "Suspicious BAD_SYMBOL",
                })
        send_msg({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics", "params": {"uri": uri, "diagnostics": diags}})
    elif method == "textDocument/definition":
        pos = params["position"]
        received_positions.append(("def", pos))
        # Also include one escaped outside-workspace URI to verify jail filtering
        escaped_uri = Path("/etc/passwd").resolve().as_uri()
        ws = Path(unquote(urlparse(root_uri).path))
        mod_uri = (ws / "mod.py").resolve().as_uri()
        send_msg({
            "jsonrpc": "2.0",
            "id": rid,
            "result": [
                {"uri": escaped_uri, "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}}},
                {"uri": mod_uri, "range": {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 10}}},
            ],
        })
    elif method == "textDocument/references":
        pos = params["position"]
        received_positions.append(("refs", pos))
        ws = Path(unquote(urlparse(root_uri).path))
        app_uri = (ws / "app.py").resolve().as_uri()
        mod_uri = (ws / "mod.py").resolve().as_uri()
        # Echo back the exact 0-indexed line & character received in a comment-like preview test, plus refs
        send_msg({
            "jsonrpc": "2.0",
            "id": rid,
            "result": [
                {"uri": mod_uri, "range": {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 10}}},
                {"uri": app_uri, "range": {"start": {"line": pos["line"], "character": pos["character"]}, "end": {"line": pos["line"], "character": pos["character"] + 3}}},
            ],
        })
    elif method == "shutdown":
        send_msg({"jsonrpc": "2.0", "id": rid, "result": None})
    elif method == "exit":
        break
'''


def _write_mock_workspace(tmp_path: Path) -> tuple[Path, list[str]]:
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "mod.py").write_text("# module\ndef helper(x):\n    return x + 1\n", encoding="utf-8")
    (ws / "app.py").write_text("from mod import helper\n\nval = helper(41)\n", encoding="utf-8")
    srv = tmp_path / "mock_lsp.py"
    srv.write_text(_MOCK_SERVER_CODE, encoding="utf-8")
    return ws, [sys.executable, str(srv)]


def test_lsp_lazy_startup_handshake_def_refs_and_diagnostics(tmp_path):
    ws, cmd = _write_mock_workspace(tmp_path)
    mgr = lsp_client.LspManager(idle_ttl_s=60.0, server_overrides={"python": cmd})
    try:
        # Lazy: nothing spawned before the first LSP call
        assert mgr.active_count() == 0

        # 1-indexed (line=3, char=7) -> 0-indexed (line=2, char=6)
        d_res = mgr.definition(ws, "app.py", 3, 7)
        assert mgr.active_count() == 1
        assert d_res["ok"] is True
        assert d_res["locations"] == [{"path": "mod.py", "start_line": 2, "end_line": 2}]
        assert "def helper(x):" in d_res["text"]
        # Escaped /etc/passwd location from server was filtered out by workspace jail
        assert "passwd" not in d_res["text"]

        # References map 1-indexed -> 0-indexed and return compact path:line: preview
        r_res = mgr.references(ws, "app.py", 3, 7, limit=1)
        assert r_res["ok"] is True
        assert len(r_res["references"]) == 1
        assert "mod.py:2: def helper(x):" in r_res["text"]

        r_res_all = mgr.references(ws, "app.py", 3, 7, limit=20)
        assert len(r_res_all["references"]) == 2
        assert "app.py:3: val = helper(41)" in r_res_all["text"]

        # Diagnostics sync didOpen + didChange
        (ws / "bad.py").write_text("x = BAD_SYMBOL\n", encoding="utf-8")
        diag1 = mgr.diagnostics(ws, "bad.py", wait_s=2.0)
        assert diag1["ok"] is True
        assert diag1["errors"] == 1
        assert "bad.py:1:5: [error] Undefined name BAD_SYMBOL" in diag1["text"]

        # Update file -> didChange triggers updated diagnostics
        (ws / "bad.py").write_text("y = 1\nz = BAD_SYMBOL\n", encoding="utf-8")
        diag2 = mgr.diagnostics(ws, "bad.py", wait_s=2.0)
        assert diag2["warnings"] == 1
        assert "bad.py:2:5: [warning] Suspicious BAD_SYMBOL" in diag2["text"]
    finally:
        mgr.shutdown()


def test_lsp_workspace_path_jail_rejects_outside_paths(tmp_path):
    ws, cmd = _write_mock_workspace(tmp_path)
    outside = tmp_path / "secret.py"
    outside.write_text("SECRET = 1\n", encoding="utf-8")

    mgr = lsp_client.LspManager(idle_ttl_s=60.0, server_overrides={"python": cmd})
    try:
        for bad in ("../secret.py", str(outside)):
            r1 = mgr.definition(ws, bad, 1, 1)
            r2 = mgr.references(ws, bad, 1, 1)
            r3 = mgr.diagnostics(ws, bad)
            assert r1["ok"] is False and "escapes" in r1["text"]
            assert r2["ok"] is False and "escapes" in r2["text"]
            assert r3["ok"] is False and "escapes" in r3["text"]
        # Rejecting bad paths must NOT even spawn a server
        assert mgr.active_count() == 0
    finally:
        mgr.shutdown()


def test_lsp_idle_timeout_terminates_subprocess(tmp_path):
    ws, cmd = _write_mock_workspace(tmp_path)
    mgr = lsp_client.LspManager(idle_ttl_s=0.25, server_overrides={"python": cmd})
    try:
        res = mgr.definition(ws, "app.py", 3, 7)
        assert res["ok"] is True
        assert mgr.active_count() == 1
        sess = next(iter(mgr._sessions.values()))
        pid = sess._proc.pid
        assert psutil.pid_exists(pid)

        # Wait past idle_ttl_s so the background reaper evicts and terminates the server
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and (mgr.active_count() > 0 or sess._proc.poll() is None):
            time.sleep(0.05)
        assert mgr.active_count() == 0
        assert sess._proc.poll() is not None
    finally:
        mgr.shutdown()


def test_lsp_graceful_fallback_when_no_binary_on_path(tmp_path, monkeypatch):
    ws, _ = _write_mock_workspace(tmp_path)
    monkeypatch.setattr(lsp_client.shutil, "which", lambda _name: None)
    mgr = lsp_client.LspManager()
    assert mgr.available_servers() == {}
    assert mgr.has_server_for("app.py") is False
    d_res = mgr.definition(ws, "app.py", 1, 1)
    assert d_res["ok"] is False and "no LSP server" in d_res["text"]
    assert mgr.post_edit_diagnostics(ws, "app.py") == ""


def test_toolhost_explore_phase_gate_and_post_edit_diagnostics(tmp_path, monkeypatch):
    ws, cmd = _write_mock_workspace(tmp_path)
    mgr = lsp_client.LspManager(idle_ttl_s=30.0, server_overrides={"python": cmd})
    monkeypatch.setattr(lsp_client, "get_lsp_manager", lambda: mgr)
    try:
        # 1. All 3 LSP tools are in EXPLORE_TOOLS
        for name in ("lsp_definition", "lsp_references", "lsp_diagnostics"):
            assert name in ShellToolHost.EXPLORE_TOOLS

        # 2. Calling lsp_definition in phase-gated battle unlocks write_file / edit_file
        model = ScriptedModel([
            'ACTION: lsp_definition\n```json\n{"path": "app.py", "line": 3, "character": 7}\n```',
            'ACTION: edit_file\n```json\n{"path": "app.py", "search": "val = helper(41)", "replace": "val = BAD_SYMBOL"}\n```',
            "DONE\nchecked definition and edited",
        ])
        tr = run_battle(
            Task(id="lsp", prompt="update app.py", verify_cmd="true"),
            str(ws), model, skills=[], facts=[], step_budget=6, plan=False, phase_gate=True,
        )
        tool_steps = [s for s in tr.steps if s.kind == "tool"]
        assert [s.tool_name for s in tool_steps[:2]] == ["lsp_definition", "edit_file"]
        assert "def helper(x):" in tool_steps[0].tool_result
        # Post-edit LSP diagnostics surfaced immediately on edit_file
        assert "[lsp app.py]" in tool_steps[1].tool_result
        assert "BAD_SYMBOL" in tool_steps[1].tool_result

        # 3. Toolhost path jail rejects out-of-repo lsp_diagnostics
        host = ShellToolHost(ws, allowed=ShellToolHost.EXPLORE_TOOLS)
        bad = host.run(ToolCall("lsp_diagnostics", {"path": "../outside.py"}))
        assert not bad.ok and "escapes" in bad.output
    finally:
        mgr.shutdown()
