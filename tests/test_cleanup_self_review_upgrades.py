"""Offline tests for the engineering & self-review cleanup pass:
- Simple math ("what is 2+2") via /chat without web search or verification refusal
- /do oracle reporting on gave-up answers and build_loop.run_do_loop
- /admin/abort residual process reporting + /admin/stop clarity + in-flight edit logs
- PulseMonitor thresholds, ring buffer, cooldown, /pulse, and /chat /do alert prefixing
- Pinned thread anchor survival across compaction + project_brain helpers
- Battle _impact_brief, _score_plan impact fields, and optional plan/diagnosis escalation
"""
from __future__ import annotations

import asyncio
import json
import subprocess

import psutil
import threading

import pytest

from magic_core import (
    autoresearch,
    build_loop,
    history as history_mod,
    job_control,
    mutation_log,
    project_brain,
    pulse as pulse_mod,
    script_edit,
    self_improve,
)
from magic_core.magic import battle as battle_mod, commands as cmd_mod
from magic_core.magic.model import ModelReply, ScriptedModel
from magic_core.magic.toolhost import ShellToolHost
from magic_core.magic.types import Task
from magic_core.server import create_app


@pytest.fixture
def loop():
    lp = asyncio.new_event_loop()
    th = threading.Thread(target=lp.run_forever, daemon=True)
    th.start()
    yield lp
    lp.call_soon_threadsafe(lp.stop)
    th.join(timeout=5)


class _SimpleChatBackend:
    name = "gemma4-26b-a4b"
    system_prompt = "You are Magic."

    async def generate(self, prompt, max_tokens=2048, temperature=0.4, history=None, **kw):
        assert "Live web search results" not in prompt
        return type("R", (), {"ok": True, "text": "2 + 2 equals 4.", "model": "magic", "meta": {}})()


class _SimpleRegistry:
    def __init__(self, backend=None):
        self._be = backend or _SimpleChatBackend()
        self.raw_config = {"persona": {"primary_model": "gemma4-26b-a4b"}}

    def names(self):
        return ["gemma4-26b-a4b"]

    def primary_model_name(self):
        return "gemma4-26b-a4b"

    def get(self, name):
        if name in ("magic", "gemma4-26b-a4b"):
            return self._be
        return None


