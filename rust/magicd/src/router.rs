//! Typed request router.
//!
//! Native port of the routing decisions that lived in Python:
//! * `magic_core/magic/hydra.py::classify_task` (chat / code / reason / deep / private),
//! * `magic_core/magic/reply.py` think gate (`/think`, `/no_think`, runtime
//!   `thinking_mode` auto|on|off, casual fast path, "looks hard" heuristics),
//! * endpoint / slash-command dispatch (`/build`, `/deep`, Builds tab) and
//!   `config/models.yaml` model resolution.
//!
//! (`magic_core/router.py` itself only fans prompts out to backends; that job
//! now belongs to `backends::BackendRegistry`.)
//!
//! Regexes come from `config/guardrails.yaml` (`hard_gates.casual_fast_path`,
//! `hard_gates.reply`) so Python and Rust share one source of truth; the
//! built-in defaults below are verbatim copies used when the file is missing.

use crate::config::ModelEntry;
use regex::Regex;
use serde::Serialize;
use serde_json::Value;
use std::path::Path;
use std::sync::OnceLock;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum TaskKind {
    Chat,
    Code,
    Reason,
    Deep,
    Private,
}

/// How a turn is served.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Mode {
    /// Casual / brief turn: thinking off.
    Fast,
    /// Normal single-model answer.
    Direct,
    /// Reasoning turn: thinking on (`/deep`, `/think`, or a hard question).
    Deep,
    /// Hive `/build` job.
    Build,
    /// Private-mode role-play (rulebook hooks apply).
    Private,
}

/// Which HTTP surface the request arrived on.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Endpoint {
    Chat,
    Deep,
    Build,
    Private,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum ThinkingMode {
    Auto,
    On,
    Off,
}

