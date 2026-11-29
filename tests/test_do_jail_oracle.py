"""/do hardening: the read-only bubblewrap jail and the deterministic on_done oracle.

* run_shell in a readonly battle runs inside bwrap: read-only filesystem
  (--ro-bind / / and $HOME), private tmpfs /tmp, no network -- so even a write
  the token deny-list MISSES fails, while df / ps / host /proc still work.
* do_oracle rejects a DONE whose answer cites a probe that never ran / printed
  nothing, or states a figure that no probe output contains (no LLM call).
"""
from __future__ import annotations

import os
import subprocess

import pytest

from magic_core import bwrap_sandbox as bws
from magic_core.magic import do_oracle as oracle
from magic_core.magic.battle import run_battle
from magic_core.magic.model import ScriptedModel
from magic_core.magic.toolhost import ShellToolHost as ToolHost, ToolCall
from magic_core.magic.types import Task

needs_bwrap = pytest.mark.skipif(not bws.HAVE_BWRAP, reason="bubblewrap not installed")


# ------------------------------------------------------------------ jail

def test_jail_argv_layout(tmp_path):
    argv = bws.readonly_jail_argv("df -h", str(tmp_path), home=str(tmp_path))
    assert argv[:4] == ["bwrap", "--ro-bind", "/", "/"]
    i = argv.index("--ro-bind", 2)
    assert argv[i:i + 3] == ["--ro-bind", str(tmp_path), str(tmp_path)]       # $HOME read-only, explicitly
    j = argv.index("--tmpfs")
    assert argv[j + 1] == "/tmp"
    assert "--unshare-net" in argv and "--unshare-pid" not in argv            # host ps/proc stay visible
    assert "--bind" not in argv                                               # nothing writable from the host
    assert argv[-3:] == ["/bin/sh", "-c", "df -h"]


