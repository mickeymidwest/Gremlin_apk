use magicd::api::{build_router, AppState};
use magicd::config::Config;
use magicd::db::Db;
use magicd::shutdown::{ProcessGuard, ShutdownSignal};
use std::path::Path;
use tokio::net::TcpListener;
use tracing::{info, warn};
use tracing_subscriber::EnvFilter;

fn maybe_start_managed_inference(cfg: &Config, proc_guard: &ProcessGuard) {
    if !cfg.manage_inference {
        return;
    }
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

    maybe_start_managed_inference(&cfg, &proc_guard);

    info!(
        bind = %bind_addr,
        llama_url = %cfg.llama_server_url,
        model = %cfg.primary_model,
        models_count = cfg.models.len(),
        db_path = %cfg.db_path,
        journal_mode = %jm,
        keepalive_secs = cfg.keepalive_secs,
        auth_enabled = cfg.auth_token.is_some(),
        "starting magicd production daemon"
    );

    let state = AppState::with_shutdown(cfg, db, shutdown.clone(), proc_guard.clone());
    let app = build_router(state);
    let listener = TcpListener::bind(&bind_addr).await?;

    axum::serve(listener, app)
        .with_graceful_shutdown(shutdown.wait_owned())
        .await?;

    proc_guard.cleanup_all();
    info!("magicd exited cleanly");
    Ok(())
}
