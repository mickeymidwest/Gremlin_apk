//! Tool-call normalization for local llama.cpp models.
//!
//! Native-Rust port of the helpers inside
//! `magic_core/backends/llamacpp_backend.py::generate_with_tools`:
//!
//! * prompt-level tool schema injection (`inject_tool_schema`),
//! * text tool-call extraction for `<tool_call>{..}</tool_call>`, Gemma 4
//!   `<|tool_call>call:NAME{..}<tool_call|>`, fenced JSON, bare / flat JSON
//!   (with the same lenient repairs) and the last-ditch `write` salvage,
//! * per-turn de-duplication of identical `(name, canonical args)` calls with a
//!   hard cap so token-repetition loops cannot fan out into dozens of calls,
//! * the reasoning-aware `max_tokens` floor and the ` /think` switch.

use crate::llm::{ChatMessage, ToolCall, ToolCallFunction, ToolDefinition};
use regex::Regex;
use serde_json::{Map, Value};
use std::collections::HashSet;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::OnceLock;
use std::time::{SystemTime, UNIX_EPOCH};

/// Max distinct tool calls accepted from a single model turn.
pub const MAX_CALLS_PER_TURN: usize = 4;
/// Tool turns get at least this many tokens so a reasoning block cannot starve
/// the tool-call JSON (the empty-content Turn 10 failure).
pub const TOOL_MAX_TOKENS_FLOOR: u32 = 6144;
/// Gemma 4 thinking turns get at least this many tokens.
pub const THINK_MAX_TOKENS_FLOOR: u32 = 1024;
/// Default when the caller sends no `max_tokens` (matches the Python worker).
pub const DEFAULT_MAX_TOKENS: u32 = 1536;

pub const THINK_MARK: &str = " /think";
pub const NOTHINK_MARK: &str = " /no_think";

/// Upper bound on text scanned by the O(n^2) bare-JSON pass.
const MAX_SCAN_BYTES: usize = 256 * 1024;

static CALL_SEQ: AtomicU64 = AtomicU64::new(0);

fn new_call_id() -> String {
    let ms = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0);
    format!("call_{ms}_{}", CALL_SEQ.fetch_add(1, Ordering::Relaxed))
}

