"""Offline unit tests for Desktop Builds cleanup (`magic_core/builds.py` & `server.py`).

Uses isolated `tmp_path` directories exclusively -- NEVER touches real `~/Downloads/`.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading

import pytest

from magic_core import builds, server
from magic_core.registry import ModelRegistry
from magic_core.router import Router


def _make_marked_build(
    root: Path,
    name: str,
    *,
    created: float,
    payload_name: str = "app.apk",
    payload_bytes: bytes = b"APK" * 1024,
    goal: str = "Test build",
    version: str = "",
) -> Path:
    bdir = root / name
    bdir.mkdir(parents=True, exist_ok=True)
    (bdir / payload_name).write_bytes(payload_bytes)
    marker = {
        "goal": goal,
        "created": created,
        "models": ["gemma4-26b-a4b"],
        "files_changed": [payload_name],
        "source": {"commit": "abcdef123456", "branch": "feat/clear-builds-ui", "dirty": False},
        "version": version,
    }
    (bdir / builds.MARKER).write_text(json.dumps(marker, indent=2), encoding="utf-8")
    return bdir


def test_delete_single_marked_build_reports_accurate_freed_bytes(tmp_path, monkeypatch):
    dl_root = tmp_path / "Downloads"
    dl_root.mkdir()
    monkeypatch.setattr(builds, "BUILDS_DIR", dl_root)

    b1 = _make_marked_build(dl_root, "magic-4-70", created=1000.0, payload_bytes=b"x" * 4096)
    b2 = _make_marked_build(dl_root, "magic-4-71", created=2000.0, payload_bytes=b"y" * 8192)
    expected_b1_bytes = sum(p.stat().st_size for p in b1.rglob("*") if p.is_file())

    res = builds.delete_build("magic-4-70")
    assert res["ok"] is True
    assert res["deleted"] == ["magic-4-70"]
    assert res["deleted_count"] == 1
    assert res["freed_bytes"] == expected_b1_bytes
    assert res["remaining"] == 1
    assert not b1.exists()
    assert b2.exists()


def test_clear_builds_keep_latest_preserves_newest_versioned_build(tmp_path, monkeypatch):
    dl_root = tmp_path / "Downloads"
    dl_root.mkdir()
    monkeypatch.setattr(builds, "BUILDS_DIR", dl_root)

    b_old1 = _make_marked_build(dl_root, "magic-4-73", created=1000.0, payload_bytes=b"a" * 2048, version="4.73 (33)")
    b_old2 = _make_marked_build(dl_root, "magic-4-74", created=2000.0, payload_bytes=b"b" * 2048, version="4.74 (34)")
    b_new = _make_marked_build(dl_root, "magic-4-75", created=3000.0, payload_bytes=b"c" * 4096, version="4.75 (35)")
    # Even if `magic-apk` alias was written 0.5s after `magic-4-75` with the same version,
    # keep_latest=True keeps the clear versioned `magic-4-75` build and frees the duplicate alias.
    b_alias = _make_marked_build(dl_root, "magic-apk", created=3000.5, payload_bytes=b"c" * 4096, version="4.75 (35)")

    # Personal unmarked folder must NEVER be touched
    personal = dl_root / "my-tax-docs"
    personal.mkdir()
    (personal / "w2.pdf").write_bytes(b"personal-pdf-data")

    res = builds.clear_builds(keep_latest=True)
    assert res["ok"] is True
    assert res["deleted_count"] == 3
    assert set(res["deleted"]) == {"magic-4-73", "magic-4-74", "magic-apk"}
    assert res["remaining"] == 1
    assert res["freed_bytes"] > 6000
    assert b_new.exists()
    assert not b_old1.exists()
    assert not b_old2.exists()
    assert not b_alias.exists()
    assert (personal / "w2.pdf").read_bytes() == b"personal-pdf-data"


def test_clear_builds_all_preserves_unmarked_personal_folders_and_files(tmp_path, monkeypatch):
    dl_root = tmp_path / "Downloads"
    dl_root.mkdir()
    monkeypatch.setattr(builds, "BUILDS_DIR", dl_root)

    _make_marked_build(dl_root, "proj-alpha", created=100.0, payload_name="run.py", payload_bytes=b"print(1)")
    _make_marked_build(dl_root, "proj-beta", created=200.0, payload_name="run.py", payload_bytes=b"print(2)")

    # Unmarked directories and loose files in the same root
    unmarked_dir = dl_root / "gremlin-checkout"
    unmarked_dir.mkdir()
    (unmarked_dir / "README.md").write_text("do not delete", encoding="utf-8")
    corrupt_marker_dir = dl_root / "broken-marker"
    corrupt_marker_dir.mkdir()
    (corrupt_marker_dir / builds.MARKER).write_text("{not valid json", encoding="utf-8")
    loose_file = dl_root / "photo.jpg"
    loose_file.write_bytes(b"jpegbytes")

    res = builds.clear_builds(keep_latest=False)
    assert res["ok"] is True
    assert res["deleted_count"] == 2
    assert set(res["deleted"]) == {"proj-alpha", "proj-beta"}
    assert res["remaining"] == 0

    # Personal/unmarked items untouched
    assert (unmarked_dir / "README.md").read_text(encoding="utf-8") == "do not delete"
    assert corrupt_marker_dir.exists()
    assert loose_file.read_bytes() == b"jpegbytes"


def test_safety_guard_rejects_traversal_symlinks_and_unmarked_dirs(tmp_path, monkeypatch):
    dl_root = tmp_path / "Downloads"
    dl_root.mkdir()
    outside = tmp_path / "outside-secret"
    outside.mkdir()
    # Even if outside directory has a `.magic-build.json`, symlink/traversal must be blocked!
    _make_marked_build(tmp_path, "outside-secret", created=500.0)
    monkeypatch.setattr(builds, "BUILDS_DIR", dl_root)

    # Symlink inside Downloads pointing outside
    sym = dl_root / "sneaky-link"
    sym.symlink_to(outside, target_is_directory=True)

    # Unmarked folder inside Downloads
    unmarked = dl_root / "personal-notes"
    unmarked.mkdir()
    (unmarked / "notes.txt").write_text("keep safe", encoding="utf-8")

    for bad_id in ("..", "../outside-secret", "a/b", "", "sneaky-link", "personal-notes"):
        with pytest.raises(builds.BuildValidationError):
            builds.delete_build(bad_id)

    with pytest.raises(builds.BuildValidationError):
        builds._validate_deletable_build_dir(dl_root, dl_root)
    with pytest.raises(builds.BuildValidationError):
        builds._validate_deletable_build_dir(outside, dl_root)
    with pytest.raises(builds.BuildValidationError):
        builds._validate_deletable_build_dir(sym, dl_root)
    with pytest.raises(builds.BuildValidationError):
        builds._validate_deletable_build_dir(unmarked, dl_root)

    with pytest.raises(builds.BuildNotFoundError):
        builds.delete_build("nonexistent-build-id")

    assert (outside / "app.apk").exists()
    assert (unmarked / "notes.txt").exists()


def test_server_builds_delete_and_clear_auth_and_http_codes(tmp_path, monkeypatch):
    dl_root = tmp_path / "Downloads"
    dl_root.mkdir()
    monkeypatch.setattr(builds, "BUILDS_DIR", dl_root)
    monkeypatch.setenv("MAGIC_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("MAGIC_PULSE_DISABLE", "1")

    _make_marked_build(dl_root, "build-one", created=100.0, payload_bytes=b"1" * 1024)
    _make_marked_build(dl_root, "build-two", created=200.0, payload_bytes=b"2" * 2048)
    _make_marked_build(dl_root, "build-three", created=300.0, payload_bytes=b"3" * 3072)
    unmarked = dl_root / "unmarked-folder"
    unmarked.mkdir()

    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    try:
        reg = ModelRegistry()
        app = server.create_app(reg, Router(reg), tmp_path, loop, token="valid-tok", admin_token="adm-tok")
        client = app.test_client()
        hdrs = {"Authorization": "Bearer valid-tok"}

        # Missing / wrong bearer auth -> 401
        assert client.delete("/builds/build-one").status_code == 401
        assert client.post("/builds/clear", json={"keep_latest": True}).status_code == 401
        assert client.delete("/builds/build-one", headers={"Authorization": "Bearer wrong"}).status_code == 401

        # Path traversal & unmarked folder -> 400
        assert client.delete("/builds/%2e%2e", headers=hdrs).status_code == 400
        assert client.delete("/builds/../outside", headers=hdrs).status_code == 400
        assert client.delete("/builds/unmarked-folder", headers=hdrs).status_code == 400
        assert unmarked.exists()

        # Unknown build -> 404
        assert client.delete("/builds/does-not-exist", headers=hdrs).status_code == 404

        # Single delete -> 200
        r_del = client.delete("/builds/build-one", headers=hdrs)
        assert r_del.status_code == 200
        d_del = r_del.get_json()
        assert d_del["ok"] is True
        assert d_del["deleted"] == ["build-one"]
        assert d_del["remaining"] == 2

        # POST /builds/clear keep_latest=True -> keeps build-three, deletes build-two
        r_keep = client.post("/builds/clear", json={"keep_latest": True}, headers=hdrs)
        assert r_keep.status_code == 200
        d_keep = r_keep.get_json()
        assert d_keep["ok"] is True
        assert d_keep["deleted"] == ["build-two"]
        assert d_keep["remaining"] == 1
        assert [b["name"] for b in d_keep["builds"]] == ["build-three"]

        # POST /builds/clear keep_latest=False -> deletes build-three, leaves unmarked
        r_all = client.post("/builds/clear", json={"keep_latest": False}, headers=hdrs)
        assert r_all.status_code == 200
        d_all = r_all.get_json()
        assert d_all["ok"] is True
        assert d_all["deleted"] == ["build-three"]
        assert d_all["remaining"] == 0
        assert unmarked.exists()
    finally:
        loop.call_soon_threadsafe(loop.stop)
