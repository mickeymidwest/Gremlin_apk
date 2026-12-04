use crate::db::Db;
use crate::shutdown::ShutdownSignal;
use axum::response::sse::{Event, KeepAlive, Sse};
use axum::response::{IntoResponse, Response};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{HashMap, VecDeque};
use std::convert::Infallible;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tokio::sync::mpsc;
use tokio_stream::wrappers::ReceiverStream;

static NEXT_JOB_NONCE: AtomicU64 = AtomicU64::new(1);

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct BrokerEvent {
    pub seq: u64,
    pub event_type: String,
    pub payload_json: String,
}

struct ActiveJob {
    job_id: String,
    kind: String,
    thread_id: String,
    #[allow(dead_code)]
    prompt: String,
    status: String,
    next_seq: u64,
    ring: VecDeque<BrokerEvent>,
    subscribers: Vec<mpsc::UnboundedSender<BrokerEvent>>,
    result: Option<Value>,
    error: Option<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct JobStatusView {
    pub job_id: String,
    pub kind: String,
    pub thread_id: String,
    pub status: String,
    pub last_event_id: u64,
    pub result: Option<Value>,
    pub error: Option<String>,
}

#[derive(Clone)]
pub struct JobBroker {
    db: Db,
    ring_cap: usize,
    keepalive_duration: Duration,
    shutdown: ShutdownSignal,
    jobs: Arc<Mutex<HashMap<String, ActiveJob>>>,
}

pub type MagicSse = Response;

impl JobBroker {
    /// The SQLite handle job events are persisted to.
    pub fn db(&self) -> &Db {
        &self.db
    }

    pub fn new(db: Db, ring_cap: usize, keepalive_secs: u64) -> Self {
        Self::with_keepalive_and_shutdown(
            db,
            ring_cap,
            Duration::from_secs(keepalive_secs.max(1)),
            ShutdownSignal::new(),
        )
    }

    pub fn with_keepalive_duration(db: Db, ring_cap: usize, keepalive_duration: Duration) -> Self {
        Self::with_keepalive_and_shutdown(db, ring_cap, keepalive_duration, ShutdownSignal::new())
    }

    pub fn with_keepalive_and_shutdown(
        db: Db,
        ring_cap: usize,
        keepalive_duration: Duration,
        shutdown: ShutdownSignal,
    ) -> Self {
        Self {
            db,
            ring_cap: ring_cap.max(8),
            keepalive_duration,
            shutdown,
            jobs: Arc::new(Mutex::new(HashMap::new())),
        }
    }

    pub fn keepalive_duration(&self) -> Duration {
        self.keepalive_duration
    }

    pub fn shutdown_signal(&self) -> &ShutdownSignal {
        &self.shutdown
    }

    pub fn generate_job_id(prefix: &str) -> String {
        let now_ms = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis() as u64)
            .unwrap_or(0);
        let nonce = NEXT_JOB_NONCE.fetch_add(1, Ordering::Relaxed);
        let clean_prefix = if prefix.trim().is_empty() {
            "job"
        } else {
            prefix.trim()
        };
        format!("{clean_prefix}-{now_ms:x}-{nonce:04x}")
    }

    pub fn running_count(&self) -> usize {
        let Ok(guard) = self.jobs.lock() else {
            return 0;
        };
        guard.values().filter(|j| j.status == "running").count()
    }

    pub fn create_job(
        &self,
        job_id: &str,
        kind: &str,
        thread_id: &str,
        prompt: &str,
    ) -> Result<String, String> {
        self.db.create_job(job_id, kind, thread_id, prompt)?;
        let mut guard = self
            .jobs
            .lock()
            .map_err(|_| "job broker mutex poisoned".to_string())?;
        guard.insert(
            job_id.to_string(),
            ActiveJob {
                job_id: job_id.to_string(),
                kind: kind.to_string(),
                thread_id: thread_id.to_string(),
                prompt: prompt.to_string(),
                status: "running".to_string(),
                next_seq: 1,
                ring: VecDeque::with_capacity(self.ring_cap.min(64)),
                subscribers: Vec::new(),
                result: None,
                error: None,
            },
        );
        Ok(job_id.to_string())
    }

    pub fn emit(&self, job_id: &str, event_type: &str, mut payload: Value) -> Result<u64, String> {
        let (seq, payload_json, is_done, ok_flag, err_text) = {
            let mut guard = self
                .jobs
                .lock()
                .map_err(|_| "job broker mutex poisoned".to_string())?;
            let job = guard
                .get_mut(job_id)
                .ok_or_else(|| format!("unknown active job_id: {job_id}"))?;

            let seq = job.next_seq;
            job.next_seq += 1;

            if !payload.is_object() {
                payload = json!({ "value": payload });
            }
            if let Some(obj) = payload.as_object_mut() {
                obj.insert("type".to_string(), json!(event_type));
                obj.insert("job_id".to_string(), json!(job_id));
                obj.insert("event_id".to_string(), json!(seq));
            }

            let payload_json = serde_json::to_string(&payload)
                .map_err(|e| format!("serialize event payload failed: {e}"))?;

            let ev = BrokerEvent {
                seq,
                event_type: event_type.to_string(),
                payload_json: payload_json.clone(),
            };

            if job.ring.len() >= self.ring_cap {
                job.ring.pop_front();
            }
            job.ring.push_back(ev.clone());

            job.subscribers.retain(|tx| tx.send(ev.clone()).is_ok());

            let is_done = event_type == "done";
            let ok_flag = payload.get("ok").and_then(|v| v.as_bool()).unwrap_or(true);
            let err_text = payload
                .get("error")
                .and_then(|v| v.as_str())
                .map(|s| s.to_string());

            if is_done {
                job.status = if ok_flag {
                    "done".to_string()
                } else {
                    "error".to_string()
                };
                job.result = Some(payload.clone());
                job.error = err_text.clone();
                job.subscribers.clear();
            }

            (seq, payload_json, is_done, ok_flag, err_text)
        };

        self.db
            .append_job_event(job_id, seq, event_type, &payload_json)?;
        if is_done {
            let status = if ok_flag { "done" } else { "error" };
            self.db
                .finish_job(job_id, status, Some(&payload_json), err_text.as_deref())?;
        }

        Ok(seq)
    }