fn re(cell: &'static OnceLock<Regex>, pat: &str) -> &'static Regex {
    cell.get_or_init(|| Regex::new(pat).expect("static regex"))
}

/// `max_tokens` actually sent to the model.
pub fn effective_max_tokens(requested: Option<u32>, has_tools: bool, think: bool) -> u32 {
    let mut mt = requested.filter(|m| *m > 0).unwrap_or(DEFAULT_MAX_TOKENS);
    if has_tools {
        mt = mt.max(TOOL_MAX_TOKENS_FLOOR);
    }
    if think {
        mt = mt.max(THINK_MAX_TOKENS_FLOOR);
    }
    mt
}

/// Strip trailing ` /think` / ` /no_think` switches from user turns.
/// Returns `true` when the LAST user turn asked for thinking.
pub fn strip_think_markers(messages: &mut [ChatMessage]) -> bool {
    let last_user = messages.iter().rposition(|m| m.role == "user");
    let mut think = false;
    for (i, m) in messages.iter_mut().enumerate() {
        if m.role != "user" {
            continue;
        }
        let Some(c) = m.content.as_mut() else { continue };
        let t = c.trim_end();
        if let Some(stripped) = t.strip_suffix(THINK_MARK) {
            *c = stripped.trim_end().to_string();
            if Some(i) == last_user {
                think = true;
            }
        } else if let Some(stripped) = t.strip_suffix(NOTHINK_MARK) {
            *c = stripped.trim_end().to_string();
        }
    }
    think
}

// ---------------------------------------------------------------------------
// Schema injection
// ---------------------------------------------------------------------------

fn render_call_text(name: &str, args: &Value) -> String {
    format!(
        "<tool_call>{{\"name\": {}, \"arguments\": {}}}</tool_call>",
        Value::String(name.to_string()),
        args
    )
}

fn push_merge(convo: &mut Vec<(String, String)>, role: &str, body: String, sep: &str) {
    if let Some(last) = convo.last_mut() {
        if last.0 == role {
            last.1.push_str(sep);
            last.1.push_str(&body);
            return;
        }
    }
    convo.push((role.to_string(), body));
}

/// Fold the tool schemas into the system prompt and flatten assistant
/// tool-calls / tool results into plain text turns, for models (or chat
/// templates) without native tool support.
pub fn inject_tool_schema(messages: &[ChatMessage], tools: &[ToolDefinition]) -> Vec<ChatMessage> {
    if tools.is_empty() {
        return messages.to_vec();
    }
    let compact: Vec<Value> = tools
        .iter()
        .filter(|t| !t.function.name.is_empty())
        .map(|t| {
            let mut o = Map::new();
            o.insert("name".into(), Value::String(t.function.name.clone()));
            o.insert("description".into(), Value::String(t.function.description.clone()));
            o.insert("parameters".into(), t.function.parameters.clone());
            Value::Object(o)
        })
        .collect();
    let tool_block = format!(
        "You have access to the following tools. Whenever you need to call a tool, \
         respond with exactly ONE block in this format, then stop immediately (no second block, no repeats):\n\
         <tool_call>{{\"name\": \"TOOL_NAME\", \"arguments\": {{\"arg\": \"value\"}}}}</tool_call>\n\
         Available tools:\n{}",
        serde_json::to_string(&compact).unwrap_or_else(|_| "[]".into())
    );

    let mut sys_parts: Vec<String> = Vec::new();
    let mut convo: Vec<(String, String)> = Vec::new();
    for m in messages {
        let role = m.role.trim().to_ascii_lowercase();
        let content = m.content.clone().unwrap_or_default();
        match role.as_str() {
            "system" => {
                if !content.trim().is_empty() {
                    sys_parts.push(content.trim().to_string());
                }
            }
            "assistant" => {
                let mut parts: Vec<String> = Vec::new();
                if !content.trim().is_empty() {
                    parts.push(content.trim().to_string());
                }
                for tc in m.tool_calls.iter().flatten() {
                    let args = serde_json::from_str::<Value>(&tc.function.arguments)
                        .unwrap_or_else(|_| Value::String(tc.function.arguments.clone()));
                    parts.push(render_call_text(&tc.function.name, &args));
                }
                push_merge(&mut convo, "assistant", parts.join("\n"), "\n");
            }
            "tool" => {
                let tname = m
                    .name
                    .clone()
                    .or_else(|| m.tool_call_id.clone())
                    .unwrap_or_else(|| "tool".into());
                push_merge(
                    &mut convo,
                    "user",
                    format!("[Tool result ({tname})]:\n{content}"),
                    "\n\n",
                );
            }
            _ => push_merge(&mut convo, "user", content, "\n\n"),
        }
    }
    sys_parts.push(tool_block);
    let mut out = vec![ChatMessage::system(sys_parts.join("\n\n"))];
    for (role, body) in convo {
        if role == "assistant" {
            out.push(ChatMessage::assistant_text(body));
        } else {
            out.push(ChatMessage::user(body));
        }
    }
    out
}

// ---------------------------------------------------------------------------
// Extraction
// ---------------------------------------------------------------------------

fn add_call(calls: &mut Vec<ToolCall>, allowed: &HashSet<String>, name: &str, args: Value) -> bool {
    if name.is_empty() || (!allowed.is_empty() && !allowed.contains(name)) {
        return false;
    }
    let arguments = match args {
        Value::String(s) => s,
        Value::Null => "{}".to_string(),
        other => other.to_string(),
    };
    calls.push(ToolCall {
        id: new_call_id(),
        kind: "function".into(),
        function: ToolCallFunction {
            name: name.to_string(),
            arguments,
        },
    });
    true
}

/// Accept both `{"name":..,"arguments":{..}}` and flat `{"name":..,"path":..}`.
fn norm_args(obj: &Map<String, Value>) -> Value {
    if let Some(a) = obj.get("arguments") {
        return a.clone();
    }
    if let Some(p) = obj.get("parameters") {
        return p.clone();
    }
    Value::Object(
        obj.iter()
            .filter(|(k, _)| !matches!(k.as_str(), "name" | "type" | "id"))
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect(),
    )
}

/// Gemma 4 native call body (`{path:<|"|>a.py<|"|>,n:3}`) -> JSON value.
pub fn gemma4_args_to_json(body: &str) -> Option<Value> {
    const Q: &str = "<|\"|>";
    let simple = body.replace(Q, "\"");
    if let Ok(v) = serde_json::from_str::<Value>(&simple) {
        return Some(v);
    }
    let mut out = String::with_capacity(body.len() + 16);
    let mut i = 0usize;
    while i < body.len() {
        let rest = &body[i..];
        if let Some(after) = rest.strip_prefix(Q) {
            let end = after.find(Q)?;
            out.push_str(&serde_json::to_string(&after[..end]).ok()?);
            i += Q.len() + end + Q.len();
            continue;
        }
        let ch = rest.chars().next()?;
        if ch.is_ascii_digit() || (ch == '-' && rest[1..].starts_with(|c: char| c.is_ascii_digit())) {
            let n = rest
                .char_indices()
                .skip(1)
                .find(|(_, c)| !(c.is_ascii_digit() || matches!(c, '.' | 'e' | 'E' | '+' | '-')))
                .map(|(j, _)| j)
                .unwrap_or(rest.len());
            out.push_str(&rest[..n]);
            i += n;
            continue;
        }
        if ch.is_ascii_alphabetic() || ch == '_' {
            let n = rest
                .find(|c: char| !(c.is_ascii_alphanumeric() || matches!(c, '_' | '-' | '.')))
                .unwrap_or(rest.len());
            let ident = &rest[..n];
            let is_key = rest[n..].trim_start().starts_with(':');
            if !is_key && matches!(ident, "true" | "false" | "null") {
                out.push_str(ident);
            } else {
                out.push_str(&serde_json::to_string(ident).ok()?);
            }
            i += n;
            continue;
        }
        out.push(ch);
        i += ch.len_utf8();
    }
    serde_json::from_str(&out).ok()
}

/// Escape raw control characters that appear inside JSON strings (Python's
/// `JSONDecoder(strict=False)` accepted them; serde_json does not).
fn escape_ctrl_in_strings(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 16);
    let (mut in_str, mut esc) = (false, false);
    for ch in s.chars() {
        if in_str {
            if esc {
                esc = false;
                out.push(ch);
                continue;
            }
            match ch {
                '\\' => {
                    esc = true;
                    out.push(ch);
                }
                '"' => {
                    in_str = false;
                    out.push(ch);
                }
                '\n' => out.push_str("\\n"),
                '\r' => out.push_str("\\r"),
                '\t' => out.push_str("\\t"),
                c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
                c => out.push(c),
            }
        } else {
            if ch == '"' {
                in_str = true;
            }
            out.push(ch);
        }
    }
    out
}

