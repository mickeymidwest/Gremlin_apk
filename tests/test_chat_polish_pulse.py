"""Unit tests for the 4-part chat polish & hardware pulse pass (`feat/chat-polish-pulse`):
1. Accurate, non-redundant Honesty Check (zero false positives on reflective/hypothetical prose,
   single unified disclaimer on unbacked execution/vitals claims, grounded vitals allowed with Pulse).
2. Smart Web Search Gating, Coreference Resolution (recent turns + rolling summary), and graceful
   low-relevance fallback.
3. Automatic Rolling Thread Compaction in SQLite (`thread_summaries`), R5 `static_context` invariance,
   cleanup on clear/delete, and Private Mode isolation.
4. Lightweight Hardware Pulse Watcher (`magic_core/hardware_pulse.py`), 30-min alert cooldown,
   `GET /status` `"hardware_pulse"`, and conditional dynamic context stamp.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from magic_core import action_honesty as ah
from magic_core import autoresearch as ar
from magic_core import hardware_pulse as hp
from magic_core import history as history_mod
from magic_core import reranker as rr_mod
from magic_core import state_db as sdb_mod
from magic_core.backends import chatfmt
from magic_core.backends.base import GenerationResult, ModelBackend, ModelInfo
from magic_core import look
from magic_core.magic import grounding, reply


# ---------------------------------------------------------------------------
# Fix 1: Accurate, Non-Redundant Honesty Check
# ---------------------------------------------------------------------------


def test_honesty_check_zero_false_positives_on_reflective_and_quoted_prose(tmp_path):
    reflective_reply = (
        "Looking at myself read-only, the biggest thing I'm lacking isn't raw compute — "
        "it's proactive background awareness and tighter memory continuity.\n\n"
        "1. **Proactive System Pulse**: If I could monitor your thermals and swap in the "
        "background, I'd be able to tell you \"Hey, your fans are pinning and I just checked "
        "your logs\" before a build even slows down. Instead of you having to run `/doctor` "
        "or wait to get that 'BUILD SUCCESSFUL' message after you've checked `journalctl`, "
        "I would already know if something drifted.\n"
        "2. **Rolling Context Compaction**: When we're 30 turns deep and I've reviewed "
        "several ideas, a rolling summary keeps the thread crisp without re-prefilling."
    )
    assert ah.claims_execution(reflective_reply) == []
    assert ah.claims_web_search(reflective_reply) == []
    assert grounding.check(reflective_reply, str(tmp_path), context="profile memory") == []


def test_honesty_check_catches_real_unbacked_execution_edits_and_live_vitals(tmp_path):
    # Unbacked test run claim
    assert ah.claims_execution("I just ran pytest and 42 passed with 0 failures.")
    assert grounding.check("I just ran pytest and 42 passed.", str(tmp_path), context="")

    # Unbacked file edit claim
    assert ah.claims_execution("I edited server.py and restarted the daemon for you.")
    assert grounding.check("I edited server.py to fix the route.", str(tmp_path), context="")

    # Unbacked live hardware vitals claim when no pulse or look ran
    assert ah.claims_execution("Current CPU temp is 74°C and everything looks cool.", context="")
    assert grounding.check("Current CPU temp is 74°C right now.", str(tmp_path), context="")


def test_honesty_check_allows_vitals_when_hardware_pulse_in_context(tmp_path):
    pulse_ctx = (
        "[Hardware Pulse: CPU 74°C load 0.82 (16c) | RAM 8.4/31.2 GiB (27%) | "
        "Swap 0 MiB | GPU 61°C 14200/16384 MiB | Disk / 42% | anomalies: none]"
    )
    reply_txt = "Current CPU temp is 74°C and your RAM is sitting at 8.4 GiB used."
    assert ah.claims_execution(reply_txt, context=pulse_ctx) == []
    assert grounding.check(reply_txt, str(tmp_path), context=pulse_ctx) == []


def test_honesty_check_never_emits_two_stacked_disclaimers(monkeypatch, tmp_path):
    monkeypatch.setattr(reply, "_PLAN", False)
    monkeypatch.setattr(reply, "_REVISE", False)
    monkeypatch.setattr(reply, "_GROUNDING_CHECK", True)
    monkeypatch.setattr(reply, "_RETRY_CAPS", {"grounding": 0, "action_honesty": 0, "code_check": 0})
    monkeypatch.setattr(look, "wants", lambda *a, **k: [])
    monkeypatch.setattr(look, "workspace_probe", lambda *a, **k: ([], ""))
    monkeypatch.setattr(ar, "should_search", lambda *a, **k: False)
    monkeypatch.setattr(ar, "needs_fact_check", lambda *a, **k: False)

    # Reply that triggers BOTH grounding.check AND action_honesty.claims_execution
    fabricating = "I checked `docker ps` and the jellyfin restart worked fine. Everything's back online."

    class _FabricatingBackend(ModelBackend):
        def __init__(self):
            super().__init__(ModelInfo(name="magic", kind="local"))

        async def generate(self, *a, **kw):
            return GenerationResult(model="magic", text=fabricating)

        async def generate_stream(self, *a, **kw):
            yield fabricating

    res = asyncio.run(reply.answer(_FabricatingBackend(), "how is jellyfin?", str(tmp_path)))
    ans = res["answer"]
    has_gr = "_Heads up — I may have this wrong:" in ans
    has_ah = "(Honesty check:" in ans
    assert (1 if has_gr else 0) + (1 if has_ah else 0) == 1

    async def _collect_stream():
        done = None
        async for kind, payload in reply.answer_stream(_FabricatingBackend(), "how is jellyfin?", str(tmp_path)):
            if kind == "done":
                done = payload
        return done

    st_done = asyncio.run(_collect_stream())
    st_ans = st_done["answer"]
    has_gr_st = "_Heads up — I may have this wrong:" in st_ans
    has_ah_st = "(Honesty check:" in st_ans
    assert (1 if has_gr_st else 0) + (1 if has_ah_st else 0) == 1


# ---------------------------------------------------------------------------
# Fix 2: Smart Web Search Gating, Coreference & Graceful Fallback
# ---------------------------------------------------------------------------


def test_web_search_gating_skips_conversational_reactions_and_meta_questions():
    for msg in (
        "you can really see his growth from the show to the movie",
        "You can really see her character development from the series to the film.",
        "So looking at yourself read-only, what do you think you're lacking that would make you run smoother besides upgrading hardware?",
        "what do you think you're lacking right now?",
    ):
        assert ar.should_search(msg) is False, msg
        assert ar.can_fallback_search(msg) is False, msg
        assert ar.needs_fact_check(
            msg,
            "In the 2017 movie release, his character matured across 5 seasons and 100 episodes.",
        ) is False, msg


def test_coreference_resolution_uses_recent_turns_and_rolling_summary(monkeypatch):
    # Resolve from recent User/Magic turns
    history = (
        "Earlier in THIS ongoing conversation (most recent last -- you are continuing it, not starting over):\n"
        "User: We were just watching Hey Arnold! The Jungle Movie.\n"
        "Magic: Arnold Shortman's journey to San Lorenzo really wraps up the cliffhanger."
    )
    q1 = ar.contextual_query("who voiced him in the movie?", history=history)
    assert "arnold" in q1.lower() or "jungle" in q1.lower()

    # Resolve from rolling thread summary when recent turns are also anaphoric
    summary = "Entities/Topics: Inuyasha, Kagome Higurashi, Yashahime"
    q2 = ar.contextual_query("when did the movie come out?", history="", summary=summary)
    assert "inuyasha" in q2.lower()

    # When anaphoric pronouns cannot be resolved from either history or summary, gather() skips search
    called = {"n": 0}

    def _spy_search(*a, **k):
        called["n"] += 1
        return []

    monkeypatch.setattr(ar.web_search, "search", _spy_search)
    srcs, ev = asyncio.run(ar.gather("you can really see his growth from the show to the movie", history=""))
    assert srcs is None and ev == ""
    assert called["n"] == 0

    srcs2, ev2 = asyncio.run(ar.gather("when did he say that in the movie?", history="", summary=""))
    assert srcs2 is None and ev2 == ""
    assert called["n"] == 0


def test_low_relevance_supplementary_search_drops_cleanly(monkeypatch):
    fake_rr = rr_mod.CpuReranker(scorer=lambda q, texts: [0.0005 for _ in texts])
    fake_rr.set_enabled(True)
    monkeypatch.setattr(rr_mod, "get_reranker", lambda: fake_rr)
    monkeypatch.setattr(
        ar.web_search,
        "search",
        lambda q, limit=5: [
            {
                "title": "Generic Agricultural Growth Chart",
                "url": "https://example.com/agriculture",
                "snippet": "Crop growth rates across seasonal cycles in temperate climates.",
            },
            {
                "title": "Corporate Revenue Growth Report",
                "url": "https://example.com/finance",
                "snippet": "Quarterly earnings and growth projections for fiscal operations.",
            },
        ],
    )
    srcs, ev = asyncio.run(ar.gather("what is the release date of the Zoids New Century Blu-ray box?", force=False))
    assert srcs is None and ev == ""


# ---------------------------------------------------------------------------
# Fix 3: Automatic Rolling Thread Compaction in SQLite
# ---------------------------------------------------------------------------


def test_rolling_thread_compaction_sqlite_crud_r5_invariance_and_private_isolation(tmp_path, monkeypatch):
    db_path = tmp_path / "data" / "magic" / "magic_state.db"
    monkeypatch.setenv("MAGIC_STATE_DB", str(db_path))
    monkeypatch.setenv("MAGIC_PULSE_DISABLE", "1")

    db = sdb_mod.StateDB(db_path=db_path, project_root=tmp_path)
    db.ensure_schema()

    # Private Mode threads are NEVER stored in thread_summaries
    assert db.upsert_thread_summary("private:secret-thread", "Should never save", summarized_up_to_idx=5) is None
    assert db.get_thread_summary("private:secret-thread") is None

    ch = history_mod.ConversationHistory(str(tmp_path), max_turns=40)
    tid = "thread-anime-architecture"
    for i in range(10):
        ch.record(
            tid,
            f"Turn {i}: We are building Project Gremlin with FastAPI and discussing Inuyasha episode {i + 1}. Must keep port 8765.",
            f"Understood for turn {i}: Project Gremlin keeps port 8765 and Inuyasha episode {i + 1} is noted.",
        )

    row = asyncio.run(ch.compact_rolling(tid, summarize=None, keep_recent=4, force=True))
    assert row is not None
    assert row["summarized_up_to_idx"] == 6
    assert row["summarized_tokens"] > 0
    assert "Gremlin" in row["summary"] or "Inuyasha" in row["summary"]
    assert "8765" in row["summary"]

    db_row = db.get_thread_summary(tid)
    assert db_row is not None
    assert db_row["summarized_up_to_idx"] == 6

    rendered = ch.render(tid)
    assert "Conversation summary (earlier turns):" in rendered
    # Old compacted turn 0 is summarized, recent turn 9 is verbatim
    assert "Turn 0: We are building" not in rendered
    assert "Turn 9: We are building" in rendered

    # Verify R5 static prefix (`static_context`) is 100% byte-identical with vs without rolling summary
    _, hist_no_sum, _ = reply._build_prompt("What port did we pick?", str(tmp_path), history="")
    _, hist_with_sum, _ = reply._build_prompt("What port did we pick?", str(tmp_path), history=rendered)

    msgs_no_sum = [{"role": "system", "content": "sys"}, *hist_no_sum, {"role": "user", "content": "q"}]
    msgs_with_sum = [{"role": "system", "content": "sys"}, *hist_with_sum, {"role": "user", "content": "q"}]
    assert chatfmt.extract_static_prefix(msgs_no_sum) == chatfmt.extract_static_prefix(msgs_with_sum)

    # Confirm the summary landed in dynamic_context turn (after date_note), not static_context
    dynamic_contents = "\n".join(m["content"] for m in hist_with_sum[2:])
    assert "Conversation summary (earlier turns):" in dynamic_contents

    # Clearing the thread deletes its thread_summaries row
    ch.clear(tid)
    assert db.get_thread_summary(tid) is None


# ---------------------------------------------------------------------------
# Fix 4: Lightweight Hardware Pulse Watcher
# ---------------------------------------------------------------------------


def test_hardware_pulse_collector_cooldown_alerts_and_conditional_injection(tmp_path, monkeypatch):
    db_path = tmp_path / "data" / "magic" / "magic_state.db"
    monkeypatch.setenv("MAGIC_STATE_DB", str(db_path))

    db = sdb_mod.StateDB(db_path=db_path, project_root=tmp_path)
    db.ensure_schema()

    sample_state = {
        "cpu_cores": 16,
        "load_1m": 1.2,
        "load_5m": 1.1,
        "load_15m": 0.9,
        "cpu_temp_c": 56.0,
        "ram_total_mib": 32000.0,
        "ram_avail_mib": 22000.0,
        "ram_used_mib": 10000.0,
        "ram_total_gib": 31.2,
        "ram_avail_gib": 21.5,
        "ram_used_gib": 9.8,
        "ram_used_pct": 31.3,
        "swap_total_mib": 8192.0,
        "swap_used_mib": 128.0,
        "root_used_pct": 44.0,
        "root_free_gib": 120.0,
        "home_used_pct": 44.0,
        "home_free_gib": 120.0,
        "vram_used_mib": None,
        "vram_total_mib": None,
        "gpu_temp_c": None,
        "gpu_util_pct": None,
        "gpu_error": "Driver/library version mismatch",
        "failed_user_units_count": 0,
        "failed_user_units": [],
    }

    watcher = hp.HardwarePulseWatcher(
        project_root=tmp_path,
        interval_s=60.0,
        cooldown_s=1800.0,
        collector_fn=lambda: dict(sample_state),
    )
    monkeypatch.setattr(hp, "get_pulse_watcher", lambda *a, **k: watcher)

    snap1 = watcher.sample_once(now_ts=1000.0)
    assert snap1["healthy"] is True
    assert snap1["active_anomalies"] == []
    assert snap1["gpu_error"] == "Driver/library version mismatch"

    # Normal chat turn with healthy pulse does NOT inject [Hardware Pulse: ...]
    assert hp.should_inject_pulse("Tell me about the history of Zoids.", snap1) is False
    _, hist_plain, _ = reply._build_prompt("Tell me about the history of Zoids.", str(tmp_path), "")
    assert not any("[Hardware Pulse:" in m["content"] for m in hist_plain)

    # Asking about box thermals/performance/RAM DOES inject [Hardware Pulse: ...] into dynamic_context
    assert hp.should_inject_pulse("Why are my fans spinning and how is my RAM usage?", snap1) is True
    _, hist_vitals, ctx_vitals = reply._build_prompt("Why are my fans spinning and how is my RAM usage?", str(tmp_path), "")
    assert any("[Hardware Pulse:" in m["content"] for m in hist_vitals[2:])
    assert "[Hardware Pulse:" in ctx_vitals
    # R5 static prefix remains untouched
    msgs_plain = [{"role": "system", "content": "sys"}, *hist_plain, {"role": "user", "content": "q"}]
    msgs_vitals = [{"role": "system", "content": "sys"}, *hist_vitals, {"role": "user", "content": "q"}]
    assert chatfmt.extract_static_prefix(msgs_plain) == chatfmt.extract_static_prefix(msgs_vitals)

    # Spike CPU temp >= 85°C and swap growth >= 512 MiB -> raises alerts with 30-min cooldown
    sample_state["cpu_temp_c"] = 88.5
    sample_state["swap_used_mib"] = 768.0  # +640 MiB delta in < 5 min
    snap2 = watcher.sample_once(now_ts=1060.0)
    assert snap2["healthy"] is False
    assert "cpu_temp_high" in snap2["active_anomalies"]
    assert "swap_growth_spike" in snap2["active_anomalies"]

    alerts_1 = [a for a in db.list_alerts() if a["alert_type"] == "hardware_pulse"]
    assert len(alerts_1) == 2

    # Second sample 60s later (within 1800s cooldown) does NOT duplicate alerts
    watcher.sample_once(now_ts=1120.0)
    alerts_2 = [a for a in db.list_alerts() if a["alert_type"] == "hardware_pulse"]
    assert len(alerts_2) == 2

    # After 1801s cooldown expires, alert can fire again
    watcher.sample_once(now_ts=2900.0)
    alerts_3 = [a for a in db.list_alerts() if a["alert_type"] == "hardware_pulse"]
    assert len(alerts_3) == 3  # cpu_temp_high re-fired (swap delta is now 0 vs 2840s)