    pub fn get_job_status(&self, job_id: &str) -> Result<Option<JobStatusView>, String> {
        {
            let guard = self
                .jobs
                .lock()
                .map_err(|_| "job broker mutex poisoned".to_string())?;
            if let Some(job) = guard.get(job_id) {
                return Ok(Some(JobStatusView {
                    job_id: job.job_id.clone(),
                    kind: job.kind.clone(),
                    thread_id: job.thread_id.clone(),
                    status: job.status.clone(),
                    last_event_id: job.next_seq.saturating_sub(1),
                    result: job.result.clone(),
                    error: job.error.clone(),
                }));
            }
        }

        let Some(rec) = self.db.get_job(job_id)? else {
            return Ok(None);
        };
        let parsed_result = rec
            .result_json
            .as_deref()
            .and_then(|raw| serde_json::from_str::<Value>(raw).ok());
        Ok(Some(JobStatusView {
            job_id: rec.job_id,
            kind: rec.kind,
            thread_id: rec.thread_id,
            status: rec.status,
            last_event_id: rec.last_event_id,
            result: parsed_result,
            error: rec.error,
        }))
    }

    /// Subscribe to a job's SSE stream, replaying any missed events with `seq > last_event_id`
    /// from the in-memory ring buffer (or SQLite WAL fallback if rotated/restarted) before
    /// streaming live events with a built-in keepalive comment (`: keepalive\n\n`).
    /// Automatically closes the stream cleanly when `ShutdownSignal` fires (`SIGTERM`/`SIGINT`).
    pub fn subscribe_sse(&self, job_id: &str, last_event_id: u64) -> Result<Option<MagicSse>, String> {
        let mut replay_events: Vec<BrokerEvent> = Vec::new();
        let mut live_rx: Option<mpsc::UnboundedReceiver<BrokerEvent>> = None;
        let mut need_db_backfill = false;
        let mut found_in_mem = false;

        {
            let mut guard = self
                .jobs
                .lock()
                .map_err(|_| "job broker mutex poisoned".to_string())?;
            if let Some(job) = guard.get_mut(job_id) {
                found_in_mem = true;
                let oldest_ring_seq = job.ring.front().map(|e| e.seq).unwrap_or(job.next_seq);
                if oldest_ring_seq > last_event_id.saturating_add(1) {
                    need_db_backfill = true;
                } else {
                    replay_events = job
                        .ring
                        .iter()
                        .filter(|e| e.seq > last_event_id)
                        .cloned()
                        .collect();
                }

                if job.status == "running" && !self.shutdown.is_triggered() {
                    let (tx, rx) = mpsc::unbounded_channel();
                    job.subscribers.push(tx);
                    live_rx = Some(rx);
                }
            }
        }

        if !found_in_mem {
            let Some(_rec) = self.db.get_job(job_id)? else {
                return Ok(None);
            };
            need_db_backfill = true;
        }

        if need_db_backfill {
            let stored = self.db.list_job_events_after(job_id, last_event_id)?;
            replay_events = stored
                .into_iter()
                .map(|s| BrokerEvent {
                    seq: s.seq,
                    event_type: s.event_type,
                    payload_json: s.payload_json,
                })
                .collect();
        }

        let mut shutdown_rx = self.shutdown.subscribe();
        let (sse_tx, sse_rx) = mpsc::channel::<Result<Event, Infallible>>(128);
        tokio::spawn(async move {
            if *shutdown_rx.borrow() {
                return;
            }
            let mut highest_seq = last_event_id;
            for ev in replay_events {
                if ev.seq <= highest_seq {
                    continue;
                }
                highest_seq = ev.seq;
                let is_done = ev.event_type == "done";
                let frame = Event::default().id(ev.seq.to_string()).data(ev.payload_json);
                tokio::select! {
                    biased;
                    _ = shutdown_rx.changed() => return,
                    res = sse_tx.send(Ok(frame)) => {
                        if res.is_err() || is_done {
                            return;
                        }
                    }
                }
            }

            if let Some(mut rx) = live_rx {
                loop {
                    tokio::select! {
                        biased;
                        _ = shutdown_rx.changed() => return,
                        maybe_ev = rx.recv() => {
                            let Some(ev) = maybe_ev else {
                                return;
                            };
                            if ev.seq <= highest_seq {
                                continue;
                            }
                            highest_seq = ev.seq;
                            let is_done = ev.event_type == "done";
                            let frame = Event::default().id(ev.seq.to_string()).data(ev.payload_json);
                            tokio::select! {
                                biased;
                                _ = shutdown_rx.changed() => return,
                                res = sse_tx.send(Ok(frame)) => {
                                    if res.is_err() || is_done {
                                        return;
                                    }
                                }
                            }
                        }
                    }
                }
            }
        });

        let keep_alive = KeepAlive::new()
            .interval(self.keepalive_duration)
            .text("keepalive");
        Ok(Some(
            Sse::new(ReceiverStream::new(sse_rx))
                .keep_alive(keep_alive)
                .into_response(),
        ))
    }
}
