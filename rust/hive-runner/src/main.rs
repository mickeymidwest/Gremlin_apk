use ignore::WalkBuilder;
use regex::Regex;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::fs;
use std::io::{self, Read, Write};
use std::path::{Component, Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

#[cfg(unix)]
use std::os::unix::process::CommandExt;

#[cfg(unix)]
extern "C" {
    fn setpgid(pid: i32, pgid: i32) -> i32;
    fn kill(pid: i32, sig: i32) -> i32;
}

const SKIP_DIRS: &[&str] = &[
    ".git",
    "node_modules",
    "__pycache__",
    "target",
    "bin",
    "obj",
    ".pytest_cache",
    ".venv",
    "venv",
];

#[derive(Debug, Deserialize)]
struct RunnerRequest {
    worktree_root: String,
    #[serde(flatten)]
    command: Action,
}

#[derive(Debug, Deserialize)]
#[serde(tag = "action", rename_all = "snake_case")]
enum Action {
    Read {
        path: String,
        #[serde(default)]
        offset: Option<usize>,
        #[serde(default)]
        limit: Option<usize>,
    },
    Edit {
        path: String,
        old_string: String,
        new_string: String,
        #[serde(default)]
        replace_all: Option<bool>,
    },
    Write {
        path: String,
        content: String,
        #[serde(default)]
        overwrite: Option<bool>,
    },
    Glob {
        pattern: String,
        #[serde(default)]
        path: Option<String>,
        #[serde(default)]
        max_results: Option<usize>,
    },
    Grep {
        pattern: String,
        #[serde(default)]
        path: Option<String>,
        #[serde(default)]
        max_matches: Option<usize>,
    },
    WorktreeCreate {
        repo_root: String,
        worktree_path: String,
        branch_name: String,
    },
    WorktreeRollback {
        repo_root: String,
        worktree_path: String,
        branch_name: String,
    },
    LockHash {
        paths: Vec<String>,
    },
    VerifyHash {
        hashes: BTreeMap<String, String>,
    },
    Bash {
        command: String,
        #[serde(default)]
        timeout_secs: Option<u64>,
    },
}

#[derive(Debug, Serialize, Deserialize, PartialEq)]
struct RunnerResponse {
    ok: bool,
    output: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    error: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    data: Option<serde_json::Value>,
}

impl RunnerResponse {
    fn ok(output: impl Into<String>, data: Option<serde_json::Value>) -> Self {
        Self {
            ok: true,
            output: output.into(),
            error: None,
            data,
        }
    }

    fn err(msg: impl Into<String>) -> Self {
        let m = msg.into();
        Self {
            ok: false,
            output: m.clone(),
            error: Some(m),
            data: None,
        }
    }
}

fn canonicalize_root(worktree_root: &str) -> Result<PathBuf, String> {
    let trimmed = worktree_root.trim();
    if trimmed.is_empty() {
        return Err("empty worktree_root".to_string());
    }
    fs::canonicalize(trimmed).map_err(|e| format!("invalid worktree_root '{trimmed}': {e}"))
}

/// Strictly resolve `raw_path` inside `root`, rejecting `..`, escaping symlinks, and external paths.
fn resolve_jailed(root: &Path, raw_path: &str, allow_nonexistent: bool) -> Result<(PathBuf, String), String> {
    let trimmed = raw_path.trim();
    if trimmed.is_empty() {
        return Err("empty path".to_string());
    }
    let p = Path::new(trimmed);
    for comp in p.components() {
        if matches!(comp, Component::ParentDir) {
            return Err(format!("Path escapes worktree root: '{raw_path}'"));
        }
    }
    let candidate = if p.is_absolute() {
        p.to_path_buf()
    } else {
        root.join(p)
    };

    if candidate.exists() {
        let canon = fs::canonicalize(&candidate)
            .map_err(|e| format!("cannot resolve path '{raw_path}': {e}"))?;
        if !canon.starts_with(root) {
            return Err(format!("Path escapes worktree root: '{raw_path}'"));
        }
        let rel = canon
            .strip_prefix(root)
            .map_err(|_| format!("Path escapes worktree root: '{raw_path}'"))?
            .to_string_lossy()
            .replace('\\', "/");
        return Ok((canon, rel));
    }

    if !allow_nonexistent {
        return Err(format!("File or directory not found: '{raw_path}'"));
    }

    let mut ancestor = candidate.as_path();
    let mut missing_rev: Vec<std::ffi::OsString> = Vec::new();
    while !ancestor.exists() {
        let Some(name) = ancestor.file_name() else {
            return Err(format!("Path escapes worktree root: '{raw_path}'"));
        };
        missing_rev.push(name.to_os_string());
        ancestor = ancestor
            .parent()
            .ok_or_else(|| format!("Path escapes worktree root: '{raw_path}'"))?;
    }
    let canon_ancestor = fs::canonicalize(ancestor)
        .map_err(|e| format!("cannot resolve parent of '{raw_path}': {e}"))?;
    if !canon_ancestor.starts_with(root) {
        return Err(format!("Path escapes worktree root: '{raw_path}'"));
    }
    let mut resolved = canon_ancestor;
    for part in missing_rev.into_iter().rev() {
        resolved.push(part);
    }
    let rel = resolved
        .strip_prefix(root)
        .map_err(|_| format!("Path escapes worktree root: '{raw_path}'"))?
        .to_string_lossy()
        .replace('\\', "/");
    Ok((resolved, rel))
}

fn should_skip_path(rel: &Path) -> bool {
    rel.components().any(|c| {
        let s = c.as_os_str().to_string_lossy();
        SKIP_DIRS.iter().any(|skip| *skip == s.as_ref())
    })
}

fn atomic_write_file(target: &Path, content: &str) -> Result<(), String> {
    if let Some(parent) = target.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("mkdir failed: {e}"))?;
    }
    let parent = target.parent().unwrap_or_else(|| Path::new("."));
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let tmp = parent.join(format!(".hive-tmp-{}-{nanos}", std::process::id()));
    let write_res = (|| -> io::Result<()> {
        let mut f = fs::File::create(&tmp)?;
        f.write_all(content.as_bytes())?;
        f.flush()?;
        f.sync_all()?;
        Ok(())
    })();
    if let Err(e) = write_res {
        let _ = fs::remove_file(&tmp);
        return Err(format!("atomic write failed: {e}"));
    }
    if let Err(e) = fs::rename(&tmp, target) {
        let _ = fs::remove_file(&tmp);
        return Err(format!("atomic rename failed: {e}"));
    }
    Ok(())
}

