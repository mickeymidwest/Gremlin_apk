"""RAM-aware resource profile for the REA MCP server (reverse engineering).

The REA wiring was sized for the old 7.5 GB box: a 1 GiB address-space cap on
sandboxed tools (Node 26 and Java can't even start under it), Ghidra on its 2G
`analyzeHeadless` default heap, JADX on JVM defaults with a 120 s operation
budget, and one 120 s deadline for every MCP call (shorter than REA's own 330 s
Ghidra startup). This module derives all of those from the host instead:

  * `launch_env(root, spec)`  -- env for the long-lived REA server: Ghidra /
    JADX heap + JADX CPUs + operation timeout, a persistent Ghidra checkpoint
    dir so analysed Programs survive REA restarts, and REA_RIZIN_COMMAND /
    REA_TSHARK_COMMAND / REA_BINWALK_COMMAND when those tools are on PATH;
  * `sandbox_mem_mb()`        -- cgroup memory cap for one sandboxed (target-
    executing) REA tool call, clamped to what is free right now;
  * `tool_timeout(name, spec)` -- per-tool MCP deadline tiers.

Values set explicitly in `data/mcp_servers.json` (`env`, `tool_timeouts`,
`sandbox_mem_mb`) always win. The profile is read once per REA launch; heap
values are JVM maxima, not reservations, so they only bite under real use --
the big tier still leaves the resident Gemma MoE experts their host RAM.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Optional

MIB = 1024 * 1024
GIB = 1024 * MIB

LARGE_BOX_TOTAL = 24 * GIB      # the 31 GiB box qualifies; the old 7.5 GB box does not
ROOMY_AVAILABLE = 12 * GIB      # free RAM at launch needed for the full large tier

PROFILES: dict[str, dict] = {
    # 31 GiB box with headroom
    "large": {"ghidra_maxmem": "6G", "jadx_heap_mib": 4096, "jadx_cpus": 4,
              "jadx_timeout_ms": 300_000, "sandbox_mem_mb": 4096},
    # 31 GiB box that is busy right now (big model + build running)
    "large-tight": {"ghidra_maxmem": "4G", "jadx_heap_mib": 3072, "jadx_cpus": 4,
                    "jadx_timeout_ms": 300_000, "sandbox_mem_mb": 3072},
    # anything under 24 GiB total
    "small": {"ghidra_maxmem": "2G", "jadx_heap_mib": 1536, "jadx_cpus": 2,
              "jadx_timeout_ms": 180_000, "sandbox_mem_mb": 2048},
}

# Optional external analyzers REA drives when it is told where they are
# (absolute paths). Auto-detected on PATH at launch unless the spec sets them.
TOOL_COMMANDS = {
    "REA_RIZIN_COMMAND": "rizin",
    "REA_TSHARK_COMMAND": "tshark",
    "REA_BINWALK_COMMAND": "binwalk",
}

SANDBOX_MIN_MB = 1536           # Node 26 + REA need well over 1 GiB just to boot
SANDBOX_MAX_MB = 6144
CHECKPOINT_REL = Path("data") / "magic" / "rea" / "ghidra_checkpoints"

# --- per-tool MCP deadlines (seconds) ---------------------------------------
# Ghidra-backed: the first call on a binary may include REA's Ghidra startup
# (default budget 330 s) plus auto-analysis.
GHIDRA_TIMEOUT_S = 600.0
GHIDRA_TOOLS = frozenset({
    "open_binary", "binary_overview", "analyze_function", "batch_decompile",
    "procedure_pseudo_code", "procedure_assembly", "get_call_graph",
    "match_native_functions", "compare_functions", "find_changed_behavior",
    "trace_native_values", "resolve_native_call_targets", "build_call_path",
    "trace_call_path", "trace_feature", "trace_application_feature",
    "audit_release_exposure", "extract_firmware", "inspect_firmware_regions",
    "search_procedures", "list_procedures", "xrefs", "find_xrefs_to_name",
    "project_managed_application_graph", "project_apple_application_graph",
    "project_harmony_application_graph", "analyze_javascript_application",
    "analyze_web_bundle", "recover_javascript_sources",
})
# JADX-backed: must outlive REA's own JADX operation timeout, or Magic gives up
# on a call REA would still have answered.
JADX_TOOLS = frozenset({
    "inspect_android_package", "inspect_android_class", "inspect_android_method",
    "search_android_classes", "trace_android_references", "inspect_android_jni_bindings",
    "project_android_application_graph", "decode_android_resources",
})
# Whole-program passes.
BULK_TIMEOUT_S = 1800.0
BULK_TOOLS = frozenset({
    "decompile_all", "evaluate_reconstruction_coverage", "verify_reconstruction",
    "build_reconstruction_obligation_ledger",
})


def is_rea_spec(spec: Optional[dict]) -> bool:
    if not isinstance(spec, dict):
        return False
    if (spec.get("name") or "").strip() == "rea" or spec.get("resource_profile") == "rea":
        return True
    return any("rea-agents" in str(a) or str(a).endswith("rea.mjs") for a in (spec.get("args") or []))


def meminfo(path: str = "/proc/meminfo") -> tuple[int, int]:
    """(MemTotal, MemAvailable) in bytes; (0, 0) if unreadable."""
    total = avail = 0
    try:
        for ln in Path(path).read_text().splitlines():
            k, _, rest = ln.partition(":")
            if k in ("MemTotal", "MemAvailable"):
                v = int(rest.split()[0]) * 1024
                if k == "MemTotal":
                    total = v
                else:
                    avail = v
    except (OSError, ValueError, IndexError):
        pass
    return total, avail


def pick_profile(total: Optional[int] = None, available: Optional[int] = None) -> str:
    if total is None or available is None:
        t, a = meminfo()
        total = t if total is None else total
        available = a if available is None else available
    if total >= LARGE_BOX_TOTAL:
        return "large" if available >= ROOMY_AVAILABLE else "large-tight"
    return "small"


def profile(total: Optional[int] = None, available: Optional[int] = None) -> dict:
    name = pick_profile(total, available)
    return {"name": name, **PROFILES[name]}


def checkpoint_dir(root: str | os.PathLike) -> Path:
    d = Path(root).resolve() / CHECKPOINT_REL
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)   # REA wants a private directory
    except OSError:
        pass
    return d


def launch_env(root: str | os.PathLike, spec: dict, *,
               total: Optional[int] = None, available: Optional[int] = None) -> dict:
    """The env to launch the REA server with: the spec's own env, plus the
    profile's defaults for every knob the spec doesn't set."""
    env = dict(spec.get("env") or {})
    prof = profile(total, available)
    defaults = {
        "GHIDRA_HEADLESS_MAXMEM": prof["ghidra_maxmem"],
        "REA_JADX_HEAP_MIB": str(prof["jadx_heap_mib"]),
        "REA_JADX_ACTIVE_PROCESSOR_COUNT": str(prof["jadx_cpus"]),
        "REA_JADX_OPERATION_TIMEOUT_MS": str(prof["jadx_timeout_ms"]),
    }
    for k, v in defaults.items():
        env.setdefault(k, v)
    for var, exe in TOOL_COMMANDS.items():
        if not env.get(var):
            found = shutil.which(exe, path=env.get("PATH") or os.environ.get("PATH"))
            if found:
                env[var] = os.path.realpath(found)
    if "REA_GHIDRA_CHECKPOINT_DIR" not in env:
        try:
            env["REA_GHIDRA_CHECKPOINT_DIR"] = str(checkpoint_dir(root))
        except OSError:
            pass
    return env


def sandbox_mem_mb(spec: Optional[dict] = None, *, total: Optional[int] = None,
                   available: Optional[int] = None) -> int:
    """cgroup MemoryMax for one sandboxed REA tool call: the profile's size,
    never more than half of what is free right now, never below what Node +
    REA need to start."""
    if isinstance(spec, dict) and spec.get("sandbox_mem_mb"):
        try:
            return max(SANDBOX_MIN_MB, int(spec["sandbox_mem_mb"]))
        except (TypeError, ValueError):
            pass
    if total is None or available is None:
        t, a = meminfo()
        total = t if total is None else total
        available = a if available is None else available
    want = PROFILES[pick_profile(total, available)]["sandbox_mem_mb"]
    if available:
        want = min(want, int(available / MIB / 2))
    return max(SANDBOX_MIN_MB, min(SANDBOX_MAX_MB, want))


def _jadx_timeout_s(spec: Optional[dict]) -> float:
    env = (spec or {}).get("env") or {}
    try:
        ms = int(env.get("REA_JADX_OPERATION_TIMEOUT_MS") or 0)
    except (TypeError, ValueError):
        ms = 0
    if ms <= 0:
        ms = PROFILES[pick_profile()]["jadx_timeout_ms"]
    return ms / 1000.0 + 60.0


def tool_timeout(tool_name: str, spec: Optional[dict] = None) -> float:
    """MCP deadline for one call: an explicit `tool_timeouts` entry, else the
    tool's tier, never below the server's base `timeout`."""
    spec = spec or {}
    name = (tool_name or "").removeprefix("mcp_rea_")
    try:
        base = float(spec.get("timeout") or 20.0)
    except (TypeError, ValueError):
        base = 20.0
    over = (spec.get("tool_timeouts") or {}).get(name)
    if over:
        try:
            return float(over)
        except (TypeError, ValueError):
            pass
    if not is_rea_spec(spec):
        return base
    if name in BULK_TOOLS:
        return max(base, BULK_TIMEOUT_S)
    if name in GHIDRA_TOOLS:
        return max(base, GHIDRA_TIMEOUT_S)
    if name in JADX_TOOLS:
        return max(base, _jadx_timeout_s(spec))
    return base
