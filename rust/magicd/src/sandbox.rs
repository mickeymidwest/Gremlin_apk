use crate::shutdown::{
    force_kill_process_group, kill_process_group, ProcessGuard, ShutdownSignal,
};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::fs;
use std::io::Write;
use std::path::{Component, Path, PathBuf};
use std::process::Stdio;
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tokio::io::AsyncReadExt;
use tokio::process::Command;

const MAX_STDIO_CHARS: usize = 12_000;

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct WorktreeSession {
    pub repo_root: PathBuf,
    pub worktree_path: PathBuf,
    pub branch_name: String,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub struct BashOutput {
    pub exit_code: i32,
    pub stdout: String,
    pub stderr: String,
    pub timed_out: bool,
}

pub fn canonicalize_worktree_root(worktree_root: &Path) -> Result<PathBuf, String> {
    fs::canonicalize(worktree_root)
        .map_err(|e| format!("invalid worktree root '{}': {e}", worktree_root.display()))
}

/// Strictly canonicalize `raw_path` against `worktree_root`, rejecting `..` traversal,
/// external absolute paths, and any symlink (including intermediate or dangling symlinks)
/// escaping the active worktree root.
pub fn resolve_jailed_path(
    worktree_root: &Path,
    raw_path: &str,
    allow_nonexistent: bool,
) -> Result<(PathBuf, String), String> {
    let canon_root = canonicalize_worktree_root(worktree_root)?;
    let trimmed = raw_path.trim();
    if trimmed.is_empty() {
        return Err("empty path".to_string());
    }

    let input_path = Path::new(trimmed);
    for comp in input_path.components() {
        if matches!(comp, Component::ParentDir) {
            return Err(format!("path escapes worktree jail ('..'): '{raw_path}'"));
        }
    }

    let rel_input = if input_path.is_absolute() {
        let stripped = input_path
            .strip_prefix(&canon_root)
            .or_else(|_| input_path.strip_prefix(worktree_root))
            .map_err(|_| format!("absolute path escapes worktree jail: '{raw_path}'"))?;
        stripped.to_path_buf()
    } else {
        input_path.to_path_buf()
    };

    // Walk component-by-component from `canon_root` so no intermediate or final symlink
    // (including dangling symlinks) can point outside `canon_root`.
    let mut cur = canon_root.clone();
    let comps: Vec<_> = rel_input
        .components()
        .filter(|c| !matches!(c, Component::CurDir))
        .collect();

    for (idx, comp) in comps.iter().enumerate() {
        let Component::Normal(seg) = comp else {
            return Err(format!("disallowed path component in '{raw_path}'"));
        };
        cur.push(seg);
        let is_last = idx + 1 == comps.len();

        match fs::symlink_metadata(&cur) {
            Ok(meta) => {
                if meta.file_type().is_symlink() {
                    let resolved_target = fs::canonicalize(&cur).map_err(|_| {
                        format!("symlink escapes or is broken inside worktree jail: '{raw_path}'")
                    })?;
                    if !resolved_target.starts_with(&canon_root) {
                        return Err(format!(
                            "symlink escapes worktree jail: '{raw_path}' -> '{}'",
                            resolved_target.display()
                        ));
                    }
                    cur = resolved_target;
                } else if is_last {
                    let resolved = fs::canonicalize(&cur)
                        .map_err(|e| format!("cannot canonicalize '{raw_path}': {e}"))?;
                    if !resolved.starts_with(&canon_root) {
                        return Err(format!("path escapes worktree jail: '{raw_path}'"));
                    }
                    cur = resolved;
                }
            }
            Err(_) => {
                if !allow_nonexistent {
                    return Err(format!("path not found in worktree: '{raw_path}'"));
                }
                // Remaining components do not exist yet; verify none are empty/traversal
                for rem in &comps[idx + 1..] {
                    let Component::Normal(rem_seg) = rem else {
                        return Err(format!("disallowed path component in '{raw_path}'"));
                    };
                    cur.push(rem_seg);
                }
                break;
            }
        }
    }

    if !cur.starts_with(&canon_root) {
        return Err(format!("path escapes worktree jail: '{raw_path}'"));
    }

    let rel_str = cur
        .strip_prefix(&canon_root)
        .map_err(|_| format!("path escapes worktree jail: '{raw_path}'"))?
        .to_string_lossy()
        .replace('\\', "/");
    let clean_rel = if rel_str.is_empty() {
        ".".to_string()
    } else {
        rel_str
    };
    Ok((cur, clean_rel))
}

/// Atomic file write inside a jailed worktree (temp file in same dir + fsync + rename).
pub fn atomic_write_jailed(
    worktree_root: &Path,
    raw_path: &str,
    content: &str,
) -> Result<(PathBuf, String), String> {
    let (target, rel) = resolve_jailed_path(worktree_root, raw_path, true)?;
    let parent = target
        .parent()
        .ok_or_else(|| format!("invalid target path: '{rel}'"))?;
    fs::create_dir_all(parent).map_err(|e| format!("create_dir_all failed: {e}"))?;

    // Re-verify parent after creation so symlinks cannot be slipped in
    let canon_root = canonicalize_worktree_root(worktree_root)?;
    let canon_parent =
        fs::canonicalize(parent).map_err(|e| format!("canonicalize parent failed: {e}"))?;
    if !canon_parent.starts_with(&canon_root) {
        return Err(format!("parent directory escapes worktree jail: '{raw_path}'"));
    }

    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let tmp_path = canon_parent.join(format!(".magicd-tmp-{}-{nanos}", std::process::id()));

    let write_res = (|| -> std::io::Result<()> {
        let mut f = fs::File::create(&tmp_path)?;
        f.write_all(content.as_bytes())?;
        f.flush()?;
        f.sync_all()?;
        Ok(())
    })();

    if let Err(e) = write_res {
        let _ = fs::remove_file(&tmp_path);
        return Err(format!("atomic write failed for '{rel}': {e}"));
    }

    let final_target = canon_parent.join(
        target
            .file_name()
            .ok_or_else(|| format!("missing filename for '{rel}'"))?,
    );
    if let Err(e) = fs::rename(&tmp_path, &final_target) {
        let _ = fs::remove_file(&tmp_path);
        return Err(format!("atomic rename failed for '{rel}': {e}"));
    }

    Ok((final_target, rel))
}

/// Compute SHA-256 hex digest of a file.
pub fn hash_file(path: &Path) -> Result<String, String> {
    let meta = fs::symlink_metadata(path)
        .map_err(|e| format!("cannot stat '{}': {e}", path.display()))?;
    if meta.file_type().is_symlink() {
        return Err(format!("refusing to hash symlink '{}'", path.display()));
    }
    if !meta.is_file() {
        return Err(format!("not a regular file: '{}'", path.display()));
    }
    let bytes = fs::read(path).map_err(|e| format!("read '{}' failed: {e}", path.display()))?;
    let mut hasher = Sha256::new();
    hasher.update(&bytes);
    Ok(hex::encode(hasher.finalize()))
}

/// Verify a locked Verifier test file matches its expected SHA-256 digest.
pub fn verify_lock(path: &Path, expected_sha256: &str) -> Result<(), String> {
    let actual = hash_file(path)?;
    let expected = expected_sha256.trim().to_ascii_lowercase();
    if actual != expected {
        return Err(format!(
            "locked file tampered: '{}' (expected sha256 {expected}, got {actual})",
            path.display()
        ));
    }
    Ok(())
}

fn sanitize_job_slug(job_id: &str) -> String {
    let slug: String = job_id
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || c == '-' || c == '_' {
                c
            } else {
                '-'
            }
        })
        .take(64)
        .collect();
    if slug.is_empty() {
        "job".to_string()
    } else {
        slug
    }
}

