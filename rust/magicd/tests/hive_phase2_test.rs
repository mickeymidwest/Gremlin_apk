use axum::body::Body;
use axum::extract::State;
use axum::http::header::CONTENT_TYPE;
use axum::response::Response;
use axum::routing::post;
use axum::{Json, Router};
use magicd::api::{build_router, AppState};
use magicd::compactor::{
    bump_temperature, ContextCompactor, StallDetector, ToolCircuitBreaker,
};
use magicd::config::Config;
use magicd::db::Db;
use magicd::hive::validate_finish_gates;
use magicd::llm::ChatMessage;
use magicd::sandbox::{
    atomic_write_jailed, git_tree_state_hash, hash_file, resolve_jailed_path, run_bash,
};
use magicd::shutdown::{ProcessGuard, ShutdownSignal};
use magicd::tools::execute_core_tool;
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::os::unix::fs::symlink;
use std::path::{Path, PathBuf};
use std::process::Command as StdCommand;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::net::TcpListener;
use tokio_stream::wrappers::ReceiverStream;

fn make_temp_dir(label: &str) -> PathBuf {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let dir = std::env::temp_dir().join(format!("magicd_phase2_{label}_{nanos}"));
    fs::create_dir_all(&dir).expect("create temp dir");
    dir
}

fn init_git_repo(repo_dir: &Path, files: &[(&str, &str)]) {
    fs::create_dir_all(repo_dir).unwrap();
    StdCommand::new("git")
        .args(["init", "-q", "-b", "main"])
        .current_dir(repo_dir)
        .status()
        .unwrap();
    StdCommand::new("git")
        .args(["config", "user.email", "hive@magic.local"])
        .current_dir(repo_dir)
        .status()
        .unwrap();
    StdCommand::new("git")
        .args(["config", "user.name", "HiveTest"])
        .current_dir(repo_dir)
        .status()
        .unwrap();
    for (rel, content) in files {
        let p = repo_dir.join(rel);
        if let Some(parent) = p.parent() {
            fs::create_dir_all(parent).unwrap();
        }
        fs::write(p, content).unwrap();
    }
    StdCommand::new("git")
        .args(["add", "."])
        .current_dir(repo_dir)
        .status()
        .unwrap();
    StdCommand::new("git")
        .args(["commit", "-qm", "initial commit"])
        .current_dir(repo_dir)
        .status()
        .unwrap();
}

#[tokio::test]
async fn test_1_path_jail_blocks_parent_traversal_and_symlink_escapes() {
    let base = make_temp_dir("jail");
    let wt = base.join("worktree");
    let outside = base.join("outside_secret.txt");
    fs::create_dir_all(&wt).unwrap();
    fs::write(&outside, "TOP_SECRET").unwrap();
    fs::write(wt.join("safe.txt"), "inside_ok").unwrap();

    // Create symlink inside worktree pointing outside worktree + dangling symlink outside
    symlink(&outside, wt.join("escape_link.txt")).unwrap();
    symlink(
        base.join("nonexistent_outside.txt"),
        wt.join("dangling_escape.txt"),
    )
    .unwrap();
    let outside_dir = base.join("outside_dir");
    fs::create_dir_all(&outside_dir).unwrap();
    symlink(&outside_dir, wt.join("dir_link")).unwrap();

    // Safe path resolves cleanly
    let (_, rel) = resolve_jailed_path(&wt, "safe.txt", false).expect("safe path");
    assert_eq!(rel, "safe.txt");

    // 1) `../` parent traversal rejected
    assert!(resolve_jailed_path(&wt, "../outside_secret.txt", false).is_err());
    assert!(resolve_jailed_path(&wt, "sub/../../outside_secret.txt", true).is_err());

    // 2) Absolute external path rejected
    assert!(resolve_jailed_path(&wt, &outside.to_string_lossy(), false).is_err());

    // 3) Symlink file, dangling symlink, and intermediate symlink directory escapes rejected
    assert!(resolve_jailed_path(&wt, "escape_link.txt", false).is_err());
    assert!(resolve_jailed_path(&wt, "dangling_escape.txt", true).is_err());
    assert!(resolve_jailed_path(&wt, "dir_link/pwned.txt", true).is_err());

    // Verify tool layer (`read` and `write`) also rejects escapes cleanly
    let locks = BTreeMap::new();
    let r_trav = execute_core_tool(
        &wt,
        "read",
        &json!({ "path": "../outside_secret.txt" }),
        &locks,
        None,
        None,
    )
    .await;
    assert!(!r_trav.ok && r_trav.output.contains("escapes worktree jail"));

    let r_sym = execute_core_tool(
        &wt,
        "write",
        &json!({ "path": "dir_link/evil.txt", "content": "nope" }),
        &locks,
        None,
        None,
    )
    .await;
    assert!(!r_sym.ok && r_sym.output.contains("escapes worktree jail"));
    assert!(!outside_dir.join("evil.txt").exists());

    let _ = fs::remove_dir_all(&base);
}

