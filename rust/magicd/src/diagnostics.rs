use crate::sandbox::{canonicalize_worktree_root, run_bash, truncate_output};
use crate::shutdown::{ProcessGuard, ShutdownSignal};
use std::env;
use std::path::{Path, PathBuf};

const MAX_DIAG_CHARS: usize = 3_500;

fn binary_on_path(bin: &str) -> bool {
    if bin.contains('/') {
        return Path::new(bin).is_file();
    }
    let Some(paths) = env::var_os("PATH") else {
        return false;
    };
    for dir in env::split_paths(&paths) {
        let cand = dir.join(bin);
        if cand.is_file() {
            return true;
        }
    }
    false
}

fn shell_quote(s: &str) -> String {
    format!("'{}'", s.replace('\'', "'\"'\"'"))
}

fn find_ancestor_with_file(worktree_root: &Path, target_file: &Path, marker: &str) -> Option<PathBuf> {
    let mut cur = target_file.parent()?;
    while cur.starts_with(worktree_root) {
        if cur.join(marker).is_file() {
            return Some(cur.to_path_buf());
        }
        cur = cur.parent()?;
    }
    None
}

/// Run a fast, worktree-scoped diagnostic check immediately after `edit` or `write`
/// on the modified file only, returning a formatted `<diagnostics>` block when
/// errors or warnings are detected (or empty string `""` when clean).
pub async fn run_post_edit_diagnostics(
    worktree_root: &Path,
    rel_path: &str,
    proc_guard: Option<&ProcessGuard>,
    shutdown: Option<&ShutdownSignal>,
) -> String {
    let Ok(canon_root) = canonicalize_worktree_root(worktree_root) else {
        return String::new();
    };
    let abs_file = canon_root.join(rel_path);
    if !abs_file.is_file() {
        return String::new();
    }

    let ext = abs_file
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();

    let raw_diag = match ext.as_str() {
        "py" => check_python(&canon_root, rel_path, proc_guard, shutdown).await,
        "rs" => check_rust(&canon_root, &abs_file, rel_path, proc_guard, shutdown).await,
        "go" => check_go(&canon_root, &abs_file, proc_guard, shutdown).await,
        "ts" | "tsx" => check_typescript(&canon_root, &abs_file, proc_guard, shutdown).await,
        _ => String::new(),
    };

    let trimmed = raw_diag.trim();
    if trimmed.is_empty() {
        String::new()
    } else {
        let clipped = truncate_output(trimmed, MAX_DIAG_CHARS);
        format!("\n\n<diagnostics file=\"{rel_path}\">\n{clipped}\n</diagnostics>")
    }
}

async fn check_python(
    canon_root: &Path,
    rel_path: &str,
    proc_guard: Option<&ProcessGuard>,
    shutdown: Option<&ShutdownSignal>,
) -> String {
    let quoted = shell_quote(rel_path);
    let mut findings: Vec<String> = Vec::new();

    if binary_on_path("pyright") {
        if let Ok(out) = run_bash(canon_root, &format!("pyright {quoted}"), 15, proc_guard, shutdown).await {
            if out.exit_code != 0 {
                let combined = format!("{}\n{}", out.stdout.trim(), out.stderr.trim())
                    .trim()
                    .to_string();
                if !combined.is_empty() {
                    findings.push(combined);
                }
            }
        }
    } else {
        let py_bin = if Path::new("venv/bin/python").is_file() {
            "python3"
        } else {
            "python3"
        };
        if let Ok(out) = run_bash(
            canon_root,
            &format!("{py_bin} -m py_compile {quoted}"),
            10,
            proc_guard,
            shutdown,
        )
        .await
        {
            if out.exit_code != 0 {
                let combined = format!("{}\n{}", out.stdout.trim(), out.stderr.trim())
                    .trim()
                    .to_string();
                findings.push(if combined.is_empty() {
                    format!("python3 -m py_compile failed (exit {})", out.exit_code)
                } else {
                    combined
                });
            }
        }

        if binary_on_path("ruff") {
            if let Ok(out) = run_bash(
                canon_root,
                &format!("ruff check --output-format=concise {quoted}"),
                10,
                proc_guard,
                shutdown,
            )
            .await
            {
                if out.exit_code != 0 {
                    let combined = format!("{}\n{}", out.stdout.trim(), out.stderr.trim())
                        .trim()
                        .to_string();
                    if !combined.is_empty() {
                        findings.push(combined);
                    }
                }
            }
        }
    }

    findings.join("\n")
}

