"""REA on the 31 GiB box: sandbox memory cap that Node/Java survive, per-tool
MCP deadlines that cancel instead of killing the server, and the RAM-aware
REA launch profile (Ghidra/JADX heap, JADX CPUs/timeout, Ghidra checkpoints)."""
from __future__ import annotations

import glob
import json
import os
import resource
import shutil
import stat
import subprocess
import sys
import threading
import time

import pytest

from magic_core import bwrap_sandbox, mcp_bridge, rea_resources
from magic_core.mcp_client import MCPClient

_SERVER = os.path.join(os.path.dirname(__file__), "mcp_echo_server.py")
GIB = 1024 ** 3


def _client(**kw):
    kw.setdefault("timeout", 10)
    return MCPClient(sys.executable, [_SERVER], name="echo", **kw)


# --------------------------------------------------------------- MCP client

def test_timeout_cancels_but_keeps_server_and_drops_late_reply():
    c = _client()
    assert c.start()
    try:
        r = c.call_tool("sleep", {"seconds": 1.5}, timeout=0.3)
        assert r["is_error"] and r.get("timed_out")
        assert "still running" in r["text"]
        assert c.alive and c.timeouts == 1 and c.hung_restarts == 0
        ids = json.loads(c.call_tool("cancelled_ids", {})["text"])
        assert ids, "client must send notifications/cancelled for the abandoned id"
        time.sleep(1.6)   # the late reply to the cancelled id arrives now
        r2 = c.call_tool("echo", {"text": "after"})
        assert r2 == {"text": "echo: after", "is_error": False}
    finally:
        c.stop()


def test_slow_call_does_not_block_other_calls():
    c = _client()
    assert c.start()
    try:
        out = {}
        t = threading.Thread(target=lambda: out.setdefault("slow", c.call_tool("sleep", {"seconds": 1.5})))
        t.start()
        time.sleep(0.2)
        t0 = time.monotonic()
        assert c.call_tool("echo", {"text": "quick"})["text"] == "echo: quick"
        assert time.monotonic() - t0 < 1.0
        t.join(5)
        assert out["slow"]["text"].startswith("slept 1.5")
    finally:
        c.stop()


def test_hung_server_is_stopped_after_failed_ping():
    c = _client(ping_timeout=0.3)
    assert c.start()
    r = c.call_tool("freeze", {"seconds": 30}, timeout=0.3)
    assert r["is_error"]
    assert c.alive is False and c.hung_restarts == 1


def test_per_call_timeout_overrides_default():
    c = _client(timeout=0.3)
    assert c.start()
    try:
        r = c.call_tool("sleep", {"seconds": 0.8}, timeout=5)
        assert r["is_error"] is False and r["text"].startswith("slept")
    finally:
        c.stop()


def test_dead_server_fails_pending_fast():
    c = _client()
    assert c.start()
    c._proc.kill()
    t0 = time.monotonic()
    assert c.call_tool("echo", {"text": "x"})["is_error"]
    assert time.monotonic() - t0 < 2


# ------------------------------------------------------------ RAM profile

def test_profile_tiers():
    assert rea_resources.pick_profile(31 * GIB, 20 * GIB) == "large"
    assert rea_resources.pick_profile(31 * GIB, 8 * GIB) == "large-tight"
    assert rea_resources.pick_profile(int(7.5 * GIB), 5 * GIB) == "small"
    big = rea_resources.profile(31 * GIB, 20 * GIB)
    assert big["ghidra_maxmem"] == "6G" and big["jadx_heap_mib"] == 4096
    assert big["jadx_cpus"] == 4 and big["jadx_timeout_ms"] == 300_000


def test_launch_env_defaults_overrides_and_checkpoint_dir(tmp_path):
    spec = {"name": "rea", "env": {"GHIDRA_INSTALL_DIR": "/opt/g", "REA_JADX_HEAP_MIB": "2048"}}
    env = rea_resources.launch_env(tmp_path, spec, total=31 * GIB, available=20 * GIB)
    assert env["GHIDRA_INSTALL_DIR"] == "/opt/g"
    assert env["REA_JADX_HEAP_MIB"] == "2048"            # explicit spec wins
    assert env["GHIDRA_HEADLESS_MAXMEM"] == "6G"
    assert env["REA_JADX_ACTIVE_PROCESSOR_COUNT"] == "4"
    assert env["REA_JADX_OPERATION_TIMEOUT_MS"] == "300000"
    ck = env["REA_GHIDRA_CHECKPOINT_DIR"]
    assert os.path.isabs(ck) and os.path.isdir(ck)
    assert ck.startswith(str(tmp_path.resolve()))
    assert stat.S_IMODE(os.stat(ck).st_mode) == 0o700
    assert spec["env"] == {"GHIDRA_INSTALL_DIR": "/opt/g", "REA_JADX_HEAP_MIB": "2048"}  # not mutated
    small = rea_resources.launch_env(tmp_path, {"name": "rea"}, total=int(7.5 * GIB), available=5 * GIB)
    assert small["GHIDRA_HEADLESS_MAXMEM"] == "2G"