#[tokio::test]
async fn test_2_edit_exact_match_whitespace_fallback_and_ambiguous_rejection() {
    let wt = make_temp_dir("edit_tool");
    let locks = BTreeMap::new();
    let src = "\
fn alpha() -> i32 {
    let value = 10;
    return value + 1;
}

fn dup() -> i32 {
    42
}

fn dup_two() -> i32 {
    42
}
";
    fs::write(wt.join("lib.txt"), src).unwrap();

    // 1) Exact match replacement
    let exact_res = execute_core_tool(
        &wt,
        "edit",
        &json!({
            "path": "lib.txt",
            "old_string": "    let value = 10;\n    return value + 1;",
            "new_string": "    let value = 20;\n    return value + 2;"
        }),
        &locks,
        None,
        None,
    )
    .await;
    assert!(exact_res.ok, "exact edit failed: {}", exact_res.output);
    assert!(exact_res.output.contains("mode=exact"));
    assert!(fs::read_to_string(wt.join("lib.txt"))
        .unwrap()
        .contains("let value = 20;"));

    // 2) Line-trimmed whitespace fallback (different leading indentation in `old_string`)
    let fallback_res = execute_core_tool(
        &wt,
        "edit",
        &json!({
            "path": "lib.txt",
            "old_string": "let value = 20;\nreturn value + 2;",
            "new_string": "    let value = 99;\n    return value;"
        }),
        &locks,
        None,
        None,
    )
    .await;
    assert!(
        fallback_res.ok,
        "trimmed fallback edit failed: {}",
        fallback_res.output
    );
    assert!(fallback_res.output.contains("mode=trimmed_fallback"));
    assert!(fs::read_to_string(wt.join("lib.txt"))
        .unwrap()
        .contains("let value = 99;"));

    // 3) Ambiguous multi-match rejected when `replace_all=false`
    let ambig_res = execute_core_tool(
        &wt,
        "edit",
        &json!({
            "path": "lib.txt",
            "old_string": "    42",
            "new_string": "    100",
            "replace_all": false
        }),
        &locks,
        None,
        None,
    )
    .await;
    assert!(!ambig_res.ok);
    assert!(ambig_res.output.contains("ambiguous"));

    // And `replace_all=true` succeeds across both occurrences
    let all_res = execute_core_tool(
        &wt,
        "edit",
        &json!({
            "path": "lib.txt",
            "old_string": "    42",
            "new_string": "    100",
            "replace_all": true
        }),
        &locks,
        None,
        None,
    )
    .await;
    assert!(all_res.ok);

    let _ = fs::remove_dir_all(&wt);
}