/// Create an isolated git worktree under `<repo_root>/.magic/worktrees/<job_id>` and register
/// it with `ProcessGuard` so `SIGTERM` shutdown cleans up in-flight worktrees automatically.
/// Subject of the root commit magicd writes into a repo it initialised itself.
/// A repo whose root commit carries it is "magicd-owned": a passing Hive build
/// may fast-forward its default branch (see [`promote_greenfield`]).
pub const GREENFIELD_COMMIT_MSG: &str = "magicd: greenfield scaffold";

const GREENFIELD_GITIGNORE: &str = ".magic/\nbin/\nobj/\ntarget/\n__pycache__/\n.venv/\nTestResults/\n.vs/\n*.user\n";

async fn git_out(dir: &Path, args: &[&str]) -> Result<String, String> {
    let out = Command::new("git")
        .arg("-C")
        .arg(dir)
        .args(["-c", "user.name=magicd", "-c", "user.email=magicd@localhost", "-c", "commit.gpgsign=false"])
        .args(args)
        .output()
        .await
        .map_err(|e| format!("git {} spawn failed: {e}", args.join(" ")))?;
    if out.status.success() {
        Ok(String::from_utf8_lossy(&out.stdout).trim().to_string())
    } else {
        Err(format!(
            "git {} failed: {}",
            args.join(" "),
            String::from_utf8_lossy(&out.stderr).trim()
        ))
    }
}

