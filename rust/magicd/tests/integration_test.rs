use axum::body::Body;
use axum::extract::State;
use axum::http::header::CONTENT_TYPE;
use axum::response::Response;
use axum::routing::post;
use axum::{Json, Router};
use magicd::api::{build_router, AppState};
use magicd::config::{parse_models_yaml, Config};
use magicd::db::Db;
use magicd::llm::{ChatCompletionRequest, ChatMessage, LlamaClient, ToolDefinition};
use magicd::shutdown::{ProcessGuard, ShutdownSignal};
use magicd::sse::JobBroker;
use serde_json::{json, Value};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command as StdCommand;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::net::TcpListener;
use tokio_stream::wrappers::ReceiverStream;

fn unique_temp_dir(label: &str) -> PathBuf {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let dir = std::env::temp_dir().join(format!("magicd_test_{label}_{nanos}"));
    fs::create_dir_all(&dir).expect("create temp test dir");
    dir
}

struct PluginGuard {
    child: Option<std::process::Child>,
    root: PathBuf,
}

impl Drop for PluginGuard {
    fn drop(&mut self) {
        if let Some(mut c) = self.child.take() {
            let _ = c.kill();
            let _ = c.wait();
        }
        if !self.root.as_os_str().is_empty() {
            let _ = fs::remove_dir_all(&self.root);
        }
    }
}

/// Spawn the local private plugin against a temp root so the proxy has a peer.
/// Returns a guard with `child = None` when the plugin has not been built.
fn start_private_plugin(magicd_url: &str, root: &Path) -> PluginGuard {
    let repo = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../..");
    let bin = repo.join("local_plugins/private-plugin/target/release/magic-private-plugin");
    if !bin.is_file() {
        return PluginGuard { child: None, root: PathBuf::new() };
    }
    let root = root.to_path_buf();
    let _ = fs::create_dir_all(root.join("local_plugins"));
    for f in ["private_rules.yaml", "private_prose_guide.md"] {
        let src = repo.join("local_plugins").join(f);
        if let Ok(text) = fs::read_to_string(&src) {
            let _ = fs::write(root.join("local_plugins").join(f), text);
        }
    }
    let child = StdCommand::new(&bin)
        .env("MAGIC_ROOT", &root)
        .env("MAGICD_URL", magicd_url)
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .spawn()
        .ok();
    let sock = root.join("data/plugins/private.sock");
    for _ in 0..100 {
        if sock.exists() { break; }
        std::thread::sleep(Duration::from_millis(50));
    }
    PluginGuard { child, root }
}

async fn spawn_router(router: Router) -> String {
    let listener = TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind ephemeral port");
    let addr = listener.local_addr().expect("local_addr");
    tokio::spawn(async move {
        let _ = axum::serve(listener, router).await;
    });
    format!("http://{addr}")
}