async fn check_rust(
    canon_root: &Path,
    abs_file: &Path,
    rel_path: &str,
    proc_guard: Option<&ProcessGuard>,
    shutdown: Option<&ShutdownSignal>,
) -> String {
    let Some(crate_dir) = find_ancestor_with_file(canon_root, abs_file, "Cargo.toml") else {
        // Standalone `.rs` file outside a Cargo crate: run `rustc --emit=metadata` syntax check
        if binary_on_path("rustc") {
            let quoted = shell_quote(rel_path);
            if let Ok(out) = run_bash(
                canon_root,
                &format!("rustc --edition=2021 --crate-type=lib --emit=metadata -o /dev/null {quoted}"),
                15,
                proc_guard,
                shutdown,
            )
            .await
            {
                if out.exit_code != 0 {
                    return format!("{}\n{}", out.stdout.trim(), out.stderr.trim())
                        .trim()
                        .to_string();
                }
            }
        }
        return String::new();
    };

    let cargo_bin = if Path::new("/home/mickey/.cargo/bin/cargo").is_file() {
        "/home/mickey/.cargo/bin/cargo"
    } else if binary_on_path("cargo") {
        "cargo"
    } else {
        return String::new();
    };

    let manifest = crate_dir.join("Cargo.toml");
    let cmd = format!(
        "{cargo_bin} check --message-format=short --offline --manifest-path {}",
        shell_quote(&manifest.to_string_lossy())
    );
    if let Ok(out) = run_bash(canon_root, &cmd, 30, proc_guard, shutdown).await {
        if out.exit_code != 0 {
            return format!("{}\n{}", out.stdout.trim(), out.stderr.trim())
                .trim()
                .to_string();
        }
    }
    String::new()
}

async fn check_go(
    canon_root: &Path,
    abs_file: &Path,
    proc_guard: Option<&ProcessGuard>,
    shutdown: Option<&ShutdownSignal>,
) -> String {
    let go_bin = if Path::new("/home/mickey/go/bin/go").is_file() {
        "/home/mickey/go/bin/go"
    } else if binary_on_path("go") {
        "go"
    } else {
        return String::new();
    };

    let work_dir = find_ancestor_with_file(canon_root, abs_file, "go.mod")
        .or_else(|| abs_file.parent().map(|p| p.to_path_buf()))
        .unwrap_or_else(|| canon_root.to_path_buf());
    let cmd = format!(
        "cd {} && {go_bin} vet ./...",
        shell_quote(&work_dir.to_string_lossy())
    );
    if let Ok(out) = run_bash(canon_root, &cmd, 20, proc_guard, shutdown).await {
        if out.exit_code != 0 {
            return format!("{}\n{}", out.stdout.trim(), out.stderr.trim())
                .trim()
                .to_string();
        }
    }
    String::new()
}

async fn check_typescript(
    canon_root: &Path,
    abs_file: &Path,
    proc_guard: Option<&ProcessGuard>,
    shutdown: Option<&ShutdownSignal>,
) -> String {
    let Some(ts_dir) = find_ancestor_with_file(canon_root, abs_file, "tsconfig.json") else {
        return String::new();
    };
    if !binary_on_path("tsc") {
        return String::new();
    }
    let cmd = format!(
        "cd {} && tsc --noEmit",
        shell_quote(&ts_dir.to_string_lossy())
    );
    if let Ok(out) = run_bash(canon_root, &cmd, 20, proc_guard, shutdown).await {
        if out.exit_code != 0 {
            return format!("{}\n{}", out.stdout.trim(), out.stderr.trim())
                .trim()
                .to_string();
        }
    }
    String::new()
}