fn handle_read(root: &Path, path: &str, offset: Option<usize>, limit: Option<usize>) -> RunnerResponse {
    let (target, rel) = match resolve_jailed(root, path, false) {
        Ok(v) => v,
        Err(e) => return RunnerResponse::err(e),
    };
    if !target.is_file() {
        return RunnerResponse::err(format!("Not a file: {rel}"));
    }
    let text = match fs::read_to_string(&target) {
        Ok(t) => t,
        Err(e) => return RunnerResponse::err(format!("read failed: {e}")),
    };
    let lines: Vec<&str> = text.lines().collect();
    let total = lines.len();
    if total == 0 {
        return RunnerResponse::ok(
            format!("[{rel}: empty file (0 lines)]"),
            Some(serde_json::json!({"path": rel, "total_lines": 0, "start_line": 0, "end_line": 0})),
        );
    }
    let off = offset.unwrap_or(1).max(1);
    let lim = limit.unwrap_or(200).clamp(1, 1000);
    if off > total {
        return RunnerResponse::ok(
            format!("[{rel}: offset {off} is past EOF ({total} lines)]"),
            Some(serde_json::json!({"path": rel, "total_lines": total, "start_line": off, "end_line": total})),
        );
    }
    let end_idx = (off - 1 + lim).min(total);
    let slice = &lines[off - 1..end_idx];
    let mut rendered = String::new();
    for (i, line) in slice.iter().enumerate() {
        let ln = off + i;
        rendered.push_str(&format!("{ln}: {line}\n"));
    }
    if end_idx < total || off > 1 {
        rendered.push_str(&format!("[Showing lines {off}-{end_idx} of {total}]"));
    }
    RunnerResponse::ok(
        rendered.trim_end().to_string(),
        Some(serde_json::json!({"path": rel, "total_lines": total, "start_line": off, "end_line": end_idx})),
    )
}

fn leading_ws(s: &str) -> &str {
    let trimmed = s.trim_start_matches([' ', '\t']);
    &s[..s.len() - trimmed.len()]
}

