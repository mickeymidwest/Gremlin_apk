//! `LlamaCppBackend`: one supervised `llama-server` subprocess per local GGUF.
//!
//! * Started lazily on first request, health-checked (`GET /health`) before use.
//! * Restarted automatically when it has crashed (checked before every request,
//!   and a request that fails because the server died is retried once).
//! * Terminated on model swap and on `magicd` shutdown (its process group is
//!   also registered with `ProcessGuard`, so `cleanup_all` reaps it).
//! * Requests are serialized by a `tokio::sync::Semaphore` warm lock: 180 s to
//!   wait while warm, 360 s while a cold load is in flight. GPU models share a
//!   single permit + residency slot so two GGUFs never co-load on the 8 GB card.

use super::context;
use super::toolparse::{self, MAX_CALLS_PER_TURN};
use super::{BoxFut, ModelBackend};
use crate::config::ModelEntry;
use crate::llm::{ChatCompletionRequest, ChatMessage, LlamaClient, LlmStreamEvent, LlmTurnResult, ToolDefinition};
use crate::shutdown::ProcessGuard;
use serde_json::{json, Map, Value};
use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Weak};
use std::time::{Duration, Instant};
use tokio::process::{Child, Command};
use tokio::sync::{mpsc, Mutex, OwnedSemaphorePermit, Semaphore};
use tracing::{info, warn};

pub const WARM_LOCK_TIMEOUT: Duration = Duration::from_secs(180);
pub const COLD_LOAD_TIMEOUT: Duration = Duration::from_secs(360);
const HEALTH_POLL: Duration = Duration::from_millis(500);
const STOP_GRACE: Duration = Duration::from_secs(5);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ToolMode {
    /// Send `tools` to llama-server (`--jinja` template + native parser).
    Native,
    /// Fold schemas into the system prompt (`toolparse::inject_tool_schema`).
    Prompt,
}

#[derive(Clone, Debug)]
pub struct ServerSpec {
    pub bin: PathBuf,
    pub model_path: String,
    pub mmproj_path: Option<String>,
    pub mmproj_offload: bool,
    pub host: String,
    pub port: u16,
    pub n_ctx: u64,
    pub n_gpu_layers: i64,
    pub flash_attn: bool,
    pub kv_cache_type: Option<String>,
    pub cpu_tensor_patterns: Vec<String>,
    pub n_threads: Option<u32>,
    pub use_mmap: bool,
    pub use_mlock: bool,
    pub jinja: bool,
    pub log_path: PathBuf,
}

impl ServerSpec {
    pub fn from_entry(entry: &ModelEntry, bin: &Path, port: u16, log_dir: &Path) -> Self {
        let n_gpu_layers = if entry.kind == "local_cpu" {
            0
        } else {
            entry.n_gpu_layers.unwrap_or(-1)
        };
        let kv = entry.kv_cache_type.clone().filter(|k| !k.is_empty() && k != "f16");
        Self {
            bin: bin.to_path_buf(),
            model_path: entry.model_path.clone().unwrap_or_default(),
            mmproj_path: entry.mmproj_path.clone().filter(|p| !p.trim().is_empty()),
            mmproj_offload: entry.mmproj_offload.unwrap_or(true),
            host: "127.0.0.1".into(),
            port,
            n_ctx: entry.n_ctx.unwrap_or(8192),
            n_gpu_layers,
            // Quantized KV needs flash attention (same rule as the Python backend).
            flash_attn: entry.flash_attn.unwrap_or(false) || kv.is_some(),
            kv_cache_type: kv,
            cpu_tensor_patterns: entry.cpu_tensor_patterns.clone(),
            n_threads: entry.n_threads,
            use_mmap: entry.use_mmap.unwrap_or(true),
            use_mlock: entry.use_mlock.unwrap_or(false),
            jinja: entry.jinja.unwrap_or(true),
            log_path: log_dir.join(format!("llama-server-{}.log", sanitize(&entry.name))),
        }
    }

    pub fn is_gpu(&self) -> bool {
        self.n_gpu_layers != 0
    }

    pub fn base_url(&self) -> String {
        format!("http://{}:{}", self.host, self.port)
    }

