import os
import subprocess
from pathlib import Path

HERE = Path(__file__).parent


def rot(log, keep):
    return subprocess.run(["bash", str(HERE / "rotate.sh"), str(log), str(keep)],
                          capture_output=True, text=True, timeout=20)


def write_and_rotate(log, gens, keep):
    for g in range(1, gens + 1):
        log.write_text(f"gen{g}\n")
        r = rot(log, keep)
        assert r.returncode == 0, r.stderr


def test_retention_and_order_with_spaces_in_path(tmp_path):
    d = tmp_path / "my logs"
    d.mkdir()
    log = d / "app log.txt"
    write_and_rotate(log, 5, 3)
    names = sorted(p.name for p in d.iterdir())
    assert names == ["app log.txt", "app log.txt.1", "app log.txt.2", "app log.txt.3"]
    assert [(d / f"app log.txt.{i}").read_text() for i in (1, 2, 3)] == ["gen5\n", "gen4\n", "gen3\n"]
    assert log.read_text() == ""


def test_numeric_generations_beyond_nine(tmp_path):
    log = tmp_path / "svc.log"
    write_and_rotate(log, 13, 12)
    for i in range(1, 13):
        assert (tmp_path / f"svc.log.{i}").read_text() == f"gen{14 - i}\n", i
    assert not (tmp_path / "svc.log.13").exists()


def test_stale_high_generation_is_pruned(tmp_path):
    log = tmp_path / "a.log"
    log.write_text("now\n")
    (tmp_path / "a.log.10").write_text("ancient\n")      # left over from keep=12
    (tmp_path / "a.log.2").write_text("old\n")
    assert rot(log, 3).returncode == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.log", "a.log.1", "a.log.3"]


def test_live_log_is_moved_not_copied(tmp_path):
    log = tmp_path / "a.log"
    log.write_text("x\n")
    ino = os.stat(log).st_ino
    assert rot(log, 2).returncode == 0
    assert os.stat(tmp_path / "a.log.1").st_ino == ino


def test_exit_codes(tmp_path):
    assert rot(tmp_path / "missing.log", 3).returncode == 1
    (tmp_path / "a.log").write_text("x")
    assert rot(tmp_path / "a.log", 0).returncode == 2
    assert rot(tmp_path / "a.log", "two").returncode == 2
    r = subprocess.run(["bash", str(HERE / "rotate.sh"), str(tmp_path / "a.log")], capture_output=True)
    assert r.returncode == 2
