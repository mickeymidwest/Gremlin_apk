"""Offline tests: Zoids on-demand Start/Stop, Auto 4 AM schedule toggle,
active-chat guard (deploy/zoid-nightly.sh), and graceful SIGTERM."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import textwrap
import time

import pytest

from magic_core import zoids_runner
from magic_core.backends.base import GenerationResult, ModelBackend, ModelInfo
from magic_core.magic import zoids_v2
from magic_core.magic.model import ModelReply
from magic_core.magic.store import Store
from magic_core.magic.types import Task
from magic_core.magic.verifier import PytestVerifier
from magic_core.registry import ModelRegistry
from magic_core.state_db import get_state_db

REPO = Path(__file__).resolve().parents[1]
H = {"Authorization": "Bearer tok"}


@pytest.fixture(autouse=True)
def _clean_gate(monkeypatch):
    monkeypatch.delenv("MAGIC_STATE_DB", raising=False)
    monkeypatch.delenv("ZOID_ACTIVE_CHAT_GUARD_MIN", raising=False)
    zoids_runner._battle_gate.clear()
    yield
    zoids_runner._battle_gate.clear()


# --------------------------------------------------------------- server

@pytest.fixture
def app_and_client(tmp_path):
    from magic_core import server
    from magic_core.persona import PersonaBackend
    from magic_core.router import Router

    class _B(ModelBackend):
        async def generate(self, *a, **k):
            return GenerationResult(model="d", text="ok")

    reg = ModelRegistry()
    be = _B(ModelInfo(name="dummy", kind="local_gguf"))
    reg.backends["dummy"] = be
    reg.backends["magic"] = PersonaBackend(ModelInfo(name="magic", kind="persona", display_name="Magic"),
                                           primary=be, fallbacks=[], system_prompt="sys")
    loop = server.start_background_loop()
    app = server.create_app(reg, Router(reg), tmp_path, loop, token="tok", admin_token="adm")
    yield app, app.test_client()
    runner = app.config["ZOIDS_MANUAL_RUNNER"]
    if runner.is_running():
        runner.stop(grace_s=1.0)
    loop.call_soon_threadsafe(loop.stop)


_FAKE_BATTLE = textwrap.dedent("""
    import signal, sys, time
    from pathlib import Path
    marker = Path(sys.argv[1])
    mode = sys.argv[2]
    if mode == "ignore":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    else:
        def _h(signum, frame):
            marker.write_text("sigterm")
            sys.exit(0)
        signal.signal(signal.SIGTERM, _h)
    marker.write_text("started")
    if mode == "quick":
        sys.exit(0)
    for _ in range(600):
        time.sleep(0.05)