    /// Exact `llama-server` argv (without the program).
    pub fn args(&self) -> Vec<String> {
        let mut a: Vec<String> = vec![
            "-m".into(),
            self.model_path.clone(),
            "--host".into(),
            self.host.clone(),
            "--port".into(),
            self.port.to_string(),
            "-c".into(),
            self.n_ctx.to_string(),
            "-np".into(),
            "1".into(),
            "-ngl".into(),
            if self.n_gpu_layers < 0 { "999".into() } else { self.n_gpu_layers.to_string() },
            // Placement is hand-tuned in models.yaml: never let --fit rewrite it.
            "--fit".into(),
            "off".into(),
            "-fa".into(),
            if self.flash_attn { "on".into() } else { "off".into() },
            "--no-webui".into(),
        ];
        if let Some(mmproj) = &self.mmproj_path {
            a.extend(["--mmproj".into(), mmproj.clone()]);
            if !self.mmproj_offload {
                a.push("--no-mmproj-offload".into());
            }
        }
        if let Some(kv) = &self.kv_cache_type {
            a.extend(["-ctk".into(), kv.clone(), "-ctv".into(), kv.clone()]);
        }
        if !self.cpu_tensor_patterns.is_empty() {
            let ot = self
                .cpu_tensor_patterns
                .iter()
                .map(|p| format!("{p}=CPU"))
                .collect::<Vec<_>>()
                .join(",");
            a.extend(["-ot".into(), ot]);
        }
        if let Some(t) = self.n_threads {
            a.extend(["-t".into(), t.to_string()]);
        }
        let load_mode = match (self.use_mmap, self.use_mlock) {
            (true, false) => "mmap",
            (true, true) => "mmap+mlock",
            (false, true) => "mlock",
            (false, false) => "none",
        };
        a.extend(["--load-mode".into(), load_mode.into()]);
        a.push(if self.jinja { "--jinja".into() } else { "--no-jinja".into() });
        a
    }
}

fn sanitize(name: &str) -> String {
    name.chars()
        .map(|c| if c.is_ascii_alphanumeric() || c == '-' || c == '_' || c == '.' { c } else { '_' })
        .collect()
}

/// Shared by all GPU backends: one inference at a time, one model resident.
pub struct GpuSlot {
    permit: Arc<Semaphore>,
    resident: std::sync::Mutex<Option<Weak<LlamaCppBackend>>>,
}

impl Default for GpuSlot {
    fn default() -> Self {
        Self {
            permit: Arc::new(Semaphore::new(1)),
            resident: std::sync::Mutex::new(None),
        }
    }
}

struct Running {
    child: Child,
    pgid: i32,
    started: Instant,
}

pub struct LlamaCppBackend {
    name: String,
    is_gemma4: bool,
    tool_mode: ToolMode,
    sampling: Map<String, Value>,
    spec: ServerSpec,
    lock: Arc<Semaphore>,
    gpu: Option<Arc<GpuSlot>>,
    proc: Mutex<Option<Running>>,
    loading: AtomicBool,
    restarts: AtomicU64,
    client: LlamaClient,
    proc_guard: ProcessGuard,
    repo_root: PathBuf,
    self_ref: Weak<LlamaCppBackend>,
}

impl LlamaCppBackend {
    pub fn new(
        entry: &ModelEntry,
        spec: ServerSpec,
        gpu: Option<Arc<GpuSlot>>,
        proc_guard: ProcessGuard,
        repo_root: PathBuf,
    ) -> Arc<Self> {
        let mut sampling = Map::new();
        if let Some(v) = entry.temperature {
            sampling.insert("temperature".into(), json!(v));
        }
        if let Some(v) = entry.top_p {
            sampling.insert("top_p".into(), json!(v));
        }
        if let Some(v) = entry.top_k {
            sampling.insert("top_k".into(), json!(v));
        }
        if let Some(v) = entry.repeat_penalty {
            sampling.insert("repeat_penalty".into(), json!(v));
        }
        let tool_mode = match entry.tool_calling.as_deref() {
            Some("prompt") => ToolMode::Prompt,
            _ if !spec.jinja => ToolMode::Prompt,
            _ => ToolMode::Native,
        };
        let lock = match &gpu {
            Some(slot) => slot.permit.clone(),
            None => Arc::new(Semaphore::new(1)),
        };
        let client = LlamaClient::new(spec.base_url());
        let is_gemma4 = entry.chat_format.as_deref() == Some("gemma4");
        Arc::new_cyclic(|self_ref| Self {
            name: entry.name.clone(),
            is_gemma4,
            tool_mode,
            sampling,
            spec,
            lock,
            gpu,
            proc: Mutex::new(None),
            loading: AtomicBool::new(false),
            restarts: AtomicU64::new(0),
            client,
            proc_guard,
            repo_root,
            self_ref: self_ref.clone(),
        })
    }