#[tokio::test]
async fn test_health_status_models_roster_and_sqlite_wal() {
    let repo_models_yaml = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../config/models.yaml");
    let yaml_text = fs::read_to_string(&repo_models_yaml).expect("read config/models.yaml");
    let manifest = parse_models_yaml(&yaml_text);
    let names: Vec<String> = manifest.models.iter().map(|m| m.name.clone()).collect();
    assert_eq!(
        names,
        vec![
            "gemma4-26b-a4b",
            "gemma4-26b-a4b-uncensored",
            "llama-3.1-8b-abliterated",
            "gemini",
        ]
    );
    assert_eq!(manifest.primary_model.as_deref(), Some("gemma4-26b-a4b"));

    let dir = unique_temp_dir("health_wal");
    let db_file = dir.join("magicd.sqlite3");
    let builds_dir = dir.join("builds");
    let sample_build = builds_dir.join("magic-apk");
    fs::create_dir_all(&sample_build).unwrap();
    fs::write(
        sample_build.join(".magic-build.json"),
        r#"{"goal":"Android APK","created":1700000000.0,"version":"4.86"}"#,
    )
    .unwrap();
    fs::write(sample_build.join("magic-apk.apk"), b"PK-mock-apk").unwrap();

    let db_path_str = db_file.to_string_lossy().to_string();
    let db = Db::open(&db_path_str).expect("open sqlite db");
    assert_eq!(db.journal_mode().expect("journal_mode"), "wal");

    let mut cfg = Config::from_env_and_args([
        "--port",
        "8765",
        "--no-auth",
        "--models-yaml",
        &repo_models_yaml.to_string_lossy(),
    ]);
    assert_eq!(cfg.port, 8765);
    cfg.db_path = db_path_str;
    cfg.builds_dir = builds_dir.to_string_lossy().to_string();
    cfg.auth_token = Some("secret-token-123".to_string());
    cfg.repo_root = dir.to_string_lossy().to_string();

    let state = AppState::new(cfg, db);
    assert_eq!(state.broker.keepalive_duration(), Duration::from_secs(10));

    let base_url = spawn_router(build_router(state)).await;
    let client = reqwest::Client::new();

    // /health is unauthenticated for liveness probes and reports WAL mode + 4-model count
    let health_resp = client
        .get(format!("{base_url}/health"))
        .send()
        .await
        .expect("GET /health");
    assert_eq!(health_resp.status(), 200);
    let health_json: Value = health_resp.json().await.expect("health json");
    assert_eq!(health_json["ok"], true);
    assert_eq!(health_json["healthy"], true);
    assert_eq!(health_json["models_count"], 4);
    assert_eq!(health_json["journal_mode"], "wal");

    // /status enforces Bearer auth and returns the 4-model roster
    let unauth_resp = client
        .get(format!("{base_url}/status"))
        .send()
        .await
        .expect("GET /status unauth");
    assert_eq!(unauth_resp.status(), 401);

    let status_json: Value = client
        .get(format!("{base_url}/status"))
        .bearer_auth("secret-token-123")
        .send()
        .await
        .expect("GET /status auth")
        .json()
        .await
        .unwrap();
    assert_eq!(status_json["ok"], true);
    assert_eq!(status_json["models"].as_array().unwrap().len(), 4);

    // /models, /private/models, and /builds parity
    let models_json: Value = client
        .get(format!("{base_url}/models"))
        .bearer_auth("secret-token-123")
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(models_json["models"].as_array().unwrap().len(), 4);

    let plugin = start_private_plugin(&base_url, &dir);
    let priv_models: Value = client
        .get(format!("{base_url}/private/models"))
        .bearer_auth("secret-token-123")
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    if plugin.child.is_some() {
        assert_eq!(priv_models["default"], "gemma4-26b-a4b-uncensored");
        assert_eq!(priv_models["cpu_model"], "llama-3.1-8b-abliterated");
    } else {
        assert_eq!(priv_models["error"], "plugin offline");
    }

    let builds_json: Value = client
        .get(format!("{base_url}/builds"))
        .bearer_auth("secret-token-123")
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(builds_json["builds"][0]["single_file"], "magic-apk.apk");

    let _ = fs::remove_dir_all(&dir);
}

#[tokio::test]
async fn test_sse_keepalive_and_last_event_id_replay() {
    let dir = unique_temp_dir("sse_replay");
    let db_file = dir.join("magicd.sqlite3");
    let db_path_str = db_file.to_string_lossy().to_string();
    let db = Db::open(&db_path_str).expect("open sqlite db");

    let cfg = Config {
        db_path: db_path_str.clone(),
        ..Config::default()
    };
    let shutdown = ShutdownSignal::new();
    let proc_guard = ProcessGuard::new();
    let fast_broker = JobBroker::with_keepalive_and_shutdown(
        db.clone(),
        64,
        Duration::from_millis(100),
        shutdown.clone(),
    );
    let mut state = AppState::with_shutdown(cfg.clone(), db.clone(), shutdown, proc_guard);
    state.broker = fast_broker.clone();

    let base_url = spawn_router(build_router(state)).await;
    let client = reqwest::Client::new();

    let job_id = "hive-job-replay-001";
    fast_broker
        .create_job(job_id, "hive_build", "thread-1", "/build demo")
        .expect("create_job");

    let emitter = fast_broker.clone();
    tokio::spawn(async move {
        emitter
            .emit(job_id, "activity", json!({ "stage": "WORKTREE" }))
            .unwrap();
        emitter
            .emit(job_id, "delta", json!({ "text": "Part 1 " }))
            .unwrap();
        tokio::time::sleep(Duration::from_millis(260)).await;
        emitter
            .emit(job_id, "delta", json!({ "text": "Part 2" }))
            .unwrap();
        emitter
            .emit(job_id, "activity", json!({ "stage": "GATE_3" }))
            .unwrap();
        emitter
            .emit(
                job_id,
                "done",
                json!({ "ok": true, "answer": "Part 1 Part 2" }),
            )
            .unwrap();
    });

    let live_resp = client
        .get(format!("{base_url}/jobs/{job_id}/stream"))
        .send()
        .await
        .expect("GET live SSE");
    assert_eq!(live_resp.status(), 200);
    let raw_live = live_resp.text().await.expect("read live SSE text");
    assert!(raw_live.contains(": keepalive"));
    for expected_id in 1..=5 {
        assert!(raw_live.contains(&format!("id: {expected_id}\n")));
    }

    // Warm ring replay
    let warm_replay = client
        .get(format!("{base_url}/jobs/{job_id}/stream"))
        .header("Last-Event-ID", "2")
        .send()
        .await
        .unwrap()
        .text()
        .await
        .unwrap();
    assert!(!warm_replay.contains("id: 2\n"));
    assert!(warm_replay.contains("id: 3\n"));
    assert!(warm_replay.contains("id: 5\n"));

    // Cold SQLite WAL replay after simulated restart
    let reopened_db = Db::open(&db_path_str).expect("reopen sqlite db");
    let restarted_url = spawn_router(build_router(AppState::new(cfg, reopened_db))).await;
    let cold_replay = client
        .get(format!("{restarted_url}/jobs/{job_id}/stream"))
        .header("Last-Event-ID", "3")
        .send()
        .await
        .unwrap()
        .text()
        .await
        .unwrap();
    assert!(!cold_replay.contains("id: 3\n"));
    assert!(cold_replay.contains("id: 4\n"));
    assert!(cold_replay.contains("id: 5\n"));

    let _ = fs::remove_dir_all(&dir);
}