""")


def _wire_fake_battle(runner, tmp_path, mode="term"):
    """Swap the runner's spawn + GPU unload for an offline stand-in that
    keeps every other part of start/stop (gate, status file, waiter) real."""
    marker = tmp_path / f"battle-{mode}.marker"
    script = tmp_path / "fake_battle.py"
    script.write_text(_FAKE_BATTLE)
    calls = {"unload": 0, "cmd": None, "env": None}
    real_popen = subprocess.Popen

    def _popen(cmd, **kw):
        calls["cmd"], calls["env"] = cmd, kw.get("env")
        assert kw.get("start_new_session") is True
        return real_popen([sys.executable, str(script), str(marker), mode], **kw)

    def _unload():
        calls["unload"] += 1

    runner._popen = _popen
    runner._unload_gpu = _unload
    runner._vram_used_mb = None  # don't poll the real card from a unit test

    def _wait_for(text, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if marker.exists() and marker.read_text() == text:
                return True
            time.sleep(0.05)
        return False

    return calls, marker, _wait_for


def test_zoids_endpoints_require_auth(app_and_client):
    _, client = app_and_client
    assert client.get("/zoids/status").status_code == 401
    assert client.post("/zoids/schedule", json={"enabled": False}).status_code == 401
    assert client.post("/zoids/start", json={}).status_code == 401
    assert client.post("/zoids/stop", json={}).status_code == 401
    bad = {"Authorization": "Bearer nope"}
    assert client.get("/zoids/status", headers=bad).status_code == 401
    assert client.post("/zoids/start", json={}, headers=bad).status_code == 401
    assert not zoids_runner.battle_running()


def test_schedule_toggle_persists_and_unifies_with_pause(app_and_client, tmp_path):
    _, client = app_and_client
    st = client.get("/zoids/status", headers=H).get_json()
    assert st["schedule_enabled"] is True and st["running"] is False  # default ON
    assert st["active_chat_guard_min"] == 15.0

    r = client.post("/zoids/schedule", json={"enabled": False}, headers=H)
    assert r.status_code == 200 and r.get_json()["schedule_enabled"] is False
    assert get_state_db(tmp_path).get_zoids_schedule_enabled() is False  # in SQLite

    assert client.post("/zoids/schedule", json={"enabled": "yes"}, headers=H).status_code == 400
    assert client.post("/zoids/schedule", json={}, headers=H).status_code == 400

    # The old indefinite "Paused" pill reads as schedule OFF; switching ON lifts it.
    db = get_state_db(tmp_path)
    db.save_controls_patch({"zoids_schedule_enabled": True})
    db.set_battles_pause("paused")
    assert client.get("/zoids/status", headers=H).get_json()["schedule_enabled"] is False
    r = client.post("/zoids/schedule", json={"enabled": True}, headers=H).get_json()
    assert r["schedule_enabled"] is True and r["pause_mode"] == "active"


def test_chat_turn_records_last_user_chat_ts(app_and_client, tmp_path):
    _, client = app_and_client
    before = time.time()
    client.post("/chat", json={"message": ""}, headers=H)  # empty -> 400, still a user turn
    ts = get_state_db(tmp_path).get_last_user_chat_ts()
    assert ts is not None and ts >= before - 1
    assert client.get("/zoids/status", headers=H).get_json()["last_user_chat_ts"] == pytest.approx(ts)


def test_start_unloads_gpu_blocks_second_start_and_chat_then_stop_restores(app_and_client, tmp_path):
    app, client = app_and_client
    runner = app.config["ZOIDS_MANUAL_RUNNER"]
    calls, marker, wait_for = _wire_fake_battle(runner, tmp_path, mode="term")

    r = client.post("/zoids/start", json={"max_bouts": 2}, headers=H)
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["running"] is True and body["source"] == "manual" and body["gate_active"] is True
    assert calls["unload"] == 1
    assert calls["env"]["MAGIC_APPROVAL_HEADLESS_DENY"] == "1"
    assert calls["env"]["ZOID_SOURCE"] == "manual"
    assert "--v2" in calls["cmd"] and "--no-commit" in calls["cmd"]
    assert calls["cmd"][calls["cmd"].index("--max-wall-minutes") + 1] == "90"  # not zoid_loop's 180
    assert calls["cmd"][calls["cmd"].index("--max-bouts") + 1] == "2"
    assert wait_for("started")

    # Concurrent start -> 409; chat -> clean busy reply; GPU loads refused.
    r2 = client.post("/zoids/start", json={}, headers=H)
    assert r2.status_code == 409 and "already running" in r2.get_json()["error"]
    rc = client.post("/chat", json={"message": "hi"}, headers=H)
    assert rc.status_code == 409
    assert rc.get_json()["error"] == zoids_runner.BUSY_MESSAGE
    rs = client.post("/chat/stream", json={"message": "hi"}, headers=H)
    assert rs.status_code == 409 and rs.get_json()["busy"] == "zoids_battle"
    with pytest.raises(zoids_runner.BattleGateActive):
        zoids_runner.check_gpu_gate()

    live = json.loads((tmp_path / "data" / "magic" / "zoids_live_status.json").read_text())
    assert live["running"] is True and live["source"] == "manual"

    rstop = client.post("/zoids/stop", headers=H)
    assert rstop.status_code == 200
    sb = rstop.get_json()
    assert sb["stop"]["stopped"] is True and sb["stop"]["killed"] is False
    assert marker.read_text() == "sigterm"  # graceful SIGTERM, not SIGKILL
    assert sb["running"] is False and sb["gate_active"] is False
    assert not zoids_runner.battle_running()
    zoids_runner.check_gpu_gate()  # chat may load the GPU again
    assert client.post("/chat", json={"message": ""}, headers=H).status_code != 409


def test_stop_falls_back_to_sigkill_when_battle_ignores_sigterm(app_and_client, tmp_path):
    app, _ = app_and_client
    runner = app.config["ZOIDS_MANUAL_RUNNER"]
    _, marker, wait_for = _wire_fake_battle(runner, tmp_path, mode="ignore")
    runner.start()
    assert wait_for("started")
    t0 = time.monotonic()
    res = runner.stop(grace_s=0.5)
    assert res["stopped"] is True and res["killed"] is True
    assert res["exit_code"] == -signal.SIGKILL
    assert time.monotonic() - t0 < 8.0
    assert not runner.is_running() and not zoids_runner.battle_running()


def test_waiter_clears_gate_when_battle_exits_on_its_own(app_and_client, tmp_path):
    app, client = app_and_client
    runner = app.config["ZOIDS_MANUAL_RUNNER"]
    _wire_fake_battle(runner, tmp_path, mode="quick")
    assert client.post("/zoids/start", json={}, headers=H).status_code == 200
    deadline = time.monotonic() + 10
    while zoids_runner.battle_running() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not zoids_runner.battle_running()
    st = client.get("/zoids/status", headers=H).get_json()
    assert st["running"] is False
    assert runner.last_exit_code == 0


def test_start_failure_clears_gate(app_and_client):
    app, client = app_and_client
    runner = app.config["ZOIDS_MANUAL_RUNNER"]

    def _boom():
        raise RuntimeError("cuda busy")
    runner._unload_gpu = _boom
    r = client.post("/zoids/start", json={}, headers=H)
    assert r.status_code == 500 and "cuda busy" in r.get_json()["error"]
    assert not zoids_runner.battle_running()
    assert client.post("/zoids/start", json={"max_bouts": "x"}, headers=H).status_code == 400


def test_start_stop_start_again_cycle(app_and_client, tmp_path):
    """Regression (2026-11-29): after a Stop, the live status kept
    stop_requested=true with running=false, which made the app disable its
    "Start Battle Now" button forever. A full Start -> Stop (SIGTERM) -> Start
    cycle must work and report a clean idle state in between."""
    app, client = app_and_client
    runner = app.config["ZOIDS_MANUAL_RUNNER"]
    _, marker, wait_for = _wire_fake_battle(runner, tmp_path, mode="term")

    assert client.post("/zoids/start", json={}, headers=H).status_code == 200
    assert wait_for("started")
    stop = client.post("/zoids/stop", headers=H).get_json()
    assert stop["stop"]["stopped"] is True and marker.read_text() == "sigterm"

    idle = client.get("/zoids/status", headers=H).get_json()
    assert idle["running"] is False
    assert idle["stop_requested"] is False      # the flag that disabled Start
    assert idle["last_error"] == ""             # a requested stop is not an error
    live = json.loads((tmp_path / "data" / "magic" / "zoids_live_status.json").read_text())
    assert live["stop_requested"] is False and live["running"] is False

    marker.unlink()
    again = client.post("/zoids/start", json={}, headers=H)
    assert again.status_code == 200, again.get_json()
    body = again.get_json()
    assert body["running"] is True and body["stop_requested"] is False and body["gate_active"] is True
    assert wait_for("started")
    assert client.post("/chat", json={"message": "hi"}, headers=H).status_code == 409
    stop2 = client.post("/zoids/stop", headers=H).get_json()
    assert stop2["stop"]["stopped"] is True and stop2["running"] is False
    assert not zoids_runner.battle_running()


def test_start_reaps_stale_stop_flag_and_dead_pid(app_and_client, tmp_path):
    """The exact on-disk state found live: running=false, stop_requested=true
    (and a crashed run's running=true with a dead pid) must not block Start."""
    app, client = app_and_client
    runner = app.config["ZOIDS_MANUAL_RUNNER"]
    _, _, wait_for = _wire_fake_battle(runner, tmp_path, mode="term")
    zoids_runner.write_live_status(tmp_path, running=False, pid=117630, source="manual",
                                   current_bout=1, total_bouts=4, stop_requested=True, stopped_early=True)
    assert client.get("/zoids/status", headers=H).get_json()["stop_requested"] is False
    assert client.post("/zoids/start", json={}, headers=H).status_code == 200
    assert wait_for("started")
    runner.stop(grace_s=2.0)

    zoids_runner.write_live_status(tmp_path, running=True, pid=2**22 + 999, source="manual", stop_requested=True)
    r = client.post("/zoids/start", json={}, headers=H)
    assert r.status_code == 200, r.get_json()
    assert wait_for("started")
    runner.stop(grace_s=2.0)


def test_battle_that_crashes_surfaces_last_error(app_and_client, tmp_path):
    app, client = app_and_client
    runner = app.config["ZOIDS_MANUAL_RUNNER"]
    script = tmp_path / "crash.py"
    script.write_text("import sys\nprint('Traceback: zoid_loop exploded', flush=True)\nsys.exit(3)\n")
    real_popen = subprocess.Popen
    runner._popen = lambda cmd, **kw: real_popen([sys.executable, str(script)], **kw)
    runner._unload_gpu = lambda: None
    runner._vram_used_mb = None
    assert client.post("/zoids/start", json={}, headers=H).status_code == 200
    deadline = time.monotonic() + 10
    while zoids_runner.battle_running() and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.1)
    st = client.get("/zoids/status", headers=H).get_json()
    assert st["running"] is False and st["gate_active"] is False
    assert st["last_exit_code"] == 3
    assert "exited with code 3" in st["last_error"] and "zoid_loop exploded" in st["last_error"]
    assert st["last_log"].endswith(".log")
    # A fresh start clears the old error.
    _, _, wait_for = _wire_fake_battle(runner, tmp_path, mode="term")
    assert client.post("/zoids/start", json={}, headers=H).status_code == 200
    assert client.get("/zoids/status", headers=H).get_json()["last_error"] == ""
    assert wait_for("started")
    runner.stop(grace_s=2.0)


