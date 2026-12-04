use crate::llm::{ChatCompletionRequest, ChatMessage, LlamaClient, LlmStreamEvent, LlmTurnResult};
use crate::sandbox::{resolve_jailed_path, truncate_output};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashMap};
use std::fs;
use std::path::Path;
use tokio::sync::mpsc;

pub const PLAN_REL_PATH: &str = ".magic/PLAN.md";
/// 0 disables periodic compaction; compaction is driven by message count / token budget.
pub const COMPACT_TURN_INTERVAL: usize = 0;
/// Compact only once history exceeds this many messages.
pub const COMPACT_MAX_MESSAGES: usize = 16;
/// Minimum number of most-recent messages kept verbatim across compaction.
pub const COMPACT_KEEP_RECENT: usize = 8;
pub const COMPACT_BUDGET_RATIO: f64 = 0.65;
pub const STALL_NGRAM_WORDS: usize = 12;
pub const STALL_REPEAT_THRESHOLD: usize = 3;
pub const TEMP_BUMP_STEP: f64 = 0.15;
pub const TEMP_BUMP_CAP: f64 = 0.85;

// ---------------------------------------------------------------------------
// 1. Living `.magic/PLAN.md` Checklist Inspector
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq, Eq)]
pub struct PlanChecklist {
    pub exists: bool,
    pub checked_count: usize,
    pub unchecked_count: usize,
    pub unchecked_items: Vec<String>,
    pub raw_content: String,
}

pub fn inspect_plan(worktree_root: &Path) -> PlanChecklist {
    let Ok((target, _)) = resolve_jailed_path(worktree_root, PLAN_REL_PATH, false) else {
        return PlanChecklist::default();
    };
    let Ok(raw) = fs::read_to_string(&target) else {
        return PlanChecklist::default();
    };

    let mut checked = 0usize;
    let mut unchecked = 0usize;
    let mut open_items = Vec::new();

    for line in raw.lines() {
        let trimmed = line.trim_start();
        if let Some(rest) = trimmed
            .strip_prefix("- [ ]")
            .or_else(|| trimmed.strip_prefix("* [ ]"))
        {
            unchecked += 1;
            open_items.push(rest.trim().to_string());
        } else if trimmed.starts_with("- [x]")
            || trimmed.starts_with("- [X]")
            || trimmed.starts_with("* [x]")
            || trimmed.starts_with("* [X]")
        {
            checked += 1;
        }
    }

    PlanChecklist {
        exists: true,
        checked_count: checked,
        unchecked_count: unchecked,
        unchecked_items: open_items,
        raw_content: raw,
    }
}

pub fn validate_plan_complete(worktree_root: &Path) -> Result<PlanChecklist, String> {
    let st = inspect_plan(worktree_root);
    if !st.exists {
        return Err(
            "missing `.magic/PLAN.md`: create `.magic/PLAN.md` with `- [ ]` / `- [x]` steps and check them off before calling `finish_task`".to_string(),
        );
    }
    if st.checked_count + st.unchecked_count == 0 {
        return Err(
            "`.magic/PLAN.md` contains zero `- [x]` checklist items: record your concrete implementation & verification steps".to_string(),
        );
    }
    if st.unchecked_count > 0 {
        let preview = st
            .unchecked_items
            .iter()
            .take(5)
            .cloned()
            .collect::<Vec<_>>()
            .join("; ");
        return Err(format!(
            "`.magic/PLAN.md` still has {} unchecked `- [ ]` item(s): {}",
            st.unchecked_count, preview
        ));
    }
    Ok(st)
}

// ---------------------------------------------------------------------------
// 2. Deterministic Context Compactor
// ---------------------------------------------------------------------------

pub fn estimate_messages_tokens(messages: &[ChatMessage]) -> usize {
    let mut chars = 0usize;
    for m in messages {
        chars += m.role.len() + 8;
        if let Some(ref c) = m.content {
            chars += c.len();
        }
        if let Some(ref tcs) = m.tool_calls {
            for tc in tcs {
                chars += tc.id.len() + tc.function.name.len() + tc.function.arguments.len() + 16;
            }
        }
    }
    (chars / 4).max(1)
}

