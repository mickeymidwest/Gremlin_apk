use std::collections::HashSet;
use std::path::Path;
use std::process::Stdio;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::process::Command;
use tokio::sync::watch;
use tracing::{info, warn};

/// Broadcast cancellation signal wired to `SIGINT` (`ctrl_c`), Unix `SIGTERM`,
/// `axum::serve(...).with_graceful_shutdown(...)`, and all active SSE streams.
#[derive(Clone)]
pub struct ShutdownSignal {
    tx: Arc<watch::Sender<bool>>,
    rx: watch::Receiver<bool>,
}

impl Default for ShutdownSignal {
    fn default() -> Self {
        Self::new()
    }
}

impl ShutdownSignal {
    pub fn new() -> Self {
        let (tx, rx) = watch::channel(false);
        Self {
            tx: Arc::new(tx),
            rx,
        }
    }

    pub fn trigger(&self) {
        let _ = self.tx.send(true);
    }

    pub fn is_triggered(&self) -> bool {
        *self.rx.borrow()
    }

    pub fn subscribe(&self) -> watch::Receiver<bool> {
        self.rx.clone()
    }

    pub async fn wait(&self) {
        let mut rx = self.rx.clone();
        if *rx.borrow() {
            return;
        }
        while rx.changed().await.is_ok() {
            if *rx.borrow() {
                return;
            }
        }
    }

    pub fn wait_owned(&self) -> impl std::future::Future<Output = ()> + Send + 'static {
        let s = self.clone();
        async move {
            s.wait().await;
        }
    }

    /// Spawn OS signal listeners (`SIGINT` + Unix `SIGTERM`) that trigger graceful shutdown.
    pub fn install_os_signals(&self) {
        let sig = self.clone();
        tokio::spawn(async move {
            #[cfg(unix)]
            {
                use tokio::signal::unix::{signal, SignalKind};
                let mut sigterm =
                    signal(SignalKind::terminate()).expect("failed to install SIGTERM handler");
                tokio::select! {
                    _ = tokio::signal::ctrl_c() => {
                        info!("received SIGINT (Ctrl-C), initiating graceful shutdown");
                    }
                    _ = sigterm.recv() => {
                        info!("received SIGTERM, initiating graceful shutdown");
                    }
                }
            }
            #[cfg(not(unix))]
            {
                let _ = tokio::signal::ctrl_c().await;
                info!("received Ctrl-C, initiating graceful shutdown");
            }
            sig.trigger();
        });
    }
}

#[derive(Clone, Debug)]
pub struct WorktreeLease {
    pub repo_root: String,
    pub worktree_path: String,
    pub branch: String,
}

/// Tracks active subprocess groups (`PGID`s) and temporary git worktree leases
/// so `magicd` cleans everything up deterministically on timeout or `SIGTERM`.
#[derive(Clone, Default)]
pub struct ProcessGuard {
    pgids: Arc<Mutex<HashSet<i32>>>,
    worktrees: Arc<Mutex<Vec<WorktreeLease>>>,
}

impl ProcessGuard {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn register_pgid(&self, pgid: i32) {
        if pgid > 0 {
            if let Ok(mut guard) = self.pgids.lock() {
                guard.insert(pgid);
            }
        }
    }

    pub fn unregister_pgid(&self, pgid: i32) {
        if let Ok(mut guard) = self.pgids.lock() {
            guard.remove(&pgid);
        }
    }

    pub fn active_pgid_count(&self) -> usize {
        self.pgids.lock().map(|g| g.len()).unwrap_or(0)
    }

    pub fn register_worktree(&self, repo_root: String, worktree_path: String, branch: String) {
        if let Ok(mut guard) = self.worktrees.lock() {
            guard.retain(|w| w.worktree_path != worktree_path);
            guard.push(WorktreeLease {
                repo_root,
                worktree_path,
                branch,
            });
        }
    }

    pub fn unregister_worktree(&self, worktree_path: &str) {
        if let Ok(mut guard) = self.worktrees.lock() {
            guard.retain(|w| w.worktree_path != worktree_path);
        }
    }

    pub fn active_worktree_count(&self) -> usize {
        self.worktrees.lock().map(|g| g.len()).unwrap_or(0)
    }

    /// Run a bash command inside its own process group (`PGID`), cancelling cleanly
    /// if either `timeout` elapses or `shutdown` fires.
    pub async fn run_bash_group(
        &self,
        cwd: &Path,
        script: &str,
        timeout: Duration,
        shutdown: &ShutdownSignal,
    ) -> Result<(i32, String), String> {
        let mut cmd = Command::new("bash");
        cmd.arg("-c")
            .arg(script)
            .current_dir(cwd)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());

        #[cfg(unix)]
        {
            cmd.process_group(0);
        }

        let child = cmd
            .spawn()
            .map_err(|e| format!("failed to spawn bash subprocess: {e}"))?;
        let pgid = child.id().unwrap_or(0) as i32;
        self.register_pgid(pgid);