/// Double every backslash that does not start a valid JSON escape.
fn fix_invalid_escapes(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 16);
    let mut it = s.chars().peekable();
    while let Some(ch) = it.next() {
        if ch == '\\' {
            match it.peek() {
                Some(n) if matches!(n, '"' | '\\' | '/' | 'b' | 'f' | 'n' | 'r' | 't' | 'u') => {
                    out.push('\\');
                    out.push(it.next().unwrap());
                }
                _ => out.push_str("\\\\"),
            }
        } else {
            out.push(ch);
        }
    }
    out
}

/// Append up to 3 missing closing braces (model dropped the trailing `}`).
fn close_braces(s: &str) -> String {
    let (mut depth, mut in_str, mut esc) = (0i32, false, false);
    for ch in s.chars() {
        if in_str {
            if esc {
                esc = false;
            } else if ch == '\\' {
                esc = true;
            } else if ch == '"' {
                in_str = false;
            }
        } else if ch == '"' {
            in_str = true;
        } else if ch == '{' {
            depth += 1;
        } else if ch == '}' {
            depth -= 1;
        }
    }
    if in_str || depth <= 0 || depth > 3 {
        return s.to_string();
    }
    format!("{}{}", s.trim_end(), "}".repeat(depth as usize))
}

/// Scan `candidate` for JSON objects/arrays naming an allowed tool.
/// Returns the byte spans of matched values.
fn scan_bare_json(candidate: &str, allowed: &HashSet<String>, calls: &mut Vec<ToolCall>) -> Vec<(usize, usize)> {
    let mut spans = Vec::new();
    if candidate.len() > MAX_SCAN_BYTES {
        return spans;
    }
    let mut idx = 0usize;
    while idx < candidate.len() {
        let ch = candidate[idx..].chars().next().unwrap_or(' ');
        if ch == '{' || ch == '[' {
            let mut it = serde_json::Deserializer::from_str(&candidate[idx..]).into_iter::<Value>();
            if let Some(Ok(v)) = it.next() {
                let end = idx + it.byte_offset();
                let items: Vec<&Value> = match &v {
                    Value::Array(a) => a.iter().collect(),
                    other => vec![other],
                };
                let mut matched = false;
                for item in items {
                    if let Value::Object(o) = item {
                        if let Some(Value::String(name)) = o.get("name") {
                            if allowed.contains(name) && add_call(calls, allowed, name, norm_args(o)) {
                                matched = true;
                            }
                        }
                    }
                }
                if matched {
                    spans.push((idx, end));
                    idx = end;
                    continue;
                }
            }
        }
        idx += ch.len_utf8();
    }
    spans
}