#[derive(Clone, Debug)]
pub struct ContextCompactor {
    pub context_window_tokens: usize,
    pub turn_interval: usize,
    pub budget_ratio: f64,
}

impl Default for ContextCompactor {
    fn default() -> Self {
        Self {
            context_window_tokens: 16_384,
            turn_interval: COMPACT_TURN_INTERVAL,
            budget_ratio: COMPACT_BUDGET_RATIO,
        }
    }
}

impl ContextCompactor {
    pub fn new(context_window_tokens: usize) -> Self {
        Self {
            context_window_tokens: context_window_tokens.max(1024),
            ..Self::default()
        }
    }

    pub fn should_compact(&self, builder_turn: usize, messages: &[ChatMessage]) -> bool {
        if messages.len() <= COMPACT_MAX_MESSAGES {
            let est = estimate_messages_tokens(messages);
            let thr = ((self.context_window_tokens as f64) * self.budget_ratio) as usize;
            return est > thr && messages.len() > COMPACT_KEEP_RECENT + 2;
        }
        let periodic = self.turn_interval > 0
            && builder_turn > 0
            && builder_turn % self.turn_interval == 0;
        let est_tokens = estimate_messages_tokens(messages);
        let threshold = ((self.context_window_tokens as f64) * self.budget_ratio) as usize;
        periodic || est_tokens > threshold
    }

    /// Prune stale raw file dumps and resolved stack traces, rebuilding active context from:
    /// `system prompt + spec + locked Verifier summary + .magic/PLAN.md + current git diff + latest tool/gate output`.
    pub fn compact(
        &self,
        system_prompt: &str,
        spec: &str,
        verifier_failure_summary: &str,
        plan_content: &str,
        git_diff: &str,
        files_written: &[String],
        recent_messages: &[ChatMessage],
    ) -> Vec<ChatMessage> {
        let mut rebuilt: Vec<ChatMessage> = Vec::with_capacity(8);
        rebuilt.push(ChatMessage::system(system_prompt.to_string()));

        let plan_block = if plan_content.trim().is_empty() {
            "(not created yet — create `.magic/PLAN.md` immediately!)".to_string()
        } else {
            truncate_output(plan_content.trim(), 3_000)
        };
        let verifier_block = if verifier_failure_summary.trim().is_empty() {
            "(none)".to_string()
        } else {
            truncate_output(verifier_failure_summary.trim(), 2_500)
        };
        let diff_block = truncate_output(git_diff.trim(), 5_000);
        let files_block = if files_written.is_empty() {
            "(none yet)".to_string()
        } else {
            files_written
                .iter()
                .map(|f| format!("- {f}"))
                .collect::<Vec<_>>()
                .join("\n")
        };

        let anchor_user = format!(
            "## Original Task Spec\n{spec}\n\n\
             ## Locked Verifier Acceptance Summary (DO NOT MODIFY LOCKED TESTS)\n{verifier_block}\n\n\
             ## Active `.magic/PLAN.md`\n{plan_block}\n\n\
             ## Files ALREADY created/modified in the worktree (do NOT rewrite them unless a test fails)\n{files_block}\n\n\
             ## Current Workspace `git diff`\n```diff\n{diff_block}\n```\n\n\
             Continue from the current workspace state. Do NOT re-write files listed above. Next: run the tests with `bash` (e.g. `python3 -m pytest -q`), fix only what fails with `edit`, update `.magic/PLAN.md` checkboxes to `[x]`, then call `finish_task` once tests pass."
        );
        rebuilt.push(ChatMessage::user(anchor_user));

        // Preserve the most recent assistant tool_calls + corresponding `role == "tool"` messages
        // (with bounded output) so OpenAI/Jinja `tool_call_id` invariants stay 100% intact.
        // Keep at least the last COMPACT_KEEP_RECENT messages, starting on an assistant boundary.
        let mut start = recent_messages.len().saturating_sub(COMPACT_KEEP_RECENT);
        while start < recent_messages.len() && recent_messages[start].role != "assistant" {
            start += 1;
        }
        let boundary = if start < recent_messages.len() {
            Some(start)
        } else {
            recent_messages
                .iter()
                .rposition(|m| m.role == "assistant" && m.tool_calls.is_some())
        };
        if let Some(last_assistant_idx) = boundary {
            let tail = &recent_messages[last_assistant_idx..];
            let all_tail_valid = tail
                .iter()
                .skip(1)
                .all(|m| m.role == "tool" || m.role == "user" || m.role == "assistant");
            if all_tail_valid {
                for m in tail {
                    let mut cloned = m.clone();
                    if cloned.role == "tool" {
                        if let Some(ref c) = cloned.content {
                            cloned.content = Some(truncate_output(c, 2_500));
                        }
                    }
                    rebuilt.push(cloned);
                }
            }
        }

        rebuilt
    }
}

