use serde::{Deserialize, Serialize};
use std::env;
use std::fs;
use std::path::Path;

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
pub struct ModelEntry {
    pub name: String,
    #[serde(rename = "type")]
    pub kind: String,
    pub display_name: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model_path: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub mmproj_path: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub mmproj_offload: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub chat_format: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub n_gpu_layers: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub n_ctx: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub kv_cache_type: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub footprint_mb: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub n_threads: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub api_key_env: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub flash_attn: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub use_mmap: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub use_mlock: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub jinja: Option<bool>,
    /// `native` (default) or `prompt` (schema injected into the system prompt).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tool_calling: Option<String>,
    /// Tensor-name regexes kept in host RAM (`llama-server -ot PATTERN=CPU`).
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub cpu_tensor_patterns: Vec<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub temperature: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub top_p: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub top_k: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub repeat_penalty: Option<f64>,
}

impl ModelEntry {
    /// Summary shape returned by `GET /status` (`magic_core/status.py` + `ModelSettingsActivity.kt`).
    pub fn to_status_summary(&self) -> serde_json::Value {
        let mut obj = serde_json::Map::new();
        obj.insert("name".to_string(), serde_json::json!(self.name));
        obj.insert("type".to_string(), serde_json::json!(self.kind));
        let disp = if self.display_name.is_empty() {
            &self.name
        } else {
            &self.display_name
        };
        obj.insert("display_name".to_string(), serde_json::json!(disp));
        if let Some(ref cf) = self.chat_format {
            obj.insert("chat_format".to_string(), serde_json::json!(cf));
        }
        if let Some(ngl) = self.n_gpu_layers {
            obj.insert("n_gpu_layers".to_string(), serde_json::json!(ngl));
        }
        if let Some(nctx) = self.n_ctx {
            obj.insert("n_ctx".to_string(), serde_json::json!(nctx));
        }
        if let Some(ref kv) = self.kv_cache_type {
            obj.insert("kv_cache_type".to_string(), serde_json::json!(kv));
        }
        serde_json::Value::Object(obj)
    }
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
pub struct ModelsManifest {
    pub models: Vec<ModelEntry>,
    pub primary_model: Option<String>,
    pub fallback_models: Vec<String>,
    pub system_prompt: Option<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Config {
    pub host: String,
    pub port: u16,
    pub llama_server_url: String,
    pub primary_model: String,
    pub fallback_models: Vec<String>,
    pub models: Vec<ModelEntry>,
    pub db_path: String,
    pub models_yaml_path: String,
    pub repo_root: String,
    pub builds_dir: String,
    pub auth_token: Option<String>,
    pub admin_token: Option<String>,
    pub system_prompt: String,
    pub keepalive_secs: u64,
    pub ring_buffer_cap: usize,
    pub manage_inference: bool,
    /// `native` (Rust backends + llama-server) or `python` (legacy :8080 worker).
    pub inference_mode: String,
    /// Explicit `llama-server` binary; otherwise `$PATH` and known build dirs.
    pub llama_server_bin: Option<String>,
    /// First localhost port for per-model llama-server processes.
    pub native_base_port: u16,
}

impl Default for Config {
    fn default() -> Self {
        Self {
            host: "0.0.0.0".to_string(),
            port: 8081,
            llama_server_url: "http://127.0.0.1:8080".to_string(),
            primary_model: "gemma4-26b-a4b".to_string(),
            fallback_models: vec!["gemini".to_string()],
            models: default_four_model_roster(),
            db_path: "data/magicd.sqlite3".to_string(),
            models_yaml_path: "config/models.yaml".to_string(),
            repo_root: ".".to_string(),
            builds_dir: default_builds_dir(),
            auth_token: None,
            admin_token: None,
            system_prompt: "Your name is Magic. Write complete, runnable code and answer directly."
                .to_string(),
            keepalive_secs: 10,
            ring_buffer_cap: 512,
            manage_inference: false,
            inference_mode: "native".to_string(),
            llama_server_bin: None,
            native_base_port: 8180,
        }
    }
}

fn default_builds_dir() -> String {
    if let Ok(home) = env::var("HOME") {
        if !home.trim().is_empty() {
            return format!("{}/Downloads", home.trim_end_matches('/'));
        }
    }
    "/tmp".to_string()
}

pub fn default_four_model_roster() -> Vec<ModelEntry> {
    vec![
        ModelEntry {
            name: "gemma4-26b-a4b".to_string(),
            kind: "local_gguf".to_string(),
            display_name: "Gemma 4 26B-A4B MoE (QAT UD-Q4_K_XL)".to_string(),
            chat_format: Some("gemma4".to_string()),
            n_gpu_layers: Some(-1),
            n_ctx: Some(16384),
            kv_cache_type: Some("q8_0".to_string()),
            footprint_mb: Some(5800),
            ..ModelEntry::default()
        },
        ModelEntry {
            name: "gemma4-26b-a4b-uncensored".to_string(),
            kind: "local_gguf".to_string(),
            display_name: "Gemma 4 26B-A4B Uncensored (HauhauCS QAT Balanced Q4_K_M)".to_string(),
            chat_format: Some("gemma4".to_string()),
            n_gpu_layers: Some(-1),
            n_ctx: Some(16384),
            kv_cache_type: Some("q8_0".to_string()),
            footprint_mb: Some(6200),
            ..ModelEntry::default()
        },
        ModelEntry {
            name: "llama-3.1-8b-abliterated".to_string(),
            kind: "local_cpu".to_string(),
            display_name: "Llama-3.1-8B (abliterated, CPU)".to_string(),
            chat_format: Some("llama-3".to_string()),
            n_ctx: Some(16384),
            kv_cache_type: Some("q8_0".to_string()),
            footprint_mb: Some(5800),
            n_threads: Some(4),
            ..ModelEntry::default()
        },
        ModelEntry {
            name: "gemini".to_string(),
            kind: "gemini".to_string(),
            display_name: "Gemini".to_string(),
            model_id: Some("gemini-2.5-flash".to_string()),
            api_key_env: Some("GEMINI_API_KEY".to_string()),
            ..ModelEntry::default()
        },
    ]
}

fn parse_yaml_bool(v: &str) -> Option<bool> {
    match v.trim().to_ascii_lowercase().as_str() {
        "true" | "yes" | "on" | "1" => Some(true),
        "false" | "no" | "off" | "0" => Some(false),
        _ => None,
    }
}

fn unquote_yaml_scalar(raw: &str) -> String {
    let mut s = raw.trim();
    if !(s.starts_with('"') || s.starts_with('\'')) {
        if let Some(idx) = s.find(" #") {
            s = s[..idx].trim();
        } else if let Some(idx) = s.find("\t#") {
            s = s[..idx].trim();
        }
    }
    if (s.starts_with('"') && s.ends_with('"') && s.len() >= 2)
        || (s.starts_with('\'') && s.ends_with('\'') && s.len() >= 2)
    {
        return s[1..s.len() - 1].to_string();
    }
    s.to_string()
}

/// Lightweight dependency-free parser for `config/models.yaml` (`models:` + `persona:`).
pub fn parse_models_yaml(text: &str) -> ModelsManifest {
    let mut manifest = ModelsManifest::default();
    let mut section = "";
    let mut current: Option<ModelEntry> = None;
    let mut list_key: Option<String> = None;
    let mut in_system_prompt = false;
    let mut sys_prompt_indent: usize = 0;
    let mut sys_lines: Vec<String> = Vec::new();

    for line in text.lines() {
        let indent = line.chars().take_while(|c| *c == ' ').count();
        let trimmed = line.trim();

        if in_system_prompt {
            if trimmed.is_empty() {
                sys_lines.push(String::new());
                continue;
            }
            if indent >= sys_prompt_indent && sys_prompt_indent > 0 {
                sys_lines.push(line[sys_prompt_indent..].to_string());
                continue;
            } else if indent > 2 && sys_prompt_indent == 0 {
                sys_prompt_indent = indent;
                sys_lines.push(line[sys_prompt_indent..].to_string());
                continue;
            } else {
                manifest.system_prompt = Some(sys_lines.join("\n").trim().to_string());
                sys_lines.clear();
                in_system_prompt = false;
            }
        }

        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }

        if indent == 0 {
            if let Some(m) = current.take() {
                if !m.name.is_empty() {
                    manifest.models.push(m);
                }
            }
            if trimmed == "models:" {
                section = "models";
            } else if trimmed == "persona:" {
                section = "persona";
            } else {
                section = "other";
            }
            continue;
        }

        if section == "models" {
            if indent >= 6 && list_key.is_some() {
                if let Some(item) = trimmed.strip_prefix("- ") {
                    if let (Some(entry), Some("cpu_tensor_patterns")) = (current.as_mut(), list_key.as_deref()) {
                        let v = unquote_yaml_scalar(item);
                        if !v.is_empty() {
                            entry.cpu_tensor_patterns.push(v);
                        }
                    }
                    continue;
                }
            }
            if indent <= 4 {
                list_key = None;
            }
            if let Some(rest) = trimmed.strip_prefix("- name:") {
                if let Some(m) = current.take() {
                    if !m.name.is_empty() {
                        manifest.models.push(m);
                    }
                }
                let name = unquote_yaml_scalar(rest);
                current = Some(ModelEntry {
                    display_name: name.clone(),
                    name,
                    ..ModelEntry::default()
                });
                continue;
            }
            if indent == 4 {
                if let Some(ref mut entry) = current {
                    if let Some((k, v)) = trimmed.split_once(':') {
                        let key = k.trim();
                        let val = unquote_yaml_scalar(v);
                        match key {
                            "type" => entry.kind = val,
                            "display_name" => entry.display_name = val,
                            "model_path" => entry.model_path = Some(val),
                            "mmproj_path" => entry.mmproj_path = Some(val),
                            "mmproj_offload" => entry.mmproj_offload = val.parse::<bool>().ok(),
                            "chat_format" => entry.chat_format = Some(val),
                            "n_gpu_layers" => entry.n_gpu_layers = val.parse::<i64>().ok(),
                            "n_ctx" => entry.n_ctx = val.parse::<u64>().ok(),
                            "kv_cache_type" => entry.kv_cache_type = Some(val),
                            "footprint_mb" => entry.footprint_mb = val.parse::<u64>().ok(),
                            "n_threads" => entry.n_threads = val.parse::<u32>().ok(),
                            "model_id" => entry.model_id = Some(val),
                            "api_key_env" => entry.api_key_env = Some(val),
                            "flash_attn" => entry.flash_attn = parse_yaml_bool(&val),
                            "use_mmap" => entry.use_mmap = parse_yaml_bool(&val),
                            "use_mlock" => entry.use_mlock = parse_yaml_bool(&val),
                            "jinja" => entry.jinja = parse_yaml_bool(&val),
                            "tool_calling" => entry.tool_calling = Some(val),
                            "temperature" => entry.temperature = val.parse::<f64>().ok(),
                            "top_p" => entry.top_p = val.parse::<f64>().ok(),
                            "top_k" => entry.top_k = val.parse::<i64>().ok(),
                            "repeat_penalty" => entry.repeat_penalty = val.parse::<f64>().ok(),
                            "cpu_tensor_patterns" => {
                                if val.is_empty() {
                                    list_key = Some(key.to_string());
                                } else {
                                    entry.cpu_tensor_patterns = val
                                        .trim_start_matches('[')
                                        .trim_end_matches(']')
                                        .split(',')
                                        .map(unquote_yaml_scalar)
                                        .filter(|p| !p.is_empty())
                                        .collect();
                                }
                            }
                            _ => {}
                        }
                    }
                }
            }
        } else if section == "persona" && indent == 2 {
            if let Some((k, v)) = trimmed.split_once(':') {
                let key = k.trim();
                let val_raw = v.trim();
                match key {
                    "primary_model" => {
                        let pm = unquote_yaml_scalar(val_raw);
                        if !pm.is_empty() {
                            manifest.primary_model = Some(pm);
                        }
                    }
                    "fallback_models" => {
                        let inner = val_raw.trim_start_matches('[').trim_end_matches(']');
                        manifest.fallback_models = inner
                            .split(',')
                            .map(unquote_yaml_scalar)
                            .filter(|s| !s.is_empty())
                            .collect();
                    }
                    "system_prompt" => {
                        if val_raw.starts_with('|') || val_raw.starts_with('>') {
                            in_system_prompt = true;
                            sys_prompt_indent = 0;
                            sys_lines.clear();
                        } else {
                            let sp = unquote_yaml_scalar(val_raw);
                            if !sp.is_empty() {
                                manifest.system_prompt = Some(sp);
                            }
                        }
                    }
                    _ => {}
                }
            }
        }
    }

