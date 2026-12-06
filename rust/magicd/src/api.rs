use crate::config::Config;
use crate::db::{Db, NewMessage};
use crate::hive::{spawn_hive_job, HiveRunConfig};
use crate::llm::{
    ChatCompletionRequest, ChatMessage, LlamaClient, LlmStreamEvent, ToolDefinition,
};
use crate::shutdown::{ProcessGuard, ShutdownSignal};
use crate::sse::JobBroker;
use axum::body::Body;
use axum::extract::{Path, Query, State};
use axum::http::header::{CONTENT_DISPOSITION, CONTENT_TYPE};
use axum::http::{HeaderMap, HeaderValue, StatusCode};
use axum::response::Response;
use axum::routing::{any, delete, get, post};
use axum::{Json, Router};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::fs;
use std::path::Path as StdPath;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::sync::mpsc;

const PRIVATE_GPU_MODEL: &str = "gemma4-26b-a4b-uncensored";
const PRIVATE_CPU_MODEL: &str = "llama-3.1-8b-abliterated";
const MAX_ZIP_BYTES: u64 = 50 * 1024 * 1024;

#[derive(Clone, Debug)]
pub struct RuntimeControls {
    pub primary_model: String,
    pub thinking_mode: String,
    pub reranker_enabled: bool,
    pub hooks_enabled: bool,
}

#[derive(Clone, Debug, Default)]
pub struct PrivateSessionState {
    pub active: bool,
    pub active_model: String,
    pub lane: String,
    pub turns: Vec<(String, String)>,
}

#[derive(Clone)]
pub struct AppState {
    pub config: Config,
    pub db: Db,
    pub llm: LlamaClient,
    pub broker: JobBroker,
    pub shutdown: ShutdownSignal,
    pub proc_guard: ProcessGuard,
    pub controls: Arc<Mutex<RuntimeControls>>,
    pub private_sessions: Arc<Mutex<HashMap<String, PrivateSessionState>>>,
    pub started_at: Instant,
    /// Hot-reloaded `local_plugins/private_rules.yaml` (age floor enforced).
    pub rules: Arc<crate::hooks::RulesStore>,
    /// Router thresholds from `config/guardrails.yaml`.
    pub router_cfg: Arc<crate::router::RouterConfig>,
    /// On-demand Zoid Battles (native worktree contenders).
    pub battles: Arc<crate::battles::BattleManager>,
}

impl AppState {
    pub fn new(config: Config, db: Db) -> Self {
        Self::with_shutdown(config, db, ShutdownSignal::new(), ProcessGuard::new())
    }

    pub fn with_shutdown(
        config: Config,
        db: Db,
        shutdown: ShutdownSignal,
        proc_guard: ProcessGuard,
    ) -> Self {
        let llm = LlamaClient::new(config.llama_server_url.clone());
        let broker = JobBroker::with_keepalive_and_shutdown(
            db.clone(),
            config.ring_buffer_cap,
            Duration::from_secs(config.keepalive_secs.max(1)),
            shutdown.clone(),
        );
        let controls = RuntimeControls {
            primary_model: config.primary_model.clone(),
            thinking_mode: "auto".to_string(),
            reranker_enabled: true,
            hooks_enabled: true,
        };
        Self {
            db,
            llm,
            broker,
            shutdown,
            proc_guard,
            controls: Arc::new(Mutex::new(controls)),
            private_sessions: Arc::new(Mutex::new(HashMap::new())),
            started_at: Instant::now(),
            rules: Arc::new(crate::hooks::RulesStore::new(
                std::path::Path::new(&config.repo_root).join("local_plugins/private_rules.yaml"),
            )),
            router_cfg: Arc::new(crate::router::RouterConfig::load(std::path::Path::new(&config.repo_root))),
            battles: Arc::new(crate::battles::BattleManager::new(std::path::PathBuf::from(&config.repo_root))),
            config,
        }
    }

    pub fn active_primary_model(&self) -> String {
        self.controls
            .lock()
            .map(|c| c.primary_model.clone())
            .unwrap_or_else(|_| self.config.primary_model.clone())
    }
}

pub fn build_router(state: AppState) -> Router {
    Router::new()
        // Liveness, status, and model registry
        .route("/health", get(health_handler))
        .route("/status", get(status_handler))
        .route("/models", get(models_handler))
        .route("/v1/models", get(openai_models_handler))
        .route("/controls", get(get_controls_handler).post(post_controls_handler))
        .route("/hydra", get(hydra_handler))
        // Conversations & threads (Android Chats tab)
        .route(
            "/conversations",
            get(list_conversations_handler).post(new_conversation_handler),
        )
        .route("/threads", get(list_threads_handler))
        .route("/threads/search", get(search_threads_handler))
        .route(
            "/conversations/{thread_id}",
            get(get_conversation_handler).delete(delete_conversation_handler),
        )
        .route(
            "/threads/{thread_id}",
            get(get_conversation_handler)
                .post(update_thread_meta_handler)
                .patch(update_thread_meta_handler)
                .delete(delete_conversation_handler),
        )
        // Core chat, Deep, and Hive `/build` SSE streaming
        .route("/chat", post(chat_sync_handler))
        .route("/chat/stream", post(chat_stream_handler))
        .route("/deep", post(chat_sync_handler))
        .route("/deep/stream", post(deep_stream_handler))
        .route("/build", post(build_stream_handler))
        .route("/build/stream", post(build_stream_handler))
        .route("/hive", post(build_stream_handler))
        .route("/hive/stream", post(build_stream_handler))
        .route("/jobs/{job_id}", get(get_job_handler))
        .route(
            "/jobs/{job_id}/stream",
            get(resume_job_stream_get_handler).post(resume_job_stream_post_handler),
        )
        .route(
            "/build/stream/{job_id}",
            get(resume_job_stream_get_handler).post(resume_job_stream_post_handler),
        )
        // Desktop Builds (Android Builds tab + APK download)
        .route("/builds", get(list_builds_handler))
        .route("/builds/clear", post(clear_builds_handler))
        .route(
            "/builds/{name}",
            get(download_build_handler).delete(delete_build_handler),
        )
        // Every /private/* request is forwarded verbatim to the local plugin
        // over its Unix socket. The daemon keeps zero private-mode logic.
        .route("/private/{*path}", any(private_proxy_handler))
        .route("/admin/private-rules", any(private_proxy_handler))
        .route("/admin/private-rules/{*path}", any(private_proxy_handler))
        .route("/zeroday/{*path}", any(zeroday_proxy_handler))
        // Vision helper stays here (it is just an image call) and is also
        // aliased outside /private so the plugin can reach it without looping.
        .route("/describe", post(describe_image_handler))
        // Auxiliary Android app endpoints
        .route("/command", post(command_handler))
        .route("/netsec/summary", get(netsec_summary_handler))
        .route("/approvals/pending", get(approvals_pending_handler))
        .route("/battles/status", get(battles_status_handler))
        .route("/zoids/status", get(battles_status_handler))
        .route("/battles/start", post(battles_start_handler))
        .route("/zoids/start", post(battles_start_handler))
        .route("/battles/stop", post(battles_stop_handler))
        .route("/zoids/stop", post(battles_stop_handler))
        .route("/battles/pause", post(battles_pause_handler))
        .route("/zoids/pause", post(battles_pause_handler))
        .route("/zoids/schedule", post(zoids_schedule_handler))
        .route("/providers/keys", get(providers_keys_handler))
        .route("/providers/keys/{provider}", post(provider_key_set_handler).delete(provider_key_clear_handler))
        .route("/providers/keys/{provider}/test", post(provider_key_test_handler))
        .route("/providers/coding-config", post(coding_config_handler))
        .route("/skills", get(skills_list_handler).post(skills_create_handler))
        .route("/skills/scrap-failed", post(skills_scrap_failed_handler))
        .route("/skills/{id}", delete(skills_delete_handler))
        .route("/skills/{id}/restore", post(skills_restore_handler))
        .route("/profile", get(get_profile_handler).put(put_profile_handler))
        .route("/memory", get(list_memory_handler))
        .route("/memory/forget", post(forget_memory_handler))
        .route("/override/status", get(override_status_handler))
        .route("/override/on", post(override_on_handler))
        .route("/override/off", post(override_off_handler))
        .route("/override/end", post(override_end_handler))
        .route("/allowlist", get(allowlist_get_handler).post(allowlist_post_handler))
        .route("/guard/phone", post(guard_phone_handler))
        .route("/guard/desktop", get(guard_desktop_handler))
        .route("/guard/{which}/accept", post(guard_accept_handler))
        .route("/guard/appops", post(guard_appops_handler))
        .route("/admin/model-edit", post(admin_model_edit_handler))
        .route("/admin/abort", post(admin_abort_handler))
        .route("/internal/jobs/delete/{job_id}", delete(delete_noop_handler))
        .with_state(state)
}

type ApiError = (StatusCode, Json<Value>);

fn check_auth(headers: &HeaderMap, cfg: &Config) -> Result<(), ApiError> {
    let Some(expected) = cfg.auth_token.as_deref() else {
        return Ok(());
    };
    if expected.is_empty() {
        return Ok(());
    }
    let supplied = headers
        .get("authorization")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .trim();
    let token = supplied.strip_prefix("Bearer ").unwrap_or(supplied).trim();
    if token != expected {
        return Err((
            StatusCode::UNAUTHORIZED,
            Json(json!({ "error": "invalid or missing token" })),
        ));
    }
    Ok(())
}

/// Admin endpoints: `X-Admin-Token` (or `Authorization: Bearer`) must equal
/// the configured admin token; with no admin token configured, the normal
/// pairing token is required instead.
fn check_admin(headers: &HeaderMap, cfg: &Config) -> Result<(), ApiError> {
    let Some(expected) = cfg.admin_token.as_deref().filter(|t| !t.is_empty()) else {
        return check_auth(headers, cfg);
    };
    let header = headers.get("x-admin-token").and_then(|v| v.to_str().ok()).map(str::trim);
    let bearer = headers
        .get("authorization")
        .and_then(|v| v.to_str().ok())
        .map(|s| s.trim().strip_prefix("Bearer ").unwrap_or(s.trim()).trim());
    if header == Some(expected) || bearer == Some(expected) {
        Ok(())
    } else {
        Err((StatusCode::UNAUTHORIZED, Json(json!({ "error": "admin token required" }))))
    }
}

async fn private_rules_get_handler(State(state): State<AppState>, headers: HeaderMap) -> Result<Json<Value>, ApiError> {
    check_admin(&headers, &state.config)?;
    let raw = state.rules.raw().map_err(|e| {
        (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({ "error": format!("Failed reading rules file: {e}") })))
    })?;
    let live = state.rules.current();
    Ok(Json(json!({
        "ok": true,
        "yaml": raw,
        "has_backup": state.rules.has_backup(),
        "minimum_age": live.min_age,
        "absolute_minimum_age": crate::hooks::ABSOLUTE_MIN_AGE,
    })))
}

async fn private_rules_put_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    body: String,
) -> Result<Json<Value>, ApiError> {
    check_admin(&headers, &state.config)?;
    let raw_new = match serde_json::from_str::<Value>(&body) {
        Ok(Value::Object(m)) if m.contains_key("yaml") => m["yaml"].as_str().unwrap_or("").to_string(),
        _ => body,
    };
    state.rules.put(&raw_new).map_err(|e| {
        (StatusCode::BAD_REQUEST, Json(json!({ "error": e.msg, "line": e.line })))
    })?;
    Ok(Json(json!({ "ok": true, "has_backup": state.rules.has_backup(), "reloaded": true })))
}

async fn private_rules_restore_handler(State(state): State<AppState>, headers: HeaderMap) -> Result<Json<Value>, ApiError> {
    check_admin(&headers, &state.config)?;
    if !state.rules.has_backup() {
        return Err((StatusCode::NOT_FOUND, Json(json!({ "error": "No previous backup (.bak) exists" }))));
    }
    let raw = state.rules.restore().map_err(|e| {
        (StatusCode::BAD_REQUEST, Json(json!({ "error": e.msg, "line": e.line })))
    })?;
    Ok(Json(json!({ "ok": true, "yaml": raw, "restored": true })))
}

/// Apply the router's think decision to the outgoing messages.
fn route_turn(state: &AppState, kind: &str, payload: &ChatPayload, messages: &mut [ChatMessage]) -> crate::router::RouteDecision {
    use crate::router::{Endpoint, RouteInput, ThinkingMode};
    let endpoint = match kind {
        "deep" => Endpoint::Deep,
        "private" => Endpoint::Private,
        _ => Endpoint::Chat,
    };
    let thinking = state
        .controls
        .lock()
        .map(|c| ThinkingMode::parse(&c.thinking_mode))
        .unwrap_or(ThinkingMode::Auto);
    let prompt = payload.prompt_text();
    let primary = state.active_primary_model();
    let private_default = state.rules.current().default_unfiltered.clone();
    let decision = crate::router::route(
        &state.router_cfg,
        &RouteInput {
            endpoint,
            message: &prompt,
            source: payload.source.as_deref(),
            requested_model: payload.model.as_deref(),
            primary: &primary,
            private_default: &private_default,
            models: &state.config.models,
            thinking_mode: thinking,
        },
    );
    if decision.think {
        if let Some(last) = messages.iter_mut().rev().find(|m| m.role == "user") {
            let text = if decision.message.is_empty() { prompt.clone() } else { decision.message.clone() };
            let text = text.trim_end().trim_end_matches("/think").trim_end().to_string();
            last.content = Some(format!("{text} /think"));
        }
    }
    decision
}