        let wait_fut = child.wait_with_output();
        let res = tokio::select! {
            out = wait_fut => {
                self.unregister_pgid(pgid);
                let output = out.map_err(|e| format!("bash wait failed: {e}"))?;
                let code = output.status.code().unwrap_or(-1);
                let mut combined = String::from_utf8_lossy(&output.stdout).to_string();
                let stderr_s = String::from_utf8_lossy(&output.stderr);
                if !stderr_s.is_empty() {
                    if !combined.is_empty() && !combined.ends_with('\n') {
                        combined.push('\n');
                    }
                    combined.push_str(&stderr_s);
                }
                Ok((code, combined))
            }
            _ = tokio::time::sleep(timeout) => {
                kill_process_group(pgid);
                self.unregister_pgid(pgid);
                Err(format!("command timed out after {}s (killed PGID {pgid})", timeout.as_secs()))
            }
            _ = shutdown.wait() => {
                kill_process_group(pgid);
                self.unregister_pgid(pgid);
                Err("daemon shutting down (killed active bash PGID)".to_string())
            }
        };

        res
    }

    /// Spawn a managed background child process in its own `PGID` so `cleanup_all`
    /// terminates it cleanly when `magicd` exits.
    pub fn spawn_managed_background(
        &self,
        program: &str,
        args: &[String],
        cwd: &Path,
    ) -> Result<i32, String> {
        let mut cmd = std::process::Command::new(program);
        cmd.args(args)
            .current_dir(cwd)
            .stdin(Stdio::null())
            .stdout(Stdio::inherit())
            .stderr(Stdio::inherit());

        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt;
            cmd.process_group(0);
        }

        let child = cmd
            .spawn()
            .map_err(|e| format!("failed to spawn {program}: {e}"))?;
        let pgid = child.id() as i32;
        self.register_pgid(pgid);
        std::thread::spawn(move || {
            let mut c = child;
            let _ = c.wait();
        });
        Ok(pgid)
    }

    /// Terminate all active process groups and roll back any uncommitted temporary worktrees.
    pub fn cleanup_all(&self) {
        let pgids: Vec<i32> = self
            .pgids
            .lock()
            .map(|mut g| g.drain().collect())
            .unwrap_or_default();

        for &pgid in &pgids {
            send_signal_to_pgid(pgid, libc::SIGTERM);
        }

        if !pgids.is_empty() {
            let deadline = Instant::now() + Duration::from_millis(200);
            while Instant::now() < deadline {
                if pgids.iter().all(|&pgid| !pgid_alive(pgid)) {
                    break;
                }
                std::thread::sleep(Duration::from_millis(15));
            }
            for &pgid in &pgids {
                if pgid_alive(pgid) {
                    send_signal_to_pgid(pgid, libc::SIGKILL);
                }
            }
            info!(count = pgids.len(), "cleaned up active subprocess groups");
        }

        let worktrees: Vec<WorktreeLease> = self
            .worktrees
            .lock()
            .map(|mut g| g.drain(..).collect())
            .unwrap_or_default();

        for wt in worktrees {
            warn!(
                worktree = %wt.worktree_path,
                branch = %wt.branch,
                "rolling back in-flight worktree on shutdown"
            );
            let _ = std::process::Command::new("git")
                .args([
                    "-C",
                    &wt.repo_root,
                    "worktree",
                    "remove",
                    "--force",
                    &wt.worktree_path,
                ])
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status();
            if Path::new(&wt.worktree_path).exists() {
                let _ = std::fs::remove_dir_all(&wt.worktree_path);
            }
            if !wt.branch.is_empty() {
                let _ = std::process::Command::new("git")
                    .args(["-C", &wt.repo_root, "branch", "-D", &wt.branch])
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .status();
            }
        }
    }
}

pub fn kill_process_group(pgid: i32) {
    if pgid <= 0 {
        return;
    }
    send_signal_to_pgid(pgid, libc::SIGTERM);
    let deadline = Instant::now() + Duration::from_millis(150);
    while Instant::now() < deadline {
        if !pgid_alive(pgid) {
            return;
        }
        std::thread::sleep(Duration::from_millis(15));
    }
    send_signal_to_pgid(pgid, libc::SIGKILL);
}

/// Immediately send `SIGKILL` to the entire negative process group (`-pgid`).
pub fn force_kill_process_group(pgid: i32) {
    if pgid > 0 {
        send_signal_to_pgid(pgid, libc::SIGKILL);
    }
}

#[cfg(unix)]
fn send_signal_to_pgid(pgid: i32, sig: i32) {
    if pgid > 0 {
        unsafe {
            let _ = libc::kill(-pgid, sig);
        }
    }
}

#[cfg(not(unix))]
fn send_signal_to_pgid(_pgid: i32, _sig: i32) {}

#[cfg(unix)]
fn pgid_alive(pgid: i32) -> bool {
    if pgid <= 0 {
        return false;
    }
    if unsafe { libc::kill(-pgid, 0) != 0 } {
        return false;
    }
    if let Ok(status_txt) = std::fs::read_to_string(format!("/proc/{pgid}/status")) {
        for line in status_txt.lines() {
            if let Some(rest) = line.strip_prefix("State:") {
                if rest.trim_start().starts_with('Z') {
                    return false;
                }
            }
        }
    }
    true
}

#[cfg(not(unix))]
fn pgid_alive(_pgid: i32) -> bool {
    false
}
