use crate::diagnostics::run_post_edit_diagnostics;
use crate::llm::ToolDefinition;
use crate::sandbox::{
    atomic_write_jailed, canonicalize_worktree_root, resolve_jailed_path, run_bash, truncate_output,
};
use crate::shutdown::{ProcessGuard, ShutdownSignal};
use ignore::WalkBuilder;
use regex::Regex;
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::fs;
use std::io::Read;
use std::path::Path;

const SKIP_DIRS: &[&str] = &[
    ".git",
    "node_modules",
    "__pycache__",
    "target",
    ".pytest_cache",
    ".venv",
    "venv",
];

const MAX_LS_ENTRIES: usize = 200;
const MAX_GLOB_RESULTS: usize = 200;
const MAX_GREP_MATCHES: usize = 150;

#[derive(Clone, Debug)]
pub struct ToolExecResult {
    pub ok: bool,
    pub output: String,
    pub modified_file: Option<String>,
}

impl ToolExecResult {
    pub fn success(output: impl Into<String>, modified_file: Option<String>) -> Self {
        Self {
            ok: true,
            output: output.into(),
            modified_file,
        }
    }

    pub fn error(msg: impl Into<String>) -> Self {
        Self {
            ok: false,
            output: format!("ERROR: {}", msg.into()),
            modified_file: None,
        }
    }
}

/// The 7 OpenCode-style core tools exposed as native OpenAI function schemas.
pub fn core_tool_definitions() -> Vec<ToolDefinition> {
    vec![
        ToolDefinition::function(
            "read",
            "Read a line-numbered slice of a file inside the worktree (`12: code...`).",
            json!({
                "type": "object",
                "properties": {
                    "path": { "type": "string", "description": "Relative path inside the worktree." },
                    "offset": { "type": "integer", "description": "1-based start line (default 1).", "default": 1 },
                    "limit": { "type": "integer", "description": "Max lines to return (default 200).", "default": 200 }
                },
                "required": ["path"]
            }),
        ),
        ToolDefinition::function(
            "edit",
            "Replace `old_string` with `new_string` in an existing file (supports line-trimmed whitespace fallback). Appends post-edit compiler/linter diagnostics. Locked Verifier test files can NOT be changed by `edit` or `write` — fix the implementation instead. If `edit` fails on an unlocked file, re-`read` it and retry with exact text, or use `write` to overwrite the whole file. Never repeat an identical failing call. `new_string` must differ from `old_string` (identical strings are a no-op and are rejected).",
            json!({
                "type": "object",
                "properties": {
                    "path": { "type": "string", "description": "Relative path inside the worktree." },
                    "old_string": { "type": "string", "description": "Exact text block to find." },
                    "new_string": { "type": "string", "description": "Replacement text block." },
                    "replace_all": { "type": "boolean", "description": "Replace all occurrences instead of requiring a unique match (default false).", "default": false }
                },
                "required": ["path", "old_string", "new_string"]
            }),
        ),
        ToolDefinition::function(
            "write",
            "Atomically write full `content` to `path` inside the worktree and run instant post-edit diagnostics.",
            json!({
                "type": "object",
                "properties": {
                    "path": { "type": "string", "description": "Relative file path inside the worktree." },
                    "content": { "type": "string", "description": "Complete file contents." }
                },
                "required": ["path", "content"]
            }),
        ),
        ToolDefinition::function(
            "ls",
            "List directory entries inside the worktree (skipping ignored/build artifacts).",
            json!({
                "type": "object",
                "properties": {
                    "path": { "type": "string", "description": "Relative directory path (default '.').", "default": "." }
                }
            }),
        ),
        ToolDefinition::function(
            "glob",
            "Find files matching a glob pattern (e.g. `**/*.rs`, `tests/test_*.py`), respecting `.gitignore`.",
            json!({
                "type": "object",
                "properties": {
                    "pattern": { "type": "string", "description": "Glob pattern relative to worktree root." }
                },
                "required": ["pattern"]
            }),
        ),
        ToolDefinition::function(
            "grep",
            "Search text files with a regex pattern inside the worktree (skipping `.gitignore` and binary files).",
            json!({
                "type": "object",
                "properties": {
                    "pattern": { "type": "string", "description": "Regular expression pattern to search for." },
                    "path": { "type": "string", "description": "Optional directory or file scope (default '.').", "default": "." }
                },
                "required": ["pattern"]
            }),
        ),
        ToolDefinition::function(
            "bash",
            "Execute a shell command inside the worktree in an isolated process group with a hard timeout.",
            json!({
                "type": "object",
                "properties": {
                    "command": { "type": "string", "description": "Shell command to execute." },
                    "timeout": { "type": "integer", "description": "Timeout in seconds (default 60).", "default": 60 }
                },
                "required": ["command"]
            }),
        ),
    ]
}

