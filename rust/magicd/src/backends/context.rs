//! Fit a chat request into the model's context window.
//!
//! `magicd` sends whole thread histories; a long thread (or a long Hive tool
//! loop) can exceed `n_ctx`, which llama-server rejects outright. Before
//! sending, the backend counts the prompt exactly (`/apply-template` +
//! `/tokenize`) when it is anywhere near the limit, then [`trim_to_budget`]
//! drops the oldest whole turns (an assistant tool-call turn always goes with
//! its tool results) and, if that is not enough, shortens the largest messages.

use crate::llm::ChatMessage;

/// Appended to the first system message when turns were dropped.
pub const TRIM_NOTE: &str = "[Note: earlier conversation was trimmed to fit the model's context window.]";

const MIN_KEEP_CHARS: usize = 600;
const PER_MESSAGE_OVERHEAD: usize = 8;

fn msg_chars(m: &ChatMessage) -> usize {
    let content = m.content.as_deref().map(str::len).unwrap_or(0);
    let calls: usize = m
        .tool_calls
        .iter()
        .flatten()
        .map(|c| c.function.name.len() + c.function.arguments.len() + 16)
        .sum();
    content + calls + PER_MESSAGE_OVERHEAD
}

/// Byte length of everything that becomes prompt text (upper bound on tokens).
pub fn approx_chars(messages: &[ChatMessage]) -> usize {
    messages.iter().map(msg_chars).sum()
}

/// Tokens to keep free for the reply.
pub fn reply_reserve(n_ctx: u64, max_tokens: u32) -> u64 {
    (max_tokens as u64).min(n_ctx / 4).max(256)
}

/// `[start, end)` ranges: an assistant turn with tool_calls plus the tool
/// results that follow it form one unit; every other message is its own unit.
fn units(messages: &[ChatMessage], from: usize) -> Vec<(usize, usize)> {
    let mut out = Vec::new();
    let mut i = from;
    while i < messages.len() {
        let mut j = i + 1;
        if messages[i].role == "assistant" && messages[i].tool_calls.as_ref().is_some_and(|c| !c.is_empty()) {
            while j < messages.len() && messages[j].role == "tool" {
                j += 1;
            }
        }
        out.push((i, j));
        i = j;
    }
    out
}

fn shorten(text: &str, keep: usize) -> String {
    if text.len() <= keep {
        return text.to_string();
    }
    let head_len = keep * 3 / 5;
    let tail_len = keep - head_len;
    let mut h = head_len;
    while !text.is_char_boundary(h) {
        h -= 1;
    }
    let mut t = text.len() - tail_len;
    while !text.is_char_boundary(t) {
        t += 1;
    }
    format!(
        "{}\n...[{} characters trimmed to fit context]...\n{}",
        &text[..h],
        t - h,
        &text[t..]
    )
}

