//! Native model backends for `magicd` (Phase 1 of the Rust migration).
//!
//! Replaces the Python `:8080` worker (`scripts/llama_openai_worker.py` +
//! `magic_core/backends/llamacpp_backend.py`): every registered model gets a
//! [`ModelBackend`], and `LlamaClient` routes requests to it by model name.
//!
//! * `local_gguf` / `local_vlm` / `local_cpu` -> [`llamacpp::LlamaCppBackend`],
//!   one supervised `llama-server` subprocess per model. GPU models share one
//!   [`llamacpp::GpuSlot`]: one inference at a time, one model resident.
//! * `gemini` -> [`remote::OpenAiRemoteBackend`] over Google's
//!   OpenAI-compatible endpoint.

pub mod context;
pub mod llamacpp;
pub mod remote;
pub mod toolparse;

use crate::config::Config;
use crate::llm::{ChatCompletionRequest, LlmStreamEvent, LlmTurnResult};
use crate::shutdown::ProcessGuard;
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::future::Future;
use std::path::{Path, PathBuf};
use std::pin::Pin;
use std::sync::Arc;
use tokio::sync::mpsc;
use tracing::{info, warn};

pub type BoxFut<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// One model `magicd` can talk to.
pub trait ModelBackend: Send + Sync {
    fn name(&self) -> &str;

    /// Streaming chat turn. Text / reasoning / tool-call deltas go to
    /// `event_tx`; the returned result is the fully normalized turn (tool
    /// calls extracted from text, de-duplicated and capped).
    fn generate_stream<'a>(
        &'a self,
        req: ChatCompletionRequest,
        event_tx: Option<mpsc::UnboundedSender<LlmStreamEvent>>,
    ) -> BoxFut<'a, Result<LlmTurnResult, String>>;

    /// Non-streaming turn, with or without `tools`.
    fn generate_with_tools<'a>(&'a self, req: ChatCompletionRequest) -> BoxFut<'a, Result<LlmTurnResult, String>>;

    /// Stop any subprocess this backend owns.
    fn shutdown<'a>(&'a self) -> BoxFut<'a, ()>;

    /// Cheap status snapshot for `/health`.
    fn status(&self) -> Value;

    /// Start / health-check the backend without generating (preload).
    fn warm<'a>(&'a self) -> BoxFut<'a, Result<(), String>> {
        Box::pin(async { Ok(()) })
    }

    /// Local base URL when the backend exposes an OpenAI-ish HTTP server.
    fn base_url(&self) -> Option<String> {
        None
    }
}

/// Where native backends find their binaries / ports / logs.
#[derive(Clone, Debug)]
pub struct NativeOptions {
    pub llama_server_bin: PathBuf,
    pub base_port: u16,
    pub log_dir: PathBuf,
    pub repo_root: PathBuf,
}

/// Locate `llama-server`: explicit path, `$PATH`, then the known local CUDA build.
pub fn resolve_llama_server_bin(explicit: Option<&str>) -> Option<PathBuf> {
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Some(p) = explicit.filter(|p| !p.trim().is_empty()) {
        candidates.push(PathBuf::from(p.trim()));
    }
    if let Ok(path) = std::env::var("PATH") {
        for dir in path.split(':').filter(|d| !d.is_empty()) {
            candidates.push(Path::new(dir).join("llama-server"));
        }
    }
    if let Ok(home) = std::env::var("HOME") {
        let home = PathBuf::from(home);
        candidates.push(home.join("llama.cpp/build-cuda-noui/bin/llama-server"));
        candidates.push(home.join("llama.cpp/build-cuda/bin/llama-server"));
        candidates.push(home.join("llama.cpp/build/bin/llama-server"));
    }
    candidates.into_iter().find(|p| is_executable(p))
}

fn is_executable(p: &Path) -> bool {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::metadata(p)
            .map(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
            .unwrap_or(false)
    }
    #[cfg(not(unix))]
    {
        p.is_file()
    }
}

pub struct BackendRegistry {
    backends: BTreeMap<String, Arc<dyn ModelBackend>>,
    primary: String,
}

impl BackendRegistry {
    pub fn new(primary: impl Into<String>) -> Self {
        Self {
            backends: BTreeMap::new(),
            primary: primary.into(),
        }
    }