/// Read-only tool subset for `spawn_scout` (`read`, `ls`, `glob`, `grep` only).
pub fn scout_tool_definitions() -> Vec<ToolDefinition> {
    core_tool_definitions()
        .into_iter()
        .filter(|t| matches!(t.function.name.as_str(), "read" | "ls" | "glob" | "grep"))
        .collect()
}

/// Full Hive Builder toolset: 7 core tools + `spawn_scout(task)` + `finish_task(summary)`.
pub fn builder_tool_definitions() -> Vec<ToolDefinition> {
    let mut tools = core_tool_definitions();
    tools.push(ToolDefinition::function(
        "spawn_scout",
        "Delegate a read-only codebase exploration question to a fast 4-turn scout sub-loop so raw file dumps do not clutter your context.",
        json!({
            "type": "object",
            "properties": {
                "task": { "type": "string", "description": "Specific exploration question for the read-only scout." }
            },
            "required": ["task"]
        }),
    ));
    tools.push(ToolDefinition::function(
        "finish_task",
        "Declare implementation complete once `.magic/PLAN.md` has zero unchecked `- [ ]` items and all tests pass.",
        json!({
            "type": "object",
            "properties": {
                "summary": { "type": "string", "description": "Concise summary of changes made and tests verified." }
            },
            "required": ["summary"]
        }),
    ));
    tools
}

fn is_skipped_component(name: &str) -> bool {
    SKIP_DIRS.contains(&name)
}

fn is_probably_binary(path: &Path) -> bool {
    let Ok(mut f) = fs::File::open(path) else {
        return true;
    };
    let mut buf = [0u8; 4096];
    let Ok(n) = f.read(&mut buf) else {
        return true;
    };
    buf[..n].contains(&0)
}

fn glob_to_regex(pattern: &str) -> Result<Regex, String> {
    let pat = pattern.trim().replace('\\', "/");
    let chars: Vec<char> = pat.chars().collect();
    let mut rx = String::from("^");
    let mut i = 0;
    while i < chars.len() {
        let c = chars[i];
        if c == '*' && i + 1 < chars.len() && chars[i + 1] == '*' {
            if i + 2 < chars.len() && chars[i + 2] == '/' {
                rx.push_str("(?:.*/)?");
                i += 3;
            } else {
                rx.push_str(".*");
                i += 2;
            }
        } else if c == '*' {
            rx.push_str("[^/]*");
            i += 1;
        } else if c == '?' {
            rx.push_str("[^/]");
            i += 1;
        } else {
            if ".+^$()[]{}|\\".contains(c) {
                rx.push('\\');
            }
            rx.push(c);
            i += 1;
        }
    }
    rx.push('$');
    Regex::new(&rx).map_err(|e| format!("invalid glob pattern '{pattern}': {e}"))
}