#[tokio::test]
async fn test_graceful_shutdown_closes_open_sse_and_cleans_up_pgids_and_worktrees() {
    let dir = unique_temp_dir("graceful_shutdown");
    let db = Db::open(&dir.join("magicd.sqlite3").to_string_lossy()).unwrap();
    let shutdown = ShutdownSignal::new();
    let proc_guard = ProcessGuard::new();

    // Set up a temporary git repo + in-flight worktree lease to verify rollback on shutdown
    let git_repo = dir.join("repo");
    fs::create_dir_all(&git_repo).unwrap();
    StdCommand::new("git")
        .args(["init", "-q", "-b", "main"])
        .current_dir(&git_repo)
        .status()
        .unwrap();
    StdCommand::new("git")
        .args(["config", "user.email", "t@m"])
        .current_dir(&git_repo)
        .status()
        .unwrap();
    StdCommand::new("git")
        .args(["config", "user.name", "m"])
        .current_dir(&git_repo)
        .status()
        .unwrap();
    fs::write(git_repo.join("f.txt"), "hello\n").unwrap();
    StdCommand::new("git")
        .args(["add", "f.txt"])
        .current_dir(&git_repo)
        .status()
        .unwrap();
    StdCommand::new("git")
        .args(["commit", "-qm", "init"])
        .current_dir(&git_repo)
        .status()
        .unwrap();

    let wt_path = dir.join("wt_inflight");
    StdCommand::new("git")
        .args([
            "worktree",
            "add",
            "-q",
            "-b",
            "hive-temp-branch",
            &wt_path.to_string_lossy(),
        ])
        .current_dir(&git_repo)
        .status()
        .unwrap();
    assert!(wt_path.exists());
    proc_guard.register_worktree(
        git_repo.to_string_lossy().to_string(),
        wt_path.to_string_lossy().to_string(),
        "hive-temp-branch".to_string(),
    );

    // Spawn a long-sleeping bash group that should be cancelled as soon as shutdown triggers
    let guard_for_bash = proc_guard.clone();
    let shutdown_for_bash = shutdown.clone();
    let dir_for_bash = dir.clone();
    let bash_handle = tokio::spawn(async move {
        guard_for_bash
            .run_bash_group(
                &dir_for_bash,
                "sleep 30",
                Duration::from_secs(60),
                &shutdown_for_bash,
            )
            .await
    });

    let cfg = Config {
        db_path: dir.join("magicd.sqlite3").to_string_lossy().to_string(),
        ..Config::default()
    };
    let state = AppState::with_shutdown(cfg, db, shutdown.clone(), proc_guard.clone());
    state
        .broker
        .create_job("long-job-1", "hive_build", "t1", "/build never-finishes")
        .unwrap();
    state
        .broker
        .emit("long-job-1", "activity", json!({ "stage": "WORKTREE" }))
        .unwrap();

    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let serve_shutdown = shutdown.clone();
    let app = build_router(state);
    let server_task = tokio::spawn(async move {
        axum::serve(listener, app)
            .with_graceful_shutdown(serve_shutdown.wait_owned())
            .await
    });

    // Connect an SSE client to the never-finishing job so an HTTP stream is actively open!
    let client = reqwest::Client::new();
    let mut sse_resp = client
        .get(format!("http://{addr}/jobs/long-job-1/stream"))
        .send()
        .await
        .expect("open SSE stream");
    assert_eq!(sse_resp.status(), 200);
    let first_chunk = sse_resp.chunk().await.unwrap().expect("initial SSE event");
    assert!(String::from_utf8_lossy(&first_chunk).contains("WORKTREE"));

    // Trigger graceful shutdown while the SSE client is still connected!
    let t0 = Instant::now();
    shutdown.trigger();

    // Server + open SSE stream + sleeping bash PGID must all exit cleanly in < 1.5s
    let serve_res = tokio::time::timeout(Duration::from_millis(1500), server_task)
        .await
        .expect("axum::serve exited within 1.5s despite open SSE stream")
        .unwrap();
    assert!(serve_res.is_ok());
    assert!(t0.elapsed() < Duration::from_secs(2));

    let bash_res = tokio::time::timeout(Duration::from_millis(1500), bash_handle)
        .await
        .expect("bash PGID cancelled promptly")
        .unwrap();
    assert!(bash_res.is_err());

    proc_guard.cleanup_all();
    assert!(!wt_path.exists(), "in-flight worktree should be rolled back on cleanup");

    let _ = fs::remove_dir_all(&dir);
}