    pub fn insert(&mut self, backend: Arc<dyn ModelBackend>) {
        self.backends.insert(backend.name().to_string(), backend);
    }

    /// Build native backends for every usable model in `cfg.models`.
    pub fn build(cfg: &Config, opts: &NativeOptions, proc_guard: &ProcessGuard) -> Result<Self, String> {
        let mut reg = Self::new(cfg.primary_model.clone());
        let gpu = Arc::new(llamacpp::GpuSlot::default());
        let mut port = opts.base_port;
        for entry in &cfg.models {
            match entry.kind.as_str() {
                "local_gguf" | "local_vlm" | "local_cpu" => {
                    let Some(model_path) = entry.model_path.as_deref().filter(|p| !p.is_empty()) else {
                        warn!(model = %entry.name, "skipping local model without model_path");
                        continue;
                    };
                    if !Path::new(model_path).is_file() {
                        warn!(model = %entry.name, path = %model_path, "skipping local model: GGUF not found");
                        continue;
                    }
                    let spec = llamacpp::ServerSpec::from_entry(entry, &opts.llama_server_bin, port, &opts.log_dir);
                    port += 1;
                    let slot = if spec.is_gpu() { Some(gpu.clone()) } else { None };
                    let be = llamacpp::LlamaCppBackend::new(entry, spec, slot, proc_guard.clone(), opts.repo_root.clone());
                    info!(model = %entry.name, port = be.port(), gpu = be.is_gpu(), "registered native llama-server backend");
                    reg.insert(be);
                }
                "api_cloud" if entry.name == "venice-coder" => {
                    let key = crate::providers::raw_key(std::path::Path::new(&cfg.repo_root));
                    reg.insert(Arc::new(remote::OpenAiRemoteBackend::venice(entry, key)));
                }
                "gemini" => {
                    reg.insert(Arc::new(remote::OpenAiRemoteBackend::gemini(entry)));
                    info!(model = %entry.name, "registered Gemini OpenAI-compatible backend");
                }
                other => warn!(model = %entry.name, kind = %other, "no native backend for model type"),
            }
        }
        if reg.backends.is_empty() {
            return Err("no usable models for native backends".into());
        }
        Ok(reg)
    }

    pub fn get(&self, model: &str) -> Option<Arc<dyn ModelBackend>> {
        self.backends.get(model).cloned()
    }

    /// Exact model, else the configured primary (the Python worker's behaviour).
    pub fn resolve(&self, model: &str) -> Option<Arc<dyn ModelBackend>> {
        let m = model.trim();
        self.get(m).or_else(|| self.get(&self.primary))
    }

    pub fn names(&self) -> Vec<String> {
        self.backends.keys().cloned().collect()
    }

    pub async fn shutdown_all(&self) {
        for be in self.backends.values() {
            be.shutdown().await;
        }
    }

    pub fn status(&self) -> Value {
        let models: BTreeMap<String, Value> = self
            .backends
            .iter()
            .map(|(k, v)| (k.clone(), v.status()))
            .collect();
        json!({ "mode": "native", "models": models })
    }
}

#[cfg(test)]
mod tests {
    use crate::config::parse_models_yaml;

    #[test]
    fn real_models_yaml_yields_llama_server_settings() {
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../config/models.yaml");
        let Ok(text) = std::fs::read_to_string(path) else { return };
        let m = parse_models_yaml(&text);
        let g = m.models.iter().find(|e| e.name == "gemma4-26b-a4b").expect("gemma entry");
        assert_eq!(g.flash_attn, Some(true));
        assert_eq!(g.jinja, Some(true));
        assert_eq!(g.tool_calling.as_deref(), Some("native"));
        assert_eq!(g.cpu_tensor_patterns, vec![r"blk\.([0-9]|1[0-9]|2[0-5])\.ffn_.*_exps\.weight".to_string()]);
        assert_eq!(g.top_k, Some(64));
        assert_eq!(g.temperature, Some(1.0));
        let u = m.models.iter().find(|e| e.name == "gemma4-26b-a4b-uncensored").expect("uncensored");
        assert_eq!(u.cpu_tensor_patterns.len(), 1);
        let c = m.models.iter().find(|e| e.name == "llama-3.1-8b-abliterated").expect("cpu");
        assert!(c.cpu_tensor_patterns.is_empty());
        assert_eq!(c.n_threads, Some(4));
    }
}
