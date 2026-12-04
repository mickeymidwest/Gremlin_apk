use reqwest::Client;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;
use std::sync::Arc;
use tokio::sync::mpsc;
use tokio_stream::StreamExt;

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub struct ToolDefinition {
    #[serde(rename = "type")]
    pub kind: String,
    pub function: ToolFunctionSchema,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub struct ToolFunctionSchema {
    pub name: String,
    pub description: String,
    pub parameters: Value,
}

impl ToolDefinition {
    pub fn function(name: impl Into<String>, description: impl Into<String>, parameters: Value) -> Self {
        Self {
            kind: "function".to_string(),
            function: ToolFunctionSchema {
                name: name.into(),
                description: description.into(),
                parameters,
            },
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub struct ToolCall {
    pub id: String,
    #[serde(rename = "type", default = "default_function_kind")]
    pub kind: String,
    pub function: ToolCallFunction,
}

fn default_function_kind() -> String {
    "function".to_string()
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub struct ToolCallFunction {
    pub name: String,
    pub arguments: String,
}

impl ToolCall {
    pub fn parsed_arguments(&self) -> Value {
        if self.function.arguments.trim().is_empty() {
            return serde_json::json!({});
        }
        serde_json::from_str::<Value>(&self.function.arguments)
            .unwrap_or_else(|_| serde_json::json!({}))
    }
}

/// OpenAI / `llama-server` (`--jinja`) compatible chat message.
/// Note: `content` intentionally serializes as `null` when `None` so assistant
/// `tool_calls` turns preserve `"content": null` across multi-turn ReAct loops.
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub struct ChatMessage {
    pub role: String,
    #[serde(default)]
    pub content: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub tool_calls: Option<Vec<ToolCall>>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub tool_call_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub name: Option<String>,
}

impl ChatMessage {
    pub fn system(content: impl Into<String>) -> Self {
        Self {
            role: "system".to_string(),
            content: Some(content.into()),
            tool_calls: None,
            tool_call_id: None,
            name: None,
        }
    }

    pub fn user(content: impl Into<String>) -> Self {
        Self {
            role: "user".to_string(),
            content: Some(content.into()),
            tool_calls: None,
            tool_call_id: None,
            name: None,
        }
    }

    pub fn assistant_text(content: impl Into<String>) -> Self {
        Self {
            role: "assistant".to_string(),
            content: Some(content.into()),
            tool_calls: None,
            tool_call_id: None,
            name: None,
        }
    }

    pub fn assistant_tool_calls(content: Option<String>, tool_calls: Vec<ToolCall>) -> Self {
        Self {
            role: "assistant".to_string(),
            content,
            tool_calls: Some(tool_calls),
            tool_call_id: None,
            name: None,
        }
    }

    pub fn tool_result(
        tool_call_id: impl Into<String>,
        name: impl Into<String>,
        content: impl Into<String>,
    ) -> Self {
        Self {
            role: "tool".to_string(),
            content: Some(content.into()),
            tool_calls: None,
            tool_call_id: Some(tool_call_id.into()),
            name: Some(name.into()),
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ChatCompletionRequest {
    pub model: String,
    pub messages: Vec<ChatMessage>,
    pub stream: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tools: Option<Vec<ToolDefinition>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tool_choice: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub temperature: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub max_tokens: Option<u32>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum LlmStreamEvent {
    TextDelta(String),
    ReasoningDelta(String),
    ToolCallDelta {
        index: usize,
        id: Option<String>,
        name: Option<String>,
        arguments_delta: String,
    },
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub struct LlmTurnResult {
    pub content: Option<String>,
    pub reasoning: Option<String>,
    pub tool_calls: Vec<ToolCall>,
    pub finish_reason: String,
    pub model: String,
}

impl LlmTurnResult {
    pub fn to_assistant_message(&self) -> ChatMessage {
        if !self.tool_calls.is_empty() {
            ChatMessage::assistant_tool_calls(self.content.clone(), self.tool_calls.clone())
        } else {
            ChatMessage {
                role: "assistant".to_string(),
                content: Some(self.content.clone().unwrap_or_default()),
                tool_calls: None,
                tool_call_id: None,
                name: None,
            }
        }
    }
}

#[derive(Default)]
struct PartialToolCall {
    id: String,
    kind: String,
    name: String,
    arguments: String,
}

#[derive(Deserialize)]
struct StreamEnvelope {
    #[serde(default)]
    model: Option<String>,
    #[serde(default)]
    choices: Vec<StreamChoice>,
}

#[derive(Deserialize)]
struct StreamChoice {
    #[serde(default)]
    delta: Option<StreamDelta>,
    #[serde(default)]
    message: Option<StreamMessageFallback>,
    #[serde(default)]
    finish_reason: Option<String>,
}

#[derive(Deserialize)]
struct StreamDelta {
    #[serde(default)]
    content: Option<String>,
    #[serde(default)]
    reasoning_content: Option<String>,
    #[serde(default)]
    tool_calls: Option<Vec<ToolCallDeltaWire>>,
}

#[derive(Deserialize)]
struct StreamMessageFallback {
    #[serde(default)]
    content: Option<String>,
    #[serde(default)]
    tool_calls: Option<Vec<ToolCall>>,
}

#[derive(Deserialize)]
struct ToolCallDeltaWire {
    #[serde(default)]
    index: Option<usize>,
    #[serde(default)]
    id: Option<String>,
    #[serde(rename = "type", default)]
    kind: Option<String>,
    #[serde(default)]
    function: Option<ToolCallFunctionDeltaWire>,
}

#[derive(Deserialize)]
struct ToolCallFunctionDeltaWire {
    #[serde(default)]
    name: Option<String>,
    #[serde(default)]
    arguments: Option<String>,
}

#[derive(Deserialize)]
struct SyncCompletionEnvelope {
    #[serde(default)]
    model: Option<String>,
    #[serde(default)]
    choices: Vec<SyncChoice>,
}

#[derive(Deserialize)]
struct SyncChoice {
    message: SyncMessageWire,
    #[serde(default)]
    finish_reason: Option<String>,
}

#[derive(Deserialize)]
struct SyncMessageWire {
    #[serde(default)]
    content: Option<String>,
    #[serde(default)]
    reasoning_content: Option<String>,
    #[serde(default)]
    tool_calls: Option<Vec<ToolCall>>,
}

#[derive(Clone)]
pub struct LlamaClient {
    http: Client,
    base_url: String,
    /// Path appended to `base_url` for chat completions.
    endpoint_path: String,
    /// Optional bearer token (OpenAI-compatible remote endpoints).
    api_key: Option<String>,
    /// Native per-model backends. When set, `chat` / `stream_chat` route by
    /// model name and never touch `base_url`.
    backends: Option<Arc<crate::backends::BackendRegistry>>,
}

impl LlamaClient {
    pub fn new(base_url: impl Into<String>) -> Self {
        let http = Client::builder()
            .no_gzip()
            .build()
            .unwrap_or_else(|_| Client::new());
        Self {
            http,
            base_url: base_url.into().trim_end_matches('/').to_string(),
            endpoint_path: "/v1/chat/completions".to_string(),
            api_key: None,
            backends: None,
        }
    }

    /// Client for an OpenAI-compatible endpoint whose chat-completions URL is
    /// `base_url + endpoint_path` (e.g. Gemini's `/v1beta/openai` + `/chat/completions`).
    pub fn openai_compatible(
        base_url: impl Into<String>,
        endpoint_path: impl Into<String>,
        api_key: Option<String>,
    ) -> Self {
        let mut c = Self::new(base_url);
        c.endpoint_path = endpoint_path.into();
        c.api_key = api_key;
        c
    }

    /// Route requests through native backends instead of `base_url`.
    pub fn with_backends(mut self, registry: Arc<crate::backends::BackendRegistry>) -> Self {
        self.backends = Some(registry);
        self
    }

    pub fn backends(&self) -> Option<&Arc<crate::backends::BackendRegistry>> {
        self.backends.as_ref()
    }

    pub fn base_url(&self) -> &str {
        &self.base_url
    }

    /// `GET {base_url}/health` returns 2xx within `timeout`.
    pub async fn health_ok(&self, timeout: std::time::Duration) -> bool {
        let url = format!("{}/health", self.base_url);
        matches!(
            self.http.get(&url).timeout(timeout).send().await,
            Ok(r) if r.status().is_success()
        )
    }

    /// POST a JSON body to an absolute URL (per-backend ports) and return JSON.
    pub async fn post_url_json(&self, url: &str, body: &Value, timeout_secs: u64) -> Result<Value, String> {
        let resp = self
            .post(url)
            .timeout(std::time::Duration::from_secs(timeout_secs))
            .json(body)
            .send()
            .await
            .map_err(|e| format!("POST {url} failed: {e}"))?;
        let status = resp.status();
        if !status.is_success() {
            let body = resp.text().await.unwrap_or_default();
            return Err(format!("POST {url} HTTP {status}: {body}"));
        }
        resp.json().await.map_err(|e| format!("invalid JSON from {url}: {e}"))
    }

    /// POST a JSON body to `{base_url}{path}` and return the JSON reply.
    pub async fn post_json(&self, path: &str, body: &Value) -> Result<Value, String> {
        let url = format!("{}{}", self.base_url, path);
        let resp = self
            .post(&url)
            .timeout(std::time::Duration::from_secs(30))
            .json(body)
            .send()
            .await
            .map_err(|e| format!("POST {url} failed: {e}"))?;
        let status = resp.status();
        if !status.is_success() {
            let body = resp.text().await.unwrap_or_default();
            return Err(format!("POST {url} HTTP {status}: {body}"));
        }
        resp.json().await.map_err(|e| format!("invalid JSON from {url}: {e}"))
    }

    fn post(&self, url: &str) -> reqwest::RequestBuilder {
        let rb = self.http.post(url);
        match self.api_key.as_deref() {
            Some(k) if !k.is_empty() => rb.bearer_auth(k),
            _ => rb,
        }
    }

    pub async fn chat(&self, req: ChatCompletionRequest) -> Result<LlmTurnResult, String> {
        if let Some(be) = self.backends.as_ref().and_then(|r| r.resolve(&req.model)) {
            return be.generate_with_tools(req).await;
        }
        let fallback_model = req.model.clone();
        let body = serde_json::to_value(&req).map_err(|e| format!("request encode error: {e}"))?;
        self.http_chat(body, &fallback_model).await
    }

    /// Non-streaming POST of a raw JSON body (lets backends add server-specific fields).
    pub async fn http_chat(&self, mut body: Value, fallback_model: &str) -> Result<LlmTurnResult, String> {
        body["stream"] = Value::Bool(false);
        let url = format!("{}{}", self.base_url, self.endpoint_path);
        let fallback_model = fallback_model.to_string();

        let resp = self
            .post(&url)
            .json(&body)
            .send()
            .await
            .map_err(|e| format!("llama-server POST {url} failed: {e}"))?;

        let status = resp.status();
        if !status.is_success() {
            let body = resp.text().await.unwrap_or_default();
            return Err(format!("llama-server HTTP {status}: {body}"));
        }

        let env: SyncCompletionEnvelope = resp
            .json()
            .await
            .map_err(|e| format!("invalid llama-server JSON response: {e}"))?;

        let choice = env
            .choices
            .into_iter()
            .next()
            .ok_or_else(|| "llama-server returned empty choices".to_string())?;

        let mut tool_calls = choice.message.tool_calls.unwrap_or_default();
        for (idx, tc) in tool_calls.iter_mut().enumerate() {
            if tc.id.trim().is_empty() {
                tc.id = format!("call_{idx}");
            }
            if tc.kind.trim().is_empty() {
                tc.kind = "function".to_string();
            }
        }

        let finish_reason = choice.finish_reason.unwrap_or_else(|| {
            if !tool_calls.is_empty() {
                "tool_calls".to_string()
            } else {
                "stop".to_string()
            }
        });

        Ok(LlmTurnResult {
            content: choice.message.content,
            reasoning: choice.message.reasoning_content,
            tool_calls,
            finish_reason,
            model: env.model.unwrap_or(fallback_model),
        })
    }

    pub async fn stream_chat(
        &self,
        req: ChatCompletionRequest,
        event_tx: Option<mpsc::UnboundedSender<LlmStreamEvent>>,
    ) -> Result<LlmTurnResult, String> {
        if let Some(be) = self.backends.as_ref().and_then(|r| r.resolve(&req.model)) {
            return be.generate_stream(req, event_tx).await;
        }
        let fallback_model = req.model.clone();
        let body = serde_json::to_value(&req).map_err(|e| format!("request encode error: {e}"))?;
        self.http_stream_chat(body, &fallback_model, event_tx).await
    }

    /// Streaming POST of a raw JSON body.
    pub async fn http_stream_chat(
        &self,
        mut body: Value,
        fallback_model: &str,
        event_tx: Option<mpsc::UnboundedSender<LlmStreamEvent>>,
    ) -> Result<LlmTurnResult, String> {
        body["stream"] = Value::Bool(true);
        let url = format!("{}{}", self.base_url, self.endpoint_path);
        let fallback_model = fallback_model.to_string();

        let resp = self
            .post(&url)
            .json(&body)
            .send()
            .await
            .map_err(|e| format!("llama-server stream POST {url} failed: {e}"))?;

        let status = resp.status();
        if !status.is_success() {
            let body = resp.text().await.unwrap_or_default();
            return Err(format!("llama-server HTTP {status}: {body}"));
        }

        let mut stream = resp.bytes_stream();
        let mut line_buf = String::new();
        let mut acc = StreamAccumulator::new(fallback_model);

        while let Some(chunk_res) = stream.next().await {
            let chunk = chunk_res.map_err(|e| format!("llama-server stream read error: {e}"))?;
            let text = String::from_utf8_lossy(&chunk);
            line_buf.push_str(&text);

            while let Some(newline_pos) = line_buf.find('\n') {
                let mut line: String = line_buf.drain(..=newline_pos).collect();
                while line.ends_with('\n') || line.ends_with('\r') {
                    line.pop();
                }
                if acc.feed_sse_line(&line, event_tx.as_ref())? {
                    return Ok(acc.finish());
                }
            }
        }

        let trailing = line_buf.trim().to_string();
        if !trailing.is_empty() {
            let _ = acc.feed_sse_line(&trailing, event_tx.as_ref())?;
        }

        Ok(acc.finish())
    }
}

struct StreamAccumulator {
    model: String,
    has_text: bool,
    text_buf: String,
    has_reasoning: bool,
    reasoning_buf: String,
    tool_calls: BTreeMap<usize, PartialToolCall>,
    finish_reason: Option<String>,
}

impl StreamAccumulator {
    fn new(default_model: String) -> Self {
        Self {
            model: default_model,
            has_text: false,
            text_buf: String::new(),
            has_reasoning: false,
            reasoning_buf: String::new(),
            tool_calls: BTreeMap::new(),
            finish_reason: None,
        }
    }

    /// Returns `Ok(true)` when `[DONE]` is reached.
    fn feed_sse_line(
        &mut self,
        line: &str,
        event_tx: Option<&mpsc::UnboundedSender<LlmStreamEvent>>,
    ) -> Result<bool, String> {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with(':') {
            return Ok(false);
        }
        let Some(data) = trimmed.strip_prefix("data:") else {
            return Ok(false);
        };
        let payload = data.trim();
        if payload == "[DONE]" {
            return Ok(true);
        }

        let env: StreamEnvelope = serde_json::from_str(payload)
            .map_err(|e| format!("invalid SSE chunk JSON ({e}): {payload}"))?;

        if let Some(m) = env.model {
            if !m.is_empty() {
                self.model = m;
            }
        }

        for choice in env.choices {
            if let Some(fr) = choice.finish_reason {
                if !fr.is_empty() {
                    self.finish_reason = Some(fr);
                }
            }

            if let Some(delta) = choice.delta {
                if let Some(c) = delta.content {
                    if !c.is_empty() {
                        self.has_text = true;
                        self.text_buf.push_str(&c);
                        if let Some(tx) = event_tx {
                            let _ = tx.send(LlmStreamEvent::TextDelta(c));
                        }
                    }
                }
                if let Some(rc) = delta.reasoning_content {
                    if !rc.is_empty() {
                        self.has_reasoning = true;
                        self.reasoning_buf.push_str(&rc);
                        if let Some(tx) = event_tx {
                            let _ = tx.send(LlmStreamEvent::ReasoningDelta(rc));
                        }
                    }
                }
                if let Some(tc_list) = delta.tool_calls {
                    for tc in tc_list {
                        let idx = tc.index.unwrap_or(0);
                        let entry = self.tool_calls.entry(idx).or_default();
                        if let Some(ref id) = tc.id {
                            if !id.is_empty() {
                                entry.id = id.clone();
                            }
                        }
                        if let Some(ref k) = tc.kind {
                            if !k.is_empty() {
                                entry.kind = k.clone();
                            }
                        }
                        let mut emitted_name: Option<String> = None;
                        let mut emitted_args = String::new();
                        if let Some(fn_delta) = tc.function {
                            if let Some(n) = fn_delta.name {
                                if !n.is_empty() {
                                    entry.name.push_str(&n);
                                    emitted_name = Some(n);
                                }
                            }
                            if let Some(a) = fn_delta.arguments {
                                if !a.is_empty() {
                                    entry.arguments.push_str(&a);
                                    emitted_args = a;
                                }
                            }
                        }
                        if let Some(tx) = event_tx {
                            let _ = tx.send(LlmStreamEvent::ToolCallDelta {
                                index: idx,
                                id: tc.id,
                                name: emitted_name,
                                arguments_delta: emitted_args,
                            });
                        }
                    }
                }
            } else if let Some(msg) = choice.message {
                if let Some(c) = msg.content {
                    if !c.is_empty() {
                        self.has_text = true;
                        self.text_buf.push_str(&c);
                    }
                }
                if let Some(tcs) = msg.tool_calls {
                    for (idx, tc) in tcs.into_iter().enumerate() {
                        self.tool_calls.insert(
                            idx,
                            PartialToolCall {
                                id: tc.id,
                                kind: tc.kind,
                                name: tc.function.name,
                                arguments: tc.function.arguments,
                            },
                        );
                    }
                }
            }
        }

        Ok(false)
    }

    fn finish(self) -> LlmTurnResult {
        let tool_calls: Vec<ToolCall> = self
            .tool_calls
            .into_iter()
            .map(|(idx, p)| ToolCall {
                id: if p.id.is_empty() {
                    format!("call_{idx}")
                } else {
                    p.id
                },
                kind: if p.kind.is_empty() {
                    "function".to_string()
                } else {
                    p.kind
                },
                function: ToolCallFunction {
                    name: p.name,
                    arguments: p.arguments,
                },
            })
            .collect();

        let finish_reason = self.finish_reason.unwrap_or_else(|| {
            if !tool_calls.is_empty() {
                "tool_calls".to_string()
            } else {
                "stop".to_string()
            }
        });

        let content = if self.has_text {
            Some(self.text_buf)
        } else if tool_calls.is_empty() {
            Some(String::new())
        } else {
            None
        };

        let reasoning = if self.has_reasoning {
            Some(self.reasoning_buf)
        } else {
            None
        };

        LlmTurnResult {
            content,
            reasoning,
            tool_calls,
            finish_reason,
            model: self.model,
        }
    }
}