// ---------------------------------------------------------------------------
// 3. Tool-Call Circuit Breaker
// ---------------------------------------------------------------------------

fn canonicalize_json(val: &Value) -> Value {
    match val {
        Value::Object(map) => {
            let mut sorted = BTreeMap::new();
            for (k, v) in map {
                sorted.insert(k.clone(), canonicalize_json(v));
            }
            let mut out = serde_json::Map::new();
            for (k, v) in sorted {
                out.insert(k, v);
            }
            Value::Object(out)
        }
        Value::Array(items) => Value::Array(items.iter().map(canonicalize_json).collect()),
        other => other.clone(),
    }
}

pub fn hash_tool_call_signature(tool_name: &str, args: &Value, git_tree_hash: &str) -> String {
    let norm_args = serde_json::to_string(&canonicalize_json(args)).unwrap_or_default();
    let mut hasher = Sha256::new();
    hasher.update(tool_name.trim().as_bytes());
    hasher.update(b"\0");
    hasher.update(norm_args.as_bytes());
    hasher.update(b"\0");
    hasher.update(git_tree_hash.trim().as_bytes());
    hex::encode(hasher.finalize())
}

#[derive(Clone, Debug, Default)]
pub struct ToolCircuitBreaker {
    last_signature: Option<String>,
    consecutive_count: usize,
    pub total_trips: usize,
}

impl ToolCircuitBreaker {
    pub fn new() -> Self {
        Self::default()
    }

    /// Hash `(tool_name, normalized_args, git_tree_hash)`. If identical twice in a row
    /// with zero workspace changes, block execution and return a deterministic pivot warning.
    pub fn check_and_record(
        &mut self,
        tool_name: &str,
        args: &Value,
        git_tree_hash: &str,
    ) -> Result<String, String> {
        let sig = hash_tool_call_signature(tool_name, args, git_tree_hash);
        if self.last_signature.as_deref() == Some(sig.as_str()) {
            self.consecutive_count += 1;
        } else {
            self.last_signature = Some(sig.clone());
            self.consecutive_count = 1;
        }

        if self.consecutive_count >= 2 {
            self.total_trips += 1;
            return Err(format!(
                "CIRCUIT BREAKER: You already ran `{tool_name}` with these exact arguments and zero workspace changes. \
                 Execution blocked — pivot your strategy, inspect a different location, or edit a file."
            ));
        }

        Ok(sig)
    }
}

// ---------------------------------------------------------------------------
// 4. Streaming CoT / N-Gram Stall Detector
// ---------------------------------------------------------------------------

pub fn bump_temperature(current_temp: f64) -> f64 {
    (current_temp + TEMP_BUMP_STEP).min(TEMP_BUMP_CAP)
}

#[derive(Clone, Debug)]
pub struct StallDetector {
    ngram_words: usize,
    repeat_threshold: usize,
    buffer: String,
    processed_words: usize,
    counts: HashMap<String, usize>,
    stalled_phrase: Option<String>,
}

impl Default for StallDetector {
    fn default() -> Self {
        Self::new(STALL_NGRAM_WORDS, STALL_REPEAT_THRESHOLD)
    }
}

impl StallDetector {
    pub fn new(ngram_words: usize, repeat_threshold: usize) -> Self {
        Self {
            ngram_words: ngram_words.max(4),
            repeat_threshold: repeat_threshold.max(2),
            buffer: String::new(),
            processed_words: 0,
            counts: HashMap::new(),
            stalled_phrase: None,
        }
    }