/// Replace `old_string` with `new_string` using exact matching first, falling back to
/// line-trimmed whitespace matching when exact whitespace differs slightly.
pub fn apply_edit_str(
    original: &str,
    old_string: &str,
    new_string: &str,
    replace_all: bool,
) -> Result<(String, &'static str, usize), String> {
    if old_string.is_empty() {
        return Err("old_string cannot be empty".to_string());
    }
    if old_string == new_string {
        return Err("old_string and new_string are identical — this edit is a no-op and changes nothing. `new_string` must contain the CHANGED text. If the file is already correct, stop editing it: run the tests with `bash`, then tick `.magic/PLAN.md`.".to_string());
    }

    let exact_matches: Vec<usize> = original.match_indices(old_string).map(|(idx, _)| idx).collect();
    if exact_matches.len() == 1 {
        let idx = exact_matches[0];
        let mut updated = String::with_capacity(original.len() + new_string.len());
        updated.push_str(&original[..idx]);
        updated.push_str(new_string);
        updated.push_str(&original[idx + old_string.len()..]);
        return Ok((updated, "exact", 1));
    }
    if exact_matches.len() > 1 {
        if !replace_all {
            return Err(format!(
                "ambiguous match: old_string matched {} locations (include more surrounding lines or set replace_all=true)",
                exact_matches.len()
            ));
        }
        return Ok((
            original.replace(old_string, new_string),
            "exact_replace_all",
            exact_matches.len(),
        ));
    }

    // Fallback: line-trimmed whitespace block match
    let orig_lines: Vec<&str> = original.split('\n').collect();
    let mut needle_lines: Vec<&str> = old_string.split('\n').collect();
    if needle_lines.last() == Some(&"") && needle_lines.len() > 1 {
        needle_lines.pop();
    }
    let needle_trimmed: Vec<&str> = needle_lines.iter().map(|l| l.trim()).collect();
    if needle_trimmed.is_empty() || needle_trimmed.iter().all(|l| l.is_empty()) {
        return Err("old_string not found in file".to_string());
    }

    let win = needle_trimmed.len();
    if win > orig_lines.len() {
        return Err("old_string not found in file".to_string());
    }

    let mut hit_starts: Vec<usize> = Vec::new();
    for start in 0..=(orig_lines.len() - win) {
        let matches_trimmed = orig_lines[start..start + win]
            .iter()
            .zip(needle_trimmed.iter())
            .all(|(a, b)| a.trim() == *b);
        if matches_trimmed {
            hit_starts.push(start);
        }
    }

    if hit_starts.is_empty() {
        return Err("old_string not found in file (checked exact and line-trimmed fallback)".to_string());
    }
    if hit_starts.len() > 1 && !replace_all {
        return Err(format!(
            "ambiguous line-trimmed match: old_string matched {} locations (include more surrounding lines or set replace_all=true)",
            hit_starts.len()
        ));
    }

    let mut replacement_lines: Vec<&str> = new_string.split('\n').collect();
    if old_string.ends_with('\n') && !new_string.ends_with('\n') {
        // keep replacement_lines as-is
    } else if new_string.ends_with('\n') && replacement_lines.last() == Some(&"") && replacement_lines.len() > 1 {
        replacement_lines.pop();
    }

    let mut out_lines: Vec<&str> = Vec::with_capacity(orig_lines.len() + replacement_lines.len());
    let mut cursor = 0usize;
    let mut applied = 0usize;
    for &start in &hit_starts {
        if start < cursor {
            continue;
        }
        out_lines.extend_from_slice(&orig_lines[cursor..start]);
        out_lines.extend_from_slice(&replacement_lines);
        cursor = start + win;
        applied += 1;
        if !replace_all {
            break;
        }
    }
    out_lines.extend_from_slice(&orig_lines[cursor..]);
    Ok((out_lines.join("\n"), "trimmed_fallback", applied))
}

/// Execute one of the 7 core OpenCode tools inside `worktree_root`.
pub async fn execute_core_tool(
    worktree_root: &Path,
    tool_name: &str,
    args: &Value,
    locked_hashes: &BTreeMap<String, String>,
    proc_guard: Option<&ProcessGuard>,
    shutdown: Option<&ShutdownSignal>,
) -> ToolExecResult {
    if let Err(blocked) = crate::hooks::pre_tool_check(worktree_root, tool_name, args) {
        return ToolExecResult::error(blocked);
    }
    match tool_name {
        "read" => exec_read(worktree_root, args),
        "edit" => exec_edit(worktree_root, args, locked_hashes, proc_guard, shutdown).await,
        "write" => exec_write(worktree_root, args, locked_hashes, proc_guard, shutdown).await,
        "ls" => exec_ls(worktree_root, args),
        "glob" => exec_glob(worktree_root, args),
        "grep" => exec_grep(worktree_root, args),
        "bash" => exec_bash(worktree_root, args, proc_guard, shutdown).await,
        other => ToolExecResult::error(format!("unknown tool '{other}'")),
    }
}