# ------------------------------------------------------------------ 1. math /chat
def test_chat_simple_math_no_search_or_refusal(tmp_path, loop, monkeypatch):
    pulse_mod.reset_pulse_monitor()
    monkeypatch.setattr(autoresearch.web_search, "search", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no web search")))
    monkeypatch.setenv("MAGIC_PLAN", "0")
    monkeypatch.setenv("MAGIC_REVISE", "0")
    app = create_app(_SimpleRegistry(), router=None, project_root=tmp_path, loop=loop, token="t", admin_token="adm")
    client = app.test_client()
    resp = client.post("/chat", headers={"Authorization": "Bearer t"}, json={"message": "what is 2+2"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert "4" in data["answer"]
    assert "cannot verify" not in data["answer"].lower()
    assert "web" not in data


# ------------------------------------------------------------------ 2. /do oracle reporting
def test_do_single_gave_up_not_marked_verified(tmp_path, monkeypatch):
    pulse_mod.reset_pulse_monitor()
    from magic_core.magic.types import Transcript

    def fake_run_battle(*a, **kw):
        return Transcript(task_id="do", final_message="(gave up: step budget exhausted)", steps=[])

    monkeypatch.setattr(battle_mod, "run_battle", fake_run_battle)
    reg = _SimpleRegistry()
    cfg = tmp_path / "models.yaml"
    cfg.write_text("models: []\npersona:\n  primary_model: gemma4-26b-a4b\n")
    ctx = cmd_mod.CommandContext(registry=reg, project_root=str(tmp_path), config_path=str(cfg))
    out = asyncio.run(cmd_mod._do_single("check disk", ctx))
    assert out["verified"] is False
    assert "[verified against probe output]" not in out["answer"]
    assert "[unverified" in out["answer"]


def test_run_do_loop_blocks_when_oracle_unverified(tmp_path, monkeypatch):
    async def fake_do_single(q, _ctx):
        return {"ok": True, "action": "do", "verified": False, "answer": "disk is 99%\n\n[unverified -- no probe]"}

    monkeypatch.setattr(cmd_mod, "_do_single", fake_do_single)
    ctx = cmd_mod.CommandContext(registry=_SimpleRegistry(), project_root=str(tmp_path), config_path=str(tmp_path / "m.yaml"))
    res = asyncio.run(build_loop.run_do_loop("--loop check disk", ctx))
    assert res["ok"] is False
    assert "VERDICT: BLOCK" in res["answer"]


# ------------------------------------------------------------------ 3. abort & stop clarity + inflight logs
def test_admin_abort_reports_still_running_and_stop_clarity(tmp_path, loop, monkeypatch):
    pulse_mod.reset_pulse_monitor()
    app = create_app(_SimpleRegistry(), router=None, project_root=tmp_path, loop=loop, token="t", admin_token="adm")
    client = app.test_client()

    stop_r = client.post("/admin/stop", headers={"X-Admin-Token": "adm"}).get_json()
    assert stop_r["ok"] is True
    assert stop_r["zoid_stop_set"] is True
    assert stop_r["halts_at"] == "after_current_round_or_step"
    assert stop_r["immediate"] is False
    assert "after the current round/step" in stop_r["note"]
    assert (tmp_path / "data" / "zoid_stop").exists()

    monkeypatch.setattr(job_control, "PROTECTED", {"sleep"})
    proc = subprocess.Popen(["sleep", "30"])
    # Only ever show abort() our own sleep child: never enumerate (or kill)
    # other descendants of the pytest process / live host workers.
    own = psutil.Process(proc.pid)
    monkeypatch.setattr(job_control, "_children", lambda: [own])
    try:
        abort_r = client.post("/admin/abort", headers={"X-Admin-Token": "adm"}).get_json()
        assert abort_r["ok"] is True
        assert abort_r["processes_stopped"] == 0
        assert any("sleep" in s for s in abort_r["still_running"])
        assert "still running:" in abort_r["note"]
        assert "sleep" in abort_r["note"]
    finally:
        proc.kill()
        proc.wait()


def test_inflight_logging_for_self_edit_and_script_fix(tmp_path, monkeypatch):
    # 1. script_edit logs in_flight before write and aborted on CancelledError
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    ext_dir = tmp_path / "external"
    ext_dir.mkdir()
    target = ext_dir / "demo.sh"
    target.write_text("#!/bin/sh\necho ok\n")

    class _SlowBox:
        def __init__(self, *a, **kw):
            pass

        async def run_safe_command(self, cmd):
            raise asyncio.CancelledError()

    monkeypatch.setattr(script_edit, "SecureExecutionSandbox", _SlowBox)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(script_edit.apply_fix(
            str(target), "#!/bin/sh\necho new\n",
            verify_command="sh demo.sh", project_root=str(proj_dir), problem="fix echo",
        ))
    entries = mutation_log.read_mutations(str(proj_dir), 10)
    kinds = [e["kind"] for e in entries]
    assert "script_edit_inflight" in kinds
    assert "script_edit_aborted" in kinds
    assert target.read_text() == "#!/bin/sh\necho ok\n"

    # 2. self_improve logs in_flight before git apply
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    (repo / "a.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)
    (repo / "a.py").write_text("x = 2\n")
    diff = subprocess.run(["git", "-C", str(repo), "diff", "a.py"], capture_output=True, text=True, check=True).stdout
    (repo / "a.py").write_text("x = 1\n")

    res = asyncio.run(self_improve.apply_patch(diff, str(repo), "bump x", "test", run_tests=False))
    assert res["applied"] is True
    repo_entries = mutation_log.read_mutations(str(repo), 10)
    assert any(e["kind"] == "self_improve_inflight" and e["status"] == "in_flight" and "a.py" in e["files_changed"]
               for e in repo_entries)


# ------------------------------------------------------------------ 4. PulseMonitor
def test_pulse_monitor_thresholds_cooldown_ring_and_routes(tmp_path, loop, monkeypatch):
    pulse_mod.reset_pulse_monitor()
    stat_p = tmp_path / "stat"
    mem_p = tmp_path / "meminfo"
    disk_p = tmp_path / "diskstats"
    therm_d = tmp_path / "thermal"
    (therm_d / "thermal_zone0").mkdir(parents=True)
    net_p = tmp_path / "tcp"

    def _write_proc(iowait_ticks, disk_ms, swap_free_kb, cpu_mc, ports_hex):
        stat_p.write_text(f"cpu  100 0 100 800 {iowait_ticks} 0 0 0 0 0\n")
        mem_p.write_text(
            "MemTotal: 32000000 kB\nMemAvailable: 20000000 kB\n"
            f"SwapTotal: 10000000 kB\nSwapFree: {swap_free_kb} kB\n"
        )
        disk_p.write_text(f"   8       0 sda 10 0 20 0 5 0 10 0 0 {disk_ms} 0\n")
        (therm_d / "thermal_zone0" / "temp").write_text(str(cpu_mc))
        rows = ["  sl  local_address rem_address   st"]
        for i, ph in enumerate(ports_hex):
            rows.append(f"   {i}: 0100007F:{ph} 00000000:0000 0A")
        net_p.write_text("\n".join(rows) + "\n")

    gpu_state = {"gpu_temp_c": 52.0, "vram_used_mb": 4200.0, "vram_total_mb": 8192.0}
    gpu_calls = [0]

    def _fake_gpu():
        gpu_calls[0] += 1
        return dict(gpu_state)

    mon = pulse_mod.PulseMonitor(
        interval_s=15.0,
        max_samples=20,
        thresholds=pulse_mod.PulseThresholds(
            iowait_pct=30.0, disk_busy_pct=80.0, cpu_temp_c=85.0,
            gpu_temp_c=80.0, swap_growth_mb=200.0, cooldown_s=300.0,
        ),
        nvidia_ttl_s=15.0,
        proc_stat_path=stat_p,
        proc_meminfo_path=mem_p,
        proc_diskstats_path=disk_p,
        thermal_root=therm_d,
        proc_net_paths=(net_p,),
        nvidia_fn=_fake_gpu,
    )

    # Sample 1 (baseline): quiet box, port 8765 listening
    _write_proc(iowait_ticks=10, disk_ms=100, swap_free_kb=10000000, cpu_mc=55000, ports_hex=["223D"])
    s1 = mon.sample_once(now=100.0)
    assert s1.listening_ports == [8765]
    assert mon.unacknowledged_alerts() == []
    assert gpu_calls[0] == 1

    # Within nvidia TTL -> cached (no extra nvidia-smi call), spike all thresholds + new port 9999 (0x270F)
    _write_proc(iowait_ticks=1000, disk_ms=14500, swap_free_kb=9600000, cpu_mc=89000, ports_hex=["223D", "270F"])
    gpu_state["gpu_temp_c"] = 86.0
    s2 = mon.sample_once(now=110.0)
    assert gpu_calls[0] == 1  # cached!
    assert s2.iowait_pct >= 30.0
    assert s2.disk_busy_pct >= 80.0
    # After TTL expires, fresh GPU temp triggers high_gpu_temp too
    s3 = mon.sample_once(now=125.0)
    assert gpu_calls[0] == 2
    assert s3.gpu_temp_c == 86.0

    kinds = {a["kind"] for a in mon.unacknowledged_alerts()}
    assert {"high_disk_iowait", "high_cpu_temp", "rapid_swap_growth", "listening_port_delta", "high_gpu_temp"} <= kinds

    # Cooldown deduplication: another hot sample within cooldown does not duplicate alerts
    before_n = len(mon.status()["alerts"])
    mon.sample_once(now=140.0)
    assert len(mon.status()["alerts"]) == before_n

    # Ring buffer stays bounded at 20 samples
    for i in range(25):
        mon.sample_once(now=200.0 + i * 15.0)
    assert mon.status()["sample_count"] == 20

    # Expose GET /pulse and prefix unacknowledged alert onto next /chat and /do
    monkeypatch.setattr(pulse_mod, "get_pulse_monitor", lambda: mon)
    monkeypatch.setattr(autoresearch.web_search, "search", lambda *a, **k: [])
    monkeypatch.setenv("MAGIC_PLAN", "0")
    monkeypatch.setenv("MAGIC_REVISE", "0")
    app = create_app(_SimpleRegistry(), router=None, project_root=tmp_path, loop=loop, token="t", admin_token="adm")
    client = app.test_client()

    assert client.get("/pulse").status_code == 401
    pr = client.get("/pulse", headers={"Authorization": "Bearer t"})
    assert pr.status_code == 200
    assert pr.get_json()["sample_count"] == 20

    chat_r = client.post("/chat", headers={"Authorization": "Bearer t"}, json={"message": "what is 2+2"})
    ans = chat_r.get_json()["answer"]
    assert "[System Pulse Alert]" in ans
    # Second chat does not repeat already-surfaced alerts
    chat_r2 = client.post("/chat", headers={"Authorization": "Bearer t"}, json={"message": "what is 2+2"})
    assert "[System Pulse Alert]" not in chat_r2.get_json()["answer"]

    # Emit a fresh alert after cooldown and verify /do prefixes it once
    mon.sample_once(now=1000.0)
    assert mon.unacknowledged_alerts()
    monkeypatch.setattr(battle_mod, "run_battle", lambda *a, **kw: type("T", (), {"steps": [], "final_message": "Disk has 10G free"})())
    cfg = tmp_path / "m.yaml"
    cfg.write_text("models: []\npersona:\n  primary_model: gemma4-26b-a4b\n")
    ctx = cmd_mod.CommandContext(registry=_SimpleRegistry(), project_root=str(tmp_path), config_path=str(cfg))
    do_res = asyncio.run(cmd_mod._do_single("check disk", ctx))
    assert "[System Pulse Alert]" in do_res["answer"]


# ------------------------------------------------------------------ 5. Thread anchor
def test_thread_anchor_survives_compaction_and_injects_at_top(tmp_path):
    ch = history_mod.ConversationHistory(str(tmp_path), max_turns=40)
    key = "debug-thread"
    ch.set_anchor(
        key,
        goal="Fix stale cache invalidation in magic_core/pulse.py",
        constraints=["Keep pulse zero-LLM", "Do not modify systemd timer"],
        ruled_out=["Not a SQLite lock issue"],
        files_in_play=["magic_core/pulse.py", "magic_core/server.py"],
    )
    # Record 20 turns and compact older ones
    for i in range(20):
        ch.record(key, f"checking step {i} in magic_core/pulse.py", f"observed step {i}")

    async def fake_summ(prompt):
        return "Discussed pulse cache debugging steps."

    assert asyncio.run(ch.compact(key, fake_summ, keep_recent=6, min_new=4)) is True
    rendered = ch.render(key)
    assert rendered.startswith("Pinned thread anchor (survives compaction):")
    assert "Fix stale cache invalidation in magic_core/pulse.py" in rendered
    assert "Keep pulse zero-LLM" in rendered
    assert "Not a SQLite lock issue" in rendered
    assert "magic_core/pulse.py" in rendered
    assert rendered.index("Pinned thread anchor") < rendered.index("Discussed pulse cache debugging steps.")

    # project_brain helpers read/write the same anchor cleanly
    loaded = project_brain.load_anchor(str(tmp_path), key)
    assert loaded["goal"] == "Fix stale cache invalidation in magic_core/pulse.py"
    assert "Pinned thread anchor" in project_brain.format_anchor(loaded)

    # Clear removes anchor too
    ch.clear(key)
    assert ch.get_anchor(key) == {"goal": "", "constraints": [], "ruled_out": [], "files_in_play": []}


# ------------------------------------------------------------------ 6. Battle impact brief & escalation
def test_battle_impact_brief_and_plan_scoring(tmp_path):
    (tmp_path / "calc.py").write_text(
        "def compute_tax(amount):\n    return amount * 0.1\n\ndef total(amount):\n    return amount + compute_tax(amount)\n"
    )
    (tmp_path / "test_calc.py").write_text("from calc import total\ndef test_total():\n    assert total(10) == 11\n")
    task = Task(id="t", prompt="Fix `compute_tax` in calc.py so total passes")
    host = ShellToolHost(tmp_path, readonly=False, allowed=ShellToolHost.EXPLORE_TOOLS)
    brief = battle_mod._impact_brief(task, str(tmp_path), host)
    assert "DEFINITION:" in brief and "def compute_tax" in brief
    assert "CALLERS:" in brief and "calc.py:5" in brief
    assert "MATCHING TESTS:" in brief and "test_calc.py" in brief

    sharp_plan = (
        "Root cause: compute_tax uses wrong rate\n"
        "Symbols/files to touch: compute_tax() in calc.py\n"
        "Verification test: pytest test_calc.py\n"
        "1. read calc.py and test_calc.py\n"
        "2. edit_file compute_tax() in calc.py\n"
        "3. run pytest test_calc.py"
    )
    bare_plan = "1. read calc.py\n2. edit compute_tax()\n3. check"
    assert battle_mod._score_plan(sharp_plan, task) > battle_mod._score_plan(bare_plan, task)


def test_battle_optional_plan_and_first_failure_diagnosis_escalation(tmp_path):
    (tmp_path / "a.py").write_text("def f():\n    return 1\n")
    (tmp_path / "b.py").write_text("from a import f\ndef g():\n    return f()\n")
    task = Task(id="mf", prompt="Fix multi-file bug across a.py and b.py", verify_cmd="true")

    plan_esc_calls = []
    diag_esc_calls = []

    def fake_plan_esc(ctx, sys_prompt):
        plan_esc_calls.append(ctx)
        return (
            "Root cause: f() returns 1 instead of 2\n"
            "Symbols/files to touch: f() in a.py, g() in b.py\n"
            "Verification test: pytest\n"
            "1. read a.py and b.py\n2. edit_file a.py\n3. run pytest"
        )

    def fake_diag_esc(task_prompt, signal, repo):
        diag_esc_calls.append(signal)
        return "Root cause is in a.py:f(); change return 1 to return 2."

    seen_prompts = []

    class _LocalRecordingModel:
        name = "local-gemma"

        def complete(self, messages, system=None, max_tokens=4096, grammar=None):
            seen_prompts.append(messages[-1]["content"])
            if len(seen_prompts) == 1:
                return ModelReply(text="1. vague local draft")
            if len(seen_prompts) == 2:
                return ModelReply(text="1. second local draft")
            if len(seen_prompts) == 3:
                return ModelReply(text="DONE\nfirst attempt")
            return ModelReply(text="DONE\nfixed after diagnosis")

    fails = iter([(False, "AssertionError: expected 2"), (True, "ok")])
    tr = battle_mod.run_battle(
        task, str(tmp_path), _LocalRecordingModel(), skills=[], facts=[],
        step_budget=4, plan=True, on_done=lambda: next(fails),
        plan_escalate=fake_plan_esc, diagnose_escalate=fake_diag_esc,
    )
    assert len(plan_esc_calls) == 1
    assert diag_esc_calls == ["AssertionError: expected 2"]
    # Execution steps stayed local and received the escalation diagnosis
    assert any("DIAGNOSIS (apply locally):" in p for p in seen_prompts)
    assert tr.final_message == "fixed after diagnosis"