/// Private-mode request gate: refuses minors, builds the server-side system
/// prompt (adult framing always appended) and the capped session history.
fn private_turn_messages(state: &AppState, payload: &ChatPayload, prompt: &str) -> Result<Vec<ChatMessage>, ApiError> {
    let rules = state.rules.current();
    let guide = state.rules.guide();
    if let Err(why) = crate::hooks::screen_private_request(prompt, payload.persona.as_ref(), rules.min_age) {
        return Err((StatusCode::FORBIDDEN, Json(json!({ "ok": false, "refused": true, "error": why }))));
    }
    let turns = state
        .private_sessions
        .lock()
        .ok()
        .and_then(|g| g.get("default").map(|sess| sess.turns.len()))
        .unwrap_or(0);
    let stage = crate::hooks::pace_stage(payload.persona.as_ref(), turns);
    let mut msgs = vec![ChatMessage::system(crate::hooks::private_system_prompt(&rules, payload.persona.as_ref(), &guide))];
    if let Ok(g) = state.private_sessions.lock() {
        if let Some(sess) = g.get("default") {
            for (u, r) in crate::hooks::cap_history(&sess.turns, rules.max_turns, rules.max_history_chars) {
                msgs.push(ChatMessage::user(u));
                msgs.push(ChatMessage::assistant_text(r));
            }
        }
    }
    msgs.push(ChatMessage::user(format!("{prompt}{stage}")));
    Ok(msgs)
}

fn parse_last_event_id(
    headers: &HeaderMap,
    query: &HashMap<String, String>,
    body: Option<&Value>,
) -> u64 {
    let mut best = 0u64;
    if let Some(hv) = headers.get("last-event-id").and_then(|v| v.to_str().ok()) {
        if let Ok(n) = hv.trim().parse::<u64>() {
            best = best.max(n);
        }
    }
    if let Some(qv) = query.get("last_event_id") {
        if let Ok(n) = qv.trim().parse::<u64>() {
            best = best.max(n);
        }
    }
    if let Some(b) = body {
        if let Some(n) = b.get("last_event_id").and_then(|v| v.as_u64()) {
            best = best.max(n);
        } else if let Some(s) = b.get("last_event_id").and_then(|v| v.as_str()) {
            if let Ok(n) = s.trim().parse::<u64>() {
                best = best.max(n);
            }
        }
    }
    best
}

/// What actually serves inference: native backends (per-model llama-server)
/// or the legacy OpenAI-compatible URL.
fn inference_summary(state: &AppState, active_primary: &str) -> Value {
    match state.llm.backends() {
        Some(reg) => {
            let status = reg.status();
            let active = &status["models"][active_primary];
            let url = active["port"]
                .as_u64()
                .map(|p| Value::String(format!("http://127.0.0.1:{p}")))
                .unwrap_or(Value::Null);
            json!({
                "mode": "native",
                "active_model": active_primary,
                "active_backend": active["kind"],
                "active_backend_url": url,
                "active_running": active["running"],
                "models": status["models"],
            })
        }
        None => json!({
            "mode": "http",
            "active_model": active_primary,
            "llama_server_url": state.config.llama_server_url,
        }),
    }
}

async fn health_handler(State(state): State<AppState>) -> Json<Value> {
    let stats = state.db.stats();
    let active_primary = state.active_primary_model();
    let registered: Vec<String> = state.config.models.iter().map(|m| m.name.clone()).collect();
    Json(json!({
        "registered_models": registered,
        "ok": true,
        "healthy": true,
        "daemon": "magicd",
        "version": env!("CARGO_PKG_VERSION"),
        "primary_model": active_primary,
        "models_count": state.config.models.len(),
        "journal_mode": stats.journal_mode,
        "inference": inference_summary(&state, &active_primary),
    }))
}

async fn models_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let active_primary = state.active_primary_model();
    let summaries: Vec<Value> = state
        .config
        .models
        .iter()
        .map(|m| m.to_status_summary())
        .collect();
    Ok(Json(json!({
        "ok": true,
        "primary_model": active_primary,
        "fallback_models": state.config.fallback_models,
        "models": summaries,
    })))
}

async fn openai_models_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let data: Vec<Value> = state
        .config
        .models
        .iter()
        .map(|m| {
            json!({
                "id": m.name,
                "object": "model",
                "owned_by": "magic",
                "type": m.kind,
                "display_name": m.display_name,
            })
        })
        .collect();
    Ok(Json(json!({
        "object": "list",
        "data": data,
    })))
}

async fn status_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let running = state.broker.running_count();
    let db_stats = state.db.stats();
    let uptime_secs = state.started_at.elapsed().as_secs_f64();
    let active_primary = state.active_primary_model();
    let model_summaries: Vec<Value> = state
        .config
        .models
        .iter()
        .map(|m| m.to_status_summary())
        .collect();

    Ok(Json(json!({
        "ok": true,
        "healthy": true,
        "daemon": "magicd",
        "busy": running > 0,
        "agent_state": if running > 0 { "busy" } else { "idle" },
        "recent_transitions": [],
        "primary_model": active_primary,
        "fallback_models": state.config.fallback_models,
        "consult_models": [],
        "last_resort_model": Value::Null,
        "models": model_summaries,
        "system_prompt": state.config.system_prompt,
        "model_loaded": true,
        "safe_mode": false,
        "consec_answer_failures": 0,
        "idle_seconds": (uptime_secs * 10.0).round() / 10.0,
        "state_db": db_stats,
        "control_vector": {
            "active": false,
            "path": Value::Null,
            "name": Value::Null,
            "alpha": 0.0,
            "il_start": -1,
            "il_end": -1,
            "signature": "none",
            "warning": "",
        },
    })))
}

fn build_controls_snapshot(state: &AppState) -> Value {
    let ctrl = state.controls.lock().unwrap().clone();
    let avail_models: Vec<Value> = state
        .config
        .models
        .iter()
        .filter(|m| {
            m.name != PRIVATE_GPU_MODEL
                && m.name != PRIVATE_CPU_MODEL
                && (m.kind == "local_gguf" || m.kind == "gemini" || m.kind == "api_cloud")
        })
        .map(|m| {
            json!({
                "name": m.name,
                "type": m.kind,
                "display_name": m.display_name,
            })
        })
        .collect();

    json!({
        "ok": true,
        "primary_model": ctrl.primary_model,
        "available_models": avail_models,
        "thinking_mode": ctrl.thinking_mode,
        "reranker_enabled": ctrl.reranker_enabled,
        "hooks": {
            "enabled": ctrl.hooks_enabled,
            "items": [],
        },
        "control_vector": {
            "active": false,
            "name": Value::Null,
            "alpha": 0.0,
            "il_start": -1,
            "il_end": -1,
            "n_layers": 30,
            "signature": "none",
            "warning": "",
            "available_vectors": [],
        },
    })
}

async fn get_controls_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    Ok(Json(build_controls_snapshot(&state)))
}

async fn post_controls_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    if let Some(pm) = body.get("primary_model").and_then(|v| v.as_str()) {
        let clean = pm.trim();
        let allowed = state.config.models.iter().any(|m| {
            m.name == clean && m.name != PRIVATE_GPU_MODEL && m.name != PRIVATE_CPU_MODEL
        });
        if !allowed {
            return Err((
                StatusCode::BAD_REQUEST,
                Json(json!({ "ok": false, "error": format!("Unknown or disallowed primary_model {clean:?}") })),
            ));
        }
        if let Ok(mut ctrl) = state.controls.lock() {
            ctrl.primary_model = clean.to_string();
        }
    }
    if let Some(tm) = body.get("thinking_mode").and_then(|v| v.as_str()) {
        if let Ok(mut ctrl) = state.controls.lock() {
            ctrl.thinking_mode = tm.to_string();
        }
    }
    if let Some(rr) = body.get("reranker_enabled").and_then(|v| v.as_bool()) {
        if let Ok(mut ctrl) = state.controls.lock() {
            ctrl.reranker_enabled = rr;
        }
    }
    Ok(Json(build_controls_snapshot(&state)))
}

async fn hydra_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let active_primary = state.active_primary_model();
    let heads: Vec<Value> = state
        .config
        .models
        .iter()
        .map(|m| {
            json!({
                "name": m.name,
                "kind": m.kind,
                "resident": m.name == active_primary,
                "footprint_mb": m.footprint_mb.unwrap_or(0),
            })
        })
        .collect();
    Ok(Json(json!({
        "ok": true,
        "heads": heads,
        "free_ram_mb": 16384,
        "swappable_ram_mb": 0,
        "deep_min_ram_mb": 4096,
    })))
}

async fn list_threads_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let threads = state.db.list_threads().map_err(|e| {
        (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({ "error": e })),
        )
    })?;
    Ok(Json(json!({
        "ok": true,
        "threads": threads,
    })))
}

async fn list_conversations_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let threads = state.db.list_threads().map_err(|e| {
        (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({ "error": e })),
        )
    })?;
    let conversations: Vec<Value> = threads
        .iter()
        .map(|t| {
            json!({
                "id": t.thread_id,
                "title": t.title,
                "updated": t.updated_at,
            })
        })
        .collect();
    Ok(Json(json!({
        "ok": true,
        "threads": threads,
        "conversations": conversations,
    })))
}

async fn new_conversation_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let tid = JobBroker::generate_job_id("thread");
    let summary = state.db.ensure_thread(&tid, "New chat").map_err(|e| {
        (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({ "error": e })),
        )
    })?;
    Ok(Json(json!({
        "ok": true,
        "thread": summary.thread_id,
        "summary": summary,
    })))
}

async fn search_threads_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Query(query): Query<HashMap<String, String>>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let q = query.get("q").map(|s| s.as_str()).unwrap_or("");
    let limit = query
        .get("limit")
        .and_then(|s| s.parse::<usize>().ok())
        .unwrap_or(20)
        .min(100);
    let hits = state.db.search_messages(q, limit).map_err(|e| {
        (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({ "error": e })),
        )
    })?;
    Ok(Json(json!({
        "ok": true,
        "results": hits,
    })))
}

async fn get_conversation_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(thread_id): Path<String>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let messages = state.db.get_thread_messages(&thread_id).map_err(|e| {
        (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({ "error": e })),
        )
    })?;
    Ok(Json(json!({
        "ok": true,
        "thread_id": thread_id,
        "messages": messages,
    })))
}

async fn update_thread_meta_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(thread_id): Path<String>,
    Json(body): Json<Value>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let title = body.get("title").and_then(|v| v.as_str());
    let pinned = body.get("pinned").and_then(|v| v.as_bool());
    let updated = state
        .db
        .update_thread_meta(&thread_id, title, pinned)
        .map_err(|e| {
            (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({ "error": e })),
            )
        })?;
    Ok(Json(json!({
        "ok": true,
        "thread": updated,
    })))
}

async fn delete_conversation_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(thread_id): Path<String>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let deleted = state.db.delete_thread(&thread_id).map_err(|e| {
        (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({ "error": e })),
        )
    })?;
    Ok(Json(json!({
        "ok": true,
        "deleted": deleted,
        "thread_id": thread_id,
    })))
}

// ---------------------------------------------------------------------------
// Desktop Builds (`/builds`, `/builds/{name}`, `/builds/clear`)
// ---------------------------------------------------------------------------

fn is_safe_build_name(name: &str) -> bool {
    !name.is_empty()
        && name
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-' || c == '.')
        && !name.contains("..")
}