fn reindent_block(new_string: &str, anchor_indent: &str) -> String {
    let new_lines: Vec<&str> = new_string.lines().collect();
    if new_lines.is_empty() {
        return new_string.to_string();
    }
    let min_common = new_lines
        .iter()
        .filter(|l| !l.trim().is_empty())
        .map(|l| leading_ws(l).len())
        .min()
        .unwrap_or(0);
    let mut out = Vec::with_capacity(new_lines.len());
    for l in new_lines {
        if l.trim().is_empty() {
            out.push(String::new());
        } else {
            let body = if l.len() >= min_common { &l[min_common..] } else { l.trim_start() };
            out.push(format!("{anchor_indent}{body}"));
        }
    }
    let mut joined = out.join("\n");
    if new_string.ends_with('\n') {
        joined.push('\n');
    }
    joined
}

fn find_trimmed_spans(orig_lines: &[&str], old_lines: &[&str]) -> Vec<(usize, usize)> {
    if old_lines.is_empty() || old_lines.len() > orig_lines.len() {
        return Vec::new();
    }
    let old_trimmed: Vec<&str> = old_lines.iter().map(|l| l.trim()).collect();
    let mut spans = Vec::new();
    let mut i = 0;
    while i + old_lines.len() <= orig_lines.len() {
        let win_trimmed: Vec<&str> = orig_lines[i..i + old_lines.len()]
            .iter()
            .map(|l| l.trim())
            .collect();
        if win_trimmed == old_trimmed {
            spans.push((i, i + old_lines.len()));
            i += old_lines.len();
        } else {
            i += 1;
        }
    }
    spans
}

fn handle_edit(
    root: &Path,
    path: &str,
    old_string: &str,
    new_string: &str,
    replace_all: bool,
) -> RunnerResponse {
    if old_string.is_empty() {
        return RunnerResponse::err("edit requires non-empty old_string");
    }
    if old_string == new_string {
        return RunnerResponse::err("edit rejected: old_string and new_string are identical");
    }
    let (target, rel) = match resolve_jailed(root, path, false) {
        Ok(v) => v,
        Err(e) => return RunnerResponse::err(e),
    };
    if !target.is_file() {
        return RunnerResponse::err(format!("File not found: {rel}"));
    }
    let original = match fs::read_to_string(&target) {
        Ok(t) => t,
        Err(e) => return RunnerResponse::err(format!("read failed: {e}")),
    };

    let exact_hits: Vec<usize> = original.match_indices(old_string).map(|(idx, _)| idx).collect();
    let (updated, strategy) = if exact_hits.len() == 1 {
        (original.replacen(old_string, new_string, 1), "exact")
    } else if exact_hits.len() > 1 {
        if !replace_all {
            let lines: Vec<String> = exact_hits
                .iter()
                .take(8)
                .map(|idx| (original[..*idx].matches('\n').count() + 1).to_string())
                .collect();
            return RunnerResponse::err(format!(
                "Ambiguous edit: old_string matched {} locations in '{}' (lines {}). Pass more context or set replace_all=true.",
                exact_hits.len(),
                rel,
                lines.join(", ")
            ));
        }
        (original.replace(old_string, new_string), "exact_all")
    } else {
        let had_trailing_nl = original.ends_with('\n');
        let orig_lines: Vec<&str> = original.lines().collect();
        let old_lines: Vec<&str> = old_string.lines().collect();
        let spans = find_trimmed_spans(&orig_lines, &old_lines);
        if spans.is_empty() {
            return RunnerResponse::err(format!(
                "old_string not found in '{rel}' (exact or whitespace-trimmed)."
            ));
        }
        if spans.len() > 1 && !replace_all {
            let line_nums: Vec<String> = spans.iter().take(8).map(|(s, _)| (s + 1).to_string()).collect();
            return RunnerResponse::err(format!(
                "Ambiguous edit (trimmed fallback): matched {} locations in '{}' (lines {}). Set replace_all=true.",
                spans.len(),
                rel,
                line_nums.join(", ")
            ));
        }
        let mut rebuilt: Vec<String> = Vec::new();
        let mut cursor = 0usize;
        let apply_spans = if replace_all { &spans[..] } else { &spans[..1] };
        for (start_i, end_i) in apply_spans {
            for &ln in &orig_lines[cursor..*start_i] {
                rebuilt.push(ln.to_string());
            }
            let anchor = leading_ws(orig_lines[*start_i]);
            let block = reindent_block(new_string, anchor);
            for ln in block.lines() {
                rebuilt.push(ln.to_string());
            }
            cursor = *end_i;
        }
        for &ln in &orig_lines[cursor..] {
            rebuilt.push(ln.to_string());
        }
        let mut out_s = rebuilt.join("\n");
        if had_trailing_nl && !out_s.ends_with('\n') {
            out_s.push('\n');
        }
        (out_s, "trimmed_indent_fallback")
    };

    if let Err(e) = atomic_write_file(&target, &updated) {
        return RunnerResponse::err(e);
    }
    RunnerResponse::ok(
        format!("Edited '{rel}' ({strategy})."),
        Some(serde_json::json!({"path": rel, "strategy": strategy})),
    )
}

