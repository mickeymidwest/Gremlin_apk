//! Generic discovery + invocation of Unix-socket plugins under `data/plugins/`.
//!
//! magicd knows nothing about red-team tooling: it asks every socket for
//! `GET /plugin/manifest`, merges the advertised tool schemas and forwards
//! calls back over the same socket. Any plugin that speaks this protocol is
//! usable from Normal Mode.

use std::path::{Path, PathBuf};
use std::time::Duration;

use serde_json::Value;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::UnixStream;

use crate::llm::ToolDefinition;

pub struct PluginTool {
    pub name: String,
    pub def: ToolDefinition,
    pub sock: PathBuf,
    pub endpoint: String,
}

async fn http(sock: &Path, method: &str, path: &str, body: Option<&str>) -> Option<String> {
    let mut stream = tokio::time::timeout(Duration::from_secs(3), UnixStream::connect(sock))
        .await
        .ok()?
        .ok()?;
    let payload = body.unwrap_or("");
    let req = format!(
        "{method} {path} HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{payload}",
        payload.len()
    );
    tokio::time::timeout(Duration::from_secs(5), stream.write_all(req.as_bytes())).await.ok()?.ok()?;
    let mut buf = Vec::new();
    let _ = tokio::time::timeout(Duration::from_secs(300), stream.read_to_end(&mut buf)).await;
    let text = String::from_utf8_lossy(&buf).to_string();
    let (head, body) = text.split_once("\r\n\r\n")?;
    if !head.starts_with("HTTP/1.1 2") {
        return None;
    }
    Some(body.to_string())
}

/// Ask every socket for a manifest and hand back the advertised tools.
pub async fn discover(root: &Path) -> Vec<PluginTool> {
    let dir = root.join("data/plugins");
    let mut out = Vec::new();
    let Ok(mut entries) = tokio::fs::read_dir(&dir).await else { return out };
    while let Ok(Some(entry)) = entries.next_entry().await {
        let path = entry.path();
        if path.extension().and_then(|e| e.to_str()) != Some("sock") {
            continue;
        }
        let Some(body) = http(&path, "GET", "/plugin/manifest", None).await else { continue };
        let Ok(manifest) = serde_json::from_str::<Value>(&body) else { continue };
        let Some(tools) = manifest.get("tools").and_then(Value::as_array) else { continue };
        let endpoint = manifest
            .pointer("/endpoints/chat")
            .and_then(Value::as_str)
            .filter(|s| s.starts_with('/'))
            .unwrap_or("/zeroday/chat")
            .to_string();
        for t in tools {
            let Some(f) = t.get("function") else { continue };
            let (Some(name), Some(desc), Some(params)) = (
                f.get("name").and_then(Value::as_str),
                f.get("description").and_then(Value::as_str),
                f.get("parameters"),
            ) else {
                continue;
            };
            out.push(PluginTool {
                name: name.to_string(),
                def: ToolDefinition::function(name, desc, params.clone()),
                sock: path.clone(),
                endpoint: endpoint.clone(),
            });
        }
    }
    out
}

/// Invoke a plugin tool. The plugin owns the argument contract; magicd only
/// forwards `task`/`target`, which is the shared shape of plugin tools.
pub async fn call(sock: &Path, endpoint: &str, args: &Value) -> Result<String, String> {
    let task = args.get("task").and_then(Value::as_str).unwrap_or("").to_string();
    let target = args.get("target").and_then(Value::as_str).unwrap_or("").to_string();
    let mode = args.get("mode").and_then(Value::as_str).unwrap_or("");
    let body = serde_json::json!({ "message": task, "target": target, "mode": mode }).to_string();
    let path = if endpoint.starts_with('/') { endpoint } else { "/zeroday/chat" };
    let raw = http(sock, "POST", path, Some(&body))
        .await
        .ok_or_else(|| format!("plugin {} unreachable", sock.display()))?;

    let mut text = String::new();
    for line in raw.lines() {
        if let Some(data) = line.strip_prefix("data: ") {
            let Ok(v) = serde_json::from_str::<Value>(data) else { continue };
            if let Some(delta) = v.get("text").and_then(Value::as_str) {
                text.push_str(delta);
            }
            if let Some(out) = v.get("output").and_then(Value::as_str) {
                text.push_str(out);
            }
        }
    }
    if text.trim().is_empty() {
        return Err("plugin returned no output".into());
    }
    Ok(text)
}