impl ThinkingMode {
    pub fn parse(s: &str) -> Self {
        match s.trim().to_ascii_lowercase().as_str() {
            "on" | "true" | "1" => Self::On,
            "off" | "false" | "0" => Self::Off,
            _ => Self::Auto,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize)]
pub struct RouteDecision {
    pub mode: Mode,
    pub task: TaskKind,
    pub think: bool,
    pub model: String,
    /// The user's text with any routing command (`/deep`, `/build`) removed.
    pub message: String,
}

pub struct RouterConfig {
    casual_re: Regex,
    fact_cue_re: Regex,
    casual_max_words: usize,
    casual_allow_qmark: bool,
    hard_re: Regex,
    hard_min_words: usize,
    think_analytical_re: Regex,
}

const DEF_CASUAL: &str = r"^(?:hi+|hey+|hello|yo|sup|morning|evening|night|thanks?|thank you|thx|ok|okay|cool|nice|got it|sounds good|lol|lmao|haha|how are you|what'?s up)[.!?\s]*$";
const DEF_FACT_CUE: &str = r"\b(?:who|what|when|where|which|whose|19\d\d|20[0-3]\d|was|were|could|did|had|made|wrote|created|directed|played|voiced|born|died|killed|aired|released|won|beat|invented|founded|starred|featured|sang|rapped)\b";
const DEF_HARD: &str = r"```|\b(code|script|function|class|bug|debug|fix|error|exception|traceback|regex|algorithm|refactor|optimi[sz]e|implement|compile|install|configure|deploy|sql|query|command|bash|shell|python|javascript|typescript|kotlin|rust|golang|docker|systemd|kubernetes|yaml|json|api|endpoint|schema|explain|why|how|how\s+(do|would|can|should)\s+i|how\s+to|why\s+(does|is|are|do|doesn)|step[-\s]by[-\s]step|calculate|prove|design|architect|compare|trace|trade-?off|difference\s+between|what(?:'s| is)\s+the\s+best)\b";
const DEF_ANALYTICAL: &str = r"\b(analy[sz]e|derive|evaluat\w*|reason(?:\s+through)?|troubleshoot|diagnos\w*|audit|deduce|infer|synthesi[sz]e|formulate|first\s+principles|pros\s+and\s+cons|walk\s+me\s+through|break\s+(?:it|this)\s+down|in\s+depth|thoroughly)\b";

fn ci(pat: &str) -> Option<Regex> {
    Regex::new(&format!("(?i){pat}")).ok()
}

fn re(cell: &'static OnceLock<Regex>, pat: &str) -> &'static Regex {
    cell.get_or_init(|| Regex::new(pat).expect("static regex"))
}

impl Default for RouterConfig {
    fn default() -> Self {
        Self {
            casual_re: ci(DEF_CASUAL).unwrap(),
            fact_cue_re: ci(DEF_FACT_CUE).unwrap(),
            casual_max_words: 5,
            casual_allow_qmark: false,
            hard_re: ci(DEF_HARD).unwrap(),
            hard_min_words: 30,
            think_analytical_re: ci(DEF_ANALYTICAL).unwrap(),
        }
    }
}

impl RouterConfig {
    /// Read overrides from `config/guardrails.yaml`; any missing / invalid key
    /// keeps its built-in default.
    pub fn from_guardrails_yaml(text: &str) -> Self {
        let mut cfg = Self::default();
        let Ok(root) = serde_yaml::from_str::<Value>(text) else { return cfg };
        let hg = &root["hard_gates"];
        let cfp = &hg["casual_fast_path"];
        let rep = &hg["reply"];
        let rx = |v: &Value| v.as_str().and_then(ci);
        if let Some(r) = rx(&cfp["greetings_and_reactions_regex"]) {
            cfg.casual_re = r;
        }
        if let Some(r) = rx(&cfp["fact_cue_regex"]) {
            cfg.fact_cue_re = r;
        }
        if let Some(n) = cfp["max_words"].as_u64() {
            cfg.casual_max_words = n as usize;
        }
        if let Some(b) = cfp["allow_question_mark"].as_bool() {
            cfg.casual_allow_qmark = b;
        }
        if let Some(r) = rx(&rep["hard_keywords_regex"]) {
            cfg.hard_re = r;
        }
        if let Some(n) = rep["hard_prompt_min_words"].as_u64() {
            cfg.hard_min_words = n as usize;
        }
        if let Some(r) = rx(&rep["think_analytical_regex"]) {
            cfg.think_analytical_re = r;
        }
        cfg
    }

    pub fn load(repo_root: &Path) -> Self {
        match std::fs::read_to_string(repo_root.join("config/guardrails.yaml")) {
            Ok(t) => Self::from_guardrails_yaml(&t),
            Err(_) => Self::default(),
        }
    }

    /// `reply.py::_is_casual_chat` (minus the web-lookup probes).
    pub fn is_casual(&self, message: &str) -> bool {
        let m = message.trim();
        if self.casual_re.is_match(m) {
            return true;
        }
        if !self.casual_allow_qmark && m.contains('?') {
            return false;
        }
        let words: Vec<&str> = m.split_whitespace().collect();
        let named_entity = words.iter().skip(1).any(|w| {
            let w = w.trim_matches(|c: char| ".,!?:;\"'()".contains(c));
            w != "I"
                && w.chars().next().is_some_and(|c| c.is_ascii_uppercase())
                && w.chars().all(|c| c.is_ascii_alphanumeric() || c == '\'' || c == '-')
        });
        words.len() <= self.casual_max_words
            && !named_entity
            && !self.hard_re.is_match(m)
            && !self.fact_cue_re.is_match(m)
    }

    /// `reply.py::_looks_hard`.
    pub fn looks_hard(&self, message: &str) -> bool {
        static NON_CASUAL: OnceLock<Regex> = OnceLock::new();
        static EXPLAIN: OnceLock<Regex> = OnceLock::new();
        let m = message.trim();
        if m.split_whitespace().count() >= self.hard_min_words {
            return true;
        }
        if !self.hard_re.is_match(m) {
            return false;
        }
        if re(&NON_CASUAL, r"(?i)```|\b(code|script|function|class|bug|debug|fix|error|exception|traceback|regex|algorithm|refactor|optimi[sz]e|implement|compile|install|configure|deploy|sql|query|command|bash|shell|python|javascript|typescript|kotlin|rust|golang|docker|systemd|kubernetes|yaml|json|api|endpoint|schema|calculate|prove|design|architect|compare|trace|trade-?off|difference\s+between|what(?:'s|\s+is)\s+the\s+best|how\s+(?:do|would|can|should)\s+i|how\s+to|step[-\s]by[-\s]step)\b").is_match(m) {
            return true;
        }
        if casual_brief(m) {
            return false;
        }
        re(&EXPLAIN, r"(?i)\bexplain\b").is_match(m)
    }
}

fn casual_brief(m: &str) -> bool {
    static BRIEF: OnceLock<Regex> = OnceLock::new();
    re(&BRIEF, r"(?i)\b(?:(?:a|an|one|two|three|\d+)\s+(?:short|quick|brief)?\s*(?:sentences?|lines?|words?)|short\s+sentence|briefly|in\s+a\s+few\s+words|fun\s+fact|quick\s+fact)\b").is_match(m)
}

/// `hydra.py::classify_task`: cheap, deterministic, no model call.
pub fn classify_task(message: &str, private: bool) -> TaskKind {
    static CODE: OnceLock<Regex> = OnceLock::new();
    static REASON: OnceLock<Regex> = OnceLock::new();
    static DEEP: OnceLock<Regex> = OnceLock::new();
    if private {
        return TaskKind::Private;
    }
    let m = message.trim();
    if m.is_empty() {
        return TaskKind::Chat;
    }
    if re(&CODE, r"(?i)```|\b(code|coding|script|function|func|method|class|bug|debug|error|traceback|regex|refactor|compile|syntax|sql|query|bash|shell|python|javascript|typescript|kotlin|rust|golang|go|java|c\+\+|html|css|yaml|json|api|endpoint|docker|systemd)\b").is_match(m) {
        return TaskKind::Code;
    }
    if re(&DEEP, r"(?i)\b(think (hard|deeply|carefully)|work (it|this) out|hard problem|complex|complicated|thoroughly|in depth|deep dive|from first principles|rigorous|prove that|derive)\b").is_match(m) {
        return TaskKind::Deep;
    }
    let hard = re(&REASON, r"(?i)\b(why|how (does|do|would|can|should)|explain|analyze|analyse|compare|trade-?off|prove|derive|design|architect|reason|think (through|about)|plan|strategy|implications|pros and cons|step[-\s]by[-\s]step|walk me through|break (it|this) down)\b").is_match(m);
    if hard && m.split_whitespace().count() >= 25 {
        return TaskKind::Deep;
    }
    if hard {
        TaskKind::Reason
    } else {
        TaskKind::Chat
    }
}

fn explicit_switch(m: &str) -> Option<bool> {
    let padded = format!(" {}", m.trim_end());
    if padded.ends_with(" /no_think") {
        Some(false)
    } else if padded.ends_with(" /think") {
        Some(true)
    } else {
        None
    }
}

/// `reply.py::_should_think_for`: whether this turn gets a reasoning block.
pub fn should_think(cfg: &RouterConfig, message: &str, mode: ThinkingMode, gemma4: bool) -> bool {
    let m = message.trim();
    if m.is_empty() {
        return false;
    }
    if let Some(sw) = explicit_switch(m) {
        return sw;
    }
    match mode {
        ThinkingMode::On => return true,
        ThinkingMode::Off => return false,
        ThinkingMode::Auto => {}
    }
    if !gemma4 {
        // reply.py::_should_think
        if cfg.is_casual(m) {
            return false;
        }
        if cfg.looks_hard(m) || cfg.think_analytical_re.is_match(m) {
            return true;
        }
        let punct = m.matches(|c| c == '?' || c == ';' || c == '\n').count();
        return m.split_whitespace().count() >= 12 && punct >= 2;
    }
    if cfg.is_casual(m) || casual_brief(m) {
        return false;
    }
    classify_task(m, false) == TaskKind::Deep
}

/// Resolve a requested model against `config/models.yaml`: exact name, then
/// case-insensitive name / display name, else `fallback`.
pub fn resolve_model(requested: Option<&str>, fallback: &str, models: &[ModelEntry]) -> String {
    let Some(req) = requested.map(str::trim).filter(|r| !r.is_empty()) else {
        return fallback.to_string();
    };
    if let Some(m) = models.iter().find(|m| m.name == req) {
        return m.name.clone();
    }
    let low = req.to_ascii_lowercase();
    models
        .iter()
        .find(|m| m.name.to_ascii_lowercase() == low || m.display_name.to_ascii_lowercase() == low)
        .map(|m| m.name.clone())
        .unwrap_or_else(|| fallback.to_string())
}

fn strip_command<'a>(m: &'a str, cmd: &str) -> Option<&'a str> {
    let t = m.trim_start();
    let rest = t.strip_prefix(cmd)?;
    if rest.is_empty() || rest.starts_with(char::is_whitespace) {
        Some(rest.trim())
    } else {
        None
    }
}