    pub fn port(&self) -> u16 {
        self.spec.port
    }

    pub fn is_gpu(&self) -> bool {
        self.spec.is_gpu()
    }

    pub fn spec(&self) -> &ServerSpec {
        &self.spec
    }

    async fn is_running(&self) -> bool {
        let mut g = self.proc.lock().await;
        matches!(g.as_mut().map(|r| r.child.try_wait()), Some(Ok(None)))
    }

    async fn acquire(&self) -> Result<OwnedSemaphorePermit, String> {
        let warm = self.is_running().await && !self.loading.load(Ordering::Relaxed);
        let wait = if warm { WARM_LOCK_TIMEOUT } else { COLD_LOAD_TIMEOUT };
        match tokio::time::timeout(wait, self.lock.clone().acquire_owned()).await {
            Ok(Ok(p)) => Ok(p),
            Ok(Err(_)) => Err(format!("{}: inference lock closed", self.name)),
            Err(_) => Err(format!(
                "{} is still busy with a previous request -- try again shortly",
                self.name
            )),
        }
    }

    /// Refuse to pull a model onto the GPU while a Zoids battle owns it
    /// (`data/magic/zoids_live_status.json`, same gate as `zoids_runner.check_gpu_gate`).
    fn check_gpu_gate(&self) -> Result<(), String> {
        let path = self.repo_root.join("data/magic/zoids_live_status.json");
        let Ok(text) = std::fs::read_to_string(&path) else { return Ok(()) };
        let Ok(v) = serde_json::from_str::<Value>(&text) else { return Ok(()) };
        if v.get("running").and_then(Value::as_bool) != Some(true) {
            return Ok(());
        }
        if v.get("native").and_then(Value::as_bool) == Some(true) {
            return Ok(());
        }
        let alive = match v.get("pid").and_then(Value::as_i64) {
            Some(pid) if pid > 0 => unsafe { libc::kill(pid as i32, 0) == 0 },
            _ => true,
        };
        if alive {
            Err("The GPU is busy with a Zoids battle -- try again when it finishes.".into())
        } else {
            Ok(())
        }
    }

    /// Must be called while holding the inference permit.
    async fn ensure_running(&self) -> Result<(), String> {
        let mut guard = self.proc.lock().await;
        if let Some(r) = guard.as_mut() {
            match r.child.try_wait() {
                Ok(None) => return Ok(()),
                Ok(Some(status)) => {
                    warn!(model = %self.name, %status, uptime_s = r.started.elapsed().as_secs(),
                        "llama-server exited unexpectedly; restarting");
                    self.restarts.fetch_add(1, Ordering::Relaxed);
                }
                Err(e) => warn!(model = %self.name, error = %e, "llama-server wait failed; restarting"),
            }
            if let Some(r) = guard.take() {
                self.proc_guard.unregister_pgid(r.pgid);
            }
        }

        if self.is_gpu() {
            self.check_gpu_gate()?;
            self.evict_other_gpu_resident().await;
        }

        self.loading.store(true, Ordering::Relaxed);
        let res = self.spawn_and_wait().await;
        self.loading.store(false, Ordering::Relaxed);
        let running = res?;
        *guard = Some(running);
        if let Some(slot) = &self.gpu {
            if let Ok(mut r) = slot.resident.lock() {
                *r = Some(self.self_ref.clone());
            }
        }
        Ok(())
    }