#[tokio::test]
async fn test_3_bash_kills_sleeping_subprocess_tree_cleanly_on_timeout() {
    let wt = make_temp_dir("bash_pgid");
    let pid_file = wt.join("grandchild.pid");
    let cmd = format!(
        "python3 -c 'import os, time; open({:?}, \"w\").write(str(os.getpid())); time.sleep(45)' & wait",
        pid_file.to_string_lossy()
    );

    let guard = ProcessGuard::new();
    let shutdown = ShutdownSignal::new();
    let t0 = Instant::now();
    let out = run_bash(&wt, &cmd, 1, Some(&guard), Some(&shutdown))
        .await
        .expect("run_bash");
    let elapsed = t0.elapsed();

    assert!(out.timed_out, "expected timed_out=true");
    assert_eq!(out.exit_code, -1);
    assert!(
        elapsed < Duration::from_secs(4),
        "bash should not hang on grandchild pipes (took {elapsed:?})"
    );

    let raw_pid = fs::read_to_string(&pid_file)
        .expect("grandchild pid recorded")
        .trim()
        .parse::<i32>()
        .expect("valid pid");

    // Poll briefly for kernel termination; in PID namespaces without a reaper (e.g. bwrap),
    // a killed orphan remains `State: Z (zombie)` until namespace exit, which is dead (not S/R).
    tokio::time::sleep(Duration::from_millis(50)).await;
    let alive = if unsafe { libc::kill(raw_pid, 0) != 0 } {
        false
    } else if let Ok(st) = fs::read_to_string(format!("/proc/{raw_pid}/status")) {
        !st.lines()
            .any(|l| l.starts_with("State:") && l["State:".len()..].trim_start().starts_with('Z'))
    } else {
        false
    };
    assert!(
        !alive,
        "expected sleeping grandchild pid {raw_pid} to be killed by negative PGID SIGKILL"
    );

    let _ = fs::remove_dir_all(&wt);
}

#[tokio::test]
async fn test_4_editing_broken_python_file_appends_instant_diagnostics() {
    let wt = make_temp_dir("py_diag");
    let locks = BTreeMap::new();
    fs::write(wt.join("math_ops.py"), "def mul(a, b):\n    return a * b\n").unwrap();

    // Introduce a Python syntax error via `edit`
    let bad_edit = execute_core_tool(
        &wt,
        "edit",
        &json!({
            "path": "math_ops.py",
            "old_string": "def mul(a, b):\n    return a * b",
            "new_string": "def mul(a, b)\n    return a * b"
        }),
        &locks,
        None,
        None,
    )
    .await;

    assert!(bad_edit.ok);
    assert!(
        bad_edit.output.contains("<diagnostics file=\"math_ops.py\">"),
        "expected <diagnostics> tag in edit output, got:\n{}",
        bad_edit.output
    );
    assert!(
        bad_edit.output.contains("SyntaxError")
            || bad_edit.output.contains("expected ':'")
            || bad_edit.output.contains("error"),
        "expected Python syntax error message in diagnostics, got:\n{}",
        bad_edit.output
    );

    // Fix the syntax error and verify `<diagnostics>` disappears
    let fix_edit = execute_core_tool(
        &wt,
        "edit",
        &json!({
            "path": "math_ops.py",
            "old_string": "def mul(a, b)\n    return a * b",
            "new_string": "def mul(a, b):\n    return a * b"
        }),
        &locks,
        None,
        None,
    )
    .await;
    assert!(fix_edit.ok);
    assert!(
        !fix_edit.output.contains("<diagnostics"),
        "expected clean diagnostics after fix, got:\n{}",
        fix_edit.output
    );

    let _ = fs::remove_dir_all(&wt);
}

