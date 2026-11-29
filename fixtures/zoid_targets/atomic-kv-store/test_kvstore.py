import json
import os
import stat
import threading
import time

import pytest

import kvstore
from kvstore import KVStore


@pytest.fixture(autouse=True)
def _umask():
    old = os.umask(0o022)
    yield
    os.umask(old)


def test_missing_file_is_empty(tmp_path):
    assert KVStore(tmp_path / "s.json").load() == {}
    assert KVStore(tmp_path / "s.json").get("x", 7) == 7


def test_set_get_delete_roundtrip(tmp_path):
    s = KVStore(tmp_path / "s.json")
    s.set("a", 1)
    s.set("b", {"n": [1, 2]})
    s.delete("a")
    assert KVStore(tmp_path / "s.json").load() == {"b": {"n": [1, 2]}}


def test_file_is_private_0600(tmp_path):
    s = KVStore(tmp_path / "s.json")
    s.set("token", "abc")
    assert stat.S_IMODE(os.stat(tmp_path / "s.json").st_mode) == 0o600


def test_failed_write_keeps_old_file_intact_and_no_temp_left(tmp_path, monkeypatch):
    s = KVStore(tmp_path / "s.json")
    s.set("a", 1)

    def boom(obj, fh, **kw):
        fh.write('{"a": 2, "b":')   # half a document, then crash
        raise OSError("disk full")

    monkeypatch.setattr(kvstore.json, "dump", boom)
    with pytest.raises(OSError):
        s.set("b", 2)
    monkeypatch.undo()
    assert json.loads((tmp_path / "s.json").read_text()) == {"a": 1}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["s.json"]


def test_concurrent_updates_never_lose_increments(tmp_path, monkeypatch):
    s = KVStore(tmp_path / "s.json")
    real_load = KVStore.load

    def slow_load(self):
        d = real_load(self)
        time.sleep(0.0005)  # widen the read-modify-write window
        return d

    monkeypatch.setattr(KVStore, "load", slow_load)

    def worker():
        for _ in range(15):
            s.update("n", lambda v: v + 1, default=0)

    ts = [threading.Thread(target=worker) for _ in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert real_load(s)["n"] == 90
