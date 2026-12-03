"""PendingConfirmations TTL + is_bare_affirmative -- confirmed live
2026-09-13: mickey said "yes" to a real build proposal 7m15s after it
was made. The old 5-minute TTL had already silently expired it, so his
"yes" fell through to ordinary chat, which improvised "Alright, let's
get this done!" and started nothing -- then fabricated "Yeah, I
finished it" when asked. Two real fixes: a much more realistic TTL,
and an honest answer for a bare "yes" with nothing pending, instead of
letting it silently do nothing while sounding like it worked."""
import time

from magic_core.intent import PendingConfirmations, Intent, is_bare_affirmative


def test_ttl_is_generous_enough_for_a_real_human_decision():
    # the exact real-world gap that broke this live: 7m15s
    from magic_core.intent import _PENDING_TTL_SECONDS
    assert _PENDING_TTL_SECONDS >= 7 * 60 + 15


def test_confirmation_survives_a_seven_minute_gap():
    pc = PendingConfirmations()
    pc.put("k", Intent(action="build_project", args={"goal": "x"}))
    # simulate 7m15s passing without a real clock sleep
    pc._pending["k"] = (pc._pending["k"][0], time.time() - (7 * 60 + 15))
    assert pc.get("k") is not None


def test_confirmation_eventually_still_expires():
    pc = PendingConfirmations(ttl_seconds=5)
    pc.put("k", Intent(action="build_project", args={}))
    pc._pending["k"] = (pc._pending["k"][0], time.time() - 10)
    assert pc.get("k") is None


def test_bare_affirmatives_detected():
    for msg in ("yes", "Yes", "yeah", "yep", "sure", "ok", "do it", "confirmed", "  yes  "):
        assert is_bare_affirmative(msg), msg


def test_a_fuller_message_is_not_a_bare_affirmative():
    # these carry their own content -- classify() should get a real
    # shot at them as standalone requests, not be shortcut around
    for msg in ("Yes build it now", "yes I like turtles", "yes please fix the router too"):
        assert not is_bare_affirmative(msg), msg


def test_empty_message_is_not_a_bare_affirmative():
    assert not is_bare_affirmative("")
    assert not is_bare_affirmative(None)


def test_casual_affirmatives_and_negatives_match():
    from magic_core.intent import is_affirmative, is_negative

    for msg in (
        "yes",
        "yeah",
        "Yea",
        "Yea go ahead",
        "yep",
        "yup!",
        "sure",
        "ok",
        "okay",
        "go ahead",
        "do it",
        "build it",
        "run it",
        "sounds good",
        "Yes, go ahead and build it!",
        "okay, sounds good!",
    ):
        assert is_affirmative(msg), msg

    for neg in ("no", "nah", "nope", "cancel", "stop", "Stop it!", "nah never mind"):
        assert is_negative(neg), neg
        assert not is_affirmative(neg), neg