    async fn evict_other_gpu_resident(&self) {
        let Some(slot) = &self.gpu else { return };
        let other = slot.resident.lock().ok().and_then(|r| r.clone());
        let Some(other) = other.and_then(|w| w.upgrade()) else { return };
        if std::ptr::eq(Arc::as_ptr(&other), self as *const Self) {
            return;
        }
        info!(from = %other.name, to = %self.name, "swapping GPU model");
        other.stop_process().await;
    }

    async fn spawn_and_wait(&self) -> Result<Running, String> {
        if let Some(dir) = self.spec.log_path.parent() {
            let _ = std::fs::create_dir_all(dir);
        }
        let log = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&self.spec.log_path)
            .map_err(|e| format!("cannot open {}: {e}", self.spec.log_path.display()))?;
        let log_err = log.try_clone().map_err(|e| e.to_string())?;
        let args = self.spec.args();
        info!(model = %self.name, bin = %self.spec.bin.display(), args = ?args, "starting llama-server");

        let mut cmd = Command::new(&self.spec.bin);
        cmd.args(&args)
            .stdin(Stdio::null())
            .stdout(Stdio::from(log))
            .stderr(Stdio::from(log_err))
            .kill_on_drop(true);
        #[cfg(unix)]
        cmd.process_group(0);
        let mut child = cmd
            .spawn()
            .map_err(|e| format!("failed to spawn {}: {e}", self.spec.bin.display()))?;
        let pgid = child.id().map(|p| p as i32).unwrap_or(0);
        self.proc_guard.register_pgid(pgid);