/// True when `dir`'s repo was initialised by magicd ([`GREENFIELD_COMMIT_MSG`] root commit).
pub fn is_magicd_greenfield_repo(dir: &Path) -> bool {
    let out = std::process::Command::new("git")
        .arg("-C")
        .arg(dir)
        .args(["log", "--format=%s", "--max-parents=0", "HEAD"])
        .output();
    match out {
        Ok(o) if o.status.success() => String::from_utf8_lossy(&o.stdout)
            .lines()
            .any(|l| l.trim() == GREENFIELD_COMMIT_MSG),
        _ => false,
    }
}

/// Make `target` a standalone git repo the Hive can branch from.
///
/// If `target` is already the top level of a repo it is left alone (`Ok(false)`).
/// Otherwise (missing dir, plain dir, or a dir nested inside some other repo) a
/// fresh repo is initialised on `main` with a `.gitignore` for build outputs and
/// `.magic/`, plus an initial commit so `git worktree add ... HEAD` works.
pub async fn ensure_target_repo(target: &Path) -> Result<bool, String> {
    fs::create_dir_all(target)
        .map_err(|e| format!("cannot create target repo dir '{}': {e}", target.display()))?;
    let canon = fs::canonicalize(target)
        .map_err(|e| format!("invalid target repo '{}': {e}", target.display()))?;
    if let Ok(top) = git_out(&canon, &["rev-parse", "--show-toplevel"]).await {
        if fs::canonicalize(&top).ok().as_deref() == Some(canon.as_path()) {
            return Ok(false);
        }
    }
    git_out(&canon, &["init", "-q", "-b", "main"]).await?;
    let gi = canon.join(".gitignore");
    if !gi.exists() {
        fs::write(&gi, GREENFIELD_GITIGNORE)
            .map_err(|e| format!("cannot write '{}': {e}", gi.display()))?;
    }
    git_out(&canon, &["add", "-A"]).await?;
    git_out(&canon, &["commit", "-q", "--allow-empty", "-m", GREENFIELD_COMMIT_MSG]).await?;
    Ok(true)
}

/// After a passing Hive build in a magicd-owned greenfield repo: commit the
/// worktree on its `hive/*` branch and fast-forward the repo's checked-out
/// branch to it, so the files land at the target path. Never touches a repo
/// magicd did not create, and never merges into a dirty checkout.
pub async fn promote_greenfield(
    repo_root: &Path,
    worktree_path: &Path,
    branch: &str,
    summary: &str,
) -> Result<String, String> {
    if !is_magicd_greenfield_repo(repo_root) {
        return Err("not a magicd greenfield repo; left on branch".to_string());
    }
    git_out(worktree_path, &["add", "-A"]).await?;
    let first_line = summary.lines().next().unwrap_or("").trim();
    let msg = format!("hive: {}", if first_line.is_empty() { "verified build" } else { first_line });
    git_out(worktree_path, &["commit", "-q", "--allow-empty", "-m", &msg]).await?;
    let dirty = git_out(repo_root, &["status", "--porcelain"]).await?;
    if !dirty.is_empty() {
        return Err(format!(
            "target checkout has local changes; verified build left on branch {branch}"
        ));
    }
    git_out(repo_root, &["merge", "-q", "--ff-only", branch]).await?;
    git_out(repo_root, &["rev-parse", "--short", "HEAD"]).await
}