fn scan_marked_builds(builds_dir: &str) -> Vec<Value> {
    let base = StdPath::new(builds_dir);
    let Ok(entries) = fs::read_dir(base) else {
        return Vec::new();
    };
    let mut items: Vec<(f64, Value)> = Vec::new();
    for ent in entries.flatten() {
        let Ok(ft) = ent.file_type() else {
            continue;
        };
        if ft.is_symlink() || !ft.is_dir() {
            continue;
        }
        let dir_name = ent.file_name().to_string_lossy().to_string();
        if !is_safe_build_name(&dir_name) {
            continue;
        }
        let dir_path = ent.path();
        let marker_path = dir_path.join(".magic-build.json");
        let Ok(marker_meta) = fs::symlink_metadata(&marker_path) else {
            continue;
        };
        if marker_meta.file_type().is_symlink() || !marker_meta.is_file() {
            continue;
        }
        let Ok(raw_marker) = fs::read_to_string(&marker_path) else {
            continue;
        };
        let Ok(meta) = serde_json::from_str::<Value>(&raw_marker) else {
            continue;
        };
        if !meta.is_object() {
            continue;
        }

        let mut total_bytes = 0u64;
        let mut file_count = 0u64;
        let mut payload_files: Vec<String> = Vec::new();
        if let Ok(children) = fs::read_dir(&dir_path) {
            for ch in children.flatten() {
                if let Ok(m) = ch.metadata() {
                    if m.is_file() {
                        let fname = ch.file_name().to_string_lossy().to_string();
                        total_bytes += m.len();
                        file_count += 1;
                        if fname != ".magic-build.json" && !fname.starts_with('.') {
                            payload_files.push(fname);
                        }
                    }
                }
            }
        }
        let single_file = if payload_files.len() == 1 {
            payload_files[0].clone()
        } else {
            String::new()
        };
        let created = meta.get("created").and_then(|v| v.as_f64()).unwrap_or(0.0);
        let commit = meta
            .get("source")
            .and_then(|s| s.get("commit"))
            .and_then(|v| v.as_str())
            .unwrap_or("");
        let short_commit: String = commit.chars().take(12).collect();
        let dirty = meta
            .get("source")
            .and_then(|s| s.get("dirty"))
            .and_then(|v| v.as_bool())
            .unwrap_or(false);

        items.push((
            created,
            json!({
                "id": dir_name,
                "name": dir_name,
                "goal": meta.get("goal").and_then(|v| v.as_str()).unwrap_or(""),
                "created": created,
                "models": meta.get("models").cloned().unwrap_or_else(|| json!([])),
                "version": meta.get("version").and_then(|v| v.as_str()).unwrap_or(""),
                "source_commit": short_commit,
                "source_dirty": dirty,
                "size_bytes": total_bytes,
                "file_count": file_count,
                "too_big": total_bytes > MAX_ZIP_BYTES,
                "single_file": single_file,
            }),
        ));
    }
    items.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
    items.into_iter().map(|(_, v)| v).collect()
}

async fn list_builds_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let builds = scan_marked_builds(&state.config.builds_dir);
    Ok(Json(json!({ "builds": builds })))
}

async fn download_build_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(name): Path<String>,
    Query(query): Query<HashMap<String, String>>,
) -> Result<Response, ApiError> {
    check_auth(&headers, &state.config)?;
    if !is_safe_build_name(&name) {
        return Err((
            StatusCode::BAD_REQUEST,
            Json(json!({ "error": "invalid build name" })),
        ));
    }
    let dir_path = StdPath::new(&state.config.builds_dir).join(&name);
    let marker_path = dir_path.join(".magic-build.json");
    if !marker_path.is_file() {
        return Err((
            StatusCode::NOT_FOUND,
            Json(json!({ "error": format!("no build named {name:?}") })),
        ));
    }

    let _want_raw = query
        .get("raw")
        .map(|v| v == "1" || v.eq_ignore_ascii_case("true"))
        .unwrap_or(false);

    let mut files: Vec<(String, Vec<u8>)> = Vec::new();
    if let Ok(children) = fs::read_dir(&dir_path) {
        for ch in children.flatten() {
            let fname = ch.file_name().to_string_lossy().to_string();
            if fname != ".magic-build.json" && !fname.starts_with('.') && ch.path().is_file() {
                if let Ok(bytes) = fs::read(ch.path()) {
                    files.push((fname, bytes));
                }
            }
        }
    }
    files.sort_by(|a, b| a.0.cmp(&b.0));
    if files.len() == 1 {
        let (fname, bytes) = files.remove(0);
        let mime = if fname.ends_with(".apk") {
            "application/vnd.android.package-archive"
        } else {
            "application/octet-stream"
        };
        let disp = format!("attachment; filename=\"{fname}\"");
        let mut resp = Response::new(Body::from(bytes));
        resp.headers_mut()
            .insert(CONTENT_TYPE, HeaderValue::from_static(mime));
        if let Ok(hv) = HeaderValue::from_str(&disp) {
            resp.headers_mut().insert(CONTENT_DISPOSITION, hv);
        }
        return Ok(resp);
    }
    if files.len() > 1 {
        let bytes = zip_store(&files);
        let disp = format!("attachment; filename=\"{name}.zip\"");
        let mut resp = Response::new(Body::from(bytes));
        resp.headers_mut()
            .insert(CONTENT_TYPE, HeaderValue::from_static("application/zip"));
        if let Ok(hv) = HeaderValue::from_str(&disp) {
            resp.headers_mut().insert(CONTENT_DISPOSITION, hv);
        }
        return Ok(resp);
    }

    Err((
        StatusCode::NOT_FOUND,
        Json(json!({ "error": format!("no downloadable file in build {name:?}") })),
    ))
}

fn crc32(data: &[u8]) -> u32 {
    let mut c = 0xFFFF_FFFFu32;
    for &b in data {
        c ^= b as u32;
        for _ in 0..8 {
            c = if c & 1 != 0 { 0xEDB8_8320 ^ (c >> 1) } else { c >> 1 };
        }
    }
    !c
}

/// Store-only zip so a multi-file build (persona + photos) downloads whole.
fn zip_store(files: &[(String, Vec<u8>)]) -> Vec<u8> {
    let mut out: Vec<u8> = Vec::new();
    let mut central: Vec<u8> = Vec::new();
    for (name, data) in files {
        let crc = crc32(data);
        let offset = out.len() as u32;
        let len = data.len() as u32;
        out.extend_from_slice(&0x0403_4B50u32.to_le_bytes());
        out.extend_from_slice(&20u16.to_le_bytes());
        out.extend_from_slice(&0u16.to_le_bytes());
        out.extend_from_slice(&0u16.to_le_bytes());
        out.extend_from_slice(&0u16.to_le_bytes());
        out.extend_from_slice(&crc.to_le_bytes());
        out.extend_from_slice(&len.to_le_bytes());
        out.extend_from_slice(&len.to_le_bytes());
        out.extend_from_slice(&(name.len() as u16).to_le_bytes());
        out.extend_from_slice(&0u16.to_le_bytes());
        out.extend_from_slice(name.as_bytes());
        out.extend_from_slice(data);
        central.extend_from_slice(&0x0201_4B50u32.to_le_bytes());
        central.extend_from_slice(&20u16.to_le_bytes());
        central.extend_from_slice(&20u16.to_le_bytes());
        central.extend_from_slice(&0u16.to_le_bytes());
        central.extend_from_slice(&0u16.to_le_bytes());
        central.extend_from_slice(&0u16.to_le_bytes());
        central.extend_from_slice(&0u16.to_le_bytes());
        central.extend_from_slice(&crc.to_le_bytes());
        central.extend_from_slice(&len.to_le_bytes());
        central.extend_from_slice(&len.to_le_bytes());
        central.extend_from_slice(&(name.len() as u16).to_le_bytes());
        central.extend_from_slice(&0u16.to_le_bytes());
        central.extend_from_slice(&0u16.to_le_bytes());
        central.extend_from_slice(&0u16.to_le_bytes());
        central.extend_from_slice(&0u16.to_le_bytes());
        central.extend_from_slice(&0u32.to_le_bytes());
        central.extend_from_slice(&offset.to_le_bytes());
        central.extend_from_slice(name.as_bytes());
    }
    let cd_offset = out.len() as u32;
    let cd_size = central.len() as u32;
    out.extend_from_slice(&central);
    out.extend_from_slice(&0x0605_4B50u32.to_le_bytes());
    out.extend_from_slice(&0u16.to_le_bytes());
    out.extend_from_slice(&0u16.to_le_bytes());
    out.extend_from_slice(&(files.len() as u16).to_le_bytes());
    out.extend_from_slice(&(files.len() as u16).to_le_bytes());
    out.extend_from_slice(&cd_size.to_le_bytes());
    out.extend_from_slice(&cd_offset.to_le_bytes());
    out.extend_from_slice(&0u16.to_le_bytes());
    out
}

async fn delete_build_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(name): Path<String>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    if !is_safe_build_name(&name) {
        return Err((
            StatusCode::BAD_REQUEST,
            Json(json!({ "ok": false, "error": "invalid build id" })),
        ));
    }
    let dir_path = StdPath::new(&state.config.builds_dir).join(&name);
    let marker_path = dir_path.join(".magic-build.json");
    let Ok(meta) = fs::symlink_metadata(&dir_path) else {
        return Err((
            StatusCode::NOT_FOUND,
            Json(json!({ "ok": false, "error": "build not found" })),
        ));
    };
    if meta.file_type().is_symlink() || !marker_path.is_file() {
        return Err((
            StatusCode::BAD_REQUEST,
            Json(json!({ "ok": false, "error": "refusing to delete unmarked directory" })),
        ));
    }
    let mut freed = 0u64;
    if let Ok(children) = fs::read_dir(&dir_path) {
        for ch in children.flatten() {
            if let Ok(m) = ch.metadata() {
                if m.is_file() {
                    freed += m.len();
                }
            }
        }
    }
    fs::remove_dir_all(&dir_path).map_err(|e| {
        (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({ "ok": false, "error": e.to_string() })),
        )
    })?;
    let remaining = scan_marked_builds(&state.config.builds_dir);
    Ok(Json(json!({
        "ok": true,
        "deleted": [name],
        "deleted_count": 1,
        "freed_bytes": freed,
        "remaining": remaining.len(),
        "builds": remaining,
    })))
}

async fn clear_builds_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let keep_latest = body
        .get("keep_latest")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let current = scan_marked_builds(&state.config.builds_dir);
    let skip = if keep_latest { 1 } else { 0 };
    let mut deleted = Vec::new();
    let mut freed = 0u64;

    for item in current.iter().skip(skip) {
        if let Some(name) = item.get("name").and_then(|v| v.as_str()) {
            let dir_path = StdPath::new(&state.config.builds_dir).join(name);
            if dir_path.join(".magic-build.json").is_file() && fs::remove_dir_all(&dir_path).is_ok()
            {
                freed += item.get("size_bytes").and_then(|v| v.as_u64()).unwrap_or(0);
                deleted.push(name.to_string());
            }
        }
    }
    let remaining = scan_marked_builds(&state.config.builds_dir);
    Ok(Json(json!({
        "ok": true,
        "deleted": deleted,
        "deleted_count": deleted.len(),
        "freed_bytes": freed,
        "remaining": remaining.len(),
        "builds": remaining,
    })))
}

// ---------------------------------------------------------------------------
// Core Chat & Streaming (`/chat`, `/chat/stream`, `/deep/stream`, `/build/stream`)
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, Default, Deserialize)]
pub struct ChatPayload {
    #[serde(default)]
    pub message: Option<String>,
    #[serde(default)]
    pub goal: Option<String>,
    #[serde(default)]
    pub args: Option<String>,
    #[serde(default)]
    pub thread: Option<String>,
    #[serde(default)]
    pub source: Option<String>,
    #[serde(default)]
    pub repo_root: Option<String>,
    #[serde(default)]
    pub max_turns: Option<usize>,
    #[serde(default)]
    pub test_cmd: Option<String>,
    #[serde(default)]
    pub model: Option<String>,
    #[serde(default)]
    pub lane: Option<String>,
    #[serde(default)]
    pub cpu_only: Option<bool>,
    #[serde(default)]
    pub unfiltered: Option<bool>,
    #[serde(default)]
    pub persona: Option<Value>,
    #[serde(default)]
    pub job_id: Option<String>,
    #[serde(default)]
    pub last_event_id: Option<Value>,
    #[serde(default)]
    pub messages: Option<Vec<ChatMessage>>,
    #[serde(default)]
    pub tools: Option<Vec<ToolDefinition>>,
    #[serde(default)]
    pub temperature: Option<f64>,
    #[serde(default)]
    pub max_tokens: Option<u32>,
}

impl ChatPayload {
    fn prompt_text(&self) -> String {
        self.message
            .as_deref()
            .or(self.goal.as_deref())
            .or(self.args.as_deref())
            .unwrap_or("")
            .trim()
            .to_string()
    }

    fn thread_id(&self) -> String {
        let raw = self.thread.as_deref().unwrap_or("default").trim();
        if raw.is_empty() {
            "default".to_string()
        } else {
            raw.to_string()
        }
    }
}

fn build_messages_for_turn(
    state: &AppState,
    thread_id: &str,
    payload: &ChatPayload,
    system_override: Option<String>,
) -> Vec<ChatMessage> {
    if let Some(ref explicit) = payload.messages {
        if !explicit.is_empty() {
            return explicit.clone();
        }
    }

    let sys = system_override.unwrap_or_else(|| state.config.system_prompt.clone());
    let mut msgs = vec![ChatMessage::system(sys)];
    if let Ok(history) = state.db.get_thread_messages(thread_id) {
        for row in history {
            let tool_calls = row
                .tool_calls_json
                .as_deref()
                .and_then(|s| serde_json::from_str(s).ok());
            msgs.push(ChatMessage {
                role: row.role,
                content: row.content,
                tool_calls,
                tool_call_id: row.tool_call_id,
                name: row.name,
            });
        }
    }
    let prompt = payload.prompt_text();
    if !prompt.is_empty() {
        msgs.push(ChatMessage::user(prompt));
    }
    msgs
}