fn exec_read(worktree_root: &Path, args: &Value) -> ToolExecResult {
    let Some(path_str) = args.get("path").and_then(|v| v.as_str()) else {
        return ToolExecResult::error("missing required 'path' argument");
    };
    let offset = args
        .get("offset")
        .and_then(|v| v.as_u64())
        .unwrap_or(1)
        .max(1) as usize;
    let limit = args
        .get("limit")
        .and_then(|v| v.as_u64())
        .unwrap_or(200)
        .clamp(1, 1000) as usize;

    let (target, rel) = match resolve_jailed_path(worktree_root, path_str, false) {
        Ok(v) => v,
        Err(e) => return ToolExecResult::error(e),
    };
    if !target.is_file() {
        return ToolExecResult::error(format!("not a regular file: '{rel}'"));
    }
    let content = match fs::read_to_string(&target) {
        Ok(c) => c,
        Err(e) => return ToolExecResult::error(format!("failed to read '{rel}': {e}")),
    };

    let lines: Vec<&str> = content.lines().collect();
    let total = lines.len();
    if total == 0 {
        return ToolExecResult::success(format!("(empty file: {rel})"), None);
    }
    let start_idx = (offset - 1).min(total);
    let end_idx = (start_idx + limit).min(total);

    let mut out = String::new();
    for (idx, line) in lines[start_idx..end_idx].iter().enumerate() {
        let line_no = start_idx + idx + 1;
        out.push_str(&format!("{line_no}: {line}\n"));
    }
    if end_idx < total {
        out.push_str(&format!(
            "... (showing lines {}-{} of {}; call read with offset={} for more)",
            start_idx + 1,
            end_idx,
            total,
            end_idx + 1
        ));
    }
    ToolExecResult::success(out.trim_end().to_string(), None)
}

async fn exec_edit(
    worktree_root: &Path,
    args: &Value,
    locked_hashes: &BTreeMap<String, String>,
    proc_guard: Option<&ProcessGuard>,
    shutdown: Option<&ShutdownSignal>,
) -> ToolExecResult {
    let Some(path_str) = args.get("path").and_then(|v| v.as_str()) else {
        return ToolExecResult::error("missing required 'path' argument");
    };
    let Some(old_string) = args.get("old_string").and_then(|v| v.as_str()) else {
        return ToolExecResult::error("missing required 'old_string' argument");
    };
    let Some(new_string) = args.get("new_string").and_then(|v| v.as_str()) else {
        return ToolExecResult::error("missing required 'new_string' argument");
    };
    let replace_all = args
        .get("replace_all")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);

    let (target, rel) = match resolve_jailed_path(worktree_root, path_str, false) {
        Ok(v) => v,
        Err(e) => return ToolExecResult::error(e),
    };
    if locked_hashes.contains_key(&rel) {
        return ToolExecResult::error(format!(
            "cannot modify locked Verifier test file '{rel}' — fix the implementation instead"
        ));
    }
    if !target.is_file() {
        return ToolExecResult::error(format!("not a regular file: '{rel}'"));
    }
    let original = match fs::read_to_string(&target) {
        Ok(c) => c,
        Err(e) => return ToolExecResult::error(format!("failed to read '{rel}': {e}")),
    };

    let (updated, mode, count) =
        match apply_edit_str(&original, old_string, new_string, replace_all) {
            Ok(v) => v,
            Err(e) => return ToolExecResult::error(format!("{rel}: {e}")),
        };

    if let Err(e) = atomic_write_jailed(worktree_root, &rel, &updated) {
        return ToolExecResult::error(e);
    }

    let diag = run_post_edit_diagnostics(worktree_root, &rel, proc_guard, shutdown).await;
    let msg = format!("Edited {rel} ({count} replacement(s), mode={mode}).{diag}");
    ToolExecResult::success(msg, Some(rel))
}

