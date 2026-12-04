use magicd::api::{build_router, AppState};
use magicd::backends::{resolve_llama_server_bin, BackendRegistry, NativeOptions};
use magicd::config::Config;
use magicd::db::Db;
use magicd::shutdown::{ProcessGuard, ShutdownSignal};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use tokio::net::TcpListener;
use tracing::{info, warn};
use tracing_subscriber::EnvFilter;

fn start_python_worker(cfg: &Config, proc_guard: &ProcessGuard) {
    let cwd = Path::new(".");
    // Prefer native `llama-server` on PATH when installed; fall back cleanly to the
    // local OpenAI-compatible GGUF worker (`scripts/llama_openai_worker.py`) backed by
    // `config/models.yaml` so all 4 active models (GPU MoE + Private GPU + Private CPU + Gemini) work.
    let worker_py = Path::new("venv/bin/python");
    let worker_script = Path::new("scripts/llama_openai_worker.py");
    if worker_py.is_file() && worker_script.is_file() {
        let port = cfg
            .llama_server_url
            .rsplit(':')
            .next()
            .and_then(|s| s.trim_end_matches('/').parse::<u16>().ok())
            .unwrap_or(8080);
        let args = vec![
            worker_script.to_string_lossy().to_string(),
            "--host".to_string(),
            "127.0.0.1".to_string(),
            "--port".to_string(),
            port.to_string(),
            "--models-yaml".to_string(),
            cfg.models_yaml_path.clone(),
        ];
        match proc_guard.spawn_managed_background(&worker_py.to_string_lossy(), &args, cwd) {
            Ok(pgid) => {
                info!(
                    pgid = pgid,
                    llama_url = %cfg.llama_server_url,
                    "spawned managed local OpenAI-compatible inference worker"
                );
            }
            Err(err) => {
                warn!(error = %err, "failed to spawn managed inference worker");
            }
        }
    }
}

/// Phase 1: native Rust backends (one supervised llama-server per local GGUF,
/// Gemini over HTTP). Falls back to the Python worker only when native
/// inference is disabled (`MAGICD_INFERENCE=python`) or impossible
/// (no llama-server binary / no usable models).
fn start_managed_inference(cfg: &Config, proc_guard: &ProcessGuard) -> Option<Arc<BackendRegistry>> {
    if !cfg.manage_inference {
        return None;
    }
    if cfg.inference_mode == "native" {
        match resolve_llama_server_bin(cfg.llama_server_bin.as_deref()) {
            Some(bin) => {
                let root = PathBuf::from(&cfg.repo_root);
                let opts = NativeOptions {
                    llama_server_bin: bin.clone(),
                    base_port: cfg.native_base_port,
                    log_dir: root.join("data/logs"),
                    repo_root: root,
                };
                match BackendRegistry::build(cfg, &opts, proc_guard) {
                    Ok(reg) => {
                        info!(bin = %bin.display(), models = ?reg.names(), "native inference backends ready (no Python worker)");
                        return Some(Arc::new(reg));
                    }
                    Err(err) => warn!(error = %err, "native backends unavailable; falling back to the Python worker"),
                }
            }
            None => warn!("llama-server binary not found; falling back to the Python worker"),
        }
    }
    start_python_worker(cfg, proc_guard);
    None
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let filter = EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info"));
    tracing_subscriber::fmt().with_env_filter(filter).init();

    let cfg = Config::from_env();
    let bind_addr = cfg.bind_addr();
    let db = Db::open(&cfg.db_path)?;
    let jm = db.journal_mode().unwrap_or_else(|_| "unknown".to_string());

    let shutdown = ShutdownSignal::new();
    shutdown.install_os_signals();
    let proc_guard = ProcessGuard::new();

    let backends = start_managed_inference(&cfg, &proc_guard);
    if let Some(reg) = backends.clone() {
        if std::env::var("MAGICD_PRELOAD_PRIMARY").map(|v| v == "1").unwrap_or(false) {
            let primary = cfg.primary_model.clone();
            tokio::spawn(async move {
                if let Some(be) = reg.get(&primary) {
                    match be.warm().await {
                        Ok(()) => info!(model = %primary, "primary model preloaded"),
                        Err(e) => warn!(model = %primary, error = %e, "primary preload failed"),
                    }
                }
            });
        }
    }

    let inference = match &backends {
        Some(reg) => format!("native ({})", reg.names().join(", ")),
        None if cfg.manage_inference => format!("python worker at {}", cfg.llama_server_url),
        None => format!("external OpenAI-compatible server at {}", cfg.llama_server_url),
    };
    info!(
        bind = %bind_addr,
        inference = %inference,
        model = %cfg.primary_model,
        models_count = cfg.models.len(),
        db_path = %cfg.db_path,
        journal_mode = %jm,
        keepalive_secs = cfg.keepalive_secs,
        auth_enabled = cfg.auth_token.is_some(),
        "starting magicd production daemon"
    );

    let mut state = AppState::with_shutdown(cfg, db, shutdown.clone(), proc_guard.clone());
    if let Some(reg) = backends.clone() {
        state.llm = state.llm.clone().with_backends(reg);
    }
    let app = build_router(state);
    let listener = TcpListener::bind(&bind_addr).await?;

    axum::serve(listener, app)
        .with_graceful_shutdown(shutdown.wait_owned())
        .await?;

    if let Some(reg) = backends {
        reg.shutdown_all().await;
    }
    proc_guard.cleanup_all();
    info!("magicd exited cleanly");
    Ok(())
}
