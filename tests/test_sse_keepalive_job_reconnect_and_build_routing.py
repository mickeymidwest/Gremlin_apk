"""Regression tests for SSE 10s keepalive, job_id/Last-Event-ID replay, and /build Hive routing."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path


def _parse_sse_events(raw_text: str) -> tuple[int, list[tuple[int | None, dict]]]:
    keepalives = 0
    events: list[tuple[int | None, dict]] = []
    cur_id: int | None = None
    for line in raw_text.splitlines():
        if line.strip() == ": keepalive":
            keepalives += 1
        elif line.startswith("id:"):
            try:
                cur_id = int(line.split(":", 1)[1].strip())
            except ValueError:
                cur_id = None
        elif line.startswith("data:"):
            payload = line.split(":", 1)[1].strip()
            if payload:
                events.append((cur_id, json.loads(payload)))
                cur_id = None
    return keepalives, events


def _make_reg_and_app(tmp_path: Path, backend):
    from magic_core import server
    from magic_core.registry import ModelRegistry
    from magic_core.router import Router

    reg = ModelRegistry()
    reg.backends["magic"] = backend
    loop = server.start_background_loop()
    app = server.create_app(reg, Router(reg), tmp_path, loop, token="tok", admin_token="adm")
    return reg, loop, app, app.test_client()


def test_sse_keepalive_default_and_slow_streams(tmp_path, monkeypatch):
    from magic_core import adversarial_gate, server
    from magic_core.magic import reply as magic_reply
    from magic_core.backends.base import GenerationResult, ModelBackend, ModelInfo
    from magic_core.magic import hydra as hydra_mod

    assert server._SSE_KEEPALIVE_INTERVAL_S == 10.0
    monkeypatch.setattr(server, "_SSE_KEEPALIVE_INTERVAL_S", 0.05)

    class _SlowChatAndDeepBackend(ModelBackend):
        async def generate(self, prompt, **kw):
            await asyncio.sleep(0.22)
            return GenerationResult(text="Deep slow result ready.", model="qwen3-30b-a3b")

        async def generate_stream(self, prompt, **kw):
            await asyncio.sleep(0.22)
            yield "Chunked "
            yield "chat answer."

    async def _slow_answer_stream(be, msg, project_root, **kw):
        await asyncio.sleep(0.22)
        yield ("delta", "Streamed ")
        yield ("done", {"answer": "Streamed slow answer.", "action": "chat", "action_ok": True, "ok": True, "source": "magic"})

    monkeypatch.setattr(magic_reply, "answer_stream", _slow_answer_stream)
    monkeypatch.setattr(hydra_mod, "deep_ram_check", lambda reg: (True, 16000.0, 8000.0))

    async def _slow_adversarial_build(router, magic_root, target_dir, goal, model_names, **kw):
        from magic_core import build_project
        build_project._emit_progress("worktree", "WORKTREE: Creating isolated sandbox", str(target_dir))
        await asyncio.sleep(0.22)
        build_project._emit_progress("gate_3", "GATE 3: Real Runtime Verification Gate", "passed")
        return {
            "ok": True,
            "passed": True,
            "answer": "Hive slow build passed all 3 gates.",
            "target": str(target_dir),
            "files_changed": ["app.py"],
            "stage_trace": ["WORKTREE", "VERIFIER", "BUILDER", "GATE 1", "GATE 2", "GATE 3", "PASS"],
            "verify_stack": "python",
            "verify_command": "pytest -q",
            "commit_sha": "abc1234",
        }

    monkeypatch.setattr(adversarial_gate, "run_adversarial_build", _slow_adversarial_build)

    reg, loop, _app, client = _make_reg_and_app(
        tmp_path, _SlowChatAndDeepBackend(ModelInfo(name="magic", kind="local"))
    )
    reg.backends["qwen3-30b-a3b"] = _SlowChatAndDeepBackend(ModelInfo(name="qwen3-30b-a3b", kind="local"))
    hdr = {"Authorization": "Bearer tok"}
    try:
        # 1) /chat/stream keepalive
        r_chat = client.post("/chat/stream", json={"message": "hello slow chat"}, headers=hdr)
        assert r_chat.status_code == 200
        ka_c, ev_c = _parse_sse_events(r_chat.get_data(as_text=True))
        assert ka_c >= 2
        done_c = next(p for _, p in ev_c if p.get("type") == "done")
        assert done_c["answer"] == "Streamed slow answer."
        assert done_c.get("job_id")

        # 2) /build/stream keepalive
        r_build = client.post(
            "/build/stream",
            json={"message": "/build slow-app: build slow app", "source": "builds_tab"},
            headers=hdr,
        )
        assert r_build.status_code == 200
        assert r_build.headers.get("X-Magic-Job-Id")
        ka_b, ev_b = _parse_sse_events(r_build.get_data(as_text=True))
        assert ka_b >= 2
        done_b = next(p for _, p in ev_b if p.get("type") == "done")
        assert done_b["ok"] is True
        assert "passed all 3 gates" in done_b["answer"]

        # 3) /deep/stream keepalive
        r_deep = client.post("/deep/stream", json={"message": "hard question"}, headers=hdr)
        assert r_deep.status_code == 200
        assert r_deep.headers.get("X-Magic-Job-Id")
        ka_d, ev_d = _parse_sse_events(r_deep.get_data(as_text=True))
        assert ka_d >= 2
        done_d = next(p for _, p in ev_d if p.get("type") == "done")
        assert "Deep slow result ready." in done_d["answer"]
    finally:
        loop.call_soon_threadsafe(loop.stop)


def test_stream_job_reconnect_with_last_event_id_replays_missed_stages_from_sqlite(tmp_path, monkeypatch):
    from magic_core import adversarial_gate, build_project, server
    from magic_core.backends.base import ModelBackend, ModelInfo
    from magic_core.stream_jobs import StreamJobManager

    # Part A: SQLite persistence across manager restarts
    mgr1 = StreamJobManager(tmp_path)
    j = mgr1.create_job("hive_build", prompt="/build demo: test")
    s1 = mgr1.append_event(j.job_id, "activity", {"stage": "worktree", "label": "WORKTREE: Sandbox created", "detail": ""})
    s2 = mgr1.append_event(j.job_id, "activity", {"stage": "verifier", "label": "VERIFIER: Locked spec", "detail": ""})
    s3 = mgr1.append_event(j.job_id, "activity", {"stage": "builder", "label": "BUILDER: Writing code", "detail": ""})
    s4 = mgr1.append_event(j.job_id, "activity", {"stage": "gate_2", "label": "GATE 2: Locked tests", "detail": ""})
    s5 = mgr1.finish_job(j.job_id, {"answer": "Hive passed", "action": "build", "ok": True})
    assert [s1, s2, s3, s4, s5] == [1, 2, 3, 4, 5]

    mgr2 = StreamJobManager(tmp_path)  # fresh in-memory cache -> loads from SQLite
    replayed = list(mgr2.stream_sse(j.job_id, last_event_id=s2))
    assert len(replayed) == 3  # BUILDER, GATE 2, done
    _, parsed = _parse_sse_events("".join(replayed))
    assert [seq for seq, _ in parsed] == [3, 4, 5]
    assert [p.get("label") or p.get("type") for _, p in parsed] == [
        "BUILDER: Writing code",
        "GATE 2: Locked tests",
        "done",
    ]

    # Part B: End-to-end HTTP reconnect on /jobs/<job_id>/stream & /chat/stream with Last-Event-ID
    monkeypatch.setattr(server, "_SSE_KEEPALIVE_INTERVAL_S", 0.05)
    stage_one_emitted = threading.Event()
    allow_finish = threading.Event()

    class _NoChatBackend(ModelBackend):
        async def generate(self, *a, **kw):
            raise AssertionError("Plain generate should not run for Hive build")

    async def _staged_build(router, magic_root, target_dir, goal, model_names, **kw):
        build_project._emit_progress("worktree", "WORKTREE: Creating isolated git worktree", str(target_dir))
        build_project._emit_progress("verifier", "VERIFIER: Writing spec-only tests", "python")
        stage_one_emitted.set()
        assert allow_finish.wait(timeout=5.0)
        build_project._emit_progress("red", "RED: Initial test failed as expected", "")
        build_project._emit_progress("builder", "BUILDER: Implemented solution", "")
        build_project._emit_progress("gate_1", "GATE 1: Static & Compile Gate", "")
        build_project._emit_progress("gate_2", "GATE 2: Locked Acceptance Gate", "")
        build_project._emit_progress("gate_3", "GATE 3: Runtime Gate", "")
        return {
            "ok": True,
            "passed": True,
            "answer": "Hive 5-stage build completed after reconnect.",
            "target": str(target_dir),
            "files_changed": ["main.py"],
            "stage_trace": ["WORKTREE", "VERIFIER", "RED", "BUILDER", "GATE 1", "GATE 2", "GATE 3", "PASS"],
        }

    monkeypatch.setattr(adversarial_gate, "run_adversarial_build", _staged_build)
    _reg, loop, app, client = _make_reg_and_app(tmp_path, _NoChatBackend(ModelInfo(name="magic", kind="local")))
    hdr = {"Authorization": "Bearer tok"}
    try:
        # Consume /build/stream in a background thread just to get job_id while build pauses
        mgr = server.stream_jobs.get_job_manager(tmp_path)
        job = mgr.create_job("hive_build", prompt="/build demo: staged", job_id="job-pre-wait")
        mgr.finish_job(job.job_id, {"answer": "ignored", "ok": True})

        first_holder: dict = {}

        def _run_initial():
            with app.test_client() as c1:
                resp = c1.post("/build/stream", json={"message": "/build demo: reconnect test"}, headers=hdr)
                first_holder["job_id"] = resp.headers.get("X-Magic-Job-Id")
                first_holder["raw"] = resp.get_data(as_text=True)

        t1 = threading.Thread(target=_run_initial, daemon=True)
        t1.start()
        assert stage_one_emitted.wait(timeout=3.0)
        # Wait briefly for SQLite write of VERIFIER event
        deadline = time.time() + 2.0
        target_job_id = ""
        seq_at_verifier = 0
        while time.time() < deadline:
            # Find the active hive_build job via SQLite index
            with mgr._db._read_conn() as conn:
                rows = conn.execute(
                    "SELECT job_id FROM stream_jobs WHERE kind = 'hive_build' AND job_id != ? ORDER BY created_at DESC",
                    (job.job_id,),
                ).fetchall()
            if rows:
                cand_id = rows[0][0]
                evs = mgr.get_events_since(cand_id, 0)
                ver_evs = [e for e in evs if "VERIFIER" in str(e["payload"].get("label", ""))]
                if ver_evs:
                    target_job_id = cand_id
                    seq_at_verifier = ver_evs[0]["seq"]
                    break
            time.sleep(0.02)

        assert target_job_id and seq_at_verifier >= 2
        allow_finish.set()
        t1.join(timeout=5.0)
        assert first_holder.get("job_id") == target_job_id

        # Reconnect AFTER VERIFIER using Last-Event-ID header on GET /jobs/<job_id>/stream
        r_resume = client.get(
            f"/jobs/{target_job_id}/stream",
            headers={**hdr, "Last-Event-ID": str(seq_at_verifier)},
        )
        assert r_resume.status_code == 200
        _, resumed_evs = _parse_sse_events(r_resume.get_data(as_text=True))
        resumed_seqs = [seq for seq, _ in resumed_evs]
        assert all(seq > seq_at_verifier for seq in resumed_seqs)
        labels = [p.get("label") or p.get("type") for _, p in resumed_evs]
        assert not any("WORKTREE" in lbl or "VERIFIER" in lbl for lbl in labels)
        assert any("BUILDER" in lbl for lbl in labels)
        assert any("GATE 3" in lbl for lbl in labels)
        assert any(p.get("type") == "done" and "after reconnect" in p.get("answer", "") for _, p in resumed_evs)

        # Also verify resuming via POST /chat/stream with {"job_id": ..., "last_event_id": ...}
        r_chat_resume = client.post(
            "/chat/stream",
            json={"job_id": target_job_id, "last_event_id": seq_at_verifier},
            headers=hdr,
        )
        assert r_chat_resume.status_code == 200
        _, chat_resumed_evs = _parse_sse_events(r_chat_resume.get_data(as_text=True))
        assert [seq for seq, _ in chat_resumed_evs] == resumed_seqs
    finally:
        allow_finish.set()
        loop.call_soon_threadsafe(loop.stop)


def test_build_and_builds_tab_route_directly_to_5_stage_hive_gate_not_plain_chat(tmp_path, monkeypatch):
    from magic_core import adversarial_gate, intent as intent_mod
    from magic_core.magic import reply as magic_reply
    from magic_core.backends.base import ModelBackend, ModelInfo
    from magic_core.magic import hydra as hydra_mod

    class _FailChatAndDeepBackend(ModelBackend):
        async def generate(self, *a, **kw):
            raise AssertionError("Plain chat or Deep markdown output must NEVER run for /build!")

        async def generate_stream(self, *a, **kw):
            raise AssertionError("Plain stream must NEVER run for /build!")
            yield ""

    async def _fail_answer_stream(*a, **kw):
        raise AssertionError("magic_reply.answer_stream must NEVER run for /build!")
        yield ("delta", "")

    async def _fail_classify(*a, **kw):
        raise AssertionError("intent.classify must NEVER hijack /build or builds_tab!")

    monkeypatch.setattr(magic_reply, "answer_stream", _fail_answer_stream)
    monkeypatch.setattr(intent_mod, "classify", _fail_classify)
    monkeypatch.setattr(hydra_mod, "deep_ram_check", lambda reg: (True, 16000.0, 8000.0))

    hive_calls: list[tuple[str, str]] = []

    async def _fake_hive_build(router, magic_root, target_dir, goal, model_names, **kw):
        hive_calls.append((goal, str(target_dir)))
        return {
            "ok": True,
            "passed": True,
            "answer": f"HIVE VERIFIED: {goal}",
            "target": str(target_dir),
            "files_changed": ["widget.py"],
            "stage_trace": ["WORKTREE", "VERIFIER", "BUILDER", "GATE 1", "GATE 2", "GATE 3", "PASS"],
            "verify_stack": "python",
            "verify_command": "pytest -q",
            "commit_sha": "deadbeef",
        }

    monkeypatch.setattr(adversarial_gate, "run_adversarial_build", _fake_hive_build)
    reg, loop, _app, client = _make_reg_and_app(
        tmp_path, _FailChatAndDeepBackend(ModelInfo(name="magic", kind="local"))
    )
    reg.backends["qwen3-30b-a3b"] = _FailChatAndDeepBackend(ModelInfo(name="qwen3-30b-a3b", kind="local"))
    hdr = {"Authorization": "Bearer tok"}
    try:
        # 1) /chat with explicit /build
        r1 = client.post("/chat", json={"message": "/build tool-a: write widget a"}, headers=hdr)
        assert r1.status_code == 200
        d1 = r1.get_json()
        assert d1["ok"] is True
        assert d1["action"] == "build"
        assert "HIVE VERIFIED: write widget a" in d1["answer"]
        assert d1["stage_trace"] == ["WORKTREE", "VERIFIER", "BUILDER", "GATE 1", "GATE 2", "GATE 3", "PASS"]

        # 2) /chat/stream with explicit /build
        r2 = client.post("/chat/stream", json={"message": "/build tool-b: write widget b"}, headers=hdr)
        assert r2.status_code == 200
        _, ev2 = _parse_sse_events(r2.get_data(as_text=True))
        done2 = next(p for _, p in ev2 if p.get("type") == "done")
        assert done2["action"] == "build"
        assert "HIVE VERIFIED: write widget b" in done2["answer"]

        # 3) /deep with explicit /build (never falls back to Deep markdown)
        r3 = client.post("/deep", json={"message": "/build tool-c: write widget c"}, headers=hdr)
        assert r3.status_code == 200
        d3 = r3.get_json()
        assert d3["action"] == "build"
        assert "HIVE VERIFIED: write widget c" in d3["answer"]

        # 4) /deep/stream with explicit /build
        r4 = client.post("/deep/stream", json={"message": "/build tool-d: write widget d"}, headers=hdr)
        assert r4.status_code == 200
        _, ev4 = _parse_sse_events(r4.get_data(as_text=True))
        done4 = next(p for _, p in ev4 if p.get("type") == "done")
        assert done4["action"] == "build"
        assert "HIVE VERIFIED: write widget d" in done4["answer"]

        # 5) /build/stream triggered from Android Builds tab (`source="builds_tab"`)
        r5 = client.post(
            "/build/stream",
            json={
                "message": "create widget e",
                "name": "tool-e",
                "goal": "write widget e",
                "source": "builds_tab",
            },
            headers=hdr,
        )
        assert r5.status_code == 200
        _, ev5 = _parse_sse_events(r5.get_data(as_text=True))
        done5 = next(p for _, p in ev5 if p.get("type") == "done")
        assert done5["action"] == "build"
        assert "HIVE VERIFIED: write widget e" in done5["answer"]

        assert [g for g, _ in hive_calls] == [
            "write widget a",
            "write widget b",
            "write widget c",
            "write widget d",
            "write widget e",
        ]
    finally:
        loop.call_soon_threadsafe(loop.stop)


def test_android_sse_client_uses_infinite_read_timeout_and_last_event_id_resume():
    repo_root = Path(__file__).resolve().parent.parent
    magic_client = (repo_root / "android/app/src/main/java/com/gremlin/app/MagicClient.kt").read_text(encoding="utf-8")
    main_activity = (repo_root / "android/app/src/main/java/com/gremlin/app/MainActivity.kt").read_text(encoding="utf-8")
    assert "desktopSseReadTimeoutMs = 0" in magic_client
    assert "readTimeout = desktopSseReadTimeoutMs" in magic_client
    assert "Last-Event-ID" in magic_client
    assert "fun buildStream(" in magic_client
    assert "fun resumeJobStream(" in magic_client
    assert "startBuildStreamTurn(" in main_activity
    assert "magicClient.resumeJobStream(" in main_activity