fn unescape_simple(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    let mut it = raw.chars();
    while let Some(c) = it.next() {
        if c != '\\' {
            out.push(c);
            continue;
        }
        match it.next() {
            Some('n') => out.push('\n'),
            Some('r') => out.push('\r'),
            Some('t') => out.push('\t'),
            Some('"') => out.push('"'),
            Some('\'') => out.push('\''),
            Some('\\') => out.push('\\'),
            Some(o) => {
                out.push('\\');
                out.push(o);
            }
            None => out.push('\\'),
        }
    }
    out
}

/// Parse tool calls a model wrote as text. Returns `(cleaned_text, calls)`;
/// calls are already de-duplicated and capped.
pub fn extract_text_tool_calls(raw_text: &str, allowed: &HashSet<String>) -> (String, Vec<ToolCall>) {
    static TAGGED: OnceLock<Regex> = OnceLock::new();
    static GEMMA: OnceLock<Regex> = OnceLock::new();
    static FENCED: OnceLock<Regex> = OnceLock::new();
    static WRITE: OnceLock<Regex> = OnceLock::new();
    static WRITE_PATH_FIRST: OnceLock<Regex> = OnceLock::new();
    static WRITE_CONTENT_FIRST: OnceLock<Regex> = OnceLock::new();

    let mut calls: Vec<ToolCall> = Vec::new();
    let mut cleaned = raw_text.to_string();

    // 1. <tool_call>{..}</tool_call>
    for m in re(&TAGGED, r"(?s)<tool_call>\s*(\{.*?\})\s*</tool_call>").captures_iter(raw_text) {
        let body = escape_ctrl_in_strings(&m[1]);
        if let Ok(Value::Object(o)) = serde_json::from_str::<Value>(&body) {
            let name = o.get("name").and_then(Value::as_str).unwrap_or("").to_string();
            if add_call(&mut calls, allowed, &name, norm_args(&o)) {
                cleaned = cleaned.replacen(&m[0], "", 1);
            }
        }
    }

    // 2. Gemma 4 native <|tool_call>call:NAME{..}<tool_call|>
    if calls.is_empty() {
        for m in re(&GEMMA, r"(?s)<\|tool_call>\s*call:([A-Za-z0-9_.\-]+)\s*(\{.*?\})\s*<tool_call\|>")
            .captures_iter(raw_text)
        {
            if let Some(args) = gemma4_args_to_json(&m[2]) {
                if add_call(&mut calls, allowed, &m[1], args) {
                    cleaned = cleaned.replacen(&m[0], "", 1);
                }
            }
        }
    }

    // 3. ```json {..} ```
    if calls.is_empty() {
        for m in re(&FENCED, r"(?s)```(?:json)?\s*(\{.*?\})\s*```").captures_iter(raw_text) {
            let body = escape_ctrl_in_strings(&m[1]);
            if let Ok(Value::Object(o)) = serde_json::from_str::<Value>(&body) {
                if let Some(Value::String(name)) = o.get("name") {
                    if allowed.contains(name) && add_call(&mut calls, allowed, &name.clone(), norm_args(&o)) {
                        cleaned = cleaned.replacen(&m[0], "", 1);
                    }
                }
            }
        }
    }

    // 4. Bare / flat JSON anywhere in the text, with lenient repairs.
    if calls.is_empty() {
        let fixed_quotes = raw_text.replace("\\'", "'");
        let fixed_escapes = fix_invalid_escapes(&fixed_quotes);
        let candidates = [
            raw_text.to_string(),
            escape_ctrl_in_strings(raw_text),
            escape_ctrl_in_strings(&fixed_quotes),
            escape_ctrl_in_strings(&fixed_escapes),
            close_braces(&escape_ctrl_in_strings(&fixed_escapes)),
        ];
        for (ci, cand) in candidates.iter().enumerate() {
            let spans = scan_bare_json(cand, allowed, &mut calls);
            if !calls.is_empty() {
                if ci == 0 {
                    for (s, e) in spans.into_iter().rev() {
                        cleaned.replace_range(s..e, "");
                    }
                } else {
                    cleaned.clear();
                }
                break;
            }
        }
    }

    // 5. Last-ditch `write` salvage for unescaped quotes inside `content`.
    if calls.is_empty() && (allowed.is_empty() || allowed.contains("write")) {
        if let Some(m) = re(&WRITE, r#"(?s)"name"\s*:\s*"write".*?"arguments"\s*:\s*\{(.*)\}\s*\}"#).captures(raw_text) {
            let inner = &m[1];
            let mut found: Option<(String, String)> = None;
            if let Some(c) = re(
                &WRITE_PATH_FIRST,
                r#"(?s)^\s*"path"\s*:\s*"([^"]+)"\s*,\s*"content"\s*:\s*"(.*)"\s*$"#,
            )
            .captures(inner)
            {
                found = Some((c[1].to_string(), c[2].to_string()));
            } else if let Some(c) = re(
                &WRITE_CONTENT_FIRST,
                r#"(?s)^\s*"content"\s*:\s*"(.*)"\s*,\s*"path"\s*:\s*"([^"]+)"\s*$"#,
            )
            .captures(inner)
            {
                found = Some((c[2].to_string(), c[1].to_string()));
            }
            if let Some((path, raw_content)) = found {
                let mut args = Map::new();
                args.insert("path".into(), Value::String(path));
                args.insert("content".into(), Value::String(unescape_simple(&raw_content)));
                let mut allow_write = allowed.clone();
                allow_write.insert("write".into());
                add_call(&mut calls, &allow_write, "write", Value::Object(args));
                cleaned.clear();
            }
        }
    }

    (cleaned.trim().to_string(), dedupe_and_cap(calls, MAX_CALLS_PER_TURN))
}

