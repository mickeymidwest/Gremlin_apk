//! Remote OpenAI-compatible backend (Gemini fallback), no Python in the loop.

use super::llamacpp::normalize_turn;
use super::toolparse;
use super::{BoxFut, ModelBackend};
use crate::config::ModelEntry;
use crate::llm::{ChatCompletionRequest, LlamaClient, LlmStreamEvent, LlmTurnResult};
use serde_json::{json, Value};
use std::collections::HashSet;
use tokio::sync::mpsc;

pub const GEMINI_OPENAI_BASE: &str = "https://generativelanguage.googleapis.com/v1beta/openai";

pub struct OpenAiRemoteBackend {
    name: String,
    model_id: String,
    base_url: String,
    endpoint_path: String,
    api_key_env: String,
}

impl OpenAiRemoteBackend {
    pub fn gemini(entry: &ModelEntry) -> Self {
        Self {
            name: entry.name.clone(),
            model_id: entry.model_id.clone().unwrap_or_else(|| "gemini-2.5-flash".into()),
            base_url: GEMINI_OPENAI_BASE.into(),
            endpoint_path: "/chat/completions".into(),
            api_key_env: entry.api_key_env.clone().unwrap_or_else(|| "GEMINI_API_KEY".into()),
        }
    }

    pub fn venice(entry: &ModelEntry, key: String) -> Self {
        Self {
            name: entry.name.clone(),
            model_id: entry.model_id.clone().unwrap_or_else(|| "deepseek-v4-1-flash-1017-uncensored".into()),
            base_url: "https://api.venice.ai/api/v1".into(),
            endpoint_path: "/chat/completions".into(),
            api_key_env: key,
        }
    }

    fn client(&self) -> Result<LlamaClient, String> {
        let key = std::env::var(&self.api_key_env).unwrap_or_default();
        if key.trim().is_empty() {
            return Err(format!("{} is not set; {} is unavailable", self.api_key_env, self.name));
        }
        Ok(LlamaClient::openai_compatible(
            self.base_url.clone(),
            self.endpoint_path.clone(),
            Some(key.trim().to_string()),
        ))
    }

    async fn run(
        &self,
        mut req: ChatCompletionRequest,
        stream: bool,
        event_tx: Option<mpsc::UnboundedSender<LlmStreamEvent>>,
    ) -> Result<LlmTurnResult, String> {
        let client = self.client()?;
        toolparse::strip_think_markers(&mut req.messages);
        let has_tools = req.tools.as_ref().is_some_and(|t| !t.is_empty());
        let allowed: HashSet<String> = req
            .tools
            .iter()
            .flatten()
            .map(|t| t.function.name.clone())
            .collect();
        req.model = self.model_id.clone();
        let mut body = serde_json::to_value(&req).map_err(|e| e.to_string())?;
        if let Value::Object(map) = &mut body {
            map.retain(|_, v| !v.is_null());
        }
        let res = if stream {
            client.http_stream_chat(body, &self.name, event_tx).await
        } else {
            client.http_chat(body, &self.name).await
        }?;
        Ok(normalize_turn(res, &self.name, has_tools, &allowed))
    }
}

impl ModelBackend for OpenAiRemoteBackend {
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
        Box::pin(async {})
    }

    fn status(&self) -> Value {
        json!({
            "kind": "openai-remote",
            "model_id": self.model_id,
            "key_present": std::env::var(&self.api_key_env).map(|k| !k.trim().is_empty()).unwrap_or(false),
        })
    }
}
