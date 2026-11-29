"""Minimal MCP (Model Context Protocol) stdio client -- the ecosystem bridge
Goose and OpenCode have. It launches an MCP server as a subprocess and speaks
newline-delimited JSON-RPC 2.0 over its stdin/stdout: initialize handshake,
tools/list, tools/call. That lets Magic plug in any stdio MCP server (filesystem,
github, sqlite, ...) and expose its tools alongside the native ones.

Synchronous API, multiplexed pipe: ONE persistent reader thread owns stdout and
routes each response to its waiter by JSON-RPC id (notifications, log lines and
late responses to abandoned ids are dropped). So:

  * a slow call no longer blocks every other call on the same server -- writes
    are serialized, waits are not;
  * a call that overruns its deadline does NOT kill the server (the old client
    had to terminate it, because an abandoned readline() thread could steal the
    next response). It sends `notifications/cancelled` for that id, then pings:
    a server that answers stays up with all its sessions (REA's open Ghidra /
    JADX projects survive one slow decompile); only a server that can't even
    answer a ping is treated as hung and stopped.

Every method fails safe (returns an error dict / [], never raises past start()),
because a flaky extension must never take down the chat.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
from typing import Optional

PROTOCOL_VERSION = "2024-11-05"
PING_TIMEOUT_S = 10.0


class MCPClient:
    def __init__(self, command: str, args: Optional[list] = None,
                 env: Optional[dict] = None, cwd: Optional[str] = None,
                 timeout: float = 20.0, name: str = "",
                 preexec_fn=None, inherit_env: bool = True,
                 ping_timeout: float = PING_TIMEOUT_S):
        self.command = command
        self.args = list(args or [])
        self.env = env
        self.cwd = cwd
        self.timeout = timeout
        self.ping_timeout = ping_timeout
        self.name = name or command
        self._preexec_fn = preexec_fn
        self._inherit_env = inherit_env
        self._proc: Optional[subprocess.Popen] = None
        self._id = 0
        self._id_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._pending: dict[int, list] = {}   # id -> [threading.Event, response|None]
        self._pending_lock = threading.Lock()
        self._reader: Optional[threading.Thread] = None
        self.server_info: dict = {}
        self.timeouts = 0          # calls that overran their deadline (server kept)
        self.hung_restarts = 0     # times a timeout + failed ping stopped the server

    # --- lifecycle -----------------------------------------------------------
    def start(self) -> bool:
        """Launch the server and run the initialize handshake. Returns True on
        success; on any failure the client is left stopped and returns False."""
        full_env = dict(os.environ) if self._inherit_env else {}
        if self.env:
            full_env.update(self.env)
        try:
            self._proc = subprocess.Popen(
                [self.command, *self.args],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, bufsize=1, env=full_env, cwd=self.cwd,
                preexec_fn=self._preexec_fn)
        except (OSError, ValueError):
            self._proc = None
            return False
        self._reader = threading.Thread(target=self._read_loop, args=(self._proc,),
                                        name=f"mcp-reader-{self.name}", daemon=True)
        self._reader.start()
        resp = self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "magic-magic", "version": "1"},
        }, probe_on_timeout=False)
        if resp is None or "error" in resp:
            self.stop()
            return False
        self.server_info = (resp.get("result") or {}).get("serverInfo", {})
        # the spec requires an 'initialized' notification after a good handshake
        self._notify("notifications/initialized", {})
        return True

    def stop(self) -> None:
        p, self._proc = self._proc, None
        if p is None:
            return
        try:
            p.stdin and p.stdin.close()
        except Exception:
            pass
        try:
            p.terminate()
            p.wait(timeout=3)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        self._fail_all_pending()

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    # --- MCP calls -----------------------------------------------------------
    def list_tools(self) -> list:
        """[{name, description, inputSchema}, ...]; [] on any problem."""
        resp = self._request("tools/list", {})
        if not resp or "error" in resp:
            return []
        return (resp.get("result") or {}).get("tools", []) or []

    def call_tool(self, name: str, arguments: dict, *, timeout: Optional[float] = None) -> dict:
        """Invoke a tool. Returns {text, is_error}. Flattens MCP's content
        blocks to text, which is what a text-only pilot can actually use.
        `timeout` overrides the client default for this one call."""
        eff = float(timeout) if timeout else float(self.timeout)
        resp = self._request("tools/call", {"name": name, "arguments": arguments or {}},
                             timeout=eff)
        if resp is None:
            if self.alive:
                return {"text": (f"MCP server {self.name}: `{name}` did not finish within "
                                 f"{int(eff)}s and was cancelled (the server is still running)"),
                        "is_error": True, "timed_out": True}
            return {"text": f"MCP server {self.name} did not respond", "is_error": True}
        if "error" in resp:
            return {"text": str(resp["error"].get("message", resp["error"])), "is_error": True}
        result = resp.get("result") or {}
        parts = []
        for block in result.get("content", []) or []:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
            elif isinstance(block, dict):
                parts.append(json.dumps(block)[:500])
        return {"text": "\n".join(parts).strip() or "(no content)",
                "is_error": bool(result.get("isError", False))}

    def ping(self, timeout: Optional[float] = None) -> bool:
        """True if the server answers anything (a result OR an error -- a
        server without `ping` still proves it is reading its stdin)."""
        return self._request("ping", {}, timeout=timeout or self.ping_timeout,
                             probe_on_timeout=False) is not None

    # --- JSON-RPC framing ----------------------------------------------------
    def _next_id(self) -> int:
        with self._id_lock:
            self._id += 1
            return self._id

    def _write(self, msg: dict) -> bool:
        p = self._proc
        if p is None or p.poll() is not None:
            return False
        try:
            with self._write_lock:
                p.stdin.write(json.dumps(msg) + "\n")
                p.stdin.flush()
            return True
        except (OSError, ValueError, AttributeError):
            return False

    def _notify(self, method: str, params: dict) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def _read_loop(self, proc: subprocess.Popen) -> None:
        """Sole owner of the server's stdout: route responses by id."""
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue   # a log line that wasn't JSON -- skip it
                if not isinstance(obj, dict) or "id" not in obj or "method" in obj:
                    continue   # notification or server->client request
                with self._pending_lock:
                    slot = self._pending.get(obj.get("id"))
                if slot is not None:   # else: late reply to a cancelled id -- drop
                    slot[1] = obj
                    slot[0].set()
        except (OSError, ValueError):
            pass
        finally:
            if proc is self._proc or self._proc is None:
                self._fail_all_pending()

    def _fail_all_pending(self) -> None:
        with self._pending_lock:
            slots = list(self._pending.values())
        for slot in slots:
            slot[0].set()   # response stays None -> caller sees a failure

    def _request(self, method: str, params: dict, *, timeout: Optional[float] = None,
                 probe_on_timeout: bool = True) -> Optional[dict]:
        """Send a request and wait for the matching-id response. None on
        failure or timeout. On timeout the request is cancelled and the server
        pinged; it is stopped only if the ping also fails (hung)."""
        if not self.alive:
            return None
        rid = self._next_id()
        slot = [threading.Event(), None]
        with self._pending_lock:
            self._pending[rid] = slot
        try:
            if not self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}):
                return None
            slot[0].wait(timeout=float(timeout if timeout is not None else self.timeout))
        finally:
            with self._pending_lock:
                self._pending.pop(rid, None)
        if slot[1] is not None:
            return slot[1]
        if not self.alive:
            return None
        # timed out on a live server
        self.timeouts += 1
        self._notify("notifications/cancelled", {"requestId": rid, "reason": "client timeout"})
        if probe_on_timeout and not self.ping():
            self.hung_restarts += 1
            self.stop()
        return None
