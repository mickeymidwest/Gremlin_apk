"""Real isolation for running model-FORGED tools.

The old "sandbox" only set cwd + a minimal PATH and passed the server's full
os.environ (leaking API keys/tokens) while running on the host filesystem
(Gemini retro-review 2026-11-13). This replaces it with:

  * bubblewrap (bwrap) namespaces: NO network (--unshare-net), read-only /usr
    /bin /lib, a tmpfs workspace, the tool's own dir bound read-only at /work;
  * a SCRUBBED env (--clearenv, only PATH/HOME/LANG) -- no secrets reach the
    tool;
  * hard resource caps via setrlimit in a preexec: RLIMIT_AS (memory),
    RLIMIT_CPU, RLIMIT_FSIZE, RLIMIT_NOFILE -- so a forged tool can't exhaust
    the box's RAM (Mickey's "sandbox the RAM-critical area for memory control").
    Written for the old 7.5GB box; the 512MB per-tool cap stays on the
    31GiB box on purpose -- a forged tool never needs more, and the resident
    MoE experts + Hive own the rest.

Sandboxed REA MCP tools (run_mcp_tool_sandboxed) are different: Node 26 and
Java reserve far more ADDRESS SPACE than they use (V8 cage, JVM compressed
class space), so an RLIMIT_AS cap of 1 GiB killed them at startup -- every
target-executing REA tool was dead. They get a real memory cap instead: a
cgroup `MemoryMax` scope (systemd-run --user --scope) sized by
rea_resources.sandbox_mem_mb(), falling back to RLIMIT_DATA (counts heap /
private writable memory, not reservations) when no user systemd is reachable.

Falls back to a scrubbed-env + rlimits run (no bwrap) if bwrap is unavailable,
so it degrades to at least as safe as the old path, never worse. Never raises.
"""
from __future__ import annotations

import os
import resource
import shutil
import subprocess
from typing import Tuple

HAVE_BWRAP = shutil.which("bwrap") is not None


def _limits(mem_mb: int, cpu_s: int):
    def _apply():
        try:
            b = int(mem_mb) * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (b, b))
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_s, cpu_s + 2))
            resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024 * 1024, 16 * 1024 * 1024))
            resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
            os.setsid()
        except Exception:
            pass
    return _apply


def _mcp_limits(cpu_s: int, data_mb: int = 0):
    """preexec for a sandboxed MCP server: CPU / file-size / fd caps, and --
    only when no cgroup scope is available -- an RLIMIT_DATA memory cap.
    Deliberately NO RLIMIT_AS (see module doc)."""
    def _apply():
        try:
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_s, cpu_s + 2))
            resource.setrlimit(resource.RLIMIT_FSIZE, (256 * 1024 * 1024, 256 * 1024 * 1024))
            resource.setrlimit(resource.RLIMIT_NOFILE, (1024, 1024))
            if data_mb > 0:
                b = int(data_mb) * 1024 * 1024
                resource.setrlimit(resource.RLIMIT_DATA, (b, b))
            os.setsid()
        except Exception:
            pass
    return _apply


_SCOPE_OK: "bool | None" = None


def cgroup_scope_available() -> bool:
    """True if `systemd-run --user --scope` can place a process in a
    memory-capped transient scope (probed once)."""
    global _SCOPE_OK
    if _SCOPE_OK is None:
        ok = False
        if shutil.which("systemd-run"):
            try:
                ok = subprocess.run(
                    ["systemd-run", "--user", "--scope", "-q", "--collect",
                     "-p", "MemoryMax=64M", "true"],
                    stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
                ).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                ok = False
        _SCOPE_OK = ok
    return _SCOPE_OK


def memory_scope_prefix(mem_mb: int) -> list:
    """argv prefix running a command inside a transient cgroup scope with a
    hard memory cap and no swap escape. systemd-run --scope execs the command
    in place, so its stdin/stdout pipes are the caller's."""
    return ["systemd-run", "--user", "--scope", "-q", "--collect",
            "-p", f"MemoryMax={int(mem_mb)}M", "-p", "MemorySwapMax=0", "--"]


_SCRUBBED_ENV = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "LANG": "C.UTF-8",
                 "PYTHONIOENCODING": "utf-8"}


def _bwrap_prefix(workdir: str) -> list:
    cmd = [
        "bwrap",
        "--clearenv",
        "--setenv", "PATH", "/usr/bin:/bin",
        "--setenv", "HOME", "/tmp",
        "--setenv", "LANG", "C.UTF-8",
        "--unshare-net", "--unshare-ipc", "--unshare-pid", "--unshare-uts",
        "--die-with-parent", "--new-session",
        "--proc", "/proc", "--dev", "/dev",
        "--tmpfs", "/tmp", "--chdir", "/tmp",
        "--ro-bind", "/usr", "/usr",
        "--ro-bind", "/bin", "/bin",
        "--ro-bind", "/lib", "/lib",
    ]
    for d in ("/lib64", "/sbin", "/etc/alternatives", "/etc/ld.so.cache",
              "/usr/lib", "/opt"):
        if os.path.exists(d):
            cmd += ["--ro-bind", d, d]
    cmd += ["--ro-bind", workdir, "/work"]
    return cmd