fn handle_write(root: &Path, path: &str, content: &str, overwrite: bool) -> RunnerResponse {
    let (target, rel) = match resolve_jailed(root, path, true) {
        Ok(v) => v,
        Err(e) => return RunnerResponse::err(e),
    };
    let existed = target.exists();
    if existed && !overwrite && rel != ".magic/PLAN.md" {
        return RunnerResponse::err(format!(
            "'{rel}' already exists; use edit or set overwrite=true"
        ));
    }
    if let Err(e) = atomic_write_file(&target, content) {
        return RunnerResponse::err(e);
    }
    RunnerResponse::ok(
        format!("Wrote '{rel}' ({} bytes).", content.len()),
        Some(serde_json::json!({"path": rel, "bytes": content.len()})),
    )
}

fn glob_to_regex(pattern: &str) -> Result<Regex, String> {
    let mut re = String::from("^");
    let chars: Vec<char> = pattern.chars().collect();
    let mut i = 0;
    while i < chars.len() {
        match chars[i] {
            '*' => {
                if i + 1 < chars.len() && chars[i + 1] == '*' {
                    if i + 2 < chars.len() && chars[i + 2] == '/' {
                        re.push_str("(?:.*/)?");
                        i += 3;
                        continue;
                    }
                    re.push_str(".*");
                    i += 2;
                    continue;
                }
                re.push_str("[^/]*");
            }
            '?' => re.push_str("[^/]"),
            '.' | '+' | '(' | ')' | '|' | '^' | '$' | '{' | '}' | '[' | ']' | '\\' => {
                re.push('\\');
                re.push(chars[i]);
            }
            c => re.push(c),
        }
        i += 1;
    }
    re.push('$');
    Regex::new(&re).map_err(|e| format!("invalid glob '{pattern}': {e}"))
}

fn build_walker(root: &Path, base: &Path) -> ignore::Walk {
    let root_owned = root.to_path_buf();
    WalkBuilder::new(base)
        .hidden(false)
        .git_ignore(true)
        .git_global(false)
        .git_exclude(true)
        .filter_entry(move |dent| {
            if let Ok(rel) = dent.path().strip_prefix(&root_owned) {
                if should_skip_path(rel) {
                    return false;
                }
            }
            true
        })
        .build()
}

fn handle_glob(root: &Path, pattern: &str, path: Option<&str>, max_results: Option<usize>) -> RunnerResponse {
    let rx = match glob_to_regex(pattern.trim()) {
        Ok(r) => r,
        Err(e) => return RunnerResponse::err(e),
    };
    let (base, _) = match resolve_jailed(root, path.unwrap_or("."), false) {
        Ok(v) => v,
        Err(e) => return RunnerResponse::err(e),
    };
    let cap = max_results.unwrap_or(200).clamp(1, 1000);
    let mut matches: Vec<String> = Vec::new();
    for entry in build_walker(root, &base).flatten() {
        if !entry.file_type().is_some_and(|ft| ft.is_file()) {
            continue;
        }
        let Ok(rel_root) = entry.path().strip_prefix(root) else { continue };
        let rel_str = rel_root.to_string_lossy().replace('\\', "/");
        let name = entry.file_name().to_string_lossy();
        if rx.is_match(&rel_str) || rx.is_match(&name) {
            matches.push(rel_str);
        }
    }
    matches.sort();
    let truncated = matches.len() > cap;
    matches.truncate(cap);
    let mut out = if matches.is_empty() {
        format!("(no files matching '{pattern}')")
    } else {
        matches.join("\n")
    };
    if truncated {
        out.push_str("\n... [results capped]");
    }
    RunnerResponse::ok(out, Some(serde_json::json!({"matches": matches, "truncated": truncated})))
}

fn is_probably_binary(bytes: &[u8]) -> bool {
    let inspect = &bytes[..bytes.len().min(8192)];
    inspect.contains(&0u8)
}