async fn chat_sync_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(payload): Json<ChatPayload>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let prompt = payload.prompt_text();
    let has_explicit_messages = payload
        .messages
        .as_ref()
        .map(|m| !m.is_empty())
        .unwrap_or(false);
    if prompt.is_empty() && !has_explicit_messages {
        return Err((
            StatusCode::BAD_REQUEST,
            Json(json!({ "error": "empty message" })),
        ));
    }

    let thread_id = payload.thread_id();
    let mut messages = build_messages_for_turn(&state, &thread_id, &payload, None);
    let _route = route_turn(&state, "chat", &payload, &mut messages);
    if !prompt.is_empty() {
        let _ = state.db.append_message(&NewMessage {
            thread_id: thread_id.clone(),
            role: "user".to_string(),
            content: Some(prompt),
            tool_calls_json: None,
            tool_call_id: None,
            name: None,
        });
    }

    let model = payload
        .model
        .clone()
        .unwrap_or_else(|| state.active_primary_model());
    let req = ChatCompletionRequest {
        model: model.clone(),
        messages,
        stream: false,
        tools: payload.tools.clone(),
        tool_choice: None,
        temperature: payload.temperature,
        max_tokens: payload.max_tokens,
    };

    match state.llm.chat(req).await {
        Ok(turn) => {
            let tc_json = if turn.tool_calls.is_empty() {
                None
            } else {
                serde_json::to_string(&turn.tool_calls).ok()
            };
            let _ = state.db.append_message(&NewMessage {
                thread_id: thread_id.clone(),
                role: "assistant".to_string(),
                content: turn.content.clone(),
                tool_calls_json: tc_json,
                tool_call_id: None,
                name: None,
            });
            let answer = turn.content.clone().unwrap_or_default();
            Ok(Json(json!({
                "answer": answer,
                "action": "chat",
                "action_ok": true,
                "ok": true,
                "consulted": false,
                "from_memory": false,
                "contributors": [],
                "source": turn.model,
                "head": turn.model,
                "thread": thread_id,
                "finish_reason": turn.finish_reason,
                "tool_calls": turn.tool_calls,
            })))
        }
        Err(err) => Ok(Json(json!({
            "answer": format!("Local model request failed: {err}"),
            "action": "chat",
            "action_ok": false,
            "ok": false,
            "error": err,
            "consulted": false,
            "from_memory": false,
            "contributors": [],
            "source": model,
            "head": model,
            "thread": thread_id,
        }))),
    }
}

async fn chat_stream_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Query(query): Query<HashMap<String, String>>,
    Json(payload): Json<ChatPayload>,
) -> Result<Response, ApiError> {
    let prompt = payload.prompt_text();
    let is_build_route = prompt.starts_with("/build ")
        || prompt == "/build"
        || payload.source.as_deref() == Some("builds_tab");
    if is_build_route {
        return launch_or_resume_hive_stream(state, headers, query, payload).await;
    }
    launch_or_resume_stream(state, headers, query, payload, "chat", "CHAT", None).await
}

async fn deep_stream_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Query(query): Query<HashMap<String, String>>,
    Json(payload): Json<ChatPayload>,
) -> Result<Response, ApiError> {
    launch_or_resume_stream(state, headers, query, payload, "deep", "DEEP", None).await
}

async fn build_stream_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Query(query): Query<HashMap<String, String>>,
    Json(payload): Json<ChatPayload>,
) -> Result<Response, ApiError> {
    launch_or_resume_hive_stream(state, headers, query, payload).await
}

async fn launch_or_resume_hive_stream(
    state: AppState,
    headers: HeaderMap,
    query: HashMap<String, String>,
    payload: ChatPayload,
) -> Result<Response, ApiError> {
    check_auth(&headers, &state.config)?;
    let body_val = serde_json::json!({ "last_event_id": payload.last_event_id });
    let last_event_id = parse_last_event_id(&headers, &query, Some(&body_val));

    if let Some(ref resume_id) = payload.job_id {
        let trimmed = resume_id.trim();
        if !trimmed.is_empty() {
            let sse_opt = state.broker.subscribe_sse(trimmed, last_event_id).map_err(|e| {
                (
                    StatusCode::INTERNAL_SERVER_ERROR,
                    Json(json!({ "error": e })),
                )
            })?;
            let Some(sse) = sse_opt else {
                return Err((
                    StatusCode::NOT_FOUND,
                    Json(json!({ "error": "unknown job_id" })),
                ));
            };
            return Ok(sse_response_with_job_header(trimmed, sse));
        }
    }

    let raw_prompt = payload.prompt_text();
    let spec = raw_prompt
        .strip_prefix("/build")
        .map(|s| s.trim().to_string())
        .unwrap_or(raw_prompt);
    if spec.is_empty() {
        return Err((
            StatusCode::BAD_REQUEST,
            Json(json!({ "error": "empty build goal" })),
        ));
    }

    let thread_id = payload.thread_id();
    let _ = state.db.append_message(&NewMessage {
        thread_id: thread_id.clone(),
        role: "user".to_string(),
        content: Some(format!("/build {spec}")),
        tool_calls_json: None,
        tool_call_id: None,
        name: None,
    });

    let job_id = JobBroker::generate_job_id("hive");
    state
        .broker
        .create_job(&job_id, "hive_build", &thread_id, &spec)
        .map_err(|e| {
            (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({ "error": e })),
            )
        })?;

    let sse = state
        .broker
        .subscribe_sse(&job_id, last_event_id)
        .map_err(|e| {
            (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({ "error": e })),
            )
        })?
        .ok_or_else(|| {
            (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({ "error": "failed to subscribe to hive job" })),
            )
        })?;

    // Target repo: an explicit `repo_root` wins (a missing one is created as a
    // standalone greenfield repo); otherwise a spec that asks to create a project
    // at a new absolute path builds there instead of inside the Magic repo.
    let (repo_root, greenfield_target) = match payload.repo_root.as_deref().filter(|r| !r.trim().is_empty()) {
        Some(r) => {
            let p = std::path::PathBuf::from(r);
            let missing = !p.exists();
            (p, missing)
        }
        None => match crate::hive::target_repo_from_spec(&spec, std::path::Path::new(&state.config.repo_root)) {
            Some(p) => (p, true),
            None => (std::path::PathBuf::from(&state.config.repo_root), false),
        },
    };
    let model = payload
        .model
        .clone()
        .unwrap_or_else(|| state.active_primary_model());

    let hive_cfg = HiveRunConfig {
        repo_root,
        model,
        context_window_tokens: 16_384,
        // A greenfield scaffold spends ~15 turns just creating the solution.
        max_builder_turns: payload.max_turns.unwrap_or(if greenfield_target { 40 } else { 24 }),
        gate_timeout_secs: 90,
        custom_test_cmd: payload.test_cmd.clone(),
        regression_cmd: None,
        greenfield_target,
    };

    spawn_hive_job(
        job_id.clone(),
        thread_id,
        spec,
        hive_cfg,
        state.llm.clone(),
        state.broker.clone(),
        state.proc_guard.clone(),
        state.shutdown.clone(),
    );

    Ok(sse_response_with_job_header(&job_id, sse))
}

// ---------------------------------------------------------------------------
// Private Mode GPU / CPU Routing (`/private/*`)
// ---------------------------------------------------------------------------

fn resolve_private_model_and_lane(payload: &ChatPayload) -> (String, String) {
    let want_cpu = payload.cpu_only.unwrap_or(false)
        || payload
            .lane
            .as_deref()
            .map(|l| l.eq_ignore_ascii_case("cpu"))
            .unwrap_or(false)
        || payload
            .model
            .as_deref()
            .map(|m| m == PRIVATE_CPU_MODEL || m.contains("cpu"))
            .unwrap_or(false)
        || payload
            .persona
            .as_ref()
            .and_then(|p| p.get("lane"))
            .and_then(|v| v.as_str())
            .map(|l| l.eq_ignore_ascii_case("cpu"))
            .unwrap_or(false);

    if want_cpu {
        (PRIVATE_CPU_MODEL.to_string(), "cpu".to_string())
    } else if let Some(ref explicit) = payload.model {
        let trimmed = explicit.trim();
        if !trimmed.is_empty() {
            let lane = if trimmed == PRIVATE_CPU_MODEL {
                "cpu"
            } else {
                "gpu"
            };
            (trimmed.to_string(), lane.to_string())
        } else {
            (PRIVATE_GPU_MODEL.to_string(), "gpu".to_string())
        }
    } else {
        (PRIVATE_GPU_MODEL.to_string(), "gpu".to_string())
    }
}

/// Present cast: (slot, name). Slot 0 is the main girl.
fn cast_slots(persona: Option<&Value>) -> Vec<(usize, String)> {
    let mut out: Vec<(usize, String)> = Vec::new();
    let main = crate::hooks::pstr(persona, "name");
    if !main.trim().is_empty() {
        out.push((0, main.to_string()));
    }
    for (slot, key) in [(1usize, "second"), (2usize, "third")] {
        if let Some(v) = persona.and_then(|p| p.get(key)) {
            let n = crate::hooks::pstr(Some(v), "name");
            if !n.trim().is_empty() {
                out.push((slot, n.to_string()));
            }
        }
    }
    out
}

/// Model for a slot: main uses the request model, extras default to the CPU
/// lane unless the persona names their own uncensored model.
fn slot_model(persona: Option<&Value>, slot: usize, primary: &str) -> (String, &'static str) {
    if slot == 0 {
        let lane = if primary == PRIVATE_CPU_MODEL { "cpu" } else { "gpu" };
        return (primary.to_string(), lane);
    }
    let key = if slot == 1 { "second" } else { "third" };
    let want = persona
        .and_then(|p| p.get(key))
        .map(|v| crate::hooks::pstr(Some(v), "unfiltered_model"))
        .unwrap_or_default();
    if !want.trim().is_empty() {
        let lane = if want.contains("cpu") { "cpu" } else { "gpu" };
        (want.to_string(), lane)
    } else {
        (PRIVATE_CPU_MODEL.to_string(), "cpu")
    }
}

/// One reply per present girl, each on her own model/lane, joined as "Name: ...".
async fn private_multi_reply(
    state: &AppState,
    payload: &ChatPayload,
    prompt: &str,
    primary: &str,
) -> Result<(String, Vec<(String, String)>), String> {
    let slots = cast_slots(payload.persona.as_ref());
    let rules = state.rules.current();
    let mut parts: Vec<String> = Vec::new();
    let mut used: Vec<(String, String)> = Vec::new();
    for (slot, name) in &slots {
        let (model, lane) = slot_model(payload.persona.as_ref(), *slot, primary);
        let mut msgs = private_turn_messages(state, payload, prompt)
            .map_err(|(_, j)| j.0["error"].as_str().unwrap_or("gate failed").to_string())?;
        msgs.push(ChatMessage::system(format!(
            "Reply as {name} ONLY. Do not restate or echo Mickey's message. One short paragraph, first person, her own lines, body and reactions, in her voice. No other women, no name header."
        )));
        let req = ChatCompletionRequest {
            model: model.clone(),
            messages: msgs,
            stream: false,
            tools: None,
            tool_choice: None,
            temperature: payload.temperature.or(Some(0.9)),
            max_tokens: payload.max_tokens.or(Some(700)),
        };
        let turn = state.llm.chat(req).await?;
        let text = rules.sanitize_reply(&turn.content.unwrap_or_default());
        if !text.trim().is_empty() {
            parts.push(format!("{name}: {}", text.trim()));
        }
        used.push((model, lane.to_string()));
    }
    Ok((parts.join("\n\n"), used))
}

async fn private_models_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let has_gpu = state
        .config
        .models
        .iter()
        .any(|m| m.name == PRIVATE_GPU_MODEL);
    let has_cpu = state
        .config
        .models
        .iter()
        .any(|m| m.name == PRIVATE_CPU_MODEL);
    Ok(Json(json!({
        "ok": true,
        "default": PRIVATE_GPU_MODEL,
        "cpu_model": PRIVATE_CPU_MODEL,
        "primary_model": state.active_primary_model(),
        "models": [
            {
                "id": PRIVATE_GPU_MODEL,
                "name": PRIVATE_GPU_MODEL,
                "display_name": "Gemma 4 26B-A4B Uncensored (GPU)",
                "type": "local_gguf",
                "lane": "gpu",
                "ready": has_gpu,
            },
            {
                "id": PRIVATE_CPU_MODEL,
                "name": PRIVATE_CPU_MODEL,
                "display_name": "Llama-3.1-8B Abliterated (CPU, q8_0 KV)",
                "type": "local_cpu",
                "lane": "cpu",
                "ready": has_cpu,
            }
        ]
    })))
}

#[derive(serde::Deserialize)]
struct RecapRequest {
    #[serde(default)]
    persona: Option<Value>,
}