/// Shrink `messages` so a prompt that measured `counted` tokens lands under
/// `budget`. Returns `None` when it already fits. The newest unit and the
/// latest user message are never dropped.
pub fn trim_to_budget(messages: &[ChatMessage], counted: u64, budget: u64) -> Option<Vec<ChatMessage>> {
    if counted <= budget {
        return None;
    }
    let total = approx_chars(messages).max(1) as f64;
    let tokens_per_char = counted as f64 / total;
    // Characters to remove, with a 15% safety margin.
    let mut need = (((counted - budget) as f64 * 1.15) / tokens_per_char).ceil() as usize;

    let lead = messages.iter().take_while(|m| m.role == "system").count();
    let us = units(messages, lead);
    let last_user = messages.iter().rposition(|m| m.role == "user");
    let protected = |u: &(usize, usize)| -> bool {
        Some(u) == us.last() || last_user.is_some_and(|lu| lu >= u.0 && lu < u.1)
    };

    // 1. Drop the oldest unprotected units (protected ones -- e.g. a Hive task
    //    anchor at the top -- are kept in place and skipped over).
    let mut drop = vec![false; us.len()];
    for (k, u) in us.iter().enumerate() {
        if need == 0 {
            break;
        }
        if protected(u) {
            continue;
        }
        need = need.saturating_sub(messages[u.0..u.1].iter().map(msg_chars).sum());
        drop[k] = true;
    }
    // Do not resume on a plain assistant reply whose question was dropped.
    if let Some(k) = (1..us.len()).find(|&k| !drop[k] && drop[k - 1]) {
        let u = us[k];
        let m = &messages[u.0];
        if m.role == "assistant" && m.tool_calls.is_none() && !protected(&u) {
            drop[k] = true;
        }
    }
    let dropped = drop.iter().any(|d| *d);
    let mut out: Vec<ChatMessage> = messages[..lead].to_vec();
    for (k, u) in us.iter().enumerate() {
        if !drop[k] {
            out.extend_from_slice(&messages[u.0..u.1]);
        }
    }

    // 2. Still too big: shorten the largest messages (never below MIN_KEEP_CHARS).
    let mut guard = 0;
    while need > 0 && guard < 64 {
        guard += 1;
        let Some((idx, len)) = out
            .iter()
            .enumerate()
            .map(|(i, m)| (i, m.content.as_deref().map(str::len).unwrap_or(0)))
            .filter(|(_, l)| *l > MIN_KEEP_CHARS)
            .max_by_key(|(_, l)| *l)
        else {
            break;
        };
        let keep = len.saturating_sub(need + 64).max(MIN_KEEP_CHARS);
        let before = len;
        let shortened = shorten(out[idx].content.as_deref().unwrap_or(""), keep);
        let after = shortened.len();
        out[idx].content = Some(shortened);
        need = need.saturating_sub(before.saturating_sub(after));
        if after >= before {
            break;
        }
    }

    if dropped {
        if let Some(sys) = out.first_mut().filter(|m| m.role == "system") {
            let c = sys.content.get_or_insert_with(String::new);
            if !c.contains(TRIM_NOTE) {
                c.push_str("\n\n");
                c.push_str(TRIM_NOTE);
            }
        }
    }
    Some(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::llm::{ToolCall, ToolCallFunction};

    fn history(turns: usize, each: usize) -> Vec<ChatMessage> {
        let mut v = vec![ChatMessage::system("You are Magic.")];
        for i in 0..turns {
            v.push(ChatMessage::user(format!("q{i} {}", "x".repeat(each))));
            v.push(ChatMessage::assistant_text(format!("a{i} {}", "y".repeat(each))));
        }
        v.push(ChatMessage::user("latest question"));
        v
    }

    #[test]
    fn fits_already_returns_none() {
        assert!(trim_to_budget(&history(2, 10), 100, 200).is_none());
    }

    #[test]
    fn drops_oldest_turns_and_keeps_system_and_latest() {
        let msgs = history(20, 1000); // ~40k chars
        let total = approx_chars(&msgs) as u64;
        let counted = total / 3; // ~3 chars/token
        let budget = counted / 2;
        let out = trim_to_budget(&msgs, counted, budget).unwrap();
        assert_eq!(out[0].role, "system");
        assert!(out[0].content.as_deref().unwrap().contains(TRIM_NOTE));
        assert_eq!(out.last().unwrap().content.as_deref(), Some("latest question"));
        assert_eq!(out[1].role, "user", "conversation resumes on a user turn");
        let est = approx_chars(&out) as f64 * counted as f64 / total as f64;
        assert!(est <= budget as f64, "est {est} > budget {budget}");
        assert!(out.len() < msgs.len());
        // contiguous: what remains is the newest suffix
        let kept_first = out[1].content.clone().unwrap();
        let pos = msgs.iter().position(|m| m.content.as_deref() == Some(kept_first.as_str())).unwrap();
        assert_eq!(&msgs[pos..], &out[1..]);
    }

    #[test]
    fn tool_results_stay_with_their_call() {
        let call = |id: &str| ToolCall {
            id: id.into(),
            kind: "function".into(),
            function: ToolCallFunction { name: "read".into(), arguments: "{}".into() },
        };
        let mut msgs = vec![ChatMessage::system("sys"), ChatMessage::user("task")];
        for i in 0..10 {
            let id = format!("c{i}");
            msgs.push(ChatMessage::assistant_tool_calls(None, vec![call(&id)]));
            msgs.push(ChatMessage::tool_result(&id, "read", "z".repeat(2000)));
        }
        let total = approx_chars(&msgs) as u64;
        let out = trim_to_budget(&msgs, total / 3, total / 9).unwrap();
        // every tool message is preceded by its assistant call
        for (i, m) in out.iter().enumerate() {
            if m.role == "tool" {
                let prev = &out[i - 1];
                assert!(prev.role == "tool" || prev.tool_calls.is_some(), "orphan tool result at {i}");
            }
        }
        // the only user message (the task) is protected, older tool turns go
        assert_eq!(out[1].content.as_deref(), Some("task"));
        assert!(out.len() < msgs.len(), "some tool turns were dropped");
        assert!(!out.iter().any(|m| m.tool_call_id.as_deref() == Some("c0")));
        // the newest tool unit survives
        assert_eq!(out.last().unwrap().tool_call_id.as_deref(), Some("c9"));
    }

    #[test]
    fn huge_single_message_is_shortened() {
        let msgs = vec![ChatMessage::system("s".repeat(60_000)), ChatMessage::user("hi")];
        let out = trim_to_budget(&msgs, 20_000, 8_000).unwrap();
        let sys = out[0].content.as_deref().unwrap();
        assert!(sys.len() < 30_000, "len {}", sys.len());
        assert!(sys.contains("characters trimmed to fit context"));
        assert_eq!(out[1].content.as_deref(), Some("hi"));
    }

    #[test]
    fn shorten_respects_utf8_boundaries() {
        let s = "é".repeat(5000);
        let out = shorten(&s, 1001);
        assert!(out.contains("trimmed"));
    }

    #[test]
    fn reserve_is_bounded() {
        assert_eq!(reply_reserve(16384, 6144), 4096);
        assert_eq!(reply_reserve(16384, 1536), 1536);
        assert_eq!(reply_reserve(16384, 10), 256);
    }
}