def test_pending_build_project_confirmation_and_folder_name_route_before_chat_or_run_command(tmp_path, monkeypatch):
    import asyncio
    import json
    from magic_core import actions as actions_mod, intent as intent_mod, server
    from magic_core.backends.base import ModelBackend, ModelInfo
    from magic_core.registry import ModelRegistry
    from magic_core.router import Router

    class _FailChatBackend(ModelBackend):
        async def generate(self, *a, **k):
            raise AssertionError("plain chat generate should not run for pending build_project")

        async def generate_stream(self, *a, **k):
            raise AssertionError("plain chat stream should not run for pending build_project")
            yield ""

    reg = ModelRegistry()
    reg.backends["magic"] = _FailChatBackend(ModelInfo(name="magic", kind="local"))

    classify_calls = []
    executed_builds = []

    async def _fake_classify(router, model_name, message, **kw):
        classify_calls.append(message)
        if "smartmerge" in message.lower() and not message.startswith("jellyfin-"):
            return intent_mod.Intent(
                action="build_project",
                args={"goal": "build smartmerge plugin"},
                confidence=0.95,
                needs_confirmation=True,
            )
        # Simulate classifier misrouting casual replies if it ever ran
        return intent_mod.Intent(action="run_command", args={"command": message}, confidence=0.9)

    async def _fake_execute(intent_obj, router, reg_, project_root, history=""):
        executed_builds.append((intent_obj.action, dict(intent_obj.args or {})))
        return {
            "ok": True,
            "action": intent_obj.action,
            "answer": f"Built {intent_obj.args.get('name')} cleanly.",
        }

    monkeypatch.setattr(intent_mod, "classify", _fake_classify)
    monkeypatch.setattr(actions_mod, "execute", _fake_execute)

    loop = server.start_background_loop()
    try:
        app = server.create_app(reg, Router(reg), tmp_path, loop, token="tok", admin_token="adm")
        client = app.test_client()
        hdr = {"Authorization": "Bearer tok"}

        # 1) Initial build_project request missing folder name -> asks for folder name, stores pending
        r1 = client.post("/chat", json={"message": "create smartmerge plugin"}, headers=hdr)
        assert r1.status_code == 200
        d1 = r1.get_json()
        assert d1["action"] == "build_project"
        assert "project folder" in d1["answer"].lower()
        assert classify_calls == ["create smartmerge plugin"]

        # 2) Folder-name reply "jellyfin-smartmerge" must NOT hit classify() / run_command / plain chat
        r2 = client.post("/chat/stream", json={"message": "jellyfin-smartmerge"}, headers=hdr)
        assert r2.status_code == 200
        frames2 = [json.loads(ln[6:]) for ln in r2.get_data(as_text=True).splitlines() if ln.startswith("data: ")]
        done2 = next(f for f in frames2 if f.get("type") == "done")
        assert done2["action"] == "build_project"
        assert "jellyfin-smartmerge" in done2["answer"]
        assert classify_calls == ["create smartmerge plugin"]  # never called on folder reply!

        # 3) Casual affirmative "Yea go ahead" routes straight into build_project execution
        r3 = client.post("/chat/stream", json={"message": "Yea go ahead"}, headers=hdr)
        assert r3.status_code == 200
        frames3 = [json.loads(ln[6:]) for ln in r3.get_data(as_text=True).splitlines() if ln.startswith("data: ")]
        done3 = next(f for f in frames3 if f.get("type") == "done")
        assert done3["action"] == "build_project"
        assert "jellyfin-smartmerge" in done3["answer"]
        assert executed_builds == [("build_project", {"goal": "build smartmerge plugin", "name": "jellyfin-smartmerge"})]
        assert classify_calls == ["create smartmerge plugin"]

        # 4) Verify "yep" also confirms pending build_project in /chat
        r4 = client.post("/chat", json={"message": "create another smartmerge app"}, headers=hdr)
        assert r4.status_code == 200
        r5 = client.post("/chat", json={"message": "app-two"}, headers=hdr)
        assert r5.status_code == 200 and r5.get_json()["action"] == "build_project"
        r6 = client.post("/chat", json={"message": "yep"}, headers=hdr)
        assert r6.status_code == 200
        assert r6.get_json()["action"] == "build_project"
        assert executed_builds[-1] == ("build_project", {"goal": "build smartmerge plugin", "name": "app-two"})

        # 5) Proposed folder name with dots (e.g. Jellyfin.Plugin.SmartMerge) auto-sanitizes
        # before confirmation prompt and streams SSE keepalives during slow build execution
        monkeypatch.setattr(server, "_SSE_KEEPALIVE_INTERVAL_S", 0.05)

        async def _slow_classify(router, model_name, message, **kw):
            return intent_mod.Intent(
                action="build_project",
                args={"name": "Jellyfin.Plugin.SmartMerge", "goal": "merge versions plugin"},
                confidence=0.95,
                needs_confirmation=True,
            )

        async def _slow_execute(intent_obj, router, reg_, project_root, history=""):
            await asyncio.sleep(0.18)
            executed_builds.append((intent_obj.action, dict(intent_obj.args or {})))
            return {"ok": True, "action": "build_project", "answer": "Built dotnet plugin."}

        monkeypatch.setattr(intent_mod, "classify", _slow_classify)
        monkeypatch.setattr(actions_mod, "execute", _slow_execute)

        r7 = client.post("/chat", json={"message": "build Jellyfin.Plugin.SmartMerge"}, headers=hdr)
        assert r7.status_code == 200
        d7 = r7.get_json()
        assert d7["action"] == "build_project"
        assert "jellyfin-plugin-smartmerge" in d7["answer"]

        r8 = client.post("/chat/stream", json={"message": "sounds good, build it"}, headers=hdr)
        assert r8.status_code == 200
        raw8 = r8.get_data(as_text=True)
        assert raw8.count(": keepalive") >= 2
        frames8 = [json.loads(ln[6:]) for ln in raw8.splitlines() if ln.startswith("data: ")]
        done8 = next(f for f in frames8 if f.get("type") == "done")
        assert done8["action"] == "build_project"
        assert executed_builds[-1] == (
            "build_project",
            {"name": "jellyfin-plugin-smartmerge", "goal": "merge versions plugin"},
        )
    finally:
        loop.call_soon_threadsafe(loop.stop)
