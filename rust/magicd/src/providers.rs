//! Venice AI credential vault + coding-assist config (port of
//! magic_core/provider_keys.py and cloud_assist.py). Keys are stored at
//! data/magic/provider_keys.json (0600) and never returned unmasked.

use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{json, Value};

pub const VAULT_REL: &str = "data/magic/provider_keys.json";
pub const DEFAULT_MODEL: &str = "deepseek-v4-1-flash-1017-uncensored";
pub const BASE_URL: &str = "https://api.venice.ai/api/v1";
pub const ENV_VAR: &str = "VENICE_API_KEY";
pub const HEAD: &str = "venice-coder";

static LOCK: Mutex<()> = Mutex::new(());

pub const MODES: [&str; 3] = ["off", "assist", "review_only"];
pub const PROVIDER_CHOICES: [&str; 2] = ["auto", "venice"];
pub const CONFIG_KEY: &str = "cloud_coding_config";

fn vault(root: &Path) -> PathBuf {
    root.join(VAULT_REL)
}

fn load_vault(root: &Path) -> Value {
    std::fs::read_to_string(vault(root))
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .filter(|v| v.get("providers").map(Value::is_object).unwrap_or(false))
        .unwrap_or_else(|| json!({ "providers": {} }))
}

fn write_vault(root: &Path, data: &Value) -> Result<(), String> {
    let path = vault(root);
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir).map_err(|e| e.to_string())?;
    }
    let tmp = path.with_extension(format!("tmp-{}", now_ms()));
    std::fs::write(&tmp, serde_json::to_string_pretty(data).unwrap_or_default())
        .map_err(|e| e.to_string())?;
    std::fs::set_permissions(&tmp, std::fs::Permissions::from_mode(0o600)).ok();
    std::fs::rename(&tmp, &path).map_err(|e| e.to_string())?;
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600)).ok();
    Ok(())
}

fn now_ms() -> u128 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_millis()).unwrap_or(0)
}

fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

pub fn raw_key(root: &Path) -> String {
    let data = load_vault(root);
    let vault_key = data["providers"]["venice"]["api_key"].as_str().unwrap_or("").trim().to_string();
    if !vault_key.is_empty() {
        return vault_key;
    }
    std::env::var(ENV_VAR).unwrap_or_default().trim().to_string()
}

pub fn model(root: &Path) -> String {
    let data = load_vault(root);
    let m = data["providers"]["venice"]["model"].as_str().unwrap_or("").trim().to_string();
    if m.is_empty() { DEFAULT_MODEL.to_string() } else { m }
}

pub fn configured(root: &Path) -> bool { !raw_key(root).is_empty() }

fn mask(key: &str) -> String {
    if key.is_empty() {
        String::new()
    } else if key.len() < 16 {
        "••••".into()
    } else {
        format!("{}…{}", &key[..4], &key[key.len() - 4..])
    }
}

fn one(root: &Path) -> Value {
    let data = load_vault(root);
    let entry = &data["providers"]["venice"];
    let vault_key = entry["api_key"].as_str().unwrap_or("").trim().to_string();
    let env_key = std::env::var(ENV_VAR).unwrap_or_default();
    let key = if !vault_key.is_empty() { vault_key.clone() } else { env_key.trim().to_string() };
    json!({
        "provider": "venice",
        "label": "Venice AI",
        "configured": !key.is_empty(),
        "source": if !vault_key.is_empty() { "vault" } else if !key.is_empty() { "env" } else { "none" },
        "masked_key": mask(&key),
        "model": if entry["model"].as_str().unwrap_or("").is_empty() { DEFAULT_MODEL } else { entry["model"].as_str().unwrap_or(DEFAULT_MODEL) },
        "default_model": DEFAULT_MODEL,
        "head": HEAD,
        "base_url": BASE_URL,
        "env_var": ENV_VAR,
        "updated": entry.get("updated").cloned().unwrap_or(Value::Null),
    })
}

fn valid_key(k: &str) -> bool {
    let b = k.as_bytes();
    (8..=512).contains(&b.len()) && b.iter().all(|c| (0x21..=0x7e).contains(c))
}

fn valid_model(m: &str) -> bool {
    let b = m.as_bytes();
    (1..=128).contains(&b.len())
        && b[0].is_ascii_alphanumeric()
        && b.iter().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'.' | b'_' | b':' | b'/' | b'-'))
}

pub fn save(root: &Path, api_key: Option<&str>, model_id: Option<&str>) -> Result<(), String> {
    let _g = LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let mut data = load_vault(root);
    let mut entry = data["providers"]["venice"].clone();
    if !entry.is_object() { entry = json!({}); }
    if let Some(k) = api_key.map(str::trim).filter(|k| !k.is_empty()) {
        if !valid_key(k) { return Err("api_key must be 8-512 printable characters with no spaces".into()); }
        entry["api_key"] = json!(k);
    }
    if let Some(m) = model_id.map(str::trim).filter(|m| !m.is_empty()) {
        if !valid_model(m) { return Err("model must be 1-128 chars of letters, digits, . _ : / -".into()); }
        entry["model"] = json!(m);
    }
    if entry.as_object().map(|o| o.is_empty()).unwrap_or(true) {
        return Err("nothing to save: give api_key and/or model".into());
    }
    entry["updated"] = json!(now());
    data["providers"]["venice"] = entry;
    write_vault(root, &data)
}

pub fn clear(root: &Path) -> Result<(), String> {
    let _g = LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let mut data = load_vault(root);
    if let Some(p) = data["providers"].as_object_mut() { p.remove("venice"); }
    write_vault(root, &data)
}