// ---------------------------------------------------------------------------
// De-duplication
// ---------------------------------------------------------------------------

fn canonical(v: &Value) -> Value {
    match v {
        Value::Object(map) => {
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort();
            let mut out = Map::new();
            for k in keys {
                out.insert(k.clone(), canonical(&map[k]));
            }
            Value::Object(out)
        }
        Value::Array(a) => Value::Array(a.iter().map(canonical).collect()),
        other => other.clone(),
    }
}

/// Drop repeated `(name, canonical args)` calls and keep at most `cap`.
pub fn dedupe_and_cap(calls: Vec<ToolCall>, cap: usize) -> Vec<ToolCall> {
    let mut seen: HashSet<(String, String)> = HashSet::new();
    let mut out = Vec::new();
    for c in calls {
        let canon = match serde_json::from_str::<Value>(if c.function.arguments.trim().is_empty() {
            "{}"
        } else {
            &c.function.arguments
        }) {
            Ok(v) => canonical(&v).to_string(),
            Err(_) => c.function.arguments.clone(),
        };
        if !seen.insert((c.function.name.clone(), canon)) {
            continue;
        }
        out.push(c);
        if out.len() >= cap {
            break;
        }
    }
    out
}

// ---------------------------------------------------------------------------
// Reasoning fallback
// ---------------------------------------------------------------------------