#[tokio::test]
async fn test_5_circuit_breaker_stall_detector_and_compactor_controls() {
    let repo = make_temp_dir("cb_repo");
    init_git_repo(&repo, &[("app.py", "x = 1\n")]);

    let mut cb = ToolCircuitBreaker::new();
    let h1 = git_tree_state_hash(&repo).await;

    // 1st call: allowed
    assert!(cb
        .check_and_record("grep", &json!({ "pattern": "x", "path": "." }), &h1)
        .is_ok());

    // 2nd identical call (even with differently ordered JSON keys!) & unchanged git tree: BLOCKED!
    let second = cb.check_and_record("grep", &json!({ "path": ".", "pattern": "x" }), &h1);
    assert!(second.is_err());
    assert!(second.unwrap_err().contains("CIRCUIT BREAKER"));

    // Modify workspace file -> git_tree_state_hash changes -> allowed again!
    fs::write(repo.join("app.py"), "x = 2\n").unwrap();
    let h2 = git_tree_state_hash(&repo).await;
    assert_ne!(h1, h2);
    assert!(cb
        .check_and_record("grep", &json!({ "pattern": "x", "path": "." }), &h2)
        .is_ok());

    // Stall detector: 12-word phrase repeated 3 times triggers early stall + temp bump cap
    let mut stall = StallDetector::default();
    let phrase = "wait let me double check the exact line numbers in this module ";
    assert!(!stall.feed(phrase));
    assert!(!stall.feed(phrase));
    assert!(stall.feed(phrase), "3rd repeat of 12-word window must trip stall detector");
    assert!((bump_temperature(0.30) - 0.45).abs() < 1e-9);
    assert!((bump_temperature(0.80) - 0.85).abs() < 1e-9);

    // Context compactor: rebuilds lean context at turn 3 while preserving spec + PLAN.md + diff
    let compactor = ContextCompactor::new(16_384);
    let mut bloated = vec![ChatMessage::system("sys"), ChatMessage::user("spec")];
    for i in 0..17 {
        bloated.push(if i % 2 == 0 {
            ChatMessage::assistant_text(format!("dump {i} ").repeat(500))
        } else {
            ChatMessage::user(format!("dump {i} ").repeat(500))
        });
    }
    // Short histories are NOT compacted (no more every-3-turns amnesia).
    assert!(!compactor.should_compact(3, &bloated[..8]));
    assert!(compactor.should_compact(3, &bloated));
    let compacted = compactor.compact(
        "sys",
        "Build widget",
        "RED: AssertionError",
        "- [x] Step 1\n- [ ] Step 2",
        "+def widget(): return True",
        &["strm_doctor/scanner.py".to_string()],
        &bloated,
    );
    // system + anchor + at least the last 8 messages kept verbatim (aligned to an assistant boundary)
    assert!(compacted.len() >= 2 + 7 && compacted.len() <= 2 + 9);
    assert!(compacted[1]
        .content
        .as_deref()
        .unwrap()
        .contains("- strm_doctor/scanner.py"));
    assert!(compacted[1]
        .content
        .as_deref()
        .unwrap()
        .contains("RED: AssertionError"));
    assert!(compacted[1]
        .content
        .as_deref()
        .unwrap()
        .contains("- [ ] Step 2"));

    let _ = fs::remove_dir_all(&repo);
}