pub fn describe(root: &Path) -> Value { json!({ "venice": one(root) }) }

// ------------------------------------------------------------ coding config

fn config_file(root: &Path) -> PathBuf { root.join("data/magic/cloud_coding_config.json") }

pub fn get_config(root: &Path) -> Value {
    // Prefer the legacy Python SQLite state so saved choices carry over.
    if let Ok(text) = read_sqlite_config(root) {
        if let Ok(v) = serde_json::from_str::<Value>(&text) {
            return validate(v, None);
        }
    }
    if let Ok(text) = std::fs::read_to_string(config_file(root)) {
        if let Ok(v) = serde_json::from_str::<Value>(&text) {
            return validate(v, None);
        }
    }
    default_config()
}

fn default_config() -> Value { json!({ "mode": "off", "provider": "auto", "allow_zoids": false }) }

fn read_sqlite_config(root: &Path) -> Result<String, ()> {
    let db = root.join("data/magic/magic_state.db");
    if !db.is_file() { return Err(()); }
    let conn = rusqlite::Connection::open_with_flags(db, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY).map_err(|_| ())?;
    conn.query_row(
        "SELECT value_json FROM controls_state WHERE key = ?1",
        [CONFIG_KEY],
        |r| r.get::<_, String>(0),
    ).map_err(|_| ())
}

fn write_sqlite_config(root: &Path, cfg: &Value) -> Result<(), String> {
    let db = root.join("data/magic/magic_state.db");
    if !db.is_file() { return Err("no state db".into()); }
    let conn = rusqlite::Connection::open(db).map_err(|e| e.to_string())?;
    conn.execute(
        "CREATE TABLE IF NOT EXISTS controls_state (key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at REAL NOT NULL)",
        [],
    ).ok();
    conn.execute(
        "INSERT INTO controls_state(key, value_json, updated_at) VALUES(?1, ?2, ?3)
         ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
        rusqlite::params![CONFIG_KEY, cfg.to_string(), now()],
    ).map_err(|e| e.to_string())?;
    Ok(())
}

fn validate(raw: Value, base: Option<Value>) -> Value {
    let mut cfg = base.unwrap_or_else(default_config);
    let Some(obj) = raw.as_object() else { return cfg };
    if let Some(m) = obj.get("mode").and_then(Value::as_str) {
        let m = m.trim().to_ascii_lowercase();
        if MODES.contains(&m.as_str()) { cfg["mode"] = json!(m); }
    }
    if let Some(p) = obj.get("provider").and_then(Value::as_str) {
        let p = p.trim().to_ascii_lowercase();
        if PROVIDER_CHOICES.contains(&p.as_str()) { cfg["provider"] = json!(p); }
    }
    if let Some(z) = obj.get("allow_zoids").and_then(Value::as_bool) { cfg["allow_zoids"] = json!(z); }
    cfg
}

pub fn set_config(root: &Path, patch: Value) -> Result<Value, String> {
    let cfg = validate(patch, Some(get_config(root)));
    if write_sqlite_config(root, &cfg).is_err() {
        let path = config_file(root);
        if let Some(d) = path.parent() { std::fs::create_dir_all(d).map_err(|e| e.to_string())?; }
        std::fs::write(&path, serde_json::to_string_pretty(&cfg).unwrap_or_default()).map_err(|e| e.to_string())?;
    }
    Ok(cfg)
}

pub fn snapshot(root: &Path) -> Value {
    json!({
        "providers": describe(root),
        "cloud_coding_config": get_config(root),
        "modes": MODES,
        "provider_choices": PROVIDER_CHOICES,
    })
}

pub async fn test_key(root: &Path, override_key: Option<&str>) -> Value {
    let key = override_key.map(str::trim).filter(|k| !k.is_empty()).map(String::from).unwrap_or_else(|| raw_key(root));
    if key.is_empty() {
        return json!({ "provider": "venice", "ok": false, "status_code": null, "latency_ms": null,
                       "balance_usd": null, "detail": "", "error": "no Venice AI key configured" });
    }
    let t0 = Instant::now();
    let client = match reqwest::Client::builder().timeout(Duration::from_secs(10)).build() {
        Ok(c) => c,
        Err(e) => return json!({ "ok": false, "error": e.to_string() }),
    };
    let url = format!("{BASE_URL}/api_keys/rate_limits");
    let resp = client.get(&url).bearer_auth(&key).header("accept", "application/json").send().await;
    let latency = t0.elapsed().as_millis() as f64;
    match resp {
        Err(e) => json!({ "provider": "venice", "ok": false, "status_code": null,
                          "latency_ms": latency, "balance_usd": null, "detail": "",
                          "error": format!("{e}") }),
        Ok(r) => {
            let status = r.status().as_u16();
            let balance = r.headers().get("x-venice-balance-usd")
                .and_then(|v| v.to_str().ok())
                .and_then(|v| v.parse::<f64>().ok());
            let body: Value = r.json().await.unwrap_or(Value::Null);
            let tier = body.get("data").and_then(|d| d.get("apiTier")).and_then(|t| t.get("id")).cloned();
            let ok = (200..300).contains(&status);
            let detail = if ok { "key accepted" } else if status == 401 { "key rejected (401)" }
                else if status == 403 { "key not allowed to read rate limits (403) -- it may be inference-only" }
                else if status == 402 { "key valid but balance exhausted (402)" }
                else { "request rejected" };
            json!({ "provider": "venice", "ok": ok, "status_code": status, "latency_ms": latency,
                    "balance_usd": balance, "detail": detail, "error": null, "tier": tier })
        }
    }
}