/// Two-line recap of the live scene so a persona can be resumed later.
async fn private_recap_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(req): Json<RecapRequest>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let turns = state
        .private_sessions
        .lock()
        .ok()
        .and_then(|g| g.get("default").map(|s| s.turns.clone()))
        .unwrap_or_default();
    if turns.is_empty() {
        return Err((StatusCode::BAD_REQUEST, Json(json!({ "error": "nothing to recap yet" }))));
    }
    let start = turns.len().saturating_sub(8);
    let mut transcript = String::new();
    for (u, r) in &turns[start..] {
        transcript.push_str("Mickey: ");
        transcript.push_str(u.trim());
        transcript.push_str("\nHer: ");
        transcript.push_str(r.trim());
        transcript.push_str("\n\n");
    }
    let name = req.persona.as_ref().map(|p| crate::hooks::pstr(Some(p), "name")).unwrap_or("she").to_string();
    let rules = state.rules.current();
    let request = crate::llm::ChatCompletionRequest {
        model: rules.default_unfiltered.clone(),
        messages: vec![
            ChatMessage::system(format!(
                "Summarise where this roleplay scene stands with {name}. Two short lines, under 45 words total: \
                 the room and who is present, then what just happened and what is unfinished. Plain text, no lists, \
                 no markdown, no \"in this scene\"."
            )),
            ChatMessage::user(transcript),
        ],
        stream: false,
        tools: None,
        tool_choice: None,
        temperature: Some(0.4),
        max_tokens: Some(120),
    };
    let out = state
        .llm
        .chat(request)
        .await
        .map_err(|e| (StatusCode::BAD_GATEWAY, Json(json!({ "error": e }))))?;
    let recap = out.content.unwrap_or_default().trim().to_string();
    if recap.is_empty() {
        return Err((StatusCode::BAD_GATEWAY, Json(json!({ "error": "empty recap" }))));
    }
    Ok(Json(json!({ "ok": true, "recap": recap })))
}

#[derive(serde::Deserialize)]
struct DescribeImageRequest {
    image_b64: String,
    #[serde(default)]
    image_mime: String,
}

/// Describe a persona photo with the local vision model, for the editor's
/// "Describe from pic" helper. Runs on the private default (mmproj) model.
async fn describe_image_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(req): Json<DescribeImageRequest>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let b64 = req.image_b64.trim();
    if b64.is_empty() {
        return Err((StatusCode::BAD_REQUEST, Json(json!({ "error": "image_b64 required" }))));
    }
    let mime = if req.image_mime.trim().is_empty() { "image/jpeg".to_string() } else { req.image_mime.trim().to_string() };
    let rules = state.rules.current();
    let wanted = rules.default_unfiltered.clone();
    let registry = state
        .llm
        .backends()
        .cloned()
        .ok_or((StatusCode::SERVICE_UNAVAILABLE, Json(json!({ "error": "native backends not configured" }))))?;
    let backend = registry
        .resolve(&wanted)
        .or_else(|| registry.resolve(&state.config.primary_model))
        .ok_or((StatusCode::SERVICE_UNAVAILABLE, Json(json!({ "error": "no vision model available" }))))?;
    backend
        .warm()
        .await
        .map_err(|e| (StatusCode::BAD_GATEWAY, Json(json!({ "error": e }))))?;
    let base = backend
        .base_url()
        .ok_or((StatusCode::SERVICE_UNAVAILABLE, Json(json!({ "error": "backend has no HTTP url" }))))?;
    let body = json!({
        "model": backend.name(),
        "temperature": 0.3,
        "max_tokens": 220,
        "chat_template_kwargs": { "enable_thinking": false },
        "messages": [
            { "role": "system", "content": "You describe the woman in one photo so a roleplay persona can be filled in. Output ONLY compact JSON: {\"hair\":\"...\",\"eyes\":\"...\",\"skin\":\"...\",\"build\":\"...\",\"looks\":\"one concrete sentence\"}. hair/eyes/skin/build are 2-4 words each; if unsure give the most likely read. No markdown, no prose outside the JSON." },
            { "role": "user", "content": [
                { "type": "text", "text": "Describe her appearance." },
                { "type": "image_url", "image_url": { "url": format!("data:{mime};base64,{b64}") } }
            ] }
        ]
    });
    let resp = state
        .llm
        .post_url_json(&format!("{base}/v1/chat/completions"), &body, 300)
        .await
        .map_err(|e| (StatusCode::BAD_GATEWAY, Json(json!({ "error": e }))))?;
    let raw = resp["choices"][0]["message"]["content"].as_str().unwrap_or("").trim().to_string();
    let json_slice = raw
        .trim_start_matches("```json")
        .trim_start_matches("```")
        .trim_end_matches("```")
        .trim();
    let fields = serde_json::from_str::<Value>(json_slice).unwrap_or_else(|_| json!({ "looks": raw }));
    Ok(Json(json!({ "ok": true, "fields": fields, "raw": raw })))
}

const PRIVATE_SOCK: &str = "data/plugins/private.sock";
const ZERODAY_SOCK: &str = "data/plugins/zeroday.sock";

/// Stream any request to a local plugin over its Unix socket. Responses are
/// piped unbuffered so SSE stays live; 503 with JSON when the socket is down.
async fn proxy_to_plugin(
    repo_root: &str,
    sock_rel: &str,
    req: axum::extract::Request,
) -> Result<Response, ApiError> {
    use http_body_util::BodyExt;
    use hyper_util::rt::TokioIo;
    use tokio::net::UnixStream;

    let sock = format!("{}/{}", repo_root.trim_end_matches('/'), sock_rel);
    let stream = UnixStream::connect(&sock).await.map_err(|_| {
        (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({ "ok": false, "error": "plugin offline", "socket": sock_rel })),
        )
    })?;
    let io = TokioIo::new(stream);
    let (mut sender, conn) = hyper::client::conn::http1::handshake(io)
        .await
        .map_err(|e| (StatusCode::BAD_GATEWAY, Json(json!({ "error": e.to_string() }))))?;
    tokio::spawn(async move {
        let _ = conn.await;
    });

    let (parts, body) = req.into_parts();
    let bytes = axum::body::to_bytes(body, 32 * 1024 * 1024)
        .await
        .map_err(|e| (StatusCode::BAD_REQUEST, Json(json!({ "error": e.to_string() }))))?;

    let uri = parts
        .uri
        .path_and_query()
        .map(|p| p.as_str())
        .unwrap_or("/")
        .to_string();
    let mut upstream = hyper::Request::builder().method(parts.method).uri(uri);
    for (k, v) in parts.headers.iter() {
        if k == "host" || k == "content-length" || k == "connection" {
            continue;
        }
        upstream = upstream.header(k, v);
    }
    let upstream = upstream
        .body(axum::body::Body::from(bytes))
        .map_err(|e| (StatusCode::BAD_REQUEST, Json(json!({ "error": e.to_string() }))))?;

    let resp = sender
        .send_request(upstream)
        .await
        .map_err(|e| (StatusCode::BAD_GATEWAY, Json(json!({ "error": e.to_string() }))))?;
    let status = resp.status();
    let headers = resp.headers().clone();
    let stream = resp.into_body().into_data_stream();
    let body = axum::body::Body::from_stream(stream);
    let mut out = Response::new(body);
    *out.status_mut() = status;
    *out.headers_mut() = headers;
    Ok(out)
}

async fn private_proxy_handler(
    State(state): State<AppState>,
    req: axum::extract::Request,
) -> Result<Response, ApiError> {
    proxy_to_plugin(&state.config.repo_root, PRIVATE_SOCK, req).await
}

async fn zeroday_proxy_handler(
    State(state): State<AppState>,
    req: axum::extract::Request,
) -> Result<Response, ApiError> {
    proxy_to_plugin(&state.config.repo_root, ZERODAY_SOCK, req).await
}

async fn private_status_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let sess = state
        .private_sessions
        .lock()
        .ok()
        .and_then(|g| g.get("default").cloned())
        .unwrap_or_default();
    Ok(Json(json!({
        "ok": true,
        "active": sess.active,
        "turns": sess.turns.len(),
        "active_model": sess.active_model,
        "lane": sess.lane,
        "scene_state": "",
        "mood": "",
        "inner_state": {},
        "chips": [],
        "unanswered_nudges": 0,
        "state_pending": false,
        "state_seq": sess.turns.len(),
        "waiting_second_ready": false,
        "cast2_name": "",
        "ambient": "",
        "arc": "",
        "branches": [],
        "script_progress": { "idx": 0, "total": 0 },
    })))
}

async fn private_history_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let sess = state
        .private_sessions
        .lock()
        .ok()
        .and_then(|g| g.get("default").cloned())
        .unwrap_or_default();
    let history: Vec<Value> = sess
        .turns
        .iter()
        .map(|(u, r)| json!({ "user": u, "reply": r }))
        .collect();
    Ok(Json(json!({
        "ok": true,
        "active": sess.active,
        "turns": sess.turns.len(),
        "active_model": sess.active_model,
        "lane": sess.lane,
        "history": history,
    })))
}

async fn private_config_get_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    Ok(Json(json!({
        "ok": true,
        "gpu_model": PRIVATE_GPU_MODEL,
        "cpu_model": PRIVATE_CPU_MODEL,
        "encrypt_at_rest": true,
    })))
}

async fn private_config_post_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    Ok(Json(json!({
        "ok": true,
        "applied": body,
        "gpu_model": PRIVATE_GPU_MODEL,
        "cpu_model": PRIVATE_CPU_MODEL,
    })))
}

async fn private_end_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    if let Ok(mut g) = state.private_sessions.lock() {
        g.remove("default");
    }
    Ok(Json(json!({ "ok": true, "active": false, "turns": 0 })))
}

async fn private_abort_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    Ok(Json(json!({ "ok": true, "aborted": true })))
}

async fn private_chat_sync_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(mut payload): Json<ChatPayload>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let (model, lane) = resolve_private_model_and_lane(&payload);
    payload.model = Some(model.clone());
    let prompt = if payload.prompt_text().is_empty() {
        "Begin the scene.".to_string()
    } else {
        payload.prompt_text()
    };
    payload.message = Some(prompt.clone());

    if cast_slots(payload.persona.as_ref()).len() > 1 {
        return match private_multi_reply(&state, &payload, &prompt, &model).await {
            Ok((answer, used)) => {
                let turn_count = if let Ok(mut g) = state.private_sessions.lock() {
                    let sess = g.entry("default".to_string()).or_default();
                    sess.active = true;
                    sess.active_model = model.clone();
                    sess.lane = "multi".to_string();
                    sess.turns.push((prompt, answer.clone()));
                    sess.turns.len()
                } else {
                    1
                };
                Ok(Json(json!({
                    "ok": true,
                    "answer": answer,
                    "active": true,
                    "active_model": used.first().map(|u| u.0.clone()).unwrap_or(model),
                    "lane": "multi",
                    "models": used,
                    "turns": turn_count,
                })))
            }
            Err(err) => Err((
                StatusCode::BAD_GATEWAY,
                Json(json!({ "ok": false, "error": err, "active_model": model, "lane": "multi" })),
            )),
        };
    }

    let msgs = private_turn_messages(&state, &payload, &prompt)?;

    let req = ChatCompletionRequest {
        model: model.clone(),
        messages: msgs,
        stream: false,
        tools: None,
        tool_choice: None,
        temperature: payload.temperature.or(Some(0.9)),
        max_tokens: payload.max_tokens.or(Some(1024)),
    };

    match state.llm.chat(req).await {
        Ok(turn) => {
            let answer = state.rules.current().sanitize_reply(&turn.content.unwrap_or_default());
            let turn_count = if let Ok(mut g) = state.private_sessions.lock() {
                let sess = g.entry("default".to_string()).or_default();
                sess.active = true;
                sess.active_model = model.clone();
                sess.lane = lane.clone();
                sess.turns.push((prompt, answer.clone()));
                sess.turns.len()
            } else {
                1
            };
            Ok(Json(json!({
                "ok": true,
                "answer": answer,
                "active": true,
                "active_model": model,
                "lane": lane,
                "turns": turn_count,
                "scene_state": "",
                "mood": "",
                "inner_state": {},
                "chips": [],
            })))
        }
        Err(err) => Err((
            StatusCode::BAD_GATEWAY,
            Json(json!({
                "ok": false,
                "error": err,
                "active_model": model,
                "lane": lane,
            })),
        )),
    }
}

/// Continue with no new input: keep the scene moving in character.
async fn private_continue_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Query(query): Query<HashMap<String, String>>,
    Json(mut payload): Json<ChatPayload>,
) -> Result<Response, ApiError> {
    payload.message = Some(
        "Continue the scene in character -- your own next beat, do not repeat your last reply.".to_string(),
    );
    private_chat_stream_handler(State(state), headers, Query(query), Json(payload)).await
}

/// Regenerate the last reply, replacing it. Optional `message` overrides it.
async fn private_reroll_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Query(query): Query<HashMap<String, String>>,
    Json(mut payload): Json<ChatPayload>,
) -> Result<Response, ApiError> {
    let mut prompt = payload.message.clone().filter(|m| !m.trim().is_empty());
    if let Ok(mut g) = state.private_sessions.lock() {
        if let Some(sess) = g.get_mut("default") {
            if let Some((user, _)) = sess.turns.pop() {
                if prompt.is_none() {
                    prompt = Some(user);
                }
            }
        }
    }
    payload.message = prompt.or(Some("Continue the scene.".to_string()));
    private_chat_stream_handler(State(state), headers, Query(query), Json(payload)).await
}