def test_launch_failure_is_reported_in_status(app_and_client):
    app, client = app_and_client
    runner = app.config["ZOIDS_MANUAL_RUNNER"]
    runner._unload_gpu = lambda: None

    def _nope(cmd, **kw):
        raise FileNotFoundError("venv/bin/python")
    runner._popen = _nope
    r = client.post("/zoids/start", json={}, headers=H)
    assert r.status_code == 500
    st = client.get("/zoids/status", headers=H).get_json()
    assert "FileNotFoundError" in st["last_error"] and st["running"] is False
    assert not zoids_runner.battle_running()


def test_stale_live_status_with_dead_pid_reads_as_idle(tmp_path):
    zoids_runner.write_live_status(tmp_path, running=True, pid=2**22 + 12345, source="nightly")
    st = zoids_runner.read_live_status(tmp_path)
    assert st["running"] is False and st.get("stale") is True


# ------------------------------------------------- deploy/zoid-nightly.sh

def _run_nightly(tmp_path, env_extra=None):
    """Run the real deploy/zoid-nightly.sh against a temp root, with a fake
    `systemctl` on PATH that records any call (a skip must never reach it)."""
    root = tmp_path / "root"
    (root / "data").mkdir(parents=True, exist_ok=True)
    fakebin = tmp_path / "bin"
    fakebin.mkdir(exist_ok=True)
    called = tmp_path / "systemctl.called"
    for tool in ("systemctl", "curl"):
        p = fakebin / tool
        p.write_text(f"#!/usr/bin/env bash\necho \"$0 $*\" >> {called}\nexit 1\n")
        p.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in ("MAGIC_STATE_DB", "MAGIC_TOKEN")}
    env.update({
        "PATH": f"{fakebin}:{env.get('PATH', '')}",
        "ZOID_ROOT": str(root),
        "ZOID_PYTHON": sys.executable,
        "ZOID_PYTHONPATH": str(REPO),
        "ZOID_DRY_RUN": "1",
    })
    env.update(env_extra or {})
    r = subprocess.run(["bash", str(REPO / "deploy" / "zoid-nightly.sh")], env=env,
                       capture_output=True, text=True, timeout=60)
    logs = list((root / "data" / "zoid").glob("nightly-*.log"))
    text = logs[0].read_text() if logs else ""
    return r.returncode, text, called.exists()


