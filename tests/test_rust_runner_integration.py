"""Integration tests for the Rust `hive-runner` wrapper + Go `magic-gateway` config."""

from __future__ import annotations

from pathlib import Path
import pytest

from magic_core import rust_runner


def test_rust_runner_clean_error_when_binary_missing(tmp_path):
    missing_bin = tmp_path / "nonexistent-hive-runner"
    with pytest.raises(rust_runner.RustRunnerNotBuiltError, match="cargo build --release"):
        rust_runner.run_action(tmp_path, "read", path="foo.py", binary_path=missing_bin)


def test_rust_runner_integration_when_compiled(tmp_path):
    if not rust_runner.is_available():
        pytest.skip("Rust hive-runner binary not built in rust/hive-runner/target; skipping live binary test")

    ws = tmp_path / "ws"
    ws.mkdir()

    # 1) Atomic write + line-numbered read
    w_res = rust_runner.write(ws, "sub/hello.py", "def add(a, b):\n    return 0\n")
    assert w_res["ok"] is True

    r_res = rust_runner.read(ws, "sub/hello.py", offset=1, limit=5)
    assert r_res["ok"] is True
    assert "1: def add(a, b):" in r_res["output"]

    # 2) Edit via trimmed indent fallback + grep + lock_hash/verify_hash
    e_res = rust_runner.edit(ws, "sub/hello.py", "return 0", "return a + b")
    assert e_res["ok"] is True

    g_res = rust_runner.grep_files(ws, r"return a \+ b")
    assert g_res["ok"] is True and "sub/hello.py:2:" in g_res["output"]

    lk = rust_runner.lock_hash(ws, ["sub/hello.py"])
    assert lk["ok"] is True
    hashes = lk["data"]["hashes"]
    assert rust_runner.verify_hash(ws, hashes)["ok"] is True

    (ws / "sub/hello.py").write_text("tampered\n", encoding="utf-8")
    vh_bad = rust_runner.verify_hash(ws, hashes)
    assert vh_bad["ok"] is False

    # 3) Path jail rejection + bash PGID timeout
    esc = rust_runner.read(ws, "../escape.txt")
    assert esc["ok"] is False and "escapes" in esc["output"]

    b_ok = rust_runner.bash(ws, "python3 -c \"print('rust_bash_ok')\"", timeout_secs=5)
    assert b_ok["ok"] is True and "rust_bash_ok" in b_ok["output"]

    # 4) Worktree create + rollback via Rust binary
    import subprocess
    repo_wt = tmp_path / "git_repo"
    repo_wt.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo_wt)], check=True)
    subprocess.run(["git", "-C", str(repo_wt), "config", "user.email", "t@m"], check=True)
    subprocess.run(["git", "-C", str(repo_wt), "config", "user.name", "m"], check=True)
    (repo_wt / "a.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_wt), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo_wt), "commit", "-qm", "init"], check=True)

    wt_dir = tmp_path / "wt_out"
    wc = rust_runner.worktree_create(repo_wt, wt_dir, "rust-wt-branch")
    assert wc["ok"] is True and (wt_dir / "a.txt").is_file()
    wr = rust_runner.worktree_rollback(repo_wt, wt_dir, "rust-wt-branch")
    assert wr["ok"] is True and not wt_dir.exists()

    # 5) OpenCodeToolset executes natively through compiled hive-runner binary
    from magic_core import opencode_tools as oc
    ts = oc.OpenCodeToolset(ws, use_rust_runner=True)
    assert ts.use_rust_runner is True
    ok_ts_w, msg_ts_w = ts.execute("write", {"path": "via_rust.py", "content": "def f(:\n"})
    assert ok_ts_w is True
    assert ("SyntaxError" in msg_ts_w or "was not closed" in msg_ts_w or "[error]" in msg_ts_w)


def test_gateway_start_script_and_heavy_verify_all_flag():
    repo = Path(__file__).resolve().parent.parent
    assert (repo / "go/magic-gateway/go.mod").is_file()
    assert (repo / "go/magic-gateway/gateway.go").is_file()
    assert (repo / "rust/hive-runner/Cargo.toml").is_file()
    assert (repo / "rust/hive-runner/src/main.rs").is_file()
    heavy_txt = (repo / "scripts/heavy.sh").read_text(encoding="utf-8")
    assert "--verify-all" in heavy_txt
    assert "cargo build --release" in heavy_txt
    assert "go test" in heavy_txt