def run_python_tool(script_path: str, stdin_data: str = "", *,
                    timeout: int = 30, mem_mb: int = 512) -> Tuple[int, str, str]:
    """Run a forged python tool fully isolated. Returns (returncode, stdout,
    stderr). returncode 124 = timeout, 137 = killed (likely OOM/CPU cap)."""
    script_path = os.path.abspath(script_path)
    workdir = os.path.dirname(script_path)
    base = os.path.basename(script_path)
    if HAVE_BWRAP:
        argv = _bwrap_prefix(workdir) + ["/usr/bin/python3", "-I", "-S",
                                         "/work/" + base]
    else:
        argv = ["python3", "-I", script_path]
    try:
        p = subprocess.run(
            argv, input=stdin_data, text=True, capture_output=True,
            timeout=timeout, env=dict(_SCRUBBED_ENV),
            preexec_fn=_limits(mem_mb, timeout))
        return p.returncode, (p.stdout or ""), (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "", "sandbox timeout"
    except Exception as e:  # noqa
        return 1, "", f"sandbox error: {type(e).__name__}: {e}"


# REA tools audited with `executesForeignCode: true` in REA's contracts:
# they launch, attach to, or drive an analysis target (PTY, debugger, Frida,
# Rizin, Cutter, Electron/browser scenario, build computer). Static analysis
# tools never execute the target and run unsandboxed; dynamic/execution tools
# MUST run inside the bubblewrap sandbox so an untrusted binary cannot harm the
# host filesystem, network, or environment.
REA_DYNAMIC_EXEC_TOOLS: frozenset[str] = frozenset({
    "capture_process_scenario",
    "capture_browser_scenario",
    "capture_electron_scenario",
    "capture_native_ui_scenario",
    "observe_native_calls",
    "gdb_console",
    "close_gdb_session",
    "start_rizin_debug_session",
    "rizin_debug_command",
    "close_rizin_debug_session",
    "execute_rizin_command",
    "instrument_with_frida",
    "load_frida_script",
    "resume_frida_session",
    "close_frida_session",
    "cutter_command",
    "start_build_computer",
    "act_on_build_computer",
    "start_build_capture",
    "export_build_environment",
    "check_build_task",
    "measure_build_task",
})

_NON_EXEC_DESTRUCTIVE_TOOLS: frozenset[str] = frozenset({
    "open_binary",
    "close_binary",
    "export_evidence_bundle",
    "reset_investigation",
    "update_analysis_settings",
})


def is_dynamic_exec_tool(tool: "dict | str") -> bool:
    """Return True if an MCP tool executes or drives a target binary/app."""
    if isinstance(tool, str):
        name = tool.removeprefix("mcp_rea_")
        return name in REA_DYNAMIC_EXEC_TOOLS
    name = str(tool.get("name") or "").removeprefix("mcp_rea_")
    if name in REA_DYNAMIC_EXEC_TOOLS:
        return True
    annotations = tool.get("annotations") or {}
    if annotations.get("destructiveHint") and name not in _NON_EXEC_DESTRUCTIVE_TOOLS:
        return True
    return False


# Launch knobs forwarded into the sandbox. REA_GHIDRA_CHECKPOINT_DIR is NOT:
# the sandbox has no writable bind for it, and a target-executing session must
# never write into the host's persistent Ghidra checkpoints.
_SANDBOX_ENV_KEYS = (
    "PATH", "REA_JADX_MCP_JAR", "REA_WABT_BIN_DIRECTORY", "GHIDRA_INSTALL_DIR", "JAVA_HOME",
    "GHIDRA_HEADLESS_MAXMEM", "REA_JADX_HEAP_MIB", "REA_JADX_ACTIVE_PROCESSOR_COUNT",
    "REA_JADX_OPERATION_TIMEOUT_MS", "REA_RIZIN_COMMAND", "REA_TSHARK_COMMAND", "REA_BINWALK_COMMAND",
)


def wrap_bwrap_command(
    argv: list[str],
    *,
    ro_binds: list[str] | None = None,
    env: dict[str, str] | None = None,
    mem_mb: int = 1024,
    require_bwrap: bool = False,
) -> tuple[list[str], dict[str, str]]:
    """Wrap an arbitrary command argv in bubblewrap isolation (--unshare-net,
    --clearenv, read-only host mounts, tmpfs /tmp) for dynamic target execution.
    Raises RuntimeError when require_bwrap=True and bwrap is unavailable."""
    safe_env = dict(_SCRUBBED_ENV)
    if env:
        for k in _SANDBOX_ENV_KEYS:
            if k in env and env[k]:
                safe_env[k] = str(env[k])
    # V8 heap below the cgroup cap so Node fails with a clean OOM error
    # before the kernel OOM-kills the whole scope.
    safe_env["NODE_OPTIONS"] = f"--max-old-space-size={max(512, int(mem_mb) * 3 // 4)}"

    if not HAVE_BWRAP:
        if require_bwrap:
            raise RuntimeError("bubblewrap (bwrap) is not installed; refusing unsandboxed execution")
        return list(argv), safe_env

    cmd = [
        "bwrap",
        "--clearenv",
        "--setenv", "HOME", "/tmp",
        "--setenv", "LANG", "C.UTF-8",
        "--setenv", "NODE_OPTIONS", safe_env["NODE_OPTIONS"],
    ]
    for k, v in safe_env.items():
        if k not in ("HOME", "LANG", "NODE_OPTIONS"):
            cmd += ["--setenv", k, v]
    cmd += [
        "--unshare-net", "--unshare-ipc", "--unshare-pid", "--unshare-uts",
        "--die-with-parent", "--new-session",
        "--proc", "/proc", "--dev", "/dev",
        "--tmpfs", "/tmp", "--chdir", "/tmp",
        "--ro-bind", "/usr", "/usr",
        "--ro-bind", "/bin", "/bin",
        "--ro-bind", "/lib", "/lib",
    ]
    seen_binds = {"/usr", "/bin", "/lib", "/tmp", "/proc", "/dev"}
    extra_dirs = [
        "/lib64", "/sbin", "/etc/alternatives", "/etc/ld.so.cache",
        "/usr/lib", "/opt",
        os.path.expanduser("~/.nvm"),
        os.path.expanduser("~/.local/bin"),
    ]
    for b in (ro_binds or []):
        if b:
            extra_dirs.append(os.path.abspath(os.path.expanduser(str(b))))
    for d in extra_dirs:
        if d and d not in seen_binds and os.path.exists(d):
            seen_binds.add(d)
            cmd += ["--ro-bind", d, d]
    cmd += list(argv)
    return cmd, safe_env


def _extract_target_binds(arguments: dict) -> list[str]:
    """Find existing local file/directory paths in tool arguments so they can be
    read-only bound into the bwrap container when inspecting/running a target.
    Files are bound individually (never mounting the whole parent directory)."""
    binds: list[str] = []
    if not isinstance(arguments, dict):
        return binds
    for val in arguments.values():
        candidates = [val] if isinstance(val, str) else (val if isinstance(val, list) else [])
        for item in candidates:
            if not isinstance(item, str) or not item.strip():
                continue
            p = os.path.abspath(os.path.expanduser(item.strip()))
            if os.path.isdir(p) or os.path.isfile(p):
                binds.append(p)
    return binds


def run_mcp_tool_sandboxed(
    spec: dict,
    tool_name: str,
    arguments: dict,
    *,
    timeout: float = 60.0,
    mem_mb: "int | None" = None,
) -> dict:
    """Execute a dynamic/target-executing MCP tool inside an isolated bubblewrap
    sandbox so reverse-engineering an untrusted binary cannot touch the host
    filesystem, network, or secrets. Fails closed if bwrap is unavailable.
    Memory is capped by a cgroup scope (RLIMIT_DATA fallback), sized from the
    host's free RAM unless `mem_mb` is given."""
    from . import mcp_client as _mc, rea_resources
    MCPClient = _mc.MCPClient
    if mem_mb is None:
        mem_mb = rea_resources.sandbox_mem_mb(spec)

    if not HAVE_BWRAP:
        return {
            "text": "MCP sandbox error: bubblewrap (bwrap) is unavailable; refusing to execute dynamic tool unsandboxed",
            "is_error": True,
        }

    command = str(spec.get("command") or "")
    args = [str(a) for a in (spec.get("args") or [])]
    if not command:
        return {"text": "MCP sandbox error: missing command", "is_error": True}

    ro_binds = _extract_target_binds(arguments or {})
    wrapped_argv, safe_env = wrap_bwrap_command(
        [command, *args],
        ro_binds=ro_binds,
        env=spec.get("env"),
        mem_mb=mem_mb,
        require_bwrap=True,
    )
    use_scope = cgroup_scope_available()
    if use_scope:
        wrapped_argv = memory_scope_prefix(mem_mb) + wrapped_argv
        # systemd-run reaches the user manager over its runtime dir
        rt = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        safe_env = {**safe_env, "XDG_RUNTIME_DIR": rt}
        dbus = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
        if dbus:
            safe_env["DBUS_SESSION_BUS_ADDRESS"] = dbus
    # CPU seconds are summed across threads: a JVM/Node tool on 4 cores burns
    # them ~4x faster than wall time.
    cpu_s = max(10, int(timeout)) * 4
    client = MCPClient(
        wrapped_argv[0],
        wrapped_argv[1:],
        env=safe_env,
        cwd="/tmp",
        timeout=timeout,
        name=f"{spec.get('name', 'mcp')}-sandbox",
        preexec_fn=_mcp_limits(cpu_s, 0 if use_scope else mem_mb),
        inherit_env=False,
    )
    if not client.start():
        return {
            "text": f"Sandboxed MCP server {spec.get('name', 'mcp')} failed to start",
            "is_error": True,
        }
    try:
        return client.call_tool(tool_name, arguments or {})
    finally:
        client.stop()



# ------------------------------------------------- read-only /do shell jail
# `/do` answers live-state questions (df, ps, systemctl status, journalctl,
# nvidia-smi, file/strings/readelf on a target) with a read-only shell. The
# jail -- not the token deny-list -- is the primary guarantee now:
#   * the whole filesystem read-only (--ro-bind / /, plus $HOME explicitly),
#     so ANY write -- a redirect, cp, sed -i, a script the deny-list never
#     heard of -- fails with "Read-only file system";
#   * a private tmpfs /tmp (scratch that vanishes with the command);
#   * no network (--unshare-net);
#   * host /proc stays visible (ps / top / free see the real box) and only
#     the GPU device nodes are passed through (nvidia-smi).
# Unix sockets on the read-only mounts (docker.sock, the systemd bus) stay
# reachable -- that is how `docker ps` / `systemctl status` work -- so
# toolhost's deny-list still runs first as a second layer against
# `docker rm` / `systemctl restart`.

def _docker_socket_paths() -> list[str]:
    """Return existing Docker daemon socket paths for safe read-only docker probes."""
    cands: list[str] = []
    for p in ("/var/run/docker.sock", "/run/docker.sock"):
        if os.path.exists(p):
            rp = os.path.realpath(p)
            if p not in cands:
                cands.append(p)
            if rp not in cands and os.path.exists(rp):
                cands.append(rp)
    rt = os.environ.get("XDG_RUNTIME_DIR")
    if rt:
        p = os.path.join(rt, "docker.sock")
        if os.path.exists(p) and p not in cands:
            cands.append(p)
    return cands


def readonly_jail_argv(
    cmd: str,
    cwd: str,
    home: "str | None" = None,
    *,
    bind_docker_sock: bool = False,
) -> list:
    home = os.path.abspath(home or os.path.expanduser("~"))
    argv = ["bwrap", "--ro-bind", "/", "/"]
    if os.path.isdir(home):
        argv += ["--ro-bind", home, home]
    argv += ["--dev", "/dev"]
    for dev in sorted(_glob_nvidia()):
        argv += ["--dev-bind", dev, dev]
    if bind_docker_sock:
        for sock in _docker_socket_paths():
            argv += ["--bind", sock, sock]
    argv += ["--tmpfs", "/tmp"]
    # a home / working dir that lives under /tmp would be hidden by the private
    # tmpfs: layer it back on top, still read-only
    for keep in dict.fromkeys(os.path.abspath(x) for x in (home, cwd) if x):
        if keep.startswith("/tmp/") and os.path.isdir(keep):
            argv += ["--ro-bind", keep, keep]
    argv += ["--unshare-net", "--unshare-ipc", "--unshare-uts",
             "--die-with-parent", "--new-session",
             "--chdir", cwd if os.path.isdir(cwd) else home,
             "/bin/sh", "-c", cmd]
    return argv


def _glob_nvidia() -> list:
    import glob
    return [d for d in glob.glob("/dev/nvidia*") if not os.path.isdir(d)]


def run_readonly_shell(
    cmd: str,
    *,
    cwd: str,
    env: "dict | None" = None,
    timeout: float = 60.0,
    home: "str | None" = None,
    bind_docker_sock: bool = False,
) -> subprocess.CompletedProcess:
    """Run `cmd` in the read-only jail. Raises RuntimeError if bwrap is missing
    (callers decide whether to fall back)."""
    if not HAVE_BWRAP:
        raise RuntimeError("bubblewrap (bwrap) is not installed")
    return subprocess.run(
        readonly_jail_argv(cmd, cwd, home, bind_docker_sock=bind_docker_sock),
        capture_output=True, text=True, timeout=timeout, env=env, stdin=subprocess.DEVNULL,
    )