async fn exec_write(
    worktree_root: &Path,
    args: &Value,
    locked_hashes: &BTreeMap<String, String>,
    proc_guard: Option<&ProcessGuard>,
    shutdown: Option<&ShutdownSignal>,
) -> ToolExecResult {
    let Some(path_str) = args.get("path").and_then(|v| v.as_str()) else {
        return ToolExecResult::error("missing required 'path' argument");
    };
    let Some(content) = args.get("content").and_then(|v| v.as_str()) else {
        return ToolExecResult::error("missing required 'content' argument");
    };

    let (_, rel_check) = match resolve_jailed_path(worktree_root, path_str, true) {
        Ok(v) => v,
        Err(e) => return ToolExecResult::error(e),
    };
    if locked_hashes.contains_key(&rel_check) {
        return ToolExecResult::error(format!(
            "cannot overwrite locked Verifier test file '{rel_check}' — fix the implementation instead"
        ));
    }

    let (_, rel) = match atomic_write_jailed(worktree_root, path_str, content) {
        Ok(v) => v,
        Err(e) => return ToolExecResult::error(e),
    };

    let diag = run_post_edit_diagnostics(worktree_root, &rel, proc_guard, shutdown).await;
    let lines = content.lines().count();
    let msg = format!("Wrote {rel} ({} bytes, {lines} lines).{diag}", content.len());
    ToolExecResult::success(msg, Some(rel))
}

fn exec_ls(worktree_root: &Path, args: &Value) -> ToolExecResult {
    let raw_path = args.get("path").and_then(|v| v.as_str()).unwrap_or(".");
    let (dir, rel) = match resolve_jailed_path(worktree_root, raw_path, false) {
        Ok(v) => v,
        Err(e) => return ToolExecResult::error(e),
    };
    if !dir.is_dir() {
        return ToolExecResult::error(format!("not a directory: '{rel}'"));
    }

    let entries = match fs::read_dir(&dir) {
        Ok(rd) => rd,
        Err(e) => return ToolExecResult::error(format!("read_dir '{rel}' failed: {e}")),
    };

    let mut names: Vec<String> = Vec::new();
    for ent in entries.flatten() {
        let name = ent.file_name().to_string_lossy().to_string();
        if is_skipped_component(&name) {
            continue;
        }
        let is_dir = ent.file_type().map(|ft| ft.is_dir()).unwrap_or(false);
        names.push(if is_dir { format!("{name}/") } else { name });
    }
    names.sort();

    let total = names.len();
    if total > MAX_LS_ENTRIES {
        names.truncate(MAX_LS_ENTRIES);
        names.push(format!("... ({} more entries)", total - MAX_LS_ENTRIES));
    }
    if names.is_empty() {
        ToolExecResult::success("(empty directory)", None)
    } else {
        ToolExecResult::success(names.join("\n"), None)
    }
}

fn build_ignore_walker(root: &Path) -> WalkBuilder {
    let mut wb = WalkBuilder::new(root);
    wb.hidden(false)
        .git_ignore(true)
        .git_global(false)
        .git_exclude(true)
        .filter_entry(|entry| {
            let name = entry.file_name().to_string_lossy();
            !is_skipped_component(&name)
        });
    wb
}

fn exec_glob(worktree_root: &Path, args: &Value) -> ToolExecResult {
    let Some(pattern) = args.get("pattern").and_then(|v| v.as_str()) else {
        return ToolExecResult::error("missing required 'pattern' argument");
    };
    let canon_root = match canonicalize_worktree_root(worktree_root) {
        Ok(r) => r,
        Err(e) => return ToolExecResult::error(e),
    };
    let rx = match glob_to_regex(pattern) {
        Ok(r) => r,
        Err(e) => return ToolExecResult::error(e),
    };

    let mut matches: Vec<String> = Vec::new();
    for entry in build_ignore_walker(&canon_root).build().flatten() {
        let p = entry.path();
        if !p.is_file() {
            continue;
        }
        let Ok(rel_path) = p.strip_prefix(&canon_root) else {
            continue;
        };
        let rel_str = rel_path.to_string_lossy().replace('\\', "/");
        if rx.is_match(&rel_str) {
            matches.push(rel_str);
            if matches.len() >= MAX_GLOB_RESULTS {
                break;
            }
        }
    }
    matches.sort();
    if matches.is_empty() {
        ToolExecResult::success(format!("No files matched pattern '{pattern}'."), None)
    } else {
        let mut out = matches.join("\n");
        if matches.len() >= MAX_GLOB_RESULTS {
            out.push_str(&format!("\n... (capped at {MAX_GLOB_RESULTS} results)"));
        }
        ToolExecResult::success(out, None)
    }
}