fn handle_grep(root: &Path, pattern: &str, path: Option<&str>, max_matches: Option<usize>) -> RunnerResponse {
    let rx = match Regex::new(pattern) {
        Ok(r) => r,
        Err(e) => return RunnerResponse::err(format!("invalid regex '{pattern}': {e}")),
    };
    let (base, _) = match resolve_jailed(root, path.unwrap_or("."), false) {
        Ok(v) => v,
        Err(e) => return RunnerResponse::err(e),
    };
    let cap = max_matches.unwrap_or(150).clamp(1, 500);
    let mut hits: Vec<String> = Vec::new();
    let mut truncated = false;

    'walk: for entry in build_walker(root, &base).flatten() {
        if !entry.file_type().is_some_and(|ft| ft.is_file()) {
            continue;
        }
        let Ok(meta) = entry.metadata() else { continue };
        if meta.len() > 1024 * 1024 {
            continue;
        }
        let Ok(raw) = fs::read(entry.path()) else { continue };
        if is_probably_binary(&raw) {
            continue;
        }
        let text = String::from_utf8_lossy(&raw);
        let Ok(rel) = entry.path().strip_prefix(root) else { continue };
        let rel_str = rel.to_string_lossy().replace('\\', "/");
        for (idx, line) in text.lines().enumerate() {
            if rx.is_match(line) {
                let snippet: String = line.trim().chars().take(200).collect();
                hits.push(format!("{rel_str}:{}: {snippet}", idx + 1));
                if hits.len() >= cap {
                    truncated = true;
                    break 'walk;
                }
            }
        }
    }

    let mut out = if hits.is_empty() {
        format!("(no matches for '{pattern}')")
    } else {
        hits.join("\n")
    };
    if truncated {
        out.push_str("\n... [matches capped]");
    }
    RunnerResponse::ok(out, Some(serde_json::json!({"matches": hits, "truncated": truncated})))
}

fn sha256_file(path: &Path) -> Result<String, String> {
    let data = fs::read(path).map_err(|e| format!("cannot read '{}': {e}", path.display()))?;
    let mut hasher = Sha256::new();
    hasher.update(&data);
    Ok(format!("{:x}", hasher.finalize()))
}

fn handle_lock_hash(root: &Path, paths: &[String]) -> RunnerResponse {
    let mut hashes = BTreeMap::new();
    for raw in paths {
        let (target, rel) = match resolve_jailed(root, raw, false) {
            Ok(v) => v,
            Err(e) => return RunnerResponse::err(e),
        };
        match sha256_file(&target) {
            Ok(digest) => {
                hashes.insert(rel, digest);
            }
            Err(e) => return RunnerResponse::err(e),
        }
    }
    let out = format!("Locked {} SHA-256 hash(es).", hashes.len());
    RunnerResponse::ok(out, Some(serde_json::json!({"hashes": hashes})))
}

fn handle_verify_hash(root: &Path, expected: &BTreeMap<String, String>) -> RunnerResponse {
    let mut tampered: Vec<String> = Vec::new();
    for (raw, want) in expected {
        match resolve_jailed(root, raw, false) {
            Ok((target, _rel)) => match sha256_file(&target) {
                Ok(got) if got == *want => {}
                Ok(_) => tampered.push(format!("{raw} (sha256 mismatch)")),
                Err(_) => tampered.push(format!("{raw} (missing)")),
            },
            Err(_) => tampered.push(format!("{raw} (missing)")),
        }
    }
    let valid = tampered.is_empty();
    let msg = if valid {
        format!("Verified {} locked SHA-256 file(s).", expected.len())
    } else {
        format!("SHA-256 mismatch on: {}", tampered.join(", "))
    };
    RunnerResponse {
        ok: valid,
        output: msg.clone(),
        error: if valid { None } else { Some(msg) },
        data: Some(serde_json::json!({"valid": valid, "tampered": tampered})),
    }
}