/// `(visible, reasoning)`: pulls `<think>..</think>` and Gemma 4
/// `<|channel>..<channel|>` blocks (and any unclosed tail) out of content, for
/// when the server did not already split them into `reasoning_content`.
pub fn split_reasoning(text: &str) -> (String, String) {
    static PAIRS: OnceLock<Regex> = OnceLock::new();
    static OPEN: OnceLock<Regex> = OnceLock::new();
    static CTRL: OnceLock<Regex> = OnceLock::new();
    let pairs = re(&PAIRS, r"(?s)<think>.*?</think>|<\|channel>.*?<channel\|>");
    let mut reasoning: Vec<String> = pairs
        .find_iter(text)
        .map(|m| m.as_str().to_string())
        .filter(|s| !s.trim().is_empty())
        .collect();
    let mut visible = pairs.replace_all(text, "").to_string();
    if let Some(m) = re(&OPEN, r"<think>|<\|channel>").find(&visible) {
        reasoning.push(visible[m.start()..].to_string());
        visible.truncate(m.start());
    }
    let visible = re(&CTRL, r"<\|?(?:turn|channel|think)\|?>|<(?:turn|channel)\|>").replace_all(&visible, "");
    (visible.trim().to_string(), reasoning.join("\n").trim().to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn allowed(names: &[&str]) -> HashSet<String> {
        names.iter().map(|s| s.to_string()).collect()
    }

    fn args_of(c: &ToolCall) -> Value {
        serde_json::from_str(&c.function.arguments).unwrap()
    }

    #[test]
    fn repeated_identical_calls_collapse_to_one() {
        let one = r#"<tool_call>{"name": "edit", "arguments": {"path": "a.py", "old_string": "x", "new_string": "y"}}</tool_call>"#;
        let reordered = r#"<tool_call>{"name": "edit", "arguments": {"new_string": "y", "path": "a.py", "old_string": "x"}}</tool_call>"#;
        let text = format!("{}{}", one.repeat(25), reordered);
        let (_, calls) = extract_text_tool_calls(&text, &allowed(&["edit", "read"]));
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0].function.name, "edit");
    }

    #[test]
    fn distinct_calls_are_capped() {
        let text: String = (0..9)
            .map(|i| format!(r#"<tool_call>{{"name": "read", "arguments": {{"path": "f{i}.py"}}}}</tool_call>"#))
            .collect();
        let (_, calls) = extract_text_tool_calls(&text, &allowed(&["read"]));
        assert_eq!(calls.len(), MAX_CALLS_PER_TURN);
        let ids: HashSet<_> = calls.iter().map(|c| c.id.clone()).collect();
        assert_eq!(ids.len(), calls.len(), "ids must be unique");
    }

    #[test]
    fn dedupe_applies_to_native_calls_too() {
        let mk = |args: &str| ToolCall {
            id: String::new(),
            kind: "function".into(),
            function: ToolCallFunction { name: "bash".into(), arguments: args.into() },
        };
        let out = dedupe_and_cap(
            vec![mk(r#"{"cmd":"ls","t":1}"#), mk(r#"{"t":1,"cmd":"ls"}"#), mk(r#"{"cmd":"pwd"}"#)],
            4,
        );
        assert_eq!(out.len(), 2);
    }

    #[test]
    fn gemma4_native_markup_with_bare_keys() {
        let text = "ok <|tool_call>call:write{path:<|\"|>src/a.py<|\"|>,content:<|\"|>print(\"hi\")\nx = {1: 2}<|\"|>,mode:-1,force:true}<tool_call|>";
        let (cleaned, calls) = extract_text_tool_calls(text, &allowed(&["write"]));
        assert_eq!(calls.len(), 1);
        let a = args_of(&calls[0]);
        assert_eq!(a["path"], "src/a.py");
        assert_eq!(a["content"], "print(\"hi\")\nx = {1: 2}");
        assert_eq!(a["mode"], -1);
        assert_eq!(a["force"], true);
        assert_eq!(cleaned, "ok");
    }

    #[test]
    fn flat_bare_json_is_accepted() {
        let text = r#"Writing it now: {"name": "write", "path": "a.py", "content": "x = 1"} done"#;
        let (cleaned, calls) = extract_text_tool_calls(text, &allowed(&["write"]));
        assert_eq!(calls.len(), 1);
        let a = args_of(&calls[0]);
        assert_eq!(a["path"], "a.py");
        assert_eq!(a["content"], "x = 1");
        assert!(a.get("name").is_none());
        assert_eq!(cleaned, "Writing it now:  done");
    }

    #[test]
    fn flat_read_call_exact_shape() {
        let text = r#"{"name": "read", "path": "src/main.rs"}"#;
        let (cleaned, calls) = extract_text_tool_calls(text, &allowed(&["read"]));
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0].function.name, "read");
        assert_eq!(args_of(&calls[0]), serde_json::json!({"path": "src/main.rs"}));
        assert!(cleaned.is_empty());
    }

    #[test]
    fn nested_arguments_json() {
        let text = r#"{"name": "edit", "arguments": {"path": "a.py", "opts": {"replace_all": true, "lines": [1, 2]}}}"#;
        let (_, calls) = extract_text_tool_calls(text, &allowed(&["edit"]));
        assert_eq!(calls.len(), 1);
        let a = args_of(&calls[0]);
        assert_eq!(a["opts"]["replace_all"], true);
        assert_eq!(a["opts"]["lines"], serde_json::json!([1, 2]));
    }

    #[test]
    fn unclosed_call_with_missing_brace_and_raw_newlines() {
        let text = "<tool_call>{\"name\": \"write\", \"arguments\": {\"path\": \"a.py\", \"content\": \"def f():\n    return 1\n\"}";
        let (_, calls) = extract_text_tool_calls(text, &allowed(&["write"]));
        assert_eq!(calls.len(), 1);
        assert_eq!(args_of(&calls[0])["content"], "def f():\n    return 1\n");
    }

    #[test]
    fn invalid_escapes_are_repaired() {
        let text = r#"{"name": "write", "arguments": {"path": "r.py", "content": "re.compile('\d+')"}}"#;
        let (_, calls) = extract_text_tool_calls(text, &allowed(&["write"]));
        assert_eq!(calls.len(), 1);
        assert_eq!(args_of(&calls[0])["content"], "re.compile('\\d+')");
    }

    #[test]
    fn fenced_json_block() {
        let text = "Here:\n```json\n{\"name\": \"read\", \"arguments\": {\"path\": \"README.md\"}}\n```";
        let (cleaned, calls) = extract_text_tool_calls(text, &allowed(&["read"]));
        assert_eq!(calls.len(), 1);
        assert_eq!(cleaned, "Here:");
    }

    #[test]
    fn unknown_tools_and_garbage_are_ignored() {
        let text = r#"<tool_call>{"name": "rm_rf", "arguments": {}}</tool_call> {not json at all} <tool_call>{"name": "read", "arguments": </tool_call>"#;
        let (cleaned, calls) = extract_text_tool_calls(text, &allowed(&["read"]));
        assert!(calls.is_empty());
        assert_eq!(cleaned, text.trim());
    }

    #[test]
    fn write_salvage_handles_unescaped_quotes() {
        let text = r#"{"name": "write", "arguments": {"path": "a.py", "content": "print("hi")\nprint('x')"}}"#;
        let (cleaned, calls) = extract_text_tool_calls(text, &allowed(&["write", "read"]));
        assert_eq!(calls.len(), 1);
        let a = args_of(&calls[0]);
        assert_eq!(a["path"], "a.py");
        assert_eq!(a["content"], "print(\"hi\")\nprint('x')");
        assert!(cleaned.is_empty());
    }

    #[test]
    fn plain_prose_yields_no_calls() {
        let text = "The answer is 42. Use {braces} freely.";
        let (cleaned, calls) = extract_text_tool_calls(text, &allowed(&["read", "write"]));
        assert!(calls.is_empty());
        assert_eq!(cleaned, text);
    }

    #[test]
    fn schema_injection_flattens_tool_turns() {
        let tools = vec![ToolDefinition::function(
            "read",
            "Read a file",
            serde_json::json!({"type": "object", "properties": {"path": {"type": "string"}}}),
        )];
        let call = ToolCall {
            id: "c1".into(),
            kind: "function".into(),
            function: ToolCallFunction { name: "read".into(), arguments: r#"{"path":"a"}"#.into() },
        };
        let msgs = vec![
            ChatMessage::system("You are Magic."),
            ChatMessage::user("read a"),
            ChatMessage::assistant_tool_calls(None, vec![call]),
            ChatMessage::tool_result("c1", "read", "hello"),
            ChatMessage::user("thanks"),
        ];
        let out = inject_tool_schema(&msgs, &tools);
        assert_eq!(out.len(), 4);
        assert_eq!(out[0].role, "system");
        let sys = out[0].content.as_deref().unwrap();
        assert!(sys.starts_with("You are Magic."));
        assert!(sys.contains("exactly ONE block"));
        assert!(sys.contains("\"name\":\"read\""));
        assert_eq!(out[2].role, "assistant");
        assert_eq!(
            out[2].content.as_deref().unwrap(),
            r#"<tool_call>{"name": "read", "arguments": {"path":"a"}}</tool_call>"#
        );
        assert_eq!(out[3].role, "user");
        assert_eq!(out[3].content.as_deref().unwrap(), "[Tool result (read)]:\nhello\n\nthanks");
        assert!(out.iter().all(|m| m.tool_calls.is_none()));
    }

    #[test]
    fn max_tokens_floors() {
        assert_eq!(effective_max_tokens(None, false, false), DEFAULT_MAX_TOKENS);
        assert_eq!(effective_max_tokens(Some(512), true, false), TOOL_MAX_TOKENS_FLOOR);
        assert_eq!(effective_max_tokens(Some(9000), true, false), 9000);
        assert_eq!(effective_max_tokens(Some(256), false, true), THINK_MAX_TOKENS_FLOOR);
        assert_eq!(effective_max_tokens(Some(0), false, false), DEFAULT_MAX_TOKENS);
    }

    #[test]
    fn think_markers_are_stripped() {
        let mut msgs = vec![ChatMessage::user("old /think"), ChatMessage::user("explain this /think  ")];
        assert!(strip_think_markers(&mut msgs));
        assert_eq!(msgs[0].content.as_deref(), Some("old"));
        assert_eq!(msgs[1].content.as_deref(), Some("explain this"));
        let mut msgs = vec![ChatMessage::user("a /think"), ChatMessage::user("b /no_think")];
        assert!(!strip_think_markers(&mut msgs));
        assert_eq!(msgs[1].content.as_deref(), Some("b"));
        let mut msgs = vec![ChatMessage::user("see http://x/think")];
        assert!(!strip_think_markers(&mut msgs));
    }

    #[test]
    fn reasoning_is_split_from_content() {
        let (v, r) = split_reasoning("<|channel>thought\nplan it<channel|>The answer.");
        assert_eq!(v, "The answer.");
        assert!(r.contains("plan it"));
        let (v, r) = split_reasoning("Partial <think>never closed");
        assert_eq!(v, "Partial");
        assert!(r.contains("never closed"));
        let (v, r) = split_reasoning("plain");
        assert_eq!((v.as_str(), r.as_str()), ("plain", ""));
    }
}