        let started = Instant::now();
        loop {
            if let Ok(Some(status)) = child.try_wait() {
                self.proc_guard.unregister_pgid(pgid);
                return Err(format!(
                    "llama-server for {} exited during startup ({status}); log tail:\n{}",
                    self.name,
                    log_tail(&self.spec.log_path, 12)
                ));
            }
            if self.client.health_ok(Duration::from_secs(2)).await {
                info!(model = %self.name, pgid, load_s = started.elapsed().as_secs_f32(), "llama-server healthy");
                return Ok(Running { child, pgid, started });
            }
            if started.elapsed() > COLD_LOAD_TIMEOUT {
                terminate(&mut child, pgid).await;
                self.proc_guard.unregister_pgid(pgid);
                return Err(format!(
                    "llama-server for {} not healthy after {}s; log tail:\n{}",
                    self.name,
                    COLD_LOAD_TIMEOUT.as_secs(),
                    log_tail(&self.spec.log_path, 12)
                ));
            }
            tokio::time::sleep(HEALTH_POLL).await;
        }
    }

    /// Stop the subprocess (SIGTERM, then SIGKILL after a grace period).
    pub async fn stop_process(&self) {
        let mut guard = self.proc.lock().await;
        if let Some(mut r) = guard.take() {
            terminate(&mut r.child, r.pgid).await;
            self.proc_guard.unregister_pgid(r.pgid);
            info!(model = %self.name, "llama-server stopped");
        }
        if let Some(slot) = &self.gpu {
            if let Ok(mut res) = slot.resident.lock() {
                let mine = res
                    .as_ref()
                    .and_then(|w| w.upgrade())
                    .map(|a| std::ptr::eq(Arc::as_ptr(&a), self as *const Self))
                    .unwrap_or(false);
                if mine {
                    *res = None;
                }
            }
        }
    }

    async fn crashed(&self) -> bool {
        let mut g = self.proc.lock().await;
        !matches!(g.as_mut().map(|r| r.child.try_wait()), Some(Ok(None)))
    }

    fn build_body(
        &self,
        messages: &[crate::llm::ChatMessage],
        tools: Option<&[ToolDefinition]>,
        req: &ChatCompletionRequest,
        max_tokens: u32,
        think: bool,
    ) -> Value {
        let mut body = Map::new();
        body.insert("model".into(), json!(self.name));
        body.insert("messages".into(), json!(messages));
        body.insert("max_tokens".into(), json!(max_tokens));
        for (k, v) in &self.sampling {
            body.insert(k.clone(), v.clone());
        }
        if let Some(t) = req.temperature {
            body.insert("temperature".into(), json!(t));
        }
        if let Some(tools) = tools.filter(|t| !t.is_empty()) {
            body.insert("tools".into(), json!(tools));
            if let Some(tc) = &req.tool_choice {
                body.insert("tool_choice".into(), tc.clone());
            }
        }
        if self.is_gemma4 {
            body.insert("chat_template_kwargs".into(), json!({ "enable_thinking": think }));
        }
        Value::Object(body)
    }

    /// Exact prompt length via the server's own template + tokenizer.
    async fn count_tokens(&self, body: &Value) -> Option<u64> {
        let tpl = self.client.post_json("/apply-template", body).await.ok()?;
        let prompt = tpl.get("prompt")?.as_str()?.to_string();
        let tok = self
            .client
            .post_json("/tokenize", &json!({ "content": prompt, "add_special": true }))
            .await
            .ok()?;
        Some(tok.get("tokens")?.as_array()?.len() as u64)
    }

    /// Trim `messages` until the prompt fits `n_ctx` minus the reply reserve.
    /// Cheap when far below the limit (byte length bounds the token count).
    async fn fit_to_context(
        &self,
        mut messages: Vec<ChatMessage>,
        tools: Option<&[ToolDefinition]>,
        req: &ChatCompletionRequest,
        max_tokens: u32,
        think: bool,
    ) -> Value {
        let budget = self
            .spec
            .n_ctx
            .saturating_sub(context::reply_reserve(self.spec.n_ctx, max_tokens));
        let tools_chars = tools
            .map(|t| serde_json::to_string(t).map(|s| s.len()).unwrap_or(0))
            .unwrap_or(0);
        for _ in 0..4 {
            let body = self.build_body(&messages, tools, req, max_tokens, think);
            if (context::approx_chars(&messages) + tools_chars) as u64 <= budget {
                return body;
            }
            let Some(counted) = self.count_tokens(&body).await else { return body };
            match context::trim_to_budget(&messages, counted, budget) {
                None => return body,
                Some(trimmed) => {
                    warn!(model = %self.name, counted, budget, before = messages.len(), after = trimmed.len(),
                        "request exceeds context; trimmed oldest turns");
                    messages = trimmed;
                }
            }
        }
        self.build_body(&messages, tools, req, max_tokens, think)
    }

    async fn send(
        &self,
        body: Value,
        stream: bool,
        event_tx: Option<mpsc::UnboundedSender<LlmStreamEvent>>,
    ) -> Result<LlmTurnResult, String> {
        if stream {
            self.client.http_stream_chat(body, &self.name, event_tx).await
        } else {
            self.client.http_chat(body, &self.name).await
        }
    }

    async fn run(
        &self,
        mut req: ChatCompletionRequest,
        stream: bool,
        event_tx: Option<mpsc::UnboundedSender<LlmStreamEvent>>,
    ) -> Result<LlmTurnResult, String> {
        let _permit = self.acquire().await?;
        self.ensure_running().await?;

        let think = toolparse::strip_think_markers(&mut req.messages) && self.is_gemma4;
        let tools: Vec<ToolDefinition> = req.tools.clone().unwrap_or_default();
        let has_tools = !tools.is_empty();
        let allowed: HashSet<String> = tools.iter().map(|t| t.function.name.clone()).collect();
        let max_tokens = toolparse::effective_max_tokens(req.max_tokens, has_tools, think);

        let mut mode = self.tool_mode;
        let (mut crash_retried, mut prompt_fallback, mut overflow_retries) = (false, false, 0u32);
        let mut overflow_counted: Option<u64> = None;
        let budget = self
            .spec
            .n_ctx
            .saturating_sub(context::reply_reserve(self.spec.n_ctx, max_tokens));
        let res = loop {
            let (mut messages, native_tools) = if has_tools && mode == ToolMode::Prompt {
                (toolparse::inject_tool_schema(&req.messages, &tools), None)
            } else {
                (req.messages.clone(), Some(tools.as_slice()))
            };
            if let Some(counted) = overflow_counted.take() {
                if let Some(t) = context::trim_to_budget(&messages, counted, budget) {
                    messages = t;
                }
            }
            let body = self.fit_to_context(messages, native_tools, &req, max_tokens, think).await;
            match self.send(body, stream, event_tx.clone()).await {
                Ok(r) => break r,
                Err(e) if overflow_retries < 2 && e.contains("exceed_context_size_error") => {
                    overflow_retries += 1;
                    overflow_counted = parse_n_prompt_tokens(&e).map(|n| n + n / 10 * overflow_retries as u64);
                    if overflow_counted.is_none() {
                        return Err(e);
                    }
                    warn!(model = %self.name, n_prompt = ?overflow_counted, "context overflow from server; trimming and retrying");
                }
                Err(e) if !crash_retried && self.crashed().await => {
                    crash_retried = true;
                    warn!(model = %self.name, error = %e, "llama-server died mid-request; restarting and retrying once");
                    self.ensure_running().await?;
                }
                Err(e) if !prompt_fallback && has_tools && mode == ToolMode::Native && e.contains("HTTP 5") => {
                    prompt_fallback = true;
                    warn!(model = %self.name, error = %e, "native tool request failed; retrying with prompt-level schema injection");
                    mode = ToolMode::Prompt;
                }
                Err(e) => return Err(e),
            }
        };
        Ok(normalize_turn(res, &self.name, has_tools, &allowed))
    }
}