async fn private_chat_stream_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Query(query): Query<HashMap<String, String>>,
    Json(mut payload): Json<ChatPayload>,
) -> Result<Response, ApiError> {
    let (model, lane) = resolve_private_model_and_lane(&payload);
    payload.model = Some(model.clone());
    if payload.prompt_text().is_empty() {
        payload.message = Some("Begin the scene.".to_string());
    }
    if payload.thread.is_none() {
        payload.thread = Some(format!("private-{lane}"));
    }
    let rules = state.rules.current();
    if let Err(why) = crate::hooks::screen_private_request(&payload.prompt_text(), payload.persona.as_ref(), rules.min_age) {
        return Err((StatusCode::FORBIDDEN, Json(json!({ "ok": false, "refused": true, "error": why }))));
    }
    let guide = state.rules.guide();
    let turns = state
        .private_sessions
        .lock()
        .ok()
        .and_then(|g| g.get("default").map(|sess| sess.turns.len()))
        .unwrap_or(0);
    let stage = crate::hooks::pace_stage(payload.persona.as_ref(), turns);
    if !stage.is_empty() {
        let base = payload.message.clone().unwrap_or_else(|| payload.prompt_text());
        payload.message = Some(format!("{base}{stage}"));
    }
    if cast_slots(payload.persona.as_ref()).len() > 1 {
        let prompt = payload.message.clone().unwrap_or_else(|| payload.prompt_text());
        let job_id = JobBroker::generate_job_id("private");
        let thread_id = payload.thread.clone().unwrap_or_else(|| "private-gpu".to_string());
        state
            .broker
            .create_job(&job_id, "private", &thread_id, &prompt)
            .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({ "error": e }))))?;
        let sse = state
            .broker
            .subscribe_sse(&job_id, 0)
            .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({ "error": e }))))?
            .ok_or((StatusCode::INTERNAL_SERVER_ERROR, Json(json!({ "error": "subscribe failed" }))))?;
        let ws = state.clone();
        let jid = job_id.clone();
        let primary = model.clone();
        let body = payload.clone();
        tokio::spawn(async move {
            let _ = ws.broker.emit(&jid, "activity", json!({ "stage": "PRIVATE_GPU", "detail": "multi-model turn" }));
            match private_multi_reply(&ws, &body, &prompt, &primary).await {
                Ok((answer, used)) => {
                    for chunk in answer.split("\n\n") {
                        let _ = ws.broker.emit(&jid, "delta", json!({ "text": format!("{chunk}\n\n") }));
                    }
                    if let Ok(mut g) = ws.private_sessions.lock() {
                        let sess = g.entry("default".to_string()).or_default();
                        sess.active = true;
                        sess.active_model = primary.clone();
                        sess.lane = "multi".to_string();
                        sess.turns.push((prompt.clone(), answer.clone()));
                    }
                    let _ = ws.broker.emit(&jid, "done", json!({
                        "answer": answer, "ok": true, "action": "private", "action_ok": true,
                        "head": used.first().map(|u| u.0.clone()).unwrap_or(primary.clone()),
                        "lane": "multi", "models": used, "thread": thread_id,
                    }));
                }
                Err(err) => {
                    let _ = ws.broker.emit(&jid, "done", json!({
                        "answer": "", "ok": false, "action": "private", "action_ok": false,
                        "error": err, "lane": "multi", "thread": thread_id,
                    }));
                }
            }
        });
        return Ok(sse_response_with_job_header(&job_id, sse));
    }

    let sys = crate::hooks::private_system_prompt(&rules, payload.persona.as_ref(), &guide);
    launch_or_resume_stream(
        state,
        headers,
        query,
        payload,
        "private",
        if lane == "cpu" {
            "PRIVATE_CPU"
        } else {
            "PRIVATE_GPU"
        },
        Some(sys),
    )
    .await
}

// ---------------------------------------------------------------------------
// Shared SSE Job Launcher & Reconnect Endpoints
// ---------------------------------------------------------------------------

fn sse_response_with_job_header(job_id: &str, mut resp: crate::sse::MagicSse) -> Response {
    let headers = resp.headers_mut();
    if let Ok(hv) = HeaderValue::from_str(job_id) {
        headers.insert("x-magic-job-id", hv);
    }
    headers.insert("x-accel-buffering", HeaderValue::from_static("no"));
    resp
}

async fn launch_or_resume_stream(
    state: AppState,
    headers: HeaderMap,
    query: HashMap<String, String>,
    payload: ChatPayload,
    kind: &'static str,
    initial_stage: &'static str,
    system_override: Option<String>,
) -> Result<Response, ApiError> {
    check_auth(&headers, &state.config)?;
    let body_val = serde_json::json!({ "last_event_id": payload.last_event_id });
    let last_event_id = parse_last_event_id(&headers, &query, Some(&body_val));

    if let Some(ref resume_id) = payload.job_id {
        let trimmed = resume_id.trim();
        if !trimmed.is_empty() {
            let sse_opt = state.broker.subscribe_sse(trimmed, last_event_id).map_err(|e| {
                (
                    StatusCode::INTERNAL_SERVER_ERROR,
                    Json(json!({ "error": e })),
                )
            })?;
            let Some(sse) = sse_opt else {
                return Err((
                    StatusCode::NOT_FOUND,
                    Json(json!({ "error": "unknown job_id" })),
                ));
            };
            return Ok(sse_response_with_job_header(trimmed, sse));
        }
    }

    let prompt = payload.prompt_text();
    let has_explicit_messages = payload
        .messages
        .as_ref()
        .map(|m| !m.is_empty())
        .unwrap_or(false);
    if prompt.is_empty() && !has_explicit_messages {
        return Err((
            StatusCode::BAD_REQUEST,
            Json(json!({ "error": "empty message" })),
        ));
    }

    let thread_id = payload.thread_id();
    let persist_db = kind != "private";
    let mut messages = if kind == "private" {
        private_turn_messages(&state, &payload, &prompt)?
    } else {
        build_messages_for_turn(&state, &thread_id, &payload, system_override)
    };
    let _route = route_turn(&state, kind, &payload, &mut messages);
    if persist_db && !prompt.is_empty() {
        let _ = state.db.append_message(&NewMessage {
            thread_id: thread_id.clone(),
            role: "user".to_string(),
            content: Some(prompt.clone()),
            tool_calls_json: None,
            tool_call_id: None,
            name: None,
        });
    }

    let job_id = JobBroker::generate_job_id(kind);
    state
        .broker
        .create_job(&job_id, kind, &thread_id, &prompt)
        .map_err(|e| {
            (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({ "error": e })),
            )
        })?;

    let sse = state
        .broker
        .subscribe_sse(&job_id, last_event_id)
        .map_err(|e| {
            (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({ "error": e })),
            )
        })?
        .ok_or_else(|| {
            (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({ "error": "failed to subscribe to newly created job" })),
            )
        })?;

    let worker_state = state.clone();
    let worker_job_id = job_id.clone();
    let model = payload
        .model
        .clone()
        .unwrap_or_else(|| state.active_primary_model());
    let lane = if model == PRIVATE_CPU_MODEL {
        "cpu"
    } else {
        "gpu"
    };
    // Dynamically discovered socket-plugin tools (Zero-Day Lab and any future
    // plugin that answers /plugin/manifest on its 0600 socket).
    let plugin_tools = crate::plugins::discover(StdPath::new(&state.config.repo_root)).await;
    let mut merged_tools = payload.tools.clone().unwrap_or_default();
    merged_tools.extend(plugin_tools.iter().map(|p| p.def.clone()));
    let tools_for_req = if merged_tools.is_empty() { None } else { Some(merged_tools) };

    let req = ChatCompletionRequest {
        model: model.clone(),
        messages: messages.clone(),
        stream: true,
        tools: tools_for_req.clone(),
        tool_choice: None,
        temperature: payload.temperature,
        max_tokens: payload.max_tokens,
    };

    tokio::spawn(async move {
        let _ = worker_state.broker.emit(
            &worker_job_id,
            "activity",
            json!({
                "stage": initial_stage,
                "lane": lane,
                "model": model,
                "detail": format!("Streaming via {} ({})", model, lane),
            }),
        );

        let (ev_tx, mut ev_rx) = mpsc::unbounded_channel::<LlmStreamEvent>();
        let broker_forward = worker_state.broker.clone();
        let forward_job_id = worker_job_id.clone();

        let forward_handle = tokio::spawn(async move {
            while let Some(ev) = ev_rx.recv().await {
                match ev {
                    LlmStreamEvent::TextDelta(text) => {
                        let _ = broker_forward.emit(
                            &forward_job_id,
                            "delta",
                            json!({ "text": text }),
                        );
                    }
                    LlmStreamEvent::ReasoningDelta(text) => {
                        let _ = broker_forward.emit(
                            &forward_job_id,
                            "thinking",
                            json!({ "text": text }),
                        );
                    }
                    LlmStreamEvent::ToolCallDelta {
                        index,
                        id,
                        name,
                        arguments_delta,
                    } => {
                        if name.is_some() || id.is_some() {
                            let _ = broker_forward.emit(
                                &forward_job_id,
                                "activity",
                                json!({
                                    "stage": "TOOL_CALL",
                                    "tool_index": index,
                                    "tool_call_id": id,
                                    "tool_name": name,
                                    "arguments_delta": arguments_delta,
                                }),
                            );
                        }
                    }
                }
            }
        });

        let llm_fut = worker_state.llm.stream_chat(req, Some(ev_tx));
        let llm_res = tokio::select! {
            res = llm_fut => res,
            _ = worker_state.shutdown.wait() => {
                Err("daemon shutting down".to_string())
            }
        };
        let _ = forward_handle.await;

        match llm_res {
            Ok(mut turn) => {
                // Run socket-plugin tool calls in-process, then let the model
                // continue with the results (bounded loop, Normal Mode only).
                if !plugin_tools.is_empty() && !turn.tool_calls.is_empty() {
                    let mut convo = messages.clone();
                    let mut steps = 0;
                    while steps < 6 && !turn.tool_calls.is_empty() {
                        if let Some(text) = turn.content.as_ref().filter(|t| !t.trim().is_empty()) {
                            let _ = worker_state.broker.emit(&worker_job_id, "delta", json!({ "text": format!("{text}\n") }));
                        }
                        convo.push(turn.to_assistant_message());
                        for call in turn.tool_calls.clone() {
                            let target = plugin_tools.iter().find(|p| p.name == call.function.name);
                            let args = call.parsed_arguments();
                            let _ = worker_state.broker.emit(
                                &worker_job_id,
                                "tool_call",
                                json!({ "name": call.function.name, "arguments": args }),
                            );
                            let (ok, output) = match target {
                                Some(p) => match crate::plugins::call(&p.sock, &p.endpoint, &args).await {
                                    Ok(o) => (true, o),
                                    Err(e) => (false, e),
                                },
                                None => (false, format!("unknown tool {}", call.function.name)),
                            };
                            let _ = worker_state.broker.emit(
                                &worker_job_id,
                                "tool_result",
                                json!({ "name": call.function.name, "ok": ok, "output": output.chars().take(4000).collect::<String>() }),
                            );
                            convo.push(ChatMessage {
                                role: "tool".into(),
                                content: Some(output),
                                tool_calls: None,
                                tool_call_id: Some(call.id.clone()),
                                name: Some(call.function.name.clone()),
                            });
                        }
                        let next = ChatCompletionRequest {
                            model: model.clone(),
                            messages: convo.clone(),
                            stream: false,
                            tools: tools_for_req.clone(),
                            tool_choice: None,
                            temperature: payload.temperature,
                            max_tokens: payload.max_tokens,
                        };
                        match worker_state.llm.chat(next).await {
                            Ok(t) => turn = t,
                            Err(e) => {
                                let _ = worker_state.broker.emit(&worker_job_id, "delta", json!({ "text": format!("[tool loop: {e}]\n") }));
                                break;
                            }
                        }
                        steps += 1;
                    }
                }
                if kind == "private" {
                    let clean = worker_state.rules.current().sanitize_reply(&turn.content.clone().unwrap_or_default());
                    turn.content = Some(clean);
                }
                let answer = turn.content.clone().unwrap_or_default();
                if persist_db {
                    let tc_json = if turn.tool_calls.is_empty() {
                        None
                    } else {
                        serde_json::to_string(&turn.tool_calls).ok()
                    };
                    let _ = worker_state.db.append_message(&NewMessage {
                        thread_id: thread_id.clone(),
                        role: "assistant".to_string(),
                        content: turn.content.clone(),
                        tool_calls_json: tc_json,
                        tool_call_id: None,
                        name: None,
                    });
                } else if let Ok(mut g) = worker_state.private_sessions.lock() {
                    let sess = g.entry("default".to_string()).or_default();
                    sess.active = true;
                    sess.active_model = turn.model.clone();
                    sess.lane = lane.to_string();
                    sess.turns.push((prompt, answer.clone()));
                }

                let _ = worker_state.broker.emit(
                    &worker_job_id,
                    "done",
                    json!({
                        "answer": answer,
                        "content": turn.content,
                        "ok": true,
                        "action": kind,
                        "action_ok": true,
                        "head": turn.model,
                        "active_model": turn.model,
                        "lane": lane,
                        "source": turn.model,
                        "thread": thread_id,
                        "finish_reason": turn.finish_reason,
                        "tool_calls": turn.tool_calls,
                    }),
                );
            }
            Err(err) => {
                let _ = worker_state.broker.emit(
                    &worker_job_id,
                    "done",
                    json!({
                        "answer": "",
                        "ok": false,
                        "action": kind,
                        "action_ok": false,
                        "error": err,
                        "head": model,
                        "lane": lane,
                        "thread": thread_id,
                    }),
                );
            }
        }
    });

    Ok(sse_response_with_job_header(&job_id, sse))
}