fn handle_worktree_create(repo_root: &str, worktree_path: &str, branch_name: &str) -> RunnerResponse {
    let repo = match canonicalize_root(repo_root) {
        Ok(r) => r,
        Err(e) => return RunnerResponse::err(e),
    };
    let wt_p = Path::new(worktree_path);
    if let Some(parent) = wt_p.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let out = Command::new("git")
        .arg("-C")
        .arg(&repo)
        .args(["worktree", "add", "-b", branch_name, worktree_path, "HEAD"])
        .output();
    match out {
        Ok(o) if o.status.success() => RunnerResponse::ok(
            format!("Created worktree '{}' on branch '{branch_name}'.", worktree_path),
            Some(serde_json::json!({"worktree_path": worktree_path, "branch_name": branch_name})),
        ),
        Ok(o) => RunnerResponse::err(format!(
            "git worktree add failed: {}",
            String::from_utf8_lossy(&o.stderr).trim()
        )),
        Err(e) => RunnerResponse::err(format!("failed to invoke git: {e}")),
    }
}

fn handle_worktree_rollback(repo_root: &str, worktree_path: &str, branch_name: &str) -> RunnerResponse {
    let repo = match canonicalize_root(repo_root) {
        Ok(r) => r,
        Err(e) => return RunnerResponse::err(e),
    };
    let _ = Command::new("git")
        .arg("-C")
        .arg(&repo)
        .args(["worktree", "remove", "--force", worktree_path])
        .output();
    if !branch_name.trim().is_empty() {
        let _ = Command::new("git")
            .arg("-C")
            .arg(&repo)
            .args(["branch", "-D", branch_name])
            .output();
    }
    if Path::new(worktree_path).exists() {
        let _ = fs::remove_dir_all(worktree_path);
    }
    RunnerResponse::ok(
        format!("Rolled back worktree '{}' cleanly.", worktree_path),
        Some(serde_json::json!({"worktree_path": worktree_path, "branch_name": branch_name})),
    )
}

fn truncate_tail(s: &str, max_bytes: usize) -> String {
    if s.len() <= max_bytes {
        return s.to_string();
    }
    let mut start = s.len() - max_bytes;
    while !s.is_char_boundary(start) && start < s.len() {
        start += 1;
    }
    format!("... [truncated]\n{}", &s[start..])
}

fn handle_bash(root: &Path, command: &str, timeout_secs: Option<u64>) -> RunnerResponse {
    if command.trim().is_empty() {
        return RunnerResponse::err("bash requires non-empty command");
    }
    let timeout = Duration::from_secs(timeout_secs.unwrap_or(60).clamp(1, 600));
    let mut cmd = Command::new("sh");
    cmd.args(["-c", command])
        .current_dir(root)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    #[cfg(unix)]
    unsafe {
        cmd.pre_exec(|| {
            setpgid(0, 0);
            Ok(())
        });
    }

    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => return RunnerResponse::err(format!("spawn failed: {e}")),
    };
    let pid = child.id();
    let stdout_pipe = child.stdout.take();
    let stderr_pipe = child.stderr.take();

    let out_handle = std::thread::spawn(move || -> String {
        let mut buf = Vec::new();
        if let Some(mut r) = stdout_pipe {
            let _ = r.read_to_end(&mut buf);
        }
        String::from_utf8_lossy(&buf).to_string()
    });
    let err_handle = std::thread::spawn(move || -> String {
        let mut buf = Vec::new();
        if let Some(mut r) = stderr_pipe {
            let _ = r.read_to_end(&mut buf);
        }
        String::from_utf8_lossy(&buf).to_string()
    });

    let deadline = Instant::now() + timeout;
    let mut timed_out = false;
    let status = loop {
        match child.try_wait() {
            Ok(Some(st)) => break Some(st),
            Ok(None) => {
                if Instant::now() >= deadline {
                    timed_out = true;
                    #[cfg(unix)]
                    unsafe {
                        kill(-(pid as i32), 9);
                    }
                    let _ = child.kill();
                    let _ = child.wait();
                    break None;
                }
                std::thread::sleep(Duration::from_millis(15));
            }
            Err(_) => break None,
        }
    };

    let stdout_str = out_handle.join().unwrap_or_default();
    let stderr_str = err_handle.join().unwrap_or_default();

    if timed_out {
        let msg = format!(
            "[timeout after {}s: process group killed]\n{}",
            timeout.as_secs(),
            truncate_tail(&format!("{stdout_str}\n{stderr_str}"), 4000).trim()
        );
        return RunnerResponse {
            ok: false,
            output: msg.clone(),
            error: Some(msg),
            data: Some(serde_json::json!({"exit_code": 124, "timed_out": true})),
        };
    }

    let code = status.and_then(|s| s.code()).unwrap_or(1);
    let body = truncate_tail(format!("{stdout_str}{stderr_str}").trim(), 8000);
    let formatted = format!("[exit {code}]\n{body}").trim_end().to_string();
    RunnerResponse {
        ok: code == 0,
        output: formatted.clone(),
        error: if code == 0 { None } else { Some(formatted) },
        data: Some(serde_json::json!({"exit_code": code, "timed_out": false})),
    }
}

