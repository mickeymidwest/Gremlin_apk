//! Zoid Battles: contender models solve one spec, each in its own isolated
//! `git worktree`, through the native Hive pipeline (guards, finish gates,
//! locked acceptance tests). First contender to pass wins.
//!
//! Writes `data/magic/zoids_live_status.json` so GPU backends refuse to pull a
//! model while a battle owns the card.

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{json, Value};

use crate::api::AppState;
use crate::hive::{run_hive_pipeline, HiveRunConfig};
use crate::sse::JobBroker;

#[derive(Default)]
struct BattleState {
    running: bool,
    source: String,
    started_at: Option<u64>,
    current_bout: usize,
    total_bouts: usize,
    current_target: String,
    passed: usize,
    failed: usize,
    stop_requested: bool,
    winner: Option<String>,
    contenders: Vec<Value>,
    last_error: String,
}

pub struct BattleManager {
    inner: Mutex<BattleState>,
    cancel: AtomicBool,
    root: PathBuf,
}

fn now() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0)
}

impl BattleManager {
    pub fn new(root: PathBuf) -> Self {
        Self { inner: Mutex::new(BattleState::default()), cancel: AtomicBool::new(false), root }
    }

    fn persist(&self, st: &BattleState) {
        let payload = json!({
            "running": st.running,
            "pid": std::process::id(),
            "source": st.source,
            "started_at": st.started_at,
            "current_bout": st.current_bout,
            "total_bouts": st.total_bouts,
            "current_target": st.current_target,
            "passed": st.passed,
            "failed": st.failed,
            "stop_requested": st.stop_requested,
            // Native battles run inside the daemon and share its model
            // semaphores, so they must not gate their own weight loads.
            "native": true,
            "updated_at": now(),
        });
        let path = self.root.join("data/magic/zoids_live_status.json");
        if let Some(dir) = path.parent() {
            let _ = std::fs::create_dir_all(dir);
        }
        let _ = std::fs::write(path, serde_json::to_string_pretty(&payload).unwrap_or_default());
    }

    pub fn status(&self) -> Value {
        let st = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        json!({
            "ok": true,
            "running": st.running,
            "source": st.source,
            "started_at": st.started_at,
            "current_bout": st.current_bout,
            "total_bouts": st.total_bouts,
            "current_target": st.current_target,
            "passed": st.passed,
            "failed": st.failed,
            "stop_requested": st.stop_requested,
            "winner": st.winner,
            "contenders": st.contenders,
            "last_error": st.last_error,
            "updated_at": now(),
        })
    }

    pub fn stop(&self) -> Value {
        self.cancel.store(true, Ordering::SeqCst);
        {
            let mut st = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            st.stop_requested = true;
            self.persist(&st);
        }
        json!({ "ok": true, "stopping": true })
    }

    /// Start a battle; refuses while one is running.
    pub fn start(&self, state: AppState, spec: String, models: Vec<String>) -> Result<Value, String> {
        let models: Vec<String> = models
            .into_iter()
            .map(|m| m.trim().to_string())
            .filter(|m| !m.is_empty())
            .collect();
        if spec.trim().is_empty() {
            return Err("spec is required".into());
        }
        if models.is_empty() {
            return Err("at least one contender model is required".into());
        }
        {
            let mut st = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            if st.running {
                return Err("a battle is already running".into());
            }
            self.cancel.store(false, Ordering::SeqCst);
            let target: String = spec.lines().next().unwrap_or("battle").chars().take(120).collect();
            *st = BattleState {
                running: true,
                source: "manual".into(),
                started_at: Some(now()),
                total_bouts: models.len(),
                current_target: target,
                contenders: models.iter().map(|m| json!({ "model": m, "state": "queued" })).collect(),
                ..Default::default()
            };
            self.persist(&st);
        }

        let manager: Arc<BattleManager> = state.battles.clone();
        tokio::spawn(async move {
            manager.run(state, spec, models).await;
            let mut st = manager.inner.lock().unwrap_or_else(|e| e.into_inner());
            st.running = false;
            manager.persist(&st);
        });
        Ok(self.status())
    }

    async fn run(&self, state: AppState, spec: String, models: Vec<String>) {
        let repo_root = PathBuf::from(&state.config.repo_root);
        for (i, model) in models.iter().enumerate() {
            if self.cancel.load(Ordering::SeqCst) {
                break;
            }
            {
                let mut st = self.inner.lock().unwrap_or_else(|e| e.into_inner());
                st.current_bout = i + 1;
                if let Some(c) = st.contenders.get_mut(i) {
                    *c = json!({ "model": model, "state": "running" });
                }
                self.persist(&st);
            }

            let job_id = JobBroker::generate_job_id("battle");
            let thread = format!("battle-{job_id}");
            let _ = state.broker.create_job(&job_id, "battle", &thread, &spec);
            let cfg = HiveRunConfig { repo_root: repo_root.clone(), model: model.clone(), ..HiveRunConfig::default() };

            let res = run_hive_pipeline(
                &job_id,
                &spec,
                &cfg,
                &state.llm,
                &state.broker,
                &state.proc_guard,
                &state.shutdown,
            )
            .await;

            let mut st = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            match res {
                Ok((wt, branch, summary, _)) => {
                    st.passed += 1;
                    st.winner = Some(model.clone());
                    if let Some(c) = st.contenders.get_mut(i) {
                        *c = json!({ "model": model, "state": "passed", "worktree": wt, "branch": branch, "summary": summary });
                    }
                    let _ = state.broker.emit(
                        &job_id,
                        "done",
                        json!({ "ok": true, "action": "battle", "action_ok": true, "answer": summary,
                                "head": model, "branch": branch, "worktree_path": wt }),
                    );
                    self.persist(&st);
                    break;
                }
                Err(err) => {
                    st.failed += 1;
                    st.last_error = err.clone();
                    if let Some(c) = st.contenders.get_mut(i) {
                        *c = json!({ "model": model, "state": "failed", "error": err });
                    }
                    let _ = state.broker.emit(
                        &job_id,
                        "done",
                        json!({ "ok": false, "action": "battle", "action_ok": false,
                                "answer": format!("Contender {model} failed: {err}"), "error": err, "head": model }),
                    );
                    self.persist(&st);
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn status_starts_idle_and_stop_flags() {
        let m = BattleManager::new(PathBuf::from("."));
        let st = m.status();
        assert_eq!(st["running"], false);
        assert_eq!(st["ok"], true);
        let stop = m.stop();
        assert_eq!(stop["stopping"], true);
        assert_eq!(m.status()["stop_requested"], true);
    }
}