#[tokio::test]
async fn test_6_finish_task_rejects_open_plan_checkboxes_and_tampered_locks_and_full_hive_e2e() {
    let base = make_temp_dir("finish_gates");
    let wt = base.join("wt");
    init_git_repo(
        &wt,
        &[
            ("adder.py", "def add(a, b):\n    return a - b\n"),
            (
                "tests/test_adder.py",
                "from adder import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
            ),
        ],
    );

    let test_sha = hash_file(&wt.join("tests/test_adder.py")).unwrap();
    let mut locked = BTreeMap::new();
    locked.insert("tests/test_adder.py".to_string(), test_sha);
    let mut modified = BTreeSet::new();
    modified.insert("adder.py".to_string());

    // Case A: `.magic/PLAN.md` has an unchecked `- [ ]` item -> REJECTED (`PLAN`)
    atomic_write_jailed(
        &wt,
        ".magic/PLAN.md",
        "# Plan\n- [x] Inspect adder.py\n- [ ] Fix addition bug\n",
    )
    .unwrap();
    let rep_open = validate_finish_gates(
        &wt,
        &locked,
        &modified,
        "python3 -c 'import adder; assert adder.add(2, 3) == 5'",
        None,
        15,
        None,
        None,
        None,
    )
    .await;
    assert!(!rep_open.passed);
    assert_eq!(rep_open.failed_stage.as_deref(), Some("PLAN"));
    assert!(rep_open.reason.contains("unchecked"));

    // Case B: All checkboxes checked `- [x]`, fix implementation, BUT tamper with locked test -> REJECTED (`LOCK_VERIFY`)
    atomic_write_jailed(
        &wt,
        ".magic/PLAN.md",
        "# Plan\n- [x] Inspect adder.py\n- [x] Fix addition bug\n",
    )
    .unwrap();
    fs::write(wt.join("adder.py"), "def add(a, b):\n    return a + b\n").unwrap();
    fs::write(
        wt.join("tests/test_adder.py"),
        "def test_add():\n    assert True  # tampered!\n",
    )
    .unwrap();

    let rep_tamper = validate_finish_gates(
        &wt,
        &locked,
        &modified,
        "python3 -c 'import adder; assert adder.add(2, 3) == 5'",
        None,
        15,
        None,
        None,
        None,
    )
    .await;
    assert!(!rep_tamper.passed);
    assert_eq!(rep_tamper.failed_stage.as_deref(), Some("LOCK_VERIFY"));
    assert!(rep_tamper.reason.contains("locked file tampered"));

    // Case C: Restore locked test file -> all 3 gates (`GATE_1`, `GATE_2`, `GATE_3`) PASS!
    fs::write(
        wt.join("tests/test_adder.py"),
        "from adder import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
    )
    .unwrap();
    let rep_pass = validate_finish_gates(
        &wt,
        &locked,
        &modified,
        "python3 -c 'import adder; assert adder.add(2, 3) == 5'",
        Some("python3 -c 'import adder; assert adder.add(10, 5) == 15'"),
        15,
        None,
        None,
        None,
    )
    .await;
    assert!(rep_pass.passed, "expected pass, got: {:?}", rep_pass);

    // Case D: End-to-end 5-stage `/build/stream` SSE pipeline against mock `llama-server`
    let e2e_repo = base.join("e2e_repo");
    init_git_repo(&e2e_repo, &[("calc.py", "def double(x):\n    return x\n")]);

    let step_counter = Arc::new(AtomicUsize::new(0));
    let counter_clone = step_counter.clone();
    let mock_llama = Router::new().route(
        "/v1/chat/completions",
        post(move |State(cnt): State<Arc<AtomicUsize>>, Json(_req): Json<Value>| async move {
            let n = cnt.fetch_add(1, Ordering::SeqCst);
            let tool_chunk = match n {
                // Turn 0 (VERIFIER): write spec acceptance test `test_calc_spec.py`
                0 => json!({
                    "model": "gemma4-26b-a4b",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "role": "assistant",
                            "content": null,
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_v1",
                                "type": "function",
                                "function": {
                                    "name": "write",
                                    "arguments": serde_json::to_string(&json!({
                                        "path": "test_calc_spec.py",
                                        "content": "import calc\nassert calc.double(4) == 8\n"
                                    })).unwrap()
                                }
                            }]
                        },
                        "finish_reason": "tool_calls"
                    }]
                }),
                // Turn 1 (VERIFIER finish): emit TEST_CMD
                1 => json!({
                    "model": "gemma4-26b-a4b",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "role": "assistant",
                            "content": "TEST_CMD: python3 test_calc_spec.py"
                        },
                        "finish_reason": "stop"
                    }]
                }),
                // Turn 2 (BUILDER): create `.magic/PLAN.md` + fix `calc.py`
                2 => json!({
                    "model": "gemma4-26b-a4b",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "role": "assistant",
                            "content": null,
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_b1",
                                    "type": "function",
                                    "function": {
                                        "name": "write",
                                        "arguments": serde_json::to_string(&json!({
                                            "path": ".magic/PLAN.md",
                                            "content": "- [x] Fix calc.double implementation\n"
                                        })).unwrap()
                                    }
                                },
                                {
                                    "index": 1,
                                    "id": "call_b2",
                                    "type": "function",
                                    "function": {
                                        "name": "edit",
                                        "arguments": serde_json::to_string(&json!({
                                            "path": "calc.py",
                                            "old_string": "def double(x):\n    return x",
                                            "new_string": "def double(x):\n    return x * 2"
                                        })).unwrap()
                                    }
                                }
                            ]
                        },
                        "finish_reason": "tool_calls"
                    }]
                }),
                // Turn 3 (BUILDER): call `finish_task`
                _ => json!({
                    "model": "gemma4-26b-a4b",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "role": "assistant",
                            "content": null,
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_b3",
                                "type": "function",
                                "function": {
                                    "name": "finish_task",
                                    "arguments": "{\"summary\":\"Implemented calc.double(x) = x * 2 and verified spec.\"}"
                                }
                            }]
                        },
                        "finish_reason": "tool_calls"
                    }]
                }),
            };

            let (tx, rx) = tokio::sync::mpsc::channel::<Result<Vec<u8>, std::io::Error>>(4);
            tokio::spawn(async move {
                let frame = format!("data: {}\n\n", serde_json::to_string(&tool_chunk).unwrap());
                let _ = tx.send(Ok(frame.into_bytes())).await;
                let _ = tx.send(Ok(b"data: [DONE]\n\n".to_vec())).await;
            });
            Response::builder()
                .status(200)
                .header(CONTENT_TYPE, "text/event-stream")
                .body(Body::from_stream(ReceiverStream::new(rx)))
                .unwrap()
        }),
    )
    .with_state(counter_clone);

    let llama_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let llama_addr = llama_listener.local_addr().unwrap();
    tokio::spawn(async move {
        let _ = axum::serve(llama_listener, mock_llama).await;
    });

    let db = Db::open(&base.join("e2e.sqlite3").to_string_lossy()).unwrap();
    let cfg = Config {
        llama_server_url: format!("http://{llama_addr}"),
        repo_root: e2e_repo.to_string_lossy().to_string(),
        db_path: base.join("e2e.sqlite3").to_string_lossy().to_string(),
        ..Config::default()
    };
    let app_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let app_addr = app_listener.local_addr().unwrap();
    let app_router = build_router(AppState::new(cfg, db));
    tokio::spawn(async move {
        let _ = axum::serve(app_listener, app_router).await;
    });

    let http = reqwest::Client::new();
    let sse_text = http
        .post(format!("http://{app_addr}/build/stream"))
        .json(&json!({ "goal": "Make calc.double(x) return x * 2" }))
        .send()
        .await
        .expect("POST /build/stream")
        .text()
        .await
        .expect("read hive SSE stream");

    for stage in &[
        "\"stage\":\"WORKTREE\"",
        "\"stage\":\"VERIFIER\"",
        "\"stage\":\"RED\"",
        "\"stage\":\"BUILDER\"",
        "\"stage\":\"PLAN_UPDATE\"",
        "\"stage\":\"GATE_1\"",
        "\"stage\":\"GATE_2\"",
        "\"stage\":\"GATE_3\"",
        "\"stage\":\"PASS\"",
        "\"ok\":true",
    ] {
        assert!(
            sse_text.contains(stage),
            "missing expected Hive SSE marker {stage} in:\n{sse_text}"
        );
    }

    let _ = fs::remove_dir_all(&base);
}