@needs_bwrap
def test_jail_blocks_writes_and_network_but_reads_live_state(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    r = bws.run_readonly_shell(f"echo pwned > {home}/f; touch {home}/g; echo rc=$?", cwd=str(home), home=str(home))
    assert "Read-only file system" in (r.stdout + r.stderr)
    assert not (home / "f").exists() and not (home / "g").exists()
    r = bws.run_readonly_shell("echo scratch > /tmp/zz_jail && cat /tmp/zz_jail", cwd=str(home), home=str(home))
    assert r.stdout.strip() == "scratch" and not os.path.exists("/tmp/zz_jail")   # private /tmp
    r = bws.run_readonly_shell(
        "python3 -c \"import socket; socket.create_connection(('1.1.1.1', 53), 2)\" 2>&1 | tail -1",
        cwd=str(home), home=str(home))
    assert "unreachable" in r.stdout.lower() or "error" in r.stdout.lower()
    r = bws.run_readonly_shell("df -P / | tail -1; cat /proc/1/comm; ps -e | wc -l", cwd=str(home), home=str(home))
    lines = r.stdout.strip().splitlines()
    assert lines[0].split()[-1] == "/" and lines[1] and int(lines[-1]) > 5     # real host process table


@needs_bwrap
def test_toolhost_readonly_shell_uses_the_jail_even_when_denylist_misses(tmp_path, monkeypatch):
    host = ToolHost(tmp_path, readonly=True)
    monkeypatch.setattr(host, "_readonly_shell_block", lambda cmd: None)      # simulate a deny-list miss
    res = host.run(ToolCall(name="run_shell", args={"cmd": "echo pwned > owned.txt"}))
    assert not res.ok and "Read-only file system" in res.output
    assert not (tmp_path / "owned.txt").exists()
    ok = host.run(ToolCall(name="run_shell", args={"cmd": "uname -s"}))
    assert ok.ok and "Linux" in ok.output


def test_toolhost_readonly_without_bwrap_still_has_denylist(tmp_path, monkeypatch):
    monkeypatch.setattr(bws, "HAVE_BWRAP", False)
    host = ToolHost(tmp_path, readonly=True)
    res = host.run(ToolCall(name="run_shell", args={"cmd": "rm -rf ./x"}))
    assert not res.ok and "read-only mode" in res.output


def test_writable_battles_are_not_jailed(tmp_path):
    host = ToolHost(tmp_path, readonly=False)
    res = host.run(ToolCall(name="run_shell", args={"cmd": "echo hi > made.txt"}))
    assert res.ok and (tmp_path / "made.txt").read_text().strip() == "hi"


# ---------------------------------------------------------------- oracle

DF = oracle.Probe("df -h /", True, "Filesystem Size Used Avail Use% Mounted on\n/dev/sda2 932G 413G 507G 45% /")
FREE = oracle.Probe("free -g", True, "Mem: 31 5 5 0 21 25")
EMPTY = oracle.Probe("journalctl -p err -b", True, "")


def test_oracle_passes_grounded_answer():
    r = oracle.check("Per `df -h /` the root disk is 45% used with 507G free of 932G.", [DF], "how full is my disk?")
    assert r.passed and r.probes_with_output == 1


def test_oracle_rejects_cited_probe_that_never_ran():
    r = oracle.check("`df -h /` says 45% used, and `free -h` shows 31 GiB of RAM.", [DF])
    assert not r.passed and r.cited_missing == ["free -h"]
    assert "cited but never run: `free -h`" in r.signal


def test_oracle_rejects_cited_probe_with_empty_output():
    r = oracle.check("No errors: `journalctl -p err -b` is clean.", [EMPTY])
    assert not r.passed and r.cited_empty == ["journalctl -p err -b"]


def test_oracle_rejects_numbers_not_in_probe_output():
    r = oracle.check("df -h shows 512G free and 48% used.", [DF])
    assert not r.passed and set(r.unverified_numbers) == {"512G", "48%"}


def test_oracle_number_rules():
    # rounded to the reply's precision is fine; question numbers, list markers,
    # command flags and small bare counts are not claims
    p = oracle.Probe("free -m", True, "Mem: 31964 12345.67 2048")
    r = oracle.check("1. Used: 12345.7 MB (`free -m`)\n2. I checked 3 things for the last 24 hours.", [p],
                     "anything wrong in the last 24 hours?")
    assert r.passed, r.signal
    r = oracle.check("RAM is 32 GB.", [p])      # 31964 MB is NOT accepted as "32 GB" -- show the probe's number
    assert not r.passed and r.unverified_numbers == ["32 GB"]


def test_oracle_needs_a_probe_for_any_figure():
    r = oracle.check("Your disk is 45% full.", [])
    assert not r.passed and "no probe produced any output" in r.signal


def test_cited_commands_detection():
    reply = "I ran `df -h /` and `echo hi`.\n$ systemctl --failed\nAlso ps -eo pid,comm and free -h showed it."
    cites = oracle.cited_commands(reply)
    assert "df -h /" in cites and "systemctl --failed" in cites and "free -h" in cites
    assert "echo hi" not in cites            # not a probe tool


def test_oracle_rejects_then_accepts_in_a_real_battle(tmp_path):
    """DONE with an invented figure is REJECTED; after running the probe and
    citing its real number, DONE is accepted."""
    host_file = tmp_path / "usage.txt"
    host_file.write_text("Use% 45%\n")
    model = ScriptedModel([
        "DONE\nThe disk is 80% full.",                                         # no probe at all -> rejected
        f'ACTION: run_shell\n```json\n{{"cmd": "cat {host_file}"}}\n```',
        f"DONE\nPer `cat {host_file}` the disk is 45% full.",
    ])
    tr = run_battle(Task(id="do", prompt="how full is the disk?"), str(tmp_path), model, skills=[], facts=[],
                    step_budget=6, plan=False, readonly=True, on_done=oracle.on_done_for("how full is the disk?"))
    notes = [s.content for s in tr.steps if s.kind == "note"]
    assert any("answer not backed by the probes" in n and "80%" in n for n in notes)
    assert "45% full" in (tr.final_message or "")
    assert oracle.check(tr.final_message, oracle.probes_from_transcript(tr)).passed


def test_zero_arg_on_done_still_supported(tmp_path):
    calls = []
    model = ScriptedModel(["DONE\nok"])
    run_battle(Task(id="x", prompt="x"), str(tmp_path), model, skills=[], facts=[], step_budget=2,
               plan=False, readonly=True, on_done=lambda: calls.append(1) or (True, "fine"))
    assert calls == [1]