pub async fn create_worktree(
    repo_root: &Path,
    job_id: &str,
    proc_guard: Option<&ProcessGuard>,
) -> Result<WorktreeSession, String> {
    let canon_repo = fs::canonicalize(repo_root)
        .map_err(|e| format!("invalid repo_root '{}': {e}", repo_root.display()))?;
    let slug = sanitize_job_slug(job_id);
    let wt_base = canon_repo.join(".magic").join("worktrees");
    fs::create_dir_all(&wt_base)
        .map_err(|e| format!("failed to create worktrees dir '{}': {e}", wt_base.display()))?;

    let wt_path = wt_base.join(&slug);
    let branch_name = format!("hive/{slug}");

    if wt_path.exists() {
        let _ = rollback_worktree(&wt_path, None).await;
    }

    let out = Command::new("git")
        .args([
            "-C",
            &canon_repo.to_string_lossy(),
            "worktree",
            "add",
            "--force",
            "-B",
            &branch_name,
            &wt_path.to_string_lossy(),
            "HEAD",
        ])
        .output()
        .await
        .map_err(|e| format!("git worktree add spawn failed: {e}"))?;

    if !out.status.success() {
        let stderr = String::from_utf8_lossy(&out.stderr);
        return Err(format!("git worktree add failed: {}", stderr.trim()));
    }

    if let Some(pg) = proc_guard {
        pg.register_worktree(
            canon_repo.to_string_lossy().to_string(),
            wt_path.to_string_lossy().to_string(),
            branch_name.clone(),
        );
    }

    Ok(WorktreeSession {
        repo_root: canon_repo,
        worktree_path: wt_path,
        branch_name,
    })
}

/// Roll back and delete a worktree created by `create_worktree`, unregistering it from `ProcessGuard`.
pub async fn rollback_worktree(
    worktree_path: &Path,
    proc_guard: Option<&ProcessGuard>,
) -> Result<(), String> {
    let wt_str = worktree_path.to_string_lossy().to_string();
    if let Some(pg) = proc_guard {
        pg.unregister_worktree(&wt_str);
    }

    // Discover parent git common dir & branch before removing the worktree
    let mut repo_root_opt: Option<PathBuf> = None;
    let mut branch_opt: Option<String> = None;

    if worktree_path.exists() {
        if let Ok(common_out) = Command::new("git")
            .args([
                "-C",
                &wt_str,
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ])
            .output()
            .await
        {
            if common_out.status.success() {
                let common = String::from_utf8_lossy(&common_out.stdout).trim().to_string();
                let common_path = PathBuf::from(&common);
                repo_root_opt = common_path.parent().map(|p| p.to_path_buf());
            }
        }

        if let Ok(br_out) = Command::new("git")
            .args(["-C", &wt_str, "rev-parse", "--abbrev-ref", "HEAD"])
            .output()
            .await
        {
            if br_out.status.success() {
                let b = String::from_utf8_lossy(&br_out.stdout).trim().to_string();
                if b.starts_with("hive/") {
                    branch_opt = Some(b);
                }
            }
        }
    }

    // Fallback: if `<repo>/.magic/worktrees/<slug>`, parent x3 is repo_root
    if repo_root_opt.is_none() {
        if let Some(p3) = worktree_path
            .parent()
            .and_then(|p| p.parent())
            .and_then(|p| p.parent())
        {
            if p3.join(".git").exists() {
                repo_root_opt = Some(p3.to_path_buf());
            }
        }
    }

    if let Some(ref repo) = repo_root_opt {
        let _ = Command::new("git")
            .args([
                "-C",
                &repo.to_string_lossy(),
                "worktree",
                "remove",
                "--force",
                &wt_str,
            ])
            .output()
            .await;
    }

    if worktree_path.exists() {
        fs::remove_dir_all(worktree_path)
            .map_err(|e| format!("failed to remove worktree '{}': {e}", worktree_path.display()))?;
    }

    if let (Some(repo), Some(branch)) = (repo_root_opt, branch_opt) {
        let _ = Command::new("git")
            .args(["-C", &repo.to_string_lossy(), "branch", "-D", &branch])
            .output()
            .await;
    }

    Ok(())
}