def test_sandbox_mem_clamped_to_free_ram():
    assert rea_resources.sandbox_mem_mb(total=31 * GIB, available=20 * GIB) == 4096
    assert rea_resources.sandbox_mem_mb(total=31 * GIB, available=5 * GIB) == 2560
    assert rea_resources.sandbox_mem_mb(total=31 * GIB, available=1 * GIB) == rea_resources.SANDBOX_MIN_MB
    assert rea_resources.sandbox_mem_mb({"sandbox_mem_mb": 5000}) == 5000
    assert rea_resources.sandbox_mem_mb({"sandbox_mem_mb": 512}) == rea_resources.SANDBOX_MIN_MB


def test_tool_timeout_tiers():
    spec = {"name": "rea", "timeout": 120, "env": {"REA_JADX_OPERATION_TIMEOUT_MS": "300000"}}
    assert rea_resources.tool_timeout("open_binary", spec) == 600
    assert rea_resources.tool_timeout("mcp_rea_binary_overview", spec) == 600
    assert rea_resources.tool_timeout("decompile_all", spec) == 1800
    assert rea_resources.tool_timeout("inspect_android_class", spec) == 360
    assert rea_resources.tool_timeout("inspect_binary_hardening", spec) == 120
    assert rea_resources.tool_timeout("open_binary", {**spec, "tool_timeouts": {"open_binary": 900}}) == 900
    assert rea_resources.tool_timeout("open_binary", {"name": "fs", "timeout": 30, "args": []}) == 30
    # REA's 330 s Ghidra startup must fit inside the Ghidra tier
    assert rea_resources.GHIDRA_TIMEOUT_S > 330


# ---------------------------------------------------------------- sandbox