fn exec_grep(worktree_root: &Path, args: &Value) -> ToolExecResult {
    let Some(pattern) = args.get("pattern").and_then(|v| v.as_str()) else {
        return ToolExecResult::error("missing required 'pattern' argument");
    };
    let scope_raw = args.get("path").and_then(|v| v.as_str()).unwrap_or(".");
    let canon_root = match canonicalize_worktree_root(worktree_root) {
        Ok(r) => r,
        Err(e) => return ToolExecResult::error(e),
    };
    let (scope_path, _) = match resolve_jailed_path(&canon_root, scope_raw, false) {
        Ok(v) => v,
        Err(e) => return ToolExecResult::error(e),
    };
    let rx = match Regex::new(pattern) {
        Ok(r) => r,
        Err(e) => return ToolExecResult::error(format!("invalid regex '{pattern}': {e}")),
    };

    let mut hits: Vec<String> = Vec::new();

    if scope_path.is_file() {
        grep_single_file(&canon_root, &scope_path, &rx, &mut hits);
    } else {
        for entry in build_ignore_walker(&scope_path).build().flatten() {
            let p = entry.path();
            if !p.is_file() {
                continue;
            }
            grep_single_file(&canon_root, p, &rx, &mut hits);
            if hits.len() >= MAX_GREP_MATCHES {
                break;
            }
        }
    }

    if hits.is_empty() {
        ToolExecResult::success(format!("No matches found for '{pattern}'."), None)
    } else {
        let mut out = hits.join("\n");
        if hits.len() >= MAX_GREP_MATCHES {
            out.push_str(&format!("\n... (capped at {MAX_GREP_MATCHES} matches)"));
        }
        ToolExecResult::success(out, None)
    }
}

fn grep_single_file(canon_root: &Path, file_path: &Path, rx: &Regex, hits: &mut Vec<String>) {
    if is_probably_binary(file_path) {
        return;
    }
    let Ok(text) = fs::read_to_string(file_path) else {
        return;
    };
    let rel_str = file_path
        .strip_prefix(canon_root)
        .unwrap_or(file_path)
        .to_string_lossy()
        .replace('\\', "/");
    for (idx, line) in text.lines().enumerate() {
        if rx.is_match(line) {
            let snippet: String = line.chars().take(240).collect();
            hits.push(format!("{rel_str}:{}: {snippet}", idx + 1));
            if hits.len() >= MAX_GREP_MATCHES {
                break;
            }
        }
    }
}

async fn exec_bash(
    worktree_root: &Path,
    args: &Value,
    proc_guard: Option<&ProcessGuard>,
    shutdown: Option<&ShutdownSignal>,
) -> ToolExecResult {
    let Some(command) = args.get("command").and_then(|v| v.as_str()) else {
        return ToolExecResult::error("missing required 'command' argument");
    };
    if command.trim().is_empty() {
        return ToolExecResult::error("command cannot be empty");
    }
    let timeout_secs = args
        .get("timeout")
        .and_then(|v| v.as_u64())
        .unwrap_or(60)
        .clamp(1, 600);

    match run_bash(worktree_root, command, timeout_secs, proc_guard, shutdown).await {
        Ok(res) => {
            let mut formatted = format!("exit_code: {}", res.exit_code);
            if res.timed_out {
                formatted.push_str(&format!(" (TIMED OUT after {timeout_secs}s — killed PGID)"));
            }
            if !res.stdout.trim().is_empty() {
                formatted.push_str("\nstdout:\n");
                formatted.push_str(res.stdout.trim_end());
            }
            if !res.stderr.trim().is_empty() {
                formatted.push_str("\nstderr:\n");
                formatted.push_str(res.stderr.trim_end());
            }
            let out = truncate_output(&formatted, 10_000);
            if res.exit_code == 0 && !res.timed_out {
                ToolExecResult::success(out, None)
            } else {
                ToolExecResult {
                    ok: false,
                    output: out,
                    modified_file: None,
                }
            }
        }
        Err(e) => ToolExecResult::error(e),
    }
}