/// Compute a deterministic SHA-256 snapshot hash of the worktree's current git state
/// (`HEAD` + `git status --porcelain` + unstaged `git diff`) for the tool circuit breaker.
pub async fn git_tree_state_hash(worktree_root: &Path) -> String {
    let wt = worktree_root.to_string_lossy().to_string();
    let head = Command::new("git")
        .args(["-C", &wt, "rev-parse", "HEAD"])
        .output()
        .await
        .ok()
        .map(|o| o.stdout)
        .unwrap_or_default();
    let status = Command::new("git")
        .args(["-C", &wt, "status", "--porcelain"])
        .output()
        .await
        .ok()
        .map(|o| o.stdout)
        .unwrap_or_default();
    let diff = Command::new("git")
        .args(["-C", &wt, "diff", "--no-ext-diff"])
        .output()
        .await
        .ok()
        .map(|o| o.stdout)
        .unwrap_or_default();

    let mut hasher = Sha256::new();
    hasher.update(&head);
    hasher.update(b"\n---\n");
    hasher.update(&status);
    hasher.update(b"\n---\n");
    hasher.update(&diff);
    // Also hash untracked file sizes + mtimes so edits to brand-new files change the hash!
    for line in String::from_utf8_lossy(&status).lines() {
        if let Some(rel) = line.strip_prefix("?? ") {
            let p = worktree_root.join(rel.trim());
            if let Ok(bytes) = fs::read(&p) {
                hasher.update(rel.as_bytes());
                hasher.update(&bytes);
            }
        }
    }
    hex::encode(hasher.finalize())
}

/// Return a bounded `git diff HEAD` + `git status --short` summary for `ContextCompactor`.
pub async fn git_diff_summary(worktree_root: &Path, max_chars: usize) -> String {
    let wt = worktree_root.to_string_lossy().to_string();
    let status = Command::new("git")
        .args(["-C", &wt, "status", "--short"])
        .output()
        .await
        .ok()
        .map(|o| String::from_utf8_lossy(&o.stdout).to_string())
        .unwrap_or_default();
    let diff = Command::new("git")
        .args(["-C", &wt, "diff", "HEAD", "--stat", "-p"])
        .output()
        .await
        .ok()
        .map(|o| String::from_utf8_lossy(&o.stdout).to_string())
        .unwrap_or_default();

    let mut combined = String::new();
    if !status.trim().is_empty() {
        combined.push_str("Status:\n");
        combined.push_str(status.trim());
        combined.push('\n');
    }
    if !diff.trim().is_empty() {
        if !combined.is_empty() {
            combined.push('\n');
        }
        combined.push_str(diff.trim());
    }
    if combined.is_empty() {
        "(no workspace changes yet)".to_string()
    } else {
        truncate_output(&combined, max_chars)
    }
}

pub fn truncate_output(s: &str, max_chars: usize) -> String {
    let total = s.chars().count();
    if total <= max_chars {
        return s.to_string();
    }
    let head_len = max_chars * 2 / 3;
    let tail_len = max_chars.saturating_sub(head_len);
    let head: String = s.chars().take(head_len).collect();
    let tail: String = s
        .chars()
        .rev()
        .take(tail_len)
        .collect::<Vec<_>>()
        .into_iter()
        .rev()
        .collect();
    format!(
        "{head}\n...[truncated {} chars]...\n{tail}",
        total.saturating_sub(max_chars)
    )
}