fn dispatch_request(req: RunnerRequest) -> RunnerResponse {
    match req.command {
        Action::WorktreeCreate {
            repo_root,
            worktree_path,
            branch_name,
        } => handle_worktree_create(&repo_root, &worktree_path, &branch_name),
        Action::WorktreeRollback {
            repo_root,
            worktree_path,
            branch_name,
        } => handle_worktree_rollback(&repo_root, &worktree_path, &branch_name),
        other => {
            let root = match canonicalize_root(&req.worktree_root) {
                Ok(r) => r,
                Err(e) => return RunnerResponse::err(e),
            };
            match other {
                Action::Read { path, offset, limit } => handle_read(&root, &path, offset, limit),
                Action::Edit {
                    path,
                    old_string,
                    new_string,
                    replace_all,
                } => handle_edit(&root, &path, &old_string, &new_string, replace_all.unwrap_or(false)),
                Action::Write {
                    path,
                    content,
                    overwrite,
                } => handle_write(&root, &path, &content, overwrite.unwrap_or(false)),
                Action::Glob {
                    pattern,
                    path,
                    max_results,
                } => handle_glob(&root, &pattern, path.as_deref(), max_results),
                Action::Grep {
                    pattern,
                    path,
                    max_matches,
                } => handle_grep(&root, &pattern, path.as_deref(), max_matches),
                Action::LockHash { paths } => handle_lock_hash(&root, &paths),
                Action::VerifyHash { hashes } => handle_verify_hash(&root, &hashes),
                Action::Bash {
                    command,
                    timeout_secs,
                } => handle_bash(&root, &command, timeout_secs),
                Action::WorktreeCreate { .. } | Action::WorktreeRollback { .. } => unreachable!(),
            }
        }
    }
}