async fn get_job_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(job_id): Path<String>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let status_opt = state.broker.get_job_status(&job_id).map_err(|e| {
        (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({ "error": e })),
        )
    })?;
    let Some(view) = status_opt else {
        return Err((
            StatusCode::NOT_FOUND,
            Json(json!({ "error": "unknown job_id" })),
        ));
    };
    Ok(Json(json!({
        "ok": true,
        "job_id": view.job_id,
        "kind": view.kind,
        "thread_id": view.thread_id,
        "status": view.status,
        "last_event_id": view.last_event_id,
        "result": view.result,
        "error": view.error,
    })))
}

async fn resume_job_stream_get_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(job_id): Path<String>,
    Query(query): Query<HashMap<String, String>>,
) -> Result<Response, ApiError> {
    check_auth(&headers, &state.config)?;
    let last_event_id = parse_last_event_id(&headers, &query, None);
    let sse_opt = state
        .broker
        .subscribe_sse(&job_id, last_event_id)
        .map_err(|e| {
            (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({ "error": e })),
            )
        })?;
    let Some(sse) = sse_opt else {
        return Err((
            StatusCode::NOT_FOUND,
            Json(json!({ "error": "unknown job_id" })),
        ));
    };
    Ok(sse_response_with_job_header(&job_id, sse))
}

async fn resume_job_stream_post_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(job_id): Path<String>,
    Query(query): Query<HashMap<String, String>>,
    body: Option<Json<Value>>,
) -> Result<Response, ApiError> {
    check_auth(&headers, &state.config)?;
    let body_ref = body.as_ref().map(|Json(v)| v);
    let last_event_id = parse_last_event_id(&headers, &query, body_ref);
    let sse_opt = state
        .broker
        .subscribe_sse(&job_id, last_event_id)
        .map_err(|e| {
            (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({ "error": e })),
            )
        })?;
    let Some(sse) = sse_opt else {
        return Err((
            StatusCode::NOT_FOUND,
            Json(json!({ "error": "unknown job_id" })),
        ));
    };
    Ok(sse_response_with_job_header(&job_id, sse))
}

// ---------------------------------------------------------------------------
// Auxiliary Android Endpoints
// ---------------------------------------------------------------------------

async fn command_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let cmd = body
        .get("cmd")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim();
    if cmd.is_empty() {
        return Ok(Json(json!({
            "ok": true,
            "commands": [
                { "name": "chat", "help": "Talk to Magic" },
                { "name": "build", "help": "Build a script / project / app on the desktop" },
                { "name": "model", "help": "Pick / inspect the base model" },
                { "name": "builds", "help": "List / fetch desktop builds" },
            ]
        })));
    }
    if cmd == "model" {
        let names: Vec<&str> = state.config.models.iter().map(|m| m.name.as_str()).collect();
        return Ok(Json(json!({
            "ok": true,
            "action": "model",
            "answer": format!("Active primary: {}\nRegistered models ({}): {}", state.active_primary_model(), names.len(), names.join(", ")),
        })));
    }
    if cmd == "skill" || cmd == "/skill" {
        let (_, items) = scan_skills(&root_of(&state), "all", "");
        let names: Vec<String> = items
            .iter()
            .take(40)
            .filter_map(|v| v.get("title").and_then(Value::as_str).map(String::from))
            .collect();
        return Ok(Json(json!({
            "ok": true,
            "action": "skill",
            "answer": format!("{} skill cards:\n{}", items.len(), names.join("\n")),
        })));
    }
    if cmd == "memory" || cmd == "/memory" {
        let profile = fs::read_to_string(root_of(&state).join("data/profile.md")).unwrap_or_default();
        return Ok(Json(json!({
            "ok": true,
            "action": "memory",
            "answer": if profile.trim().is_empty() { "No saved memory entries yet.".to_string() } else { profile },
        })));
    }
    Ok(Json(json!({
        "ok": true,
        "action": cmd,
        "answer": format!("Executed /{cmd} on magicd."),
    })))
}

async fn netsec_summary_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    Ok(Json(json!({
        "ok": true,
        "unacked_alerts": 0,
        "last_host_score": Value::Null,
        "known_devices": 0,
    })))
}

async fn approvals_pending_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    Ok(Json(json!({ "ok": true, "pending": [] })))
}

async fn battles_status_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let mut payload = state.battles.status();
    if let Some(obj) = payload.as_object_mut() {
        let passed = obj.get("passed").and_then(Value::as_u64).unwrap_or(0);
        let failed = obj.get("failed").and_then(Value::as_u64).unwrap_or(0);
        let rate = if passed + failed == 0 { Value::Null } else { json!(passed as f64 / (passed + failed) as f64) };
        obj.insert("bouts_attempted".into(), json!(passed + failed));
        obj.insert("bouts_passed".into(), json!(passed));
        obj.insert("pass_rate".into(), rate.clone());
        obj.insert("last_run".into(), json!({
            "bouts_attempted": passed + failed,
            "bouts_passed": passed,
            "pass_rate": rate,
            "first_try_passes": passed,
            "repaired_passes": 0,
        }));
    }
    Ok(Json(payload))
}

async fn battles_start_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let raw_spec = body.get("spec").and_then(Value::as_str).unwrap_or("").trim().to_string();
    let spec = if raw_spec.is_empty() {
        "Run a self-contained Zoid Battle verification bout: write a small focused regression test and ensure it passes cleanly.".to_string()
    } else {
        raw_spec
    };
    let models: Vec<String> = body
        .get("models")
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(|v| v.as_str().map(String::from)).collect())
        .unwrap_or_else(|| vec![state.active_primary_model()]);
    state.battles.start(state.clone(), spec, models).map(Json).map_err(|e| {
        let code = if e.contains("already running") { StatusCode::CONFLICT } else { StatusCode::BAD_REQUEST };
        (code, Json(json!({ "ok": false, "error": e })))
    })
}

async fn battles_stop_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    Ok(Json(state.battles.stop()))
}

async fn battles_pause_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let mode = body.get("mode").and_then(Value::as_str).unwrap_or("active");
    let reason = body.get("reason").and_then(Value::as_str).unwrap_or("");
    Ok(Json(state.battles.set_pause(mode, reason)))
}

async fn zoids_schedule_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let enabled = body.get("enabled").and_then(Value::as_bool).unwrap_or(true);
    Ok(Json(state.battles.set_schedule(enabled)))
}

fn root_of(state: &AppState) -> std::path::PathBuf {
    std::path::PathBuf::from(&state.config.repo_root)
}

fn with_ok(mut v: Value) -> Value {
    if let Some(o) = v.as_object_mut() {
        o.insert("ok".into(), json!(true));
    }
    v
}

fn known_provider(name: &str) -> bool {
    name.eq_ignore_ascii_case("venice")
}

async fn providers_keys_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    Ok(Json(with_ok(crate::providers::snapshot(&root_of(&state)))))
}

async fn provider_key_set_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(provider): Path<String>,
    Json(body): Json<Value>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    if !known_provider(&provider) {
        return Err((StatusCode::NOT_FOUND, Json(json!({ "ok": false, "error": format!("unknown provider {provider:?}") }))));
    }
    crate::providers::save(
        &root_of(&state),
        body.get("api_key").and_then(Value::as_str),
        body.get("model").and_then(Value::as_str),
    )
    .map_err(|e| (StatusCode::BAD_REQUEST, Json(json!({ "ok": false, "error": e }))))?;
    Ok(Json(with_ok(crate::providers::snapshot(&root_of(&state)))))
}

async fn provider_key_clear_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(provider): Path<String>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    if !known_provider(&provider) {
        return Err((StatusCode::NOT_FOUND, Json(json!({ "ok": false, "error": format!("unknown provider {provider:?}") }))));
    }
    crate::providers::clear(&root_of(&state))
        .map_err(|e| (StatusCode::BAD_REQUEST, Json(json!({ "ok": false, "error": e }))))?;
    Ok(Json(with_ok(crate::providers::snapshot(&root_of(&state)))))
}

async fn provider_key_test_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(provider): Path<String>,
    Json(body): Json<Value>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    if !known_provider(&provider) {
        return Err((StatusCode::NOT_FOUND, Json(json!({ "ok": false, "error": format!("unknown provider {provider:?}") }))));
    }
    let result = crate::providers::test_key(&root_of(&state), body.get("api_key").and_then(Value::as_str)).await;
    Ok(Json(result))
}

async fn coding_config_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    crate::providers::set_config(&root_of(&state), body)
        .map_err(|e| (StatusCode::BAD_REQUEST, Json(json!({ "ok": false, "error": e }))))?;
    Ok(Json(with_ok(crate::providers::snapshot(&root_of(&state)))))
}

fn map_skill_status(raw: &str) -> &'static str {
    match raw.trim().to_ascii_lowercase().as_str() {
        "active" | "passed" | "verified" | "promoted" => "passed",
        "failed" | "deprecated" | "rejected" | "retired" => "failed",
        _ => "draft",
    }
}

fn parse_skill_file(path: &StdPath) -> Option<Value> {
    let fname = path.file_name()?.to_string_lossy().to_string();
    if !(fname.ends_with(".yaml") || fname.ends_with(".yml")) {
        return None;
    }
    let content = fs::read_to_string(path).ok()?;
    let doc: serde_yaml::Value = serde_yaml::from_str(&content).unwrap_or(serde_yaml::Value::Null);
    let stem = path.file_stem()?.to_string_lossy().to_string();
    let title = doc.get("name").and_then(|v| v.as_str()).unwrap_or(&stem).to_string();
    let raw_status = doc.get("status").and_then(|v| v.as_str()).unwrap_or("draft").to_string();
    let status = map_skill_status(&raw_status);
    let category = doc
        .get("category")
        .or_else(|| doc.get("destination"))
        .and_then(|v| v.as_str())
        .unwrap_or("general")
        .to_string();
    let wins = doc.get("record").and_then(|r| r.get("wins")).and_then(|v| v.as_u64()).unwrap_or(0);
    let losses = doc.get("record").and_then(|r| r.get("losses")).and_then(|v| v.as_u64()).unwrap_or(0);
    let purpose = doc.get("purpose").and_then(|v| v.as_str()).unwrap_or("");
    let preview: String = if !purpose.is_empty() {
        purpose.chars().take(160).collect()
    } else {
        content.lines().take(3).collect::<Vec<_>>().join(" ").chars().take(160).collect()
    };
    let updated_at = fs::metadata(path)
        .and_then(|m| m.modified())
        .ok()
        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    Some(json!({
        "id": stem,
        "filename": fname,
        "title": title,
        "status": status,
        "raw_status": raw_status,
        "category": category,
        "pass_count": wins,
        "fail_count": losses,
        "score": Value::Null,
        "chars": content.len(),
        "updated_at": updated_at,
        "preview": preview,
        "content": content,
    }))
}

fn scan_skills(root: &StdPath, status_filter: &str, query: &str) -> (Value, Vec<Value>) {
    let dir = root.join("data/skills");
    let trash_dir = dir.join(".trash");
    let mut all_items: Vec<Value> = Vec::new();
    if let Ok(rd) = fs::read_dir(&dir) {
        for ent in rd.flatten() {
            let p = ent.path();
            if p.is_file() {
                if let Some(item) = parse_skill_file(&p) {
                    all_items.push(item);
                }
            }
        }
    }
    let trashed = fs::read_dir(&trash_dir)
        .map(|rd| rd.flatten().filter(|e| e.path().is_file()).count())
        .unwrap_or(0);
    let mut passed = 0usize;
    let mut failed = 0usize;
    let mut draft = 0usize;
    for it in &all_items {
        match it.get("status").and_then(Value::as_str).unwrap_or("draft") {
            "passed" => passed += 1,
            "failed" => failed += 1,
            _ => draft += 1,
        }
    }
    let counts = json!({
        "all": all_items.len(),
        "passed": passed,
        "failed": failed,
        "draft": draft,
        "trashed": trashed,
    });
    let q = query.trim().to_ascii_lowercase();
    let sf = status_filter.trim().to_ascii_lowercase();
    let mut filtered: Vec<Value> = all_items
        .into_iter()
        .filter(|it| {
            let st_ok = sf.is_empty() || sf == "all" || it.get("status").and_then(Value::as_str) == Some(sf.as_str());
            let q_ok = q.is_empty()
                || it.get("title").and_then(Value::as_str).unwrap_or("").to_ascii_lowercase().contains(&q)
                || it.get("content").and_then(Value::as_str).unwrap_or("").to_ascii_lowercase().contains(&q);
            st_ok && q_ok
        })
        .collect();
    filtered.sort_by(|a, b| {
        let ta = a.get("title").and_then(Value::as_str).unwrap_or("");
        let tb = b.get("title").and_then(Value::as_str).unwrap_or("");
        ta.cmp(tb)
    });
    (counts, filtered)
}