/// Post-process one turn: split leaked reasoning, extract text tool calls,
/// de-duplicate + cap all tool calls, and fill ids.
pub fn normalize_turn(
    mut res: LlmTurnResult,
    model: &str,
    has_tools: bool,
    allowed: &HashSet<String>,
) -> LlmTurnResult {
    if res.tool_calls.is_empty() {
        if let Some(text) = res.content.clone().filter(|t| !t.is_empty()) {
            let (visible, reasoning) = toolparse::split_reasoning(&text);
            if !reasoning.is_empty() {
                res.reasoning = Some(match res.reasoning.take() {
                    Some(r) if !r.is_empty() => format!("{r}\n{reasoning}"),
                    _ => reasoning,
                });
            }
            res.content = Some(visible.clone());
            if has_tools {
                let (cleaned, calls) = toolparse::extract_text_tool_calls(&visible, allowed);
                if !calls.is_empty() {
                    res.tool_calls = calls;
                    res.finish_reason = "tool_calls".into();
                    res.content = if cleaned.trim().is_empty() { None } else { Some(cleaned) };
                }
            }
        }
    }
    if !res.tool_calls.is_empty() {
        res.tool_calls = toolparse::dedupe_and_cap(std::mem::take(&mut res.tool_calls), MAX_CALLS_PER_TURN);
        for (i, tc) in res.tool_calls.iter_mut().enumerate() {
            if tc.id.trim().is_empty() {
                tc.id = format!("call_{i}");
            }
            if tc.kind.trim().is_empty() {
                tc.kind = "function".into();
            }
        }
    }
    res.model = model.to_string();
    res
}

