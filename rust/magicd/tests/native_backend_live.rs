//! Live checks against the real local models. Opt-in (needs the GGUFs, a
//! CUDA llama-server and a free GPU):
//!
//!     cargo test --release --test native_backend_live -- --ignored --nocapture

use magicd::backends::{resolve_llama_server_bin, BackendRegistry, NativeOptions};
use magicd::config::{parse_models_yaml, Config};
use magicd::llm::{ChatCompletionRequest, ChatMessage, LlmStreamEvent, ToolDefinition};
use magicd::shutdown::ProcessGuard;
use serde_json::{json, Value};
use std::path::PathBuf;
use std::time::Duration;
use tokio::sync::mpsc;

const PORT_BASE: u16 = 8190;

fn registry() -> (BackendRegistry, ProcessGuard) {
    let root = PathBuf::from(concat!(env!("CARGO_MANIFEST_DIR"), "/../.."));
    let text = std::fs::read_to_string(root.join("config/models.yaml")).expect("models.yaml");
    let mut cfg = Config::default();
    cfg.models = parse_models_yaml(&text).models;
    let opts = NativeOptions {
        llama_server_bin: resolve_llama_server_bin(None).expect("llama-server binary"),
        base_port: PORT_BASE,
        log_dir: root.join("data/logs"),
        repo_root: root,
    };
    let pg = ProcessGuard::new();
    (BackendRegistry::build(&cfg, &opts, &pg).expect("registry"), pg)
}

fn read_tool() -> ToolDefinition {
    ToolDefinition::function(
        "read",
        "Read a file from the workspace and return its contents.",
        json!({"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}),
    )
}

fn req(messages: Vec<ChatMessage>, tools: Option<Vec<ToolDefinition>>) -> ChatCompletionRequest {
    ChatCompletionRequest {
        model: "gemma4-26b-a4b".into(),
        messages,
        stream: true,
        tools,
        tool_choice: None,
        temperature: Some(0.2),
        max_tokens: Some(512),
    }
}

fn port_in_use(port: u16) -> bool {
    std::net::TcpStream::connect(("127.0.0.1", port)).is_ok()
}

#[tokio::test]
#[ignore]
async fn live_gemma4_stream_tool_call_crash_restart_and_shutdown() {
    let (reg, _pg) = registry();
    let be = reg.get("gemma4-26b-a4b").expect("gemma backend");
    let port = be.status()["port"].as_u64().unwrap() as u16;

    // 1. Streaming tool call through the native backend.
    let (tx, mut rx) = mpsc::unbounded_channel();
    let res = be
        .generate_stream(
            req(
                vec![
                    ChatMessage::system("You are a coding agent. Always act through tools."),
                    ChatMessage::user("Open the file README.md with the read tool."),
                ],
                Some(vec![read_tool()]),
            ),
            Some(tx),
        )
        .await
        .expect("tool turn");
    let mut events = 0;
    while let Ok(ev) = rx.try_recv() {
        if !matches!(ev, LlmStreamEvent::TextDelta(ref t) if t.is_empty()) {
            events += 1;
        }
    }
    println!("tool turn: finish={} calls={:?} events={events}", res.finish_reason, res.tool_calls);
    assert_eq!(res.tool_calls.len(), 1, "exactly one tool call");
    assert_eq!(res.tool_calls[0].function.name, "read");
    let args: Value = serde_json::from_str(&res.tool_calls[0].function.arguments).unwrap();
    assert!(args["path"].as_str().unwrap_or("").contains("README"), "args: {args}");
    assert!(events > 0, "stream events were forwarded");

    // 2. Plain streaming chat.
    let (tx, mut rx) = mpsc::unbounded_channel();
    let res = be
        .generate_stream(req(vec![ChatMessage::user("Reply with exactly: pong")], None), Some(tx))
        .await
        .expect("chat turn");
    let mut text = String::new();
    while let Ok(ev) = rx.try_recv() {
        if let LlmStreamEvent::TextDelta(t) = ev {
            text.push_str(&t);
        }
    }
    println!("chat turn: {:?} (streamed {:?})", res.content, text);
    assert!(res.content.unwrap_or_default().to_lowercase().contains("pong"));
    assert!(text.to_lowercase().contains("pong"));

    // 3. Kill llama-server behind the backend's back -> next request restarts it.
    let _ = std::process::Command::new("pkill")
        .args(["-KILL", "-f", &format!("port {port} -c")])
        .status();
    tokio::time::sleep(Duration::from_secs(1)).await;
    let res = be
        .generate_with_tools(req(vec![ChatMessage::user("Reply with exactly: back")], None))
        .await
        .expect("request after crash");
    println!("after crash: {:?} status={}", res.content, be.status());
    assert!(res.content.unwrap_or_default().to_lowercase().contains("back"));
    assert!(be.status()["restarts"].as_u64().unwrap() >= 1);

    // 4. Clean shutdown frees the port.
    reg.shutdown_all().await;
    tokio::time::sleep(Duration::from_millis(500)).await;
    assert!(!port_in_use(port), "llama-server still listening after shutdown");
}