def test_nightly_skips_when_schedule_disabled_without_touching_service(tmp_path):
    root = tmp_path / "root"
    get_state_db(root).set_zoids_schedule_enabled(False)
    rc, log, touched = _run_nightly(tmp_path)
    assert rc == 0
    assert "skipped: schedule disabled" in log
    assert "dry-run" not in log
    assert not touched  # never called systemctl/curl -> magic.service untouched


def test_nightly_skips_when_app_paused(tmp_path):
    get_state_db(tmp_path / "root").set_battles_pause("skip_tonight")
    rc, log, touched = _run_nightly(tmp_path)
    assert rc == 0 and "skipped: schedule disabled" in log and not touched


def test_nightly_skips_when_user_chatted_recently(tmp_path):
    get_state_db(tmp_path / "root").note_user_chat(time.time() - 5 * 60)  # 5 min ago
    rc, log, touched = _run_nightly(tmp_path)
    assert rc == 0
    assert "skipped: user active in chat" in log
    assert not touched


def test_nightly_runs_when_last_chat_older_than_guard(tmp_path):
    get_state_db(tmp_path / "root").note_user_chat(time.time() - 20 * 60)  # 20 min ago
    rc, log, touched = _run_nightly(tmp_path)
    assert rc == 0
    assert "dry-run: would start battle" in log
    assert "skipped" not in log
    # ...and the guard window is configurable
    rc, log, _ = _run_nightly(tmp_path, {"ZOID_ACTIVE_CHAT_GUARD_MIN": "30"})
    assert "skipped: user active in chat" in log