def _child_limits(preexec):
    code = ("import resource,json;print(json.dumps([resource.getrlimit(resource.RLIMIT_AS)[0],"
            "resource.getrlimit(resource.RLIMIT_DATA)[0],resource.getrlimit(resource.RLIMIT_NOFILE)[0]]))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         preexec_fn=preexec, timeout=20).stdout
    return json.loads(out)


def test_mcp_limits_never_cap_address_space():
    as_, data, nofile = _child_limits(bwrap_sandbox._mcp_limits(60, 0))
    assert as_ == resource.RLIM_INFINITY and data == resource.RLIM_INFINITY and nofile == 1024
    as_, data, _ = _child_limits(bwrap_sandbox._mcp_limits(60, 2048))
    assert as_ == resource.RLIM_INFINITY and data == 2048 * 1024 * 1024


def _capture_sandbox(monkeypatch, scope_ok):
    monkeypatch.setattr(bwrap_sandbox, "HAVE_BWRAP", True)
    monkeypatch.setattr(bwrap_sandbox, "cgroup_scope_available", lambda: scope_ok)
    cap = {}

    class _Fake:
        def __init__(self, command, args=None, env=None, cwd=None, timeout=20.0, name="",
                     preexec_fn=None, inherit_env=True):
            cap.update(command=command, args=list(args or []), env=env, timeout=timeout)

        def start(self):
            return False

        def stop(self):
            pass

    from magic_core import mcp_client
    monkeypatch.setattr(mcp_client, "MCPClient", _Fake)
    bwrap_sandbox.run_mcp_tool_sandboxed(
        {"name": "rea", "command": "node", "args": ["rea.mjs", "mcp"],
         "env": {"GHIDRA_HEADLESS_MAXMEM": "6G", "REA_GHIDRA_CHECKPOINT_DIR": "/x"}},
        "gdb_console", {}, timeout=60, mem_mb=3072)
    return cap


def test_sandbox_uses_cgroup_scope(monkeypatch):
    cap = _capture_sandbox(monkeypatch, True)
    argv = [cap["command"], *cap["args"]]
    assert argv[0] == "systemd-run" and "MemoryMax=3072M" in argv and "MemorySwapMax=0" in argv
    assert "bwrap" in argv and argv.index("bwrap") > argv.index("--")
    assert "NODE_OPTIONS" in argv and "--max-old-space-size=2304" in argv
    # heap knob forwarded into the sandbox, host checkpoint dir is not
    assert "GHIDRA_HEADLESS_MAXMEM" in argv and "REA_GHIDRA_CHECKPOINT_DIR" not in argv
    assert cap["env"].get("XDG_RUNTIME_DIR")


def test_sandbox_without_scope_runs_bwrap_directly(monkeypatch):
    cap = _capture_sandbox(monkeypatch, False)
    assert cap["command"] == "bwrap"


def _find_node():
    n = shutil.which("node")
    if n:
        return n
    cands = sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin/node")))
    return cands[-1] if cands else None


@pytest.mark.skipif(not bwrap_sandbox.HAVE_BWRAP, reason="needs bwrap")
def test_node_actually_boots_inside_new_sandbox():
    """The regression: under the old 1 GiB RLIMIT_AS Node 26 crashed at startup."""
    node = _find_node()
    if not node:
        pytest.skip("node not installed")
    mem = rea_resources.SANDBOX_MIN_MB
    argv, env = bwrap_sandbox.wrap_bwrap_command([node, "-e", "console.log('booted')"], mem_mb=mem)
    scope = bwrap_sandbox.cgroup_scope_available()
    if scope:
        argv = bwrap_sandbox.memory_scope_prefix(mem) + argv
        env = {**env, "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"}
        if os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
            env["DBUS_SESSION_BUS_ADDRESS"] = os.environ["DBUS_SESSION_BUS_ADDRESS"]
    r = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60,
                       preexec_fn=bwrap_sandbox._mcp_limits(60, 0 if scope else mem))
    assert "booted" in r.stdout, r.stderr[-800:]


# ----------------------------------------------------------------- bridge

def test_bridge_passes_tier_deadline(monkeypatch):
    seen = {}

    class _C:
        timeout = 120.0

        def call_tool(self, name, args, timeout=None):
            seen[name] = timeout
            return {"text": "{}", "is_error": False}

    spec = {"name": "rea", "timeout": 120, "command": "node", "args": ["rea.mjs", "mcp"]}
    for tn in ("open_binary", "inspect_binary_hardening", "decompile_all"):
        mcp_bridge._invoke_mcp_tool(_C(), spec, tn, {"properties": {"path": {}}}, {"path": "/bin/ls"})
    assert seen == {"open_binary": 600, "inspect_binary_hardening": 120, "decompile_all": 1800}


def test_register_all_launches_rea_with_profile(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "mcp_servers.json").write_text(json.dumps([{
        "name": "rea", "command": "node", "args": ["rea.mjs", "mcp"],
        "env": {"GHIDRA_INSTALL_DIR": "/opt/g"}, "timeout": 120}]))
    launched = {}

    class _Fake:
        def __init__(self, command, args=None, env=None, cwd=None, timeout=20.0, name=""):
            launched.update(env=env, timeout=timeout)
            self.alive = True

        def start(self):
            return True

        def list_tools(self):
            return []

        def stop(self):
            pass

    monkeypatch.setattr(mcp_bridge, "MCPClient", _Fake)
    monkeypatch.setattr(mcp_bridge, "_CLIENTS", {})
    monkeypatch.setattr(mcp_bridge, "_SPECS", {})
    from magic_core import tools as tools_mod
    mcp_bridge.register_all(str(tmp_path), registry=tools_mod.ToolRegistry())
    env = launched["env"]
    assert env["GHIDRA_INSTALL_DIR"] == "/opt/g"
    for k in ("GHIDRA_HEADLESS_MAXMEM", "REA_JADX_HEAP_MIB", "REA_JADX_ACTIVE_PROCESSOR_COUNT",
              "REA_JADX_OPERATION_TIMEOUT_MS", "REA_GHIDRA_CHECKPOINT_DIR"):
        assert env.get(k), k
    assert mcp_bridge._SPECS["rea"]["env"] is env   # sandbox sees the same profile
    assert launched["timeout"] == 120