#[derive(Clone, Default)]
struct MockLlamaState {
    captured_requests: Arc<Mutex<Vec<Value>>>,
}

async fn mock_llama_completions(
    State(st): State<MockLlamaState>,
    Json(req): Json<Value>,
) -> Response {
    let is_stream = req.get("stream").and_then(|v| v.as_bool()).unwrap_or(false);
    let model_name = req
        .get("model")
        .and_then(|v| v.as_str())
        .unwrap_or("gemma4-26b-a4b")
        .to_string();
    let call_num = {
        let mut guard = st.captured_requests.lock().unwrap();
        guard.push(req.clone());
        guard.len()
    };

    if !is_stream {
        let body = json!({
            "model": model_name,
            "choices": [{
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": format!("Reply from {model_name}"),
                },
                "finish_reason": "stop"
            }]
        });
        return Response::builder()
            .status(200)
            .header(CONTENT_TYPE, "application/json")
            .body(Body::from(serde_json::to_vec(&body).unwrap()))
            .unwrap();
    }

    let (tx, rx) = tokio::sync::mpsc::channel::<Result<Vec<u8>, std::io::Error>>(16);
    tokio::spawn(async move {
        if call_num == 1 {
            let chunks = vec![
                json!({
                    "model": "gemma4-26b-a4b",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "role": "assistant",
                            "content": null,
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_gemma_42",
                                "type": "function",
                                "function": { "name": "read", "arguments": "{\"path\":" }
                            }]
                        },
                        "finish_reason": null
                    }]
                }),
                json!({
                    "model": "gemma4-26b-a4b",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "content": null,
                            "tool_calls": [{
                                "index": 0,
                                "function": { "arguments": "\"src/main.rs\"," }
                            }]
                        },
                        "finish_reason": null
                    }]
                }),
                json!({
                    "model": "gemma4-26b-a4b",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "content": null,
                            "tool_calls": [{
                                "index": 0,
                                "function": { "arguments": "\"limit\":50}" }
                            }]
                        },
                        "finish_reason": "tool_calls"
                    }]
                }),
            ];
            for c in chunks {
                let frame = format!("data: {}\n\n", serde_json::to_string(&c).unwrap());
                let _ = tx.send(Ok(frame.into_bytes())).await;
            }
            let _ = tx.send(Ok(b"data: [DONE]\n\n".to_vec())).await;
        } else {
            let chunks = vec![
                json!({
                    "model": model_name,
                    "choices": [{
                        "index": 0,
                        "delta": { "role": "assistant", "content": "Checked " },
                        "finish_reason": null
                    }]
                }),
                json!({
                    "model": model_name,
                    "choices": [{
                        "index": 0,
                        "delta": { "content": "src/main.rs cleanly." },
                        "finish_reason": "stop"
                    }]
                }),
            ];
            for c in chunks {
                let frame = format!("data: {}\n\n", serde_json::to_string(&c).unwrap());
                let _ = tx.send(Ok(frame.into_bytes())).await;
            }
            let _ = tx.send(Ok(b"data: [DONE]\n\n".to_vec())).await;
        }
    });

    Response::builder()
        .status(200)
        .header(CONTENT_TYPE, "text/event-stream")
        .body(Body::from_stream(ReceiverStream::new(rx)))
        .unwrap()
}