def test_nightly_skips_while_manual_battle_running(tmp_path):
    zoids_runner.write_live_status(tmp_path / "root", running=True, pid=os.getpid(), source="manual")
    rc, log, touched = _run_nightly(tmp_path)
    assert rc == 0 and "skipped: manual battle already running" in log and not touched


# ---------------------------------------------------- zoids_v2 SIGTERM

def _repo(dst: Path) -> Path:
    dst.mkdir(parents=True, exist_ok=True)
    (dst / "mod.py").write_text("def add(a, b):\n    return a - b\n")
    (dst / "test_mod.py").write_text("from mod import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    return dst


def test_stop_shield_defers_sigterm_until_write_completes():
    zoids_v2._reset_stop_state()
    done = []
    with pytest.raises(zoids_v2.ZoidStopRequested):
        with zoids_v2._stop_shield():
            zoids_v2._sigterm_handler(signal.SIGTERM, None)  # must NOT raise mid-write
            done.append("write finished")
    assert done == ["write finished"]
    # A second SIGTERM after the first only sets the flag.
    zoids_v2._sigterm_handler(signal.SIGTERM, None)
    assert zoids_v2.stop_requested()
    zoids_v2._reset_stop_state()


def test_sigterm_mid_run_keeps_completed_bouts_and_writes_partial_digest(tmp_path):
    store = Store(tmp_path / "store")
    repo_a, repo_b, repo_c = (_repo(tmp_path / n) for n in ("a", "b", "c"))
    prev = signal.getsignal(signal.SIGTERM)

    class _Model:
        name = "gemma4-26b-a4b"

        def complete(self, messages, system=None, max_tokens=4096, grammar=None, think=None):
            opening = messages[0]["content"] if messages else ""
            if "TARGET-B" in opening:
                os.kill(os.getpid(), signal.SIGTERM)  # "Stop Battle" lands mid-bout
                time.sleep(0.2)
                raise AssertionError("SIGTERM should have interrupted this bout")
            if any("AUTO-CHECK after your edit (all green)" in m.get("content", "") for m in messages):
                return ModelReply(text="DONE\nFixed.", meta={})
            return ModelReply(
                text='ACTION: edit_file\n```json\n{"path": "mod.py", "search": "return a - b", "replace": "return a + b"}\n```',
                meta={},
            )

    def _tgt(name, repo, tag):
        return {"name": name, "repo": repo, "verifier": PytestVerifier(), "step_budget": 6,
                "phase_gate": False, "grammar_constrained": False,
                "task": Task(id=name, prompt=f"Fix add in mod.py {tag}", verify_cmd="python -m pytest -q")}

    logs: list[str] = []
    digest = zoids_v2.run_nightly_v2(
        store, _Model(),
        [_tgt("alpha", repo_a, "TARGET-A"), _tgt("bravo", repo_b, "TARGET-B"), _tgt("charlie", repo_c, "TARGET-C")],
        max_bouts=3, log=logs.append,
    )
    # Handler restored; the process was not killed.
    assert signal.getsignal(signal.SIGTERM) == prev
    assert digest["stopped_early"] is True
    names = [b["target_name"] for b in digest["bouts"]]
    assert names == ["alpha"]  # alpha completed + kept; bravo interrupted; charlie never ran
    assert all(b["passed"] for b in digest["bouts"])
    assert any("SIGTERM" in m for m in logs)

    # Digest JSONL + scheduler JSON are intact and parseable.
    lines = (store.root / "data" / "magic" / "battle_digests.jsonl").read_text().splitlines()
    last = json.loads(lines[-1])
    assert last["stopped_early"] is True and last["run_id"] == digest["run_id"]
    sched = json.loads((Path(store.magic_dir) / "zoids_scheduler.json").read_text())
    for n in names:
        assert sched["targets"][n]["attempts"] >= 1
    live = zoids_runner.read_live_status(store.root)
    assert live["running"] is False and live["stopped_early"] is True
    assert not zoids_v2.stop_requested()  # reset for the next run