    if in_system_prompt && !sys_lines.is_empty() {
        manifest.system_prompt = Some(sys_lines.join("\n").trim().to_string());
    }
    if let Some(m) = current.take() {
        if !m.name.is_empty() {
            manifest.models.push(m);
        }
    }

    manifest
}

impl Config {
    pub fn from_env() -> Self {
        Self::from_env_and_args(env::args().skip(1))
    }

    pub fn load_models_from_disk(&mut self) {
        let p = Path::new(&self.models_yaml_path);
        let Ok(raw) = fs::read_to_string(p) else {
            return;
        };
        let manifest = parse_models_yaml(&raw);
        if !manifest.models.is_empty() {
            self.models = manifest.models;
        }
        if let Some(pm) = manifest.primary_model {
            self.primary_model = pm;
        }
        if !manifest.fallback_models.is_empty() {
            self.fallback_models = manifest.fallback_models;
        }
        if let Some(sp) = manifest.system_prompt {
            if !sp.is_empty() {
                self.system_prompt = sp;
            }
        }
    }

    pub fn from_env_and_args<I, S>(args: I) -> Self
    where
        I: IntoIterator<Item = S>,
        S: AsRef<str>,
    {
        let mut cfg = Self::default();
        let mut explicit_model_override = false;
        let mut explicit_token_override = false;
        let mut disable_auth = env::var("MAGIC_NO_AUTH")
            .map(|v| v == "1" || v.eq_ignore_ascii_case("true"))
            .unwrap_or(false);

        if let Ok(v) = env::var("MAGIC_MODELS_YAML") {
            if !v.trim().is_empty() {
                cfg.models_yaml_path = v.trim().to_string();
            }
        }

        let collected: Vec<String> = args.into_iter().map(|s| s.as_ref().to_string()).collect();
        for idx in 0..collected.len() {
            if collected[idx] == "--models-yaml" && idx + 1 < collected.len() {
                cfg.models_yaml_path = collected[idx + 1].clone();
            } else if let Some(rest) = collected[idx].strip_prefix("--models-yaml=") {
                cfg.models_yaml_path = rest.to_string();
            }
        }

        cfg.load_models_from_disk();

        if let Ok(v) = env::var("MAGIC_HOST") {
            if !v.trim().is_empty() {
                cfg.host = v.trim().to_string();
            }
        }
        if let Ok(v) = env::var("MAGIC_PORT") {
            if let Ok(p) = v.trim().parse::<u16>() {
                cfg.port = p;
            }
        }
        if let Ok(v) = env::var("MAGIC_LLAMA_URL") {
            if !v.trim().is_empty() {
                cfg.llama_server_url = v.trim().trim_end_matches('/').to_string();
            }
        }
        if let Ok(v) = env::var("MAGIC_PRIMARY_MODEL") {
            if !v.trim().is_empty() {
                cfg.primary_model = v.trim().to_string();
                explicit_model_override = true;
            }
        }
        if let Ok(v) = env::var("MAGIC_DB_PATH") {
            if !v.trim().is_empty() {
                cfg.db_path = v.trim().to_string();
            }
        }
        if let Ok(v) = env::var("MAGIC_BUILDS_DIR") {
            if !v.trim().is_empty() {
                cfg.builds_dir = v.trim().to_string();
            }
        }
        if let Ok(v) = env::var("MAGIC_REPO_ROOT") {
            if !v.trim().is_empty() {
                cfg.repo_root = v.trim().to_string();
            }
        }
        if let Ok(v) = env::var("MAGIC_TOKEN") {
            let trimmed = v.trim().to_string();
            if !trimmed.is_empty() {
                cfg.auth_token = Some(trimmed);
                explicit_token_override = true;
            }
        }
        if let Ok(v) = env::var("MAGIC_ADMIN_TOKEN") {
            let trimmed = v.trim().to_string();
            if !trimmed.is_empty() {
                cfg.admin_token = Some(trimmed);
            }
        }
        if let Ok(v) = env::var("MAGIC_SYSTEM_PROMPT") {
            if !v.trim().is_empty() {
                cfg.system_prompt = v;
            }
        }
        if let Ok(v) = env::var("MAGIC_SSE_KEEPALIVE_SECS") {
            if let Ok(secs) = v.trim().parse::<u64>() {
                if secs > 0 {
                    cfg.keepalive_secs = secs;
                }
            }
        }
        if let Ok(v) = env::var("MAGICD_INFERENCE") {
            let v = v.trim().to_ascii_lowercase();
            if v == "native" || v == "python" {
                cfg.inference_mode = v;
            }
        }
        if let Ok(v) = env::var("MAGICD_LLAMA_SERVER") {
            if !v.trim().is_empty() {
                cfg.llama_server_bin = Some(v.trim().to_string());
            }
        }
        if let Ok(v) = env::var("MAGICD_NATIVE_PORT_BASE") {
            if let Ok(p) = v.trim().parse::<u16>() {
                cfg.native_base_port = p;
            }
        }
        if let Ok(v) = env::var("MAGIC_MANAGE_INFERENCE") {
            if v == "1" || v.eq_ignore_ascii_case("true") {
                cfg.manage_inference = true;
            }
        }

        let mut i = 0;
        while i < collected.len() {
            let arg = collected[i].as_str();
            if arg == "--port" && i + 1 < collected.len() {
                if let Ok(p) = collected[i + 1].parse::<u16>() {
                    cfg.port = p;
                }
                i += 2;
                continue;
            }
            if let Some(rest) = arg.strip_prefix("--port=") {
                if let Ok(p) = rest.parse::<u16>() {
                    cfg.port = p;
                }
                i += 1;
                continue;
            }
            if arg == "--host" && i + 1 < collected.len() {
                cfg.host = collected[i + 1].clone();
                i += 2;
                continue;
            }
            if let Some(rest) = arg.strip_prefix("--host=") {
                cfg.host = rest.to_string();
                i += 1;
                continue;
            }
            if arg == "--llama-url" && i + 1 < collected.len() {
                cfg.llama_server_url = collected[i + 1].trim_end_matches('/').to_string();
                i += 2;
                continue;
            }
            if let Some(rest) = arg.strip_prefix("--llama-url=") {
                cfg.llama_server_url = rest.trim_end_matches('/').to_string();
                i += 1;
                continue;
            }
            if arg == "--db-path" && i + 1 < collected.len() {
                cfg.db_path = collected[i + 1].clone();
                i += 2;
                continue;
            }
            if let Some(rest) = arg.strip_prefix("--db-path=") {
                cfg.db_path = rest.to_string();
                i += 1;
                continue;
            }
            if arg == "--model" && i + 1 < collected.len() {
                cfg.primary_model = collected[i + 1].clone();
                explicit_model_override = true;
                i += 2;
                continue;
            }
            if let Some(rest) = arg.strip_prefix("--model=") {
                cfg.primary_model = rest.to_string();
                explicit_model_override = true;
                i += 1;
                continue;
            }
            if arg == "--token" && i + 1 < collected.len() {
                let tok = collected[i + 1].trim().to_string();
                cfg.auth_token = if tok.is_empty() { None } else { Some(tok) };
                explicit_token_override = true;
                i += 2;
                continue;
            }
            if let Some(rest) = arg.strip_prefix("--token=") {
                let tok = rest.trim().to_string();
                cfg.auth_token = if tok.is_empty() { None } else { Some(tok) };
                explicit_token_override = true;
                i += 1;
                continue;
            }
            if arg == "--no-auth" {
                disable_auth = true;
                cfg.auth_token = None;
                i += 1;
                continue;
            }
            if arg == "--manage-inference" {
                cfg.manage_inference = true;
                i += 1;
                continue;
            }
            if arg == "--inference" && i + 1 < collected.len() {
                let v = collected[i + 1].trim().to_ascii_lowercase();
                if v == "native" || v == "python" {
                    cfg.inference_mode = v;
                }
                i += 2;
                continue;
            }
            if arg == "--llama-server-bin" && i + 1 < collected.len() {
                cfg.llama_server_bin = Some(collected[i + 1].clone());
                i += 2;
                continue;
            }
            if arg == "--repo-root" && i + 1 < collected.len() {
                cfg.repo_root = collected[i + 1].clone();
                i += 2;
                continue;
            }
            if let Some(rest) = arg.strip_prefix("--repo-root=") {
                cfg.repo_root = rest.to_string();
                i += 1;
                continue;
            }
            if arg == "--keepalive-secs" && i + 1 < collected.len() {
                if let Ok(secs) = collected[i + 1].parse::<u64>() {
                    if secs > 0 {
                        cfg.keepalive_secs = secs;
                    }
                }
                i += 2;
                continue;
            }
            i += 1;
        }

        let _ = explicit_model_override;

        // Auto-load persistent pairing token from `data/server_token.txt` (and `data/admin_token.txt`)
        // so existing paired Android clients connect seamlessly on cutover.
        if !disable_auth && !explicit_token_override {
            if let Ok(raw_tok) = fs::read_to_string("data/server_token.txt") {
                let tok = raw_tok.trim().to_string();
                if !tok.is_empty() {
                    cfg.auth_token = Some(tok);
                }
            }
        }
        if cfg.admin_token.is_none() {
            if let Ok(raw_adm) = fs::read_to_string("data/admin_token.txt") {
                let adm = raw_adm.trim().to_string();
                if !adm.is_empty() {
                    cfg.admin_token = Some(adm);
                }
            }
        }

        // Register the opt-in Venice coding head when a key exists.
        let root = Path::new(&cfg.repo_root);
        if crate::providers::configured(root) {
            cfg.models.push(ModelEntry {
                name: crate::providers::HEAD.into(),
                kind: "api_cloud".into(),
                display_name: "Venice AI coder (cloud)".into(),
                model_id: Some(crate::providers::model(root)),
                ..ModelEntry::default()
            });
        }

        cfg
    }

    pub fn bind_addr(&self) -> String {
        format!("{}:{}", self.host, self.port)
    }
}