pub struct RouteInput<'a> {
    pub endpoint: Endpoint,
    pub message: &'a str,
    pub source: Option<&'a str>,
    pub requested_model: Option<&'a str>,
    pub primary: &'a str,
    pub private_default: &'a str,
    pub models: &'a [ModelEntry],
    pub thinking_mode: ThinkingMode,
}

pub fn route(cfg: &RouterConfig, input: &RouteInput) -> RouteDecision {
    let msg = input.message;
    let is_gemma4 = |name: &str| {
        input
            .models
            .iter()
            .find(|m| m.name == name)
            .and_then(|m| m.chat_format.as_deref())
            == Some("gemma4")
    };

    // 1. Hive builds: /build endpoint, `/build <spec>`, or the Builds tab.
    let build_cmd = strip_command(msg, "/build");
    if input.endpoint == Endpoint::Build || build_cmd.is_some() || input.source == Some("builds_tab") {
        let model = resolve_model(input.requested_model, input.primary, input.models);
        return RouteDecision {
            mode: Mode::Build,
            task: TaskKind::Code,
            think: false,
            model,
            message: build_cmd.unwrap_or(msg).trim().to_string(),
        };
    }

    // 2. Private mode: rulebook-governed, never auto-thinks.
    if input.endpoint == Endpoint::Private {
        let model = resolve_model(input.requested_model, input.private_default, input.models);
        return RouteDecision {
            mode: Mode::Private,
            task: TaskKind::Private,
            think: explicit_switch(msg) == Some(true),
            model,
            message: msg.to_string(),
        };
    }

    let model = resolve_model(input.requested_model, input.primary, input.models);

    // 3. Deep: /deep endpoint or `/deep` / `/think` command.
    let deep_cmd = strip_command(msg, "/deep").or_else(|| strip_command(msg, "/think"));
    if input.endpoint == Endpoint::Deep || deep_cmd.is_some() {
        let text = deep_cmd.unwrap_or(msg).trim().to_string();
        return RouteDecision {
            mode: Mode::Deep,
            task: classify_task(&text, false),
            think: explicit_switch(&text) != Some(false),
            model,
            message: text,
        };
    }

    // 4. Plain chat: think gate decides Deep vs Fast vs Direct.
    let task = classify_task(msg, false);
    let think = should_think(cfg, msg, input.thinking_mode, is_gemma4(&model));
    let mode = if think {
        Mode::Deep
    } else if cfg.is_casual(msg) {
        Mode::Fast
    } else {
        Mode::Direct
    };
    RouteDecision {
        mode,
        task,
        think,
        model,
        message: msg.to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn models() -> Vec<ModelEntry> {
        vec![
            ModelEntry {
                name: "gemma4-26b-a4b".into(),
                display_name: "Gemma 4 26B".into(),
                chat_format: Some("gemma4".into()),
                ..ModelEntry::default()
            },
            ModelEntry {
                name: "gemma4-26b-a4b-uncensored".into(),
                chat_format: Some("gemma4".into()),
                ..ModelEntry::default()
            },
            ModelEntry {
                name: "llama-3.1-8b-abliterated".into(),
                chat_format: Some("llama-3".into()),
                ..ModelEntry::default()
            },
        ]
    }

    fn chat<'a>(models: &'a [ModelEntry], msg: &'a str, tm: ThinkingMode) -> RouteInput<'a> {
        RouteInput {
            endpoint: Endpoint::Chat,
            message: msg,
            source: None,
            requested_model: None,
            primary: "gemma4-26b-a4b",
            private_default: "gemma4-26b-a4b-uncensored",
            models,
            thinking_mode: tm,
        }
    }

    #[test]
    fn classify_matches_hydra() {
        assert_eq!(classify_task("fix this python traceback", false), TaskKind::Code);
        assert_eq!(classify_task("think hard about this puzzle", false), TaskKind::Deep);
        assert_eq!(classify_task("why is the sky blue", false), TaskKind::Reason);
        assert_eq!(classify_task("good morning magic", false), TaskKind::Chat);
        assert_eq!(classify_task("anything", true), TaskKind::Private);
        let long = format!("explain why {}", "word ".repeat(30));
        assert_eq!(classify_task(&long, false), TaskKind::Deep);
    }

    #[test]
    fn casual_greeting_is_fast() {
        let cfg = RouterConfig::default();
        let ms = models();
        let d = route(&cfg, &chat(&ms, "hey!", ThinkingMode::Auto));
        assert_eq!((d.mode, d.think), (Mode::Fast, false));
        assert!(!cfg.is_casual("Who directed Batman Beyond"));
    }

    #[test]
    fn ordinary_question_is_direct() {
        let cfg = RouterConfig::default();
        let ms = models();
        let d = route(&cfg, &chat(&ms, "What is a good name for a cat?", ThinkingMode::Auto));
        assert_eq!((d.mode, d.think), (Mode::Direct, false));
        assert_eq!(d.model, "gemma4-26b-a4b");
    }

    #[test]
    fn hard_question_on_gemma4_goes_deep() {
        let cfg = RouterConfig::default();
        let ms = models();
        let d = route(&cfg, &chat(&ms, "Think carefully: is P equal to NP?", ThinkingMode::Auto));
        assert_eq!((d.mode, d.think), (Mode::Deep, true));
    }

    #[test]
    fn thinking_mode_and_switches() {
        let cfg = RouterConfig::default();
        let ms = models();
        assert!(route(&cfg, &chat(&ms, "hey", ThinkingMode::On)).think);
        assert!(!route(&cfg, &chat(&ms, "think hard about it", ThinkingMode::Off)).think);
        assert!(route(&cfg, &chat(&ms, "hello there /think", ThinkingMode::Off)).think);
        assert!(!route(&cfg, &chat(&ms, "think hard about it /no_think", ThinkingMode::On)).think);
    }

    #[test]
    fn slash_commands_dispatch() {
        let cfg = RouterConfig::default();
        let ms = models();
        let b = route(&cfg, &chat(&ms, "/build a todo CLI in rust", ThinkingMode::Auto));
        assert_eq!(b.mode, Mode::Build);
        assert_eq!(b.message, "a todo CLI in rust");
        let d = route(&cfg, &chat(&ms, "/deep why do magnets work", ThinkingMode::Off));
        assert_eq!((d.mode, d.think), (Mode::Deep, true));
        assert_eq!(d.message, "why do magnets work");
        // "/builder" is not the /build command
        assert_ne!(route(&cfg, &chat(&ms, "/builder stuff", ThinkingMode::Auto)).mode, Mode::Build);
        let mut tab = chat(&ms, "make a game", ThinkingMode::Auto);
        tab.source = Some("builds_tab");
        assert_eq!(route(&cfg, &tab).mode, Mode::Build);
    }

    #[test]
    fn private_endpoint_and_model_resolution() {
        let cfg = RouterConfig::default();
        let ms = models();
        let mut p = chat(&ms, "hi", ThinkingMode::On);
        p.endpoint = Endpoint::Private;
        let d = route(&cfg, &p);
        assert_eq!((d.mode, d.think), (Mode::Private, false));
        assert_eq!(d.model, "gemma4-26b-a4b-uncensored");
        assert_eq!(resolve_model(Some("GEMMA 4 26B"), "x", &ms), "gemma4-26b-a4b");
        assert_eq!(resolve_model(Some("nope"), "gemma4-26b-a4b", &ms), "gemma4-26b-a4b");
        assert_eq!(resolve_model(None, "fallback", &ms), "fallback");
    }

    #[test]
    fn guardrails_yaml_overrides() {
        let y = "hard_gates:\n  casual_fast_path:\n    max_words: 2\n    allow_question_mark: true\n    greetings_and_reactions_regex: '^yo$'\n  reply:\n    hard_prompt_min_words: 3\n";
        let cfg = RouterConfig::from_guardrails_yaml(y);
        assert!(cfg.is_casual("yo"));
        assert!(!cfg.is_casual("hello there friend"));
        assert!(cfg.looks_hard("one two three"));
        let bad = RouterConfig::from_guardrails_yaml("hard_gates: [unclosed");
        assert!(bad.is_casual("hey"));
    }
}