#[tokio::test]
async fn test_mock_llama_server_streaming_tool_calls_and_private_gpu_cpu_routing() {
    let mock_state = MockLlamaState::default();
    let mock_router = Router::new()
        .route("/v1/chat/completions", post(mock_llama_completions))
        .with_state(mock_state.clone());
    let llama_url = spawn_router(mock_router).await;

    let llm = LlamaClient::new(llama_url.clone());
    let read_tool = ToolDefinition::function(
        "read",
        "Read slice of a file",
        json!({
            "type": "object",
            "properties": {
                "path": { "type": "string" },
                "limit": { "type": "integer" }
            },
            "required": ["path"]
        }),
    );

    let mut history = vec![
        ChatMessage::system("You are Magic."),
        ChatMessage::user("Inspect src/main.rs"),
    ];
    let turn1 = llm
        .stream_chat(
            ChatCompletionRequest {
                model: "gemma4-26b-a4b".to_string(),
                messages: history.clone(),
                stream: true,
                tools: Some(vec![read_tool.clone()]),
                tool_choice: None,
                temperature: Some(0.2),
                max_tokens: Some(512),
            },
            None,
        )
        .await
        .expect("stream_chat turn 1");

    assert_eq!(turn1.content, None);
    assert_eq!(turn1.finish_reason, "tool_calls");
    assert_eq!(turn1.tool_calls[0].id, "call_gemma_42");
    assert_eq!(
        turn1.tool_calls[0].parsed_arguments(),
        json!({ "path": "src/main.rs", "limit": 50 })
    );

    history.push(turn1.to_assistant_message());
    history.push(ChatMessage::tool_result(
        "call_gemma_42",
        "read",
        "1: fn main() {}",
    ));

    let dir = unique_temp_dir("mock_llama");
    let db = Db::open(&dir.join("magicd.sqlite3").to_string_lossy()).expect("open db");
    let mut cfg = Config {
        llama_server_url: llama_url,
        db_path: dir.join("magicd.sqlite3").to_string_lossy().to_string(),
        ..Config::default()
    };
    cfg.repo_root = dir.to_string_lossy().to_string();
    let magicd_url = spawn_router(build_router(AppState::new(cfg, db))).await;
    let http = reqwest::Client::new();

    // Streaming chat with tool result
    let sse_resp = http
        .post(format!("{magicd_url}/chat/stream"))
        .json(&json!({
            "thread": "react-thread-1",
            "messages": history,
            "tools": [read_tool],
        }))
        .send()
        .await
        .expect("POST /chat/stream");
    assert_eq!(sse_resp.status(), 200);
    let sse_body = sse_resp.text().await.unwrap();
    assert!(sse_body.contains("Checked src/main.rs cleanly."));

    let plugin = start_private_plugin(&magicd_url, &dir);
    if plugin.child.is_some() {
    // Private Mode GPU default -> gemma4-26b-a4b-uncensored
    let priv_gpu: Value = http
        .post(format!("{magicd_url}/private/chat"))
        .json(&json!({ "message": "Hello GPU lane" }))
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(priv_gpu["ok"], true, "{priv_gpu}");
    assert_eq!(priv_gpu["lane"], "gpu");
    assert_eq!(priv_gpu["active_model"], "gemma4-26b-a4b-uncensored");

    // Private Mode CPU lane -> llama-3.1-8b-abliterated
    let priv_cpu: Value = http
        .post(format!("{magicd_url}/private/chat"))
        .json(&json!({ "message": "Hello CPU lane", "lane": "cpu" }))
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(priv_cpu["ok"], true);
    assert_eq!(priv_cpu["lane"], "cpu");
    assert_eq!(priv_cpu["active_model"], "llama-3.1-8b-abliterated");
    }

    // Verify wire payload sent to llama-server preserved `"content": null` and `"tool_call_id": "call_gemma_42"`
    let captured = mock_state.captured_requests.lock().unwrap();
    assert_eq!(captured.len(), 4);
    let turn2_msgs = captured[1]["messages"].as_array().unwrap();
    assert!(turn2_msgs[2]["content"].is_null());
    assert_eq!(turn2_msgs[3]["tool_call_id"], "call_gemma_42");

    let _ = fs::remove_dir_all(&dir);
}