fn main() {
    let mut input = String::new();
    if let Err(e) = io::stdin().read_to_string(&mut input) {
        let resp = RunnerResponse::err(format!("failed to read stdin: {e}"));
        println!("{}", serde_json::to_string(&resp).unwrap());
        return;
    }
    let req: RunnerRequest = match serde_json::from_str(&input) {
        Ok(r) => r,
        Err(e) => {
            let resp = RunnerResponse::err(format!("invalid JSON command: {e}"));
            println!("{}", serde_json::to_string(&resp).unwrap());
            std::process::exit(2);
        }
    };
    let resp = dispatch_request(req);
    let exit_code = if resp.ok { 0 } else { 1 };
    println!("{}", serde_json::to_string(&resp).unwrap());
    if exit_code != 0 {
        std::process::exit(exit_code);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn mk_temp_dir(label: &str) -> PathBuf {
        let ns = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos();
        let d = std::env::temp_dir().join(format!("hive_runner_test_{label}_{}_{ns}", std::process::id()));
        fs::create_dir_all(&d).unwrap();
        d
    }

    #[test]
    fn path_jail_blocks_parent_escape_and_symlink_escape() {
        let outside = mk_temp_dir("outside");
        let outside_file = outside.join("secret.txt");
        fs::write(&outside_file, "SECRET").unwrap();

        let ws = mk_temp_dir("ws_jail");
        fs::write(ws.join("ok.txt"), "hello\n").unwrap();
        #[cfg(unix)]
        std::os::unix::fs::symlink(&outside_file, ws.join("escape_link.txt")).unwrap();

        let esc1 = dispatch_request(serde_json::from_value(serde_json::json!({
            "worktree_root": ws,
            "action": "read",
            "path": "../outside/secret.txt"
        })).unwrap());
        assert!(!esc1.ok);
        assert!(esc1.output.contains("escapes"));

        #[cfg(unix)]
        {
            let esc2 = dispatch_request(serde_json::from_value(serde_json::json!({
                "worktree_root": ws,
                "action": "read",
                "path": "escape_link.txt"
            })).unwrap());
            assert!(!esc2.ok);
            assert!(esc2.output.contains("escapes"));
        }

        let _ = fs::remove_dir_all(&ws);
        let _ = fs::remove_dir_all(&outside);
    }

    #[test]
    fn edit_exact_and_trimmed_fallback_and_ambiguity() {
        let ws = mk_temp_dir("edit");
        let f = ws.join("app.py");
        fs::write(&f, "def compute(x):\n    temp = x + 1\n    return temp\n").unwrap();

        let r1 = dispatch_request(serde_json::from_value(serde_json::json!({
            "worktree_root": ws,
            "action": "edit",
            "path": "app.py",
            "old_string": "    temp = x + 1",
            "new_string": "    temp = x + 10"
        })).unwrap());
        assert!(r1.ok);

        // Indentation-trimmed fallback
        let r2 = dispatch_request(serde_json::from_value(serde_json::json!({
            "worktree_root": ws,
            "action": "edit",
            "path": "app.py",
            "old_string": "temp = x + 10\nreturn temp",
            "new_string": "temp = x + 20\nreturn temp * 2"
        })).unwrap());
        assert!(r2.ok);
        let after = fs::read_to_string(&f).unwrap();
        assert!(after.contains("    temp = x + 20\n    return temp * 2"));

        // Ambiguity check
        let dup = ws.join("dup.py");
        fs::write(&dup, "v = 1\nv = 1\n").unwrap();
        let amb = dispatch_request(serde_json::from_value(serde_json::json!({
            "worktree_root": ws,
            "action": "edit",
            "path": "dup.py",
            "old_string": "v = 1",
            "new_string": "v = 9"
        })).unwrap());
        assert!(!amb.ok);
        assert!(amb.output.contains("matched 2"));

        let rep_all = dispatch_request(serde_json::from_value(serde_json::json!({
            "worktree_root": ws,
            "action": "edit",
            "path": "dup.py",
            "old_string": "v = 1",
            "new_string": "v = 9",
            "replace_all": true
        })).unwrap());
        assert!(rep_all.ok);
        assert_eq!(fs::read_to_string(&dup).unwrap().matches("v = 9").count(), 2);

        let _ = fs::remove_dir_all(&ws);
    }

    #[test]
    fn grep_skips_ignored_dirs_and_lock_verify_hash_detects_tamper() {
        let ws = mk_temp_dir("grep_hash");
        fs::create_dir_all(ws.join("node_modules/pkg")).unwrap();
        fs::write(ws.join("node_modules/pkg/skip.js"), "needle_hit\n").unwrap();
        fs::create_dir_all(ws.join("src")).unwrap();
        fs::write(ws.join("src/main.rs"), "fn needle_hit() {}\n").unwrap();

        let gr = dispatch_request(serde_json::from_value(serde_json::json!({
            "worktree_root": ws,
            "action": "grep",
            "pattern": "needle_hit"
        })).unwrap());
        assert!(gr.ok);
        assert!(gr.output.contains("src/main.rs:1:"));
        assert!(!gr.output.contains("node_modules"));

        let locked = dispatch_request(serde_json::from_value(serde_json::json!({
            "worktree_root": ws,
            "action": "lock_hash",
            "paths": ["src/main.rs"]
        })).unwrap());
        assert!(locked.ok);
        let hashes: BTreeMap<String, String> =
            serde_json::from_value(locked.data.unwrap()["hashes"].clone()).unwrap();

        let v_ok = dispatch_request(serde_json::from_value(serde_json::json!({
            "worktree_root": ws,
            "action": "verify_hash",
            "hashes": hashes
        })).unwrap());
        assert!(v_ok.ok);

        fs::write(ws.join("src/main.rs"), "fn tampered() {}\n").unwrap();
        let v_bad = dispatch_request(serde_json::from_value(serde_json::json!({
            "worktree_root": ws,
            "action": "verify_hash",
            "hashes": hashes
        })).unwrap());
        assert!(!v_bad.ok);
        assert!(v_bad.output.contains("src/main.rs"));

        let _ = fs::remove_dir_all(&ws);
    }

    #[test]
    fn bash_timeout_kills_process_group_cleanly() {
        let ws = mk_temp_dir("bash_pgid");
        let start = Instant::now();
        let res = dispatch_request(serde_json::from_value(serde_json::json!({
            "worktree_root": ws,
            "action": "bash",
            "command": "sleep 30 & sleep 30",
            "timeout_secs": 1
        })).unwrap());
        assert!(!res.ok);
        assert!(res.output.contains("timeout"));
        assert!(start.elapsed() < Duration::from_secs(5));
        let _ = fs::remove_dir_all(&ws);
    }
}