/// `n_prompt_tokens` from llama-server's `exceed_context_size_error` body.
fn parse_n_prompt_tokens(err: &str) -> Option<u64> {
    static RE: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
    let re = RE.get_or_init(|| regex::Regex::new(r#"n_prompt_tokens\\?"?\s*:\s*(\d+)"#).unwrap());
    re.captures(err).and_then(|c| c[1].parse().ok())
}

async fn terminate(child: &mut Child, pgid: i32) {
    if pgid > 0 {
        unsafe {
            libc::kill(-pgid, libc::SIGTERM);
        }
    }
    if tokio::time::timeout(STOP_GRACE, child.wait()).await.is_err() {
        if pgid > 0 {
            unsafe {
                libc::kill(-pgid, libc::SIGKILL);
            }
        }
        let _ = child.kill().await;
    }
}

fn log_tail(path: &Path, n: usize) -> String {
    let text = std::fs::read_to_string(path).unwrap_or_default();
    let lines: Vec<&str> = text.lines().collect();
    lines[lines.len().saturating_sub(n)..].join("\n")
}

impl ModelBackend for LlamaCppBackend {
    fn name(&self) -> &str {
        &self.name
    }

    fn generate_stream<'a>(
        &'a self,
        req: ChatCompletionRequest,
        event_tx: Option<mpsc::UnboundedSender<LlmStreamEvent>>,
    ) -> BoxFut<'a, Result<LlmTurnResult, String>> {
        Box::pin(self.run(req, true, event_tx))
    }

    fn generate_with_tools<'a>(&'a self, req: ChatCompletionRequest) -> BoxFut<'a, Result<LlmTurnResult, String>> {
        Box::pin(self.run(req, false, None))
    }

    fn shutdown<'a>(&'a self) -> BoxFut<'a, ()> {
        Box::pin(self.stop_process())
    }

    fn warm<'a>(&'a self) -> BoxFut<'a, Result<(), String>> {
        Box::pin(async move {
            let _permit = self.acquire().await?;
            self.ensure_running().await
        })
    }

    fn base_url(&self) -> Option<String> {
        Some(format!("http://127.0.0.1:{}", self.port()))
    }

    fn status(&self) -> Value {
        let running = self
            .proc
            .try_lock()
            .map(|mut g| matches!(g.as_mut().map(|r| r.child.try_wait()), Some(Ok(None))))
            .ok();
        json!({
            "kind": "llama-server",
            "port": self.spec.port,
            "gpu": self.is_gpu(),
            "tool_mode": if self.tool_mode == ToolMode::Native { "native" } else { "prompt" },
            "running": running,
            "loading": self.loading.load(Ordering::Relaxed),
            "restarts": self.restarts.load(Ordering::Relaxed),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::llm::{ToolCall, ToolCallFunction};

    fn gemma_entry() -> ModelEntry {
        ModelEntry {
            name: "gemma4-26b-a4b".into(),
            kind: "local_gguf".into(),
            model_path: Some("/m/gemma.gguf".into()),
            chat_format: Some("gemma4".into()),
            n_gpu_layers: Some(-1),
            n_ctx: Some(16384),
            kv_cache_type: Some("q8_0".into()),
            flash_attn: Some(true),
            cpu_tensor_patterns: vec![r"blk\.([0-9]|1[0-9]|2[0-5])\.ffn_.*_exps\.weight".into()],
            ..ModelEntry::default()
        }
    }

    #[test]
    fn gemma_spec_args_match_models_yaml() {
        let spec = ServerSpec::from_entry(&gemma_entry(), Path::new("/bin/llama-server"), 8180, Path::new("/tmp"));
        let a = spec.args().join(" ");
        assert!(a.contains("-m /m/gemma.gguf"));
        assert!(a.contains("--port 8180"));
        assert!(a.contains("-c 16384"));
        assert!(a.contains("-np 1"));
        assert!(a.contains("-ngl 999"));
        assert!(a.contains("--fit off"));
        assert!(a.contains("-fa on"));
        assert!(a.contains("-ctk q8_0 -ctv q8_0"));
        assert!(a.contains(r"-ot blk\.([0-9]|1[0-9]|2[0-5])\.ffn_.*_exps\.weight=CPU"));
        assert!(a.contains("--load-mode mmap"));
        assert!(a.contains("--jinja"));
        assert!(spec.is_gpu());
    }

    #[test]
    fn mmproj_is_passed_for_vision_models() {
        let mut e = gemma_entry();
        e.mmproj_path = Some("/m/mmproj.gguf".into());
        e.mmproj_offload = Some(false);
        let spec = ServerSpec::from_entry(&e, Path::new("/bin/llama-server"), 8180, Path::new("/tmp"));
        let a = spec.args().join(" ");
        assert!(a.contains("--mmproj /m/mmproj.gguf"));
        assert!(a.contains("--no-mmproj-offload"), "projector stays off the GPU");
        // Without a projector the flag is absent.
        let plain = ServerSpec::from_entry(&gemma_entry(), Path::new("/bin/llama-server"), 8180, Path::new("/tmp"));
        assert!(!plain.args().join(" ").contains("--mmproj"));
    }

    #[test]
    fn cpu_lane_never_offloads() {
        let e = ModelEntry {
            name: "llama-3.1-8b-abliterated".into(),
            kind: "local_cpu".into(),
            model_path: Some("/m/llama.gguf".into()),
            n_ctx: Some(16384),
            kv_cache_type: Some("q8_0".into()),
            n_threads: Some(4),
            ..ModelEntry::default()
        };
        let spec = ServerSpec::from_entry(&e, Path::new("/bin/llama-server"), 8182, Path::new("/tmp"));
        let a = spec.args().join(" ");
        assert!(!spec.is_gpu());
        assert!(a.contains("-ngl 0"));
        assert!(a.contains("-t 4"));
        assert!(a.contains("-fa on"), "quantized KV forces flash attention");
    }

    fn turn(content: Option<&str>, calls: Vec<ToolCall>) -> LlmTurnResult {
        LlmTurnResult {
            content: content.map(String::from),
            reasoning: None,
            tool_calls: calls,
            finish_reason: "stop".into(),
            model: "x".into(),
        }
    }

    #[test]
    fn normalize_extracts_and_dedupes_text_calls() {
        let allowed: HashSet<String> = ["edit".to_string()].into_iter().collect();
        let one = r#"<tool_call>{"name": "edit", "arguments": {"path": "t.py", "old_string": "a", "new_string": "b"}}</tool_call>"#;
        let out = normalize_turn(turn(Some(&one.repeat(25)), vec![]), "gemma", true, &allowed);
        assert_eq!(out.tool_calls.len(), 1);
        assert_eq!(out.finish_reason, "tool_calls");
        assert!(out.content.is_none());
        assert_eq!(out.model, "gemma");
    }

    #[test]
    fn normalize_dedupes_native_calls_and_fills_ids() {
        let mk = || ToolCall {
            id: String::new(),
            kind: String::new(),
            function: ToolCallFunction { name: "read".into(), arguments: r#"{"path":"a"}"#.into() },
        };
        let out = normalize_turn(turn(None, vec![mk(), mk(), mk()]), "gemma", true, &HashSet::new());
        assert_eq!(out.tool_calls.len(), 1);
        assert_eq!(out.tool_calls[0].id, "call_0");
        assert_eq!(out.tool_calls[0].kind, "function");
    }

    #[test]
    fn normalize_moves_leaked_thoughts_to_reasoning() {
        let out = normalize_turn(
            turn(Some("<|channel>thought\nhmm<channel|>Hello!"), vec![]),
            "gemma",
            false,
            &HashSet::new(),
        );
        assert_eq!(out.content.as_deref(), Some("Hello!"));
        assert!(out.reasoning.unwrap().contains("hmm"));
        assert!(out.tool_calls.is_empty());
    }

    #[test]
    fn reasoning_block_before_tool_call_is_split_off() {
        let allowed: HashSet<String> = ["read".to_string()].into_iter().collect();
        let text = "<|channel>thought\nI should look at the file first.<channel|><tool_call>{\"name\": \"read\", \"arguments\": {\"path\": \"README.md\"}}</tool_call>";
        let out = normalize_turn(turn(Some(text), vec![]), "gemma", true, &allowed);
        assert_eq!(out.tool_calls.len(), 1);
        assert_eq!(out.tool_calls[0].function.name, "read");
        assert!(out.reasoning.unwrap().contains("look at the file"));
        assert!(out.content.is_none());
    }

    #[test]
    fn tool_turn_budget_survives_reasoning() {
        // Turn-10 regression: a reasoning block must not be able to eat the
        // whole tool-turn budget, whatever the caller asked for.
        for asked in [None, Some(256), Some(1536)] {
            assert!(toolparse::effective_max_tokens(asked, true, true) >= toolparse::TOOL_MAX_TOKENS_FLOOR);
        }
    }

    #[test]
    fn parses_overflow_error() {
        let e = r#"llama-server HTTP 400 Bad Request: {"error":{"code":400,"message":"request (17981 tokens) exceeds the available context size (16384 tokens), try increasing it","type":"exceed_context_size_error","n_prompt_tokens":17981,"n_ctx":16384}}"#;
        assert_eq!(parse_n_prompt_tokens(e), Some(17981));
        assert_eq!(parse_n_prompt_tokens(r#"{\"n_prompt_tokens\":42}"#), Some(42));
        assert_eq!(parse_n_prompt_tokens("HTTP 500"), None);
    }

    #[test]
    fn empty_tool_turn_stays_empty_without_panicking() {
        let allowed: HashSet<String> = ["edit".to_string()].into_iter().collect();
        let out = normalize_turn(turn(Some(""), vec![]), "gemma", true, &allowed);
        assert!(out.tool_calls.is_empty());
        assert_eq!(out.content.as_deref(), Some(""));
    }
}