/// Run a shell command inside `worktree_root` in its own Unix session & process group (`setsid`),
/// wired into `ProcessGuard` and `ShutdownSignal`.
/// On timeout, sends `SIGKILL` to the entire negative `-PGID` so child trees never leak or hang.
pub async fn run_bash(
    worktree_root: &Path,
    command: &str,
    timeout_secs: u64,
    proc_guard: Option<&ProcessGuard>,
    shutdown: Option<&ShutdownSignal>,
) -> Result<BashOutput, String> {
    let canon_root = canonicalize_worktree_root(worktree_root)?;
    let effective_timeout = Duration::from_secs(timeout_secs.clamp(1, 600));

    let mut cmd = Command::new("bash");
    cmd.arg("-c")
        .arg(command)
        .current_dir(&canon_root)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    #[cfg(unix)]
    unsafe {
        cmd.pre_exec(|| {
            if libc::setsid() == -1 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("failed to spawn bash in worktree: {e}"))?;
    let pgid = child.id().unwrap_or(0) as i32;

    if let Some(pg) = proc_guard {
        pg.register_pgid(pgid);
    }

    let mut stdout_pipe = child.stdout.take().expect("stdout piped");
    let mut stderr_pipe = child.stderr.take().expect("stderr piped");

    let stdout_task = tokio::spawn(async move {
        let mut buf = Vec::new();
        let _ = stdout_pipe.read_to_end(&mut buf).await;
        String::from_utf8_lossy(&buf).to_string()
    });
    let stderr_task = tokio::spawn(async move {
        let mut buf = Vec::new();
        let _ = stderr_pipe.read_to_end(&mut buf).await;
        String::from_utf8_lossy(&buf).to_string()
    });

    enum Outcome {
        Exited(std::io::Result<std::process::ExitStatus>),
        TimedOut,
        Shutdown,
    }

    let outcome = if let Some(sig) = shutdown {
        tokio::select! {
            status = child.wait() => Outcome::Exited(status),
            _ = tokio::time::sleep(effective_timeout) => Outcome::TimedOut,
            _ = sig.wait() => Outcome::Shutdown,
        }
    } else {
        tokio::select! {
            status = child.wait() => Outcome::Exited(status),
            _ = tokio::time::sleep(effective_timeout) => Outcome::TimedOut,
        }
    };

    match outcome {
        Outcome::Exited(status_res) => {
            // Reap any stray background children in the same PGID before unregistering
            force_kill_process_group(pgid);
            if let Some(pg) = proc_guard {
                pg.unregister_pgid(pgid);
            }
            let status = status_res.map_err(|e| format!("bash wait failed: {e}"))?;
            let out_s = stdout_task.await.unwrap_or_default();
            let err_s = stderr_task.await.unwrap_or_default();
            Ok(BashOutput {
                exit_code: status.code().unwrap_or(-1),
                stdout: truncate_output(&out_s, MAX_STDIO_CHARS),
                stderr: truncate_output(&err_s, MAX_STDIO_CHARS),
                timed_out: false,
            })
        }
        Outcome::TimedOut => {
            // Hard timeout: immediately send SIGKILL to the entire negative PGID!
            force_kill_process_group(pgid);
            let _ = child.wait().await;
            if let Some(pg) = proc_guard {
                pg.unregister_pgid(pgid);
            }
            let out_s = tokio::time::timeout(Duration::from_millis(200), stdout_task)
                .await
                .ok()
                .and_then(|r| r.ok())
                .unwrap_or_default();
            let err_s = tokio::time::timeout(Duration::from_millis(200), stderr_task)
                .await
                .ok()
                .and_then(|r| r.ok())
                .unwrap_or_default();
            Ok(BashOutput {
                exit_code: -1,
                stdout: truncate_output(&out_s, MAX_STDIO_CHARS),
                stderr: truncate_output(&err_s, MAX_STDIO_CHARS),
                timed_out: true,
            })
        }
        Outcome::Shutdown => {
            kill_process_group(pgid);
            let _ = child.wait().await;
            if let Some(pg) = proc_guard {
                pg.unregister_pgid(pgid);
            }
            stdout_task.abort();
            stderr_task.abort();
            Err("daemon shutting down (terminated active bash process group)".to_string())
        }
    }
}
