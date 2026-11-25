"""Offline tests for /battles/* pause API and /skills/* inspector/scrapper API."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
import urllib.parse

import yaml

from magic_core import server
from magic_core.magic import skill_admin
from magic_core.magic.store import Store
from magic_core.state_db import StateDB


def _make_app_ctx(tmp_path: Path):
    root = tmp_path / "repo"
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "models.yaml").write_text("models: {}\n", encoding="utf-8")
    (root / "data" / "skills" / "_deprecated").mkdir(parents=True, exist_ok=True)

    class _FakePrimary:
        _llm = object()

        def control_vector_status(self):
            return {"active": False}

    class _FakeReg:
        raw_config = {"persona": {"primary_model": "gemma4-26b-a4b"}}

        def get(self, name):
            return SimpleNamespace(system_prompt="hi", primary=_FakePrimary())

        def primary_model_name(self):
            return "gemma4-26b-a4b"

        def available_names(self):
            return ["gemma4-26b-a4b"]

    loop = asyncio.new_event_loop()
    tok = "test-battles-skills-tok"
    app = server.create_app(_FakeReg(), SimpleNamespace(), root, loop, tok, "admin-tok")
    return root, app, loop, tok


def _write_skill_yaml(path: Path, *, sid: str, name: str, status: str, purpose: str, wins: int = 0, losses: int = 0):
    payload = {
        "id": sid,
        "name": name,
        "status": status,
        "destination": "card",
        "purpose": purpose,
        "trigger_when": f"when working on {name}",
        "procedure": [f"step one for {name}", "verify tests"],
        "provenance": ["zoids_v2:b1"],
        "record": {"uses": wins + losses, "wins": wins, "losses": losses, "score_deltas": [0.5] if wins else []},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")


def test_battles_status_and_pause_modes_persist_across_reload(tmp_path):
    root, app, loop, tok = _make_app_ctx(tmp_path)
    hdr = {"Authorization": f"Bearer {tok}"}
    try:
        with app.test_client() as client:
            r0 = client.get("/battles/status", headers=hdr)
            assert r0.status_code == 200
            d0 = r0.get_json()
            assert d0["ok"] is True
            assert d0["paused"] is False
            assert d0["mode"] == "active"

            # skip_tonight -> 24h pause with ISO timestamp
            r_skip = client.post("/battles/pause", headers=hdr, json={"mode": "skip_tonight"})
            assert r_skip.status_code == 200
            d_skip = r_skip.get_json()
            assert d_skip["paused"] is True
            assert d_skip["mode"] == "skip_tonight"
            assert d_skip["paused_until"] is not None

            # GET /status includes paused & paused_until inside "battles"
            st = client.get("/status", headers=hdr).get_json()
            assert st["battles"]["paused"] is True
            assert st["battles"]["paused_until"] == d_skip["paused_until"]

            # paused -> permanent pause
            r_pause = client.post("/battles/pause", headers=hdr, json={"mode": "paused"})
            assert r_pause.status_code == 200
            d_pause = r_pause.get_json()
            assert d_pause["paused"] is True
            assert d_pause["mode"] == "paused"
            assert d_pause["paused_until"] is None

            # invalid mode -> HTTP 400
            r_bad = client.post("/battles/pause", headers=hdr, json={"mode": "bogus"})
            assert r_bad.status_code == 400

            # Persistence check across fresh StateDB instance
            fresh_db = StateDB(project_root=root)
            persisted = fresh_db.get_battles_pause()
            assert persisted["paused"] is True
            assert persisted["mode"] == "paused"

            # Expiry check for skip_tonight
            fresh_db.set_battles_pause("skip_tonight", now=1000.0)
            assert fresh_db.get_battles_pause(now=1500.0)["paused"] is True
            assert fresh_db.get_battles_pause(now=1000.0 + 25 * 3600.0)["paused"] is False

            # active -> clears pause cleanly
            r_act = client.post("/battles/pause", headers=hdr, json={"mode": "active"})
            assert r_act.status_code == 200
            assert r_act.get_json()["paused"] is False
            assert r_act.get_json()["mode"] == "active"
    finally:
        loop.close()


def test_skills_list_filter_search_and_classification(tmp_path):
    root, app, loop, tok = _make_app_ctx(tmp_path)
    skills_dir = root / "data" / "skills"
    _write_skill_yaml(skills_dir / "pytest-green.yaml", sid="skill_pass", name="pytest-green", status="active", purpose="Verify pytest passes", wins=3, losses=0)
    _write_skill_yaml(skills_dir / "draft-fuzz.yaml", sid="skill_draft", name="draft-fuzz", status="candidate", purpose="Write libFuzzer harness", wins=1, losses=0)
    _write_skill_yaml(skills_dir / "_deprecated" / "broken-patch__bad1.yaml", sid="skill_fail", name="broken-patch", status="deprecated", purpose="Obsolete broken patch", wins=0, losses=4)
    # Anything already inside .trash/ must be excluded from counts/items
    _write_skill_yaml(skills_dir / ".trash" / "trashed-old.yaml", sid="skill_trash", name="trashed-old", status="active", purpose="Already trashed")

    hdr = {"Authorization": f"Bearer {tok}"}
    try:
        with app.test_client() as client:
            r_all = client.get("/skills", headers=hdr)
            assert r_all.status_code == 200
            body = r_all.get_json()
            assert body["counts"] == {"all": 3, "passed": 1, "failed": 1, "draft": 1, "trashed": 1}
            assert [it["status"] for it in body["items"]] == ["failed", "draft", "passed"]

            r_passed = client.get("/skills?status=passed", headers=hdr).get_json()
            assert len(r_passed["items"]) == 1
            assert r_passed["items"][0]["title"] == "pytest-green"
            assert r_passed["items"][0]["raw_status"] == "active"
            assert r_passed["items"][0]["pass_count"] == 3
            assert r_passed["items"][0]["score"] == 0.5

            r_q = client.get("/skills?q=libfuzzer", headers=hdr).get_json()
            assert len(r_q["items"]) == 1
            assert r_q["items"][0]["status"] == "draft"
    finally:
        loop.close()


def test_skills_scrap_restore_bulk_and_traversal_guards(tmp_path):
    root, app, loop, tok = _make_app_ctx(tmp_path)
    skills_dir = root / "data" / "skills"
    _write_skill_yaml(skills_dir / "good-rule.yaml", sid="skill_g", name="good-rule", status="active", purpose="Good active skill", wins=4)
    _write_skill_yaml(skills_dir / "draft-rule.yaml", sid="skill_d", name="draft-rule", status="candidate", purpose="Candidate skill")
    _write_skill_yaml(skills_dir / "_deprecated" / "bad-one__111.yaml", sid="skill_b1", name="bad-one", status="deprecated", purpose="Failed rule 1", losses=3)
    _write_skill_yaml(skills_dir / "rejected-two.yaml", sid="skill_b2", name="rejected-two", status="rejected", purpose="Failed rule 2", losses=2)

    store = Store(root)
    assert len(store.read_skills()) == 4

    hdr = {"Authorization": f"Bearer {tok}"}
    try:
        with app.test_client() as client:
            # Traversal rejection -> HTTP 400
            enc_trav = urllib.parse.quote("../../etc/passwd", safe="")
            r_trav1 = client.delete(f"/skills/{enc_trav}", headers=hdr)
            assert r_trav1.status_code == 400

            r_trav2 = client.delete("/skills/good..bad", headers=hdr)
            assert r_trav2.status_code == 400

            r_404 = client.delete("/skills/does-not-exist.yaml", headers=hdr)
            assert r_404.status_code == 404

            # Scrap single card -> moves to .trash and invalidates Store skill cache
            r_del = client.delete("/skills/draft-rule.yaml", headers=hdr)
            assert r_del.status_code == 200
            d_del = r_del.get_json()
            assert d_del["ok"] is True
            assert d_del["can_restore"] is True
            assert d_del["counts"]["draft"] == 0
            assert d_del["counts"]["trashed"] == 1
            assert not (skills_dir / "draft-rule.yaml").exists()
            assert (skills_dir / ".trash" / "draft-rule.yaml").is_file()
            assert len(store.read_skills()) == 3

            # Restore scrapped card -> moves back cleanly and refreshes cache
            r_rest = client.post("/skills/draft-rule.yaml/restore", headers=hdr, json={})
            assert r_rest.status_code == 200
            assert (skills_dir / "draft-rule.yaml").is_file()
            assert r_rest.get_json()["counts"]["draft"] == 1
            assert len(store.read_skills()) == 4

            # Bulk scrap-failed -> removes both deprecated/rejected cards cleanly
            r_bulk = client.post("/skills/scrap-failed", headers=hdr, json={})
            assert r_bulk.status_code == 200
            b_data = r_bulk.get_json()
            assert b_data["scrapped_count"] == 2
            assert b_data["counts"] == {"all": 2, "passed": 1, "failed": 0, "draft": 1, "trashed": 2}
            assert (skills_dir / "good-rule.yaml").is_file()
            assert (skills_dir / "draft-rule.yaml").is_file()
            assert not (skills_dir / "_deprecated" / "bad-one__111.yaml").exists()
            assert not (skills_dir / "rejected-two.yaml").exists()

            # Restore deprecated card puts it back under _deprecated/
            r_rest_dep = client.post("/skills/_deprecated__bad-one__111.yaml/restore", headers=hdr, json={})
            assert r_rest_dep.status_code == 200
            assert (skills_dir / "_deprecated" / "bad-one__111.yaml").is_file()
    finally:
        loop.close()


def test_skill_admin_status_variants():
    assert skill_admin.normalize_skill_status("active") == "passed"
    assert skill_admin.normalize_skill_status("verified") == "passed"
    assert skill_admin.normalize_skill_status("deprecated") == "failed"
    assert skill_admin.normalize_skill_status("rejected") == "failed"
    assert skill_admin.normalize_skill_status("candidate", in_deprecated_dir=True) == "failed"
    assert skill_admin.normalize_skill_status("candidate") == "draft"


def test_create_skill_endpoint_writes_valid_card_and_updates_counts(tmp_path):
    root, app, loop, tok = _make_app_ctx(tmp_path)
    hdr = {"Authorization": f"Bearer {tok}"}
    try:
        with app.test_client() as client:
            # Missing purpose/steps -> HTTP 400
            r_bad = client.post("/skills", headers=hdr, json={"title": "Empty"})
            assert r_bad.status_code == 400

            # Create active ("passed") skill with multi-line steps
            r_ok = client.post(
                "/skills",
                headers=hdr,
                json={
                    "title": "Verify Gradle Incremental",
                    "purpose": "Always run compileDebugKotlin before full assembleDebug",
                    "trigger_when": "When editing Android Kotlin files",
                    "steps": "1. Run compileDebugKotlin first\n2. Fix any type errors\n3. Run build_apk.sh",
                    "status": "active",
                },
            )
            assert r_ok.status_code == 200
            data = r_ok.get_json()
            assert data["ok"] is True
            assert data["skill"]["title"] == "verify-gradle-incremental"
            assert data["skill"]["status"] == "passed"
            assert data["counts"]["passed"] == 1
            assert data["counts"]["all"] == 1

            # Create draft ("candidate") skill with same title -> auto-deduped slug (-2)
            r_draft = client.post(
                "/skills",
                headers=hdr,
                json={
                    "title": "Verify Gradle Incremental",
                    "purpose": "Draft variant",
                    "steps": "- Step A\n- Step B",
                    "status": "draft",
                },
            )
            assert r_draft.status_code == 200
            d2 = r_draft.get_json()
            assert d2["skill"]["title"] == "verify-gradle-incremental-2"
            assert d2["skill"]["status"] == "draft"
            assert d2["counts"]["all"] == 2
            assert d2["counts"]["passed"] == 1
            assert d2["counts"]["draft"] == 1

            # Store.read_skills() loads both newly created cards cleanly
            loaded = Store(root).read_skills()
            assert len(loaded) == 2
    finally:
        loop.close()