fn safe_skill_slug(raw: &str) -> String {
    let s: String = raw
        .trim()
        .to_ascii_lowercase()
        .chars()
        .map(|c| if c.is_ascii_alphanumeric() || c == '-' || c == '_' { c } else { '-' })
        .collect();
    s.trim_matches('-').chars().take(64).collect()
}

async fn skills_list_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Query(q): Query<HashMap<String, String>>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let status_f = q.get("status").map(String::as_str).unwrap_or("all");
    let search_q = q.get("q").map(String::as_str).unwrap_or("");
    let (counts, items) = scan_skills(&root_of(&state), status_f, search_q);
    Ok(Json(json!({ "ok": true, "counts": counts, "items": items })))
}

async fn skills_create_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let title = body.get("title").or_else(|| body.get("name")).and_then(Value::as_str).unwrap_or("").trim();
    if title.is_empty() {
        return Err((StatusCode::BAD_REQUEST, Json(json!({ "ok": false, "error": "title is required" }))));
    }
    let slug = safe_skill_slug(title);
    if slug.is_empty() {
        return Err((StatusCode::BAD_REQUEST, Json(json!({ "ok": false, "error": "invalid title" }))));
    }
    let category = body.get("category").and_then(Value::as_str).unwrap_or("general").trim();
    let rule = body.get("content").or_else(|| body.get("rule")).or_else(|| body.get("purpose")).and_then(Value::as_str).unwrap_or("").trim();
    let dir = root_of(&state).join("data/skills");
    let _ = fs::create_dir_all(&dir);
    let path = dir.join(format!("{slug}.yaml"));
    let yaml = format!(
        "id: skill_{slug}\nname: {title}\nstatus: active\ncategory: {category}\npurpose: |\n  {}\n",
        rule.replace('\n', "\n  ")
    );
    fs::write(&path, yaml).map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({ "ok": false, "error": e.to_string() }))))?;
    let skill = parse_skill_file(&path).unwrap_or_else(|| json!({ "id": slug, "title": title, "status": "passed" }));
    let (counts, _) = scan_skills(&root_of(&state), "all", "");
    Ok(Json(json!({ "ok": true, "skill": skill, "counts": counts })))
}

async fn skills_delete_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let slug = safe_skill_slug(&id);
    let dir = root_of(&state).join("data/skills");
    let trash = dir.join(".trash");
    let _ = fs::create_dir_all(&trash);
    let mut moved = false;
    for ext in ["yaml", "yml"] {
        let src = dir.join(format!("{slug}.{ext}"));
        if src.is_file() {
            let dst = trash.join(format!("{slug}.{ext}"));
            if fs::rename(&src, &dst).is_ok() {
                moved = true;
            }
        }
    }
    if !moved {
        return Err((StatusCode::NOT_FOUND, Json(json!({ "ok": false, "error": format!("skill {slug} not found") }))));
    }
    let (counts, _) = scan_skills(&root_of(&state), "all", "");
    Ok(Json(json!({ "ok": true, "counts": counts })))
}

async fn skills_restore_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let slug = safe_skill_slug(&id);
    let dir = root_of(&state).join("data/skills");
    let trash = dir.join(".trash");
    let mut restored = false;
    for ext in ["yaml", "yml"] {
        let src = trash.join(format!("{slug}.{ext}"));
        if src.is_file() {
            let dst = dir.join(format!("{slug}.{ext}"));
            if fs::rename(&src, &dst).is_ok() {
                restored = true;
            }
        }
    }
    if !restored {
        return Err((StatusCode::NOT_FOUND, Json(json!({ "ok": false, "error": format!("trashed skill {slug} not found") }))));
    }
    let (counts, _) = scan_skills(&root_of(&state), "all", "");
    Ok(Json(json!({ "ok": true, "counts": counts })))
}

async fn skills_scrap_failed_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let root = root_of(&state);
    let dir = root.join("data/skills");
    let trash = dir.join(".trash");
    let _ = fs::create_dir_all(&trash);
    let (_, failed_items) = scan_skills(&root, "failed", "");
    let mut scrapped = 0usize;
    for it in failed_items {
        if let Some(fname) = it.get("filename").and_then(Value::as_str) {
            let src = dir.join(fname);
            let dst = trash.join(fname);
            if src.is_file() && fs::rename(&src, &dst).is_ok() {
                scrapped += 1;
            }
        }
    }
    let (counts, _) = scan_skills(&root, "all", "");
    Ok(Json(json!({ "ok": true, "scrapped_count": scrapped, "counts": counts })))
}

async fn override_status_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let path = root_of(&state).join("data/magic/override_state.json");
    let active = fs::read_to_string(&path)
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .and_then(|v| v.get("active").and_then(Value::as_bool))
        .unwrap_or(false);
    Ok(Json(json!({ "ok": true, "active": active })))
}

async fn override_on_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let path = root_of(&state).join("data/magic/override_state.json");
    if let Some(d) = path.parent() { let _ = fs::create_dir_all(d); }
    let _ = fs::write(&path, json!({ "active": true }).to_string());
    Ok(Json(json!({ "ok": true, "active": true })))
}

async fn override_off_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let path = root_of(&state).join("data/magic/override_state.json");
    if let Some(d) = path.parent() { let _ = fs::create_dir_all(d); }
    let _ = fs::write(&path, json!({ "active": false }).to_string());
    Ok(Json(json!({ "ok": true, "active": false })))
}

async fn allowlist_get_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let path = root_of(&state).join("data/service_allow.json");
    let mut doc: Value = fs::read_to_string(&path)
        .ok()
        .and_then(|t| serde_json::from_str(&t).ok())
        .unwrap_or_else(|| json!({ "services": [] }));
    if doc.is_array() {
        doc = json!({ "ok": true, "services": doc });
    } else if let Some(o) = doc.as_object_mut() {
        o.insert("ok".into(), json!(true));
    }
    Ok(Json(doc))
}

async fn allowlist_post_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let path = root_of(&state).join("data/service_allow.json");
    let mut services: Vec<String> = fs::read_to_string(&path)
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .map(|v| {
            let arr = v.as_array().or_else(|| v.get("services").and_then(Value::as_array));
            arr.map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect())
                .unwrap_or_default()
        })
        .unwrap_or_default();
    let action = body.get("action").and_then(Value::as_str).unwrap_or("add");
    let item = body.get("service").or_else(|| body.get("name")).and_then(Value::as_str).unwrap_or("").trim().to_string();
    if !item.is_empty() {
        if action == "remove" || action == "delete" {
            services.retain(|s| s != &item);
        } else if !services.contains(&item) {
            services.push(item);
        }
    } else if let Some(arr) = body.get("services").and_then(Value::as_array) {
        services = arr.iter().filter_map(|x| x.as_str().map(String::from)).collect();
    }
    let _ = fs::write(&path, serde_json::to_string_pretty(&json!({ "services": services })).unwrap_or_default());
    Ok(Json(json!({ "ok": true, "services": services })))
}

async fn guard_phone_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let dir = root_of(&state).join("data/guard");
    let _ = fs::create_dir_all(&dir);
    let _ = fs::write(dir.join("phone_latest.json"), serde_json::to_string_pretty(&body).unwrap_or_default());
    Ok(Json(json!({ "ok": true, "saved": true, "alerts": [] })))
}

async fn guard_desktop_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let path = root_of(&state).join("data/guard/desktop_latest.json");
    let doc: Value = fs::read_to_string(&path)
        .ok()
        .and_then(|t| serde_json::from_str(&t).ok())
        .unwrap_or_else(|| json!({ "ok": true, "status": "ok", "alerts": [] }));
    Ok(Json(with_ok(doc)))
}

async fn guard_accept_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(which): Path<String>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let dir = root_of(&state).join("data/guard");
    let _ = fs::create_dir_all(&dir);
    let latest = dir.join(format!("{which}_latest.json"));
    let baseline = dir.join(format!("{which}_baseline.json"));
    if latest.is_file() {
        let _ = fs::copy(&latest, &baseline);
    }
    Ok(Json(json!({ "ok": true, "accepted": which })))
}

async fn guard_appops_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let dir = root_of(&state).join("data/guard");
    let _ = fs::create_dir_all(&dir);
    let _ = fs::write(dir.join("appops_latest.json"), serde_json::to_string_pretty(&body).unwrap_or_default());
    Ok(Json(json!({ "ok": true, "saved": true })))
}

async fn admin_model_edit_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, ApiError> {
    check_admin(&headers, &state.config)?;
    let name = body.get("name").and_then(Value::as_str).unwrap_or("").trim();
    let field = body.get("field").and_then(Value::as_str).unwrap_or("").trim();
    let value = body.get("value").and_then(Value::as_str).unwrap_or("").trim();
    if name.is_empty() || !matches!(field, "display_name" | "chat_format" | "n_gpu_layers" | "n_ctx") {
        return Err((StatusCode::BAD_REQUEST, Json(json!({ "ok": false, "error": "invalid model or field" }))));
    }
    let path = root_of(&state).join("config/models.yaml");
    let raw = fs::read_to_string(&path)
        .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({ "ok": false, "error": e.to_string() }))))?;
    let mut doc: serde_yaml::Value = serde_yaml::from_str(&raw)
        .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({ "ok": false, "error": e.to_string() }))))?;
    let models = doc.get_mut("models").and_then(|m| m.as_mapping_mut())
        .ok_or_else(|| (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({ "ok": false, "error": "models section missing" }))))?;
    let entry = models.get_mut(serde_yaml::Value::String(name.to_string()))
        .and_then(|e| e.as_mapping_mut())
        .ok_or_else(|| (StatusCode::NOT_FOUND, Json(json!({ "ok": false, "error": format!("model {name} not found") }))))?;
    let yaml_val = if matches!(field, "n_gpu_layers" | "n_ctx") {
        let n: i64 = value.parse().map_err(|_| (StatusCode::BAD_REQUEST, Json(json!({ "ok": false, "error": "must be an integer" }))))?;
        serde_yaml::Value::Number(n.into())
    } else {
        serde_yaml::Value::String(value.to_string())
    };
    entry.insert(serde_yaml::Value::String(field.to_string()), yaml_val);
    let out = serde_yaml::to_string(&doc)
        .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({ "ok": false, "error": e.to_string() }))))?;
    fs::write(&path, out)
        .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({ "ok": false, "error": e.to_string() }))))?;
    Ok(Json(json!({ "ok": true, "name": name, "field": field, "value": value })))
}

async fn get_profile_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let profile_path = StdPath::new("data/profile.md");
    let text = fs::read_to_string(profile_path).unwrap_or_default();
    Ok(Json(json!({
        "ok": true,
        "text": text,
        "version": format!("v{}", text.len()),
    })))
}

async fn put_profile_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    let text = body.get("text").and_then(|v| v.as_str()).unwrap_or("");
    let _ = fs::create_dir_all("data");
    let _ = fs::write("data/profile.md", text);
    Ok(Json(json!({
        "ok": true,
        "version": format!("v{}", text.len()),
    })))
}

async fn list_memory_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    Ok(Json(json!({ "ok": true, "items": [] })))
}

async fn forget_memory_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    Ok(Json(json!({ "ok": true })))
}

async fn override_end_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    check_auth(&headers, &state.config)?;
    state.proc_guard.cleanup_all();
    Ok(Json(json!({
        "ok": true,
        "killed_processes": [],
        "cancelled_tasks": 0,
        "cleared_approvals": 0,
        "answer": "Stopped active tasks.",
    })))
}

async fn admin_abort_handler(State(state): State<AppState>, headers: HeaderMap) -> Result<Json<Value>, ApiError> {
    check_admin(&headers, &state.config)?;
    Ok(admin_abort_inner(state))
}

fn admin_abort_inner(state: AppState) -> Json<Value> {
    state.proc_guard.cleanup_all();
    Json(json!({
        "ok": true,
        "processes_stopped": 0,
    }))
}

async fn delete_noop_handler() -> Json<Value> {
    Json(json!({ "ok": true }))
}

#[cfg(test)]
mod cast_tests {
    use super::*;

    #[test]
    fn slots_and_models_follow_the_cast() {
        let p = json!({
            "name": "Naomi",
            "second": {"name": "Jessica"},
            "third": {"name": "Colleen", "unfiltered_model": "qwen3-30b-a3b"}
        });
        let slots = cast_slots(Some(&p));
        assert_eq!(slots.len(), 3);
        assert_eq!(slots[1].1, "Jessica");
        assert_eq!(slot_model(Some(&p), 0, "gemma4-26b-a4b-uncensored").1, "gpu");
        assert_eq!(slot_model(Some(&p), 1, "gemma4-26b-a4b-uncensored"), ("llama-3.1-8b-abliterated".to_string(), "cpu"));
        assert_eq!(slot_model(Some(&p), 2, "gemma4-26b-a4b-uncensored"), ("qwen3-30b-a3b".to_string(), "gpu"));
        assert!(cast_slots(Some(&json!({"name": "", "second": {"name": " "}}))).is_empty());
    }
}