    pub fn stalled_phrase(&self) -> Option<&str> {
        self.stalled_phrase.as_deref()
    }

    /// Feed a newly streamed token delta; returns `true` as soon as any `ngram_words`+
    /// word window repeats `repeat_threshold` times.
    pub fn feed(&mut self, delta: &str) -> bool {
        if self.stalled_phrase.is_some() {
            return true;
        }
        if delta.is_empty() {
            return false;
        }
        self.buffer.push_str(delta);

        let words: Vec<&str> = self.buffer.split_whitespace().collect();
        // Keep the last word unfinalized unless trailing whitespace arrived, so partial tokens don't skew n-grams
        let complete_len = if self.buffer.ends_with(char::is_whitespace) {
            words.len()
        } else {
            words.len().saturating_sub(1)
        };

        if complete_len < self.ngram_words {
            return false;
        }

        let max_start = complete_len - self.ngram_words;
        while self.processed_words <= max_start {
            let start = self.processed_words;
            self.processed_words += 1;
            let window = words[start..start + self.ngram_words]
                .iter()
                .map(|w| w.to_ascii_lowercase())
                .collect::<Vec<_>>()
                .join(" ");
            let entry = self.counts.entry(window.clone()).or_insert(0);
            *entry += 1;
            if *entry >= self.repeat_threshold {
                self.stalled_phrase = Some(window);
                return true;
            }
        }

        false
    }
}

/// Stream an LLM turn while monitoring for 12+ word n-gram stalls. If a stall is detected,
/// aborts the in-flight generation immediately, bumps temperature by `+0.15` (capped at `0.85`),
/// and retries once.
pub async fn stream_chat_with_stall_guard(
    llm: &LlamaClient,
    mut req: ChatCompletionRequest,
    forward_tx: Option<mpsc::UnboundedSender<LlmStreamEvent>>,
) -> Result<(LlmTurnResult, bool, f64), String> {
    let base_temp = req.temperature.unwrap_or(0.3);
    req.temperature = Some(base_temp);

    for attempt in 0..2 {
        let cur_temp = req.temperature.unwrap_or(base_temp);
        let (inner_tx, mut inner_rx) = mpsc::unbounded_channel::<LlmStreamEvent>();
        let (stall_abort_tx, mut stall_abort_rx) = mpsc::channel::<String>(1);
        let fwd_clone = forward_tx.clone();

        let monitor_task = tokio::spawn(async move {
            let mut detector = StallDetector::default();
            while let Some(ev) = inner_rx.recv().await {
                let stalled = match &ev {
                    LlmStreamEvent::TextDelta(t) => detector.feed(t),
                    LlmStreamEvent::ReasoningDelta(r) => detector.feed(r),
                    LlmStreamEvent::ToolCallDelta { .. } => false,
                };
                if let Some(ref fwd) = fwd_clone {
                    let _ = fwd.send(ev);
                }
                if stalled {
                    let phrase = detector
                        .stalled_phrase()
                        .unwrap_or("repeated n-gram")
                        .to_string();
                    let _ = stall_abort_tx.send(phrase).await;
                    return;
                }
            }
        });

        let req_attempt = req.clone();
        let stream_fut = llm.stream_chat(req_attempt, Some(inner_tx));

        let attempt_outcome = tokio::select! {
            res = stream_fut => {
                let _ = monitor_task.await;
                Ok(res)
            }
            Some(phrase) = stall_abort_rx.recv() => {
                monitor_task.abort();
                Err(phrase)
            }
        };

        match attempt_outcome {
            Ok(Ok(turn)) => {
                return Ok((turn, attempt > 0, cur_temp));
            }
            Ok(Err(err)) => {
                return Err(err);
            }
            Err(stalled_phrase) => {
                if attempt == 0 {
                    let bumped = bump_temperature(cur_temp);
                    req.temperature = Some(bumped);
                    continue;
                }
                return Err(format!(
                    "generation stalled repeatedly on 12-word phrase: '{stalled_phrase}'"
                ));
            }
        }
    }

    Err("exhausted stall retry budget".to_string())
}
