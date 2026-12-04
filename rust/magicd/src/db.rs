use rusqlite::{params, Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use std::fs;
use std::path::Path;
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Clone)]
pub struct Db {
    conn: Arc<Mutex<Connection>>,
    path: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ThreadSummary {
    pub thread_id: String,
    pub title: String,
    pub pinned: bool,
    pub message_count: i64,
    pub preview: String,
    pub created_at: f64,
    pub updated_at: f64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct StoredMessage {
    pub id: i64,
    pub thread_id: String,
    pub role: String,
    pub content: Option<String>,
    pub tool_calls_json: Option<String>,
    pub tool_call_id: Option<String>,
    pub name: Option<String>,
    pub created_at: f64,
}

#[derive(Clone, Debug)]
pub struct NewMessage {
    pub thread_id: String,
    pub role: String,
    pub content: Option<String>,
    pub tool_calls_json: Option<String>,
    pub tool_call_id: Option<String>,
    pub name: Option<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct JobRecord {
    pub job_id: String,
    pub kind: String,
    pub thread_id: String,
    pub prompt: String,
    pub status: String,
    pub last_event_id: u64,
    pub result_json: Option<String>,
    pub error: Option<String>,
    pub created_at: i64,
    pub updated_at: i64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct StoredJobEvent {
    pub job_id: String,
    pub seq: u64,
    pub event_type: String,
    pub payload_json: String,
    pub created_at: i64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct DbStats {
    pub path: String,
    pub journal_mode: String,
    pub threads: i64,
    pub messages: i64,
    pub jobs: i64,
    pub job_events: i64,
}

fn now_unix_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

impl Db {
    pub fn open(db_path: &str) -> Result<Self, String> {
        if db_path != ":memory:" {
            if let Some(parent) = Path::new(db_path).parent() {
                if !parent.as_os_str().is_empty() {
                    fs::create_dir_all(parent)
                        .map_err(|e| format!("failed to create db parent dir: {e}"))?;
                }
            }
        }

        let conn = if db_path == ":memory:" {
            Connection::open_in_memory().map_err(|e| format!("sqlite open_in_memory failed: {e}"))?
        } else {
            Connection::open(db_path).map_err(|e| format!("sqlite open({db_path}) failed: {e}"))?
        };

        conn.execute_batch(
            "
            PRAGMA journal_mode = WAL;
            PRAGMA synchronous = NORMAL;
            PRAGMA foreign_keys = ON;
            PRAGMA busy_timeout = 5000;

            CREATE TABLE IF NOT EXISTS threads (
                thread_id   TEXT PRIMARY KEY,
                title       TEXT NOT NULL,
                pinned      INTEGER NOT NULL DEFAULT 0,
                created_at  INTEGER NOT NULL,
                updated_at  INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS messages (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_id       TEXT NOT NULL,
                role            TEXT NOT NULL,
                content         TEXT,
                tool_calls_json TEXT,
                tool_call_id    TEXT,
                name            TEXT,
                created_at      INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(thread_id, id);

            CREATE TABLE IF NOT EXISTS jobs (
                job_id        TEXT PRIMARY KEY,
                kind          TEXT NOT NULL,
                thread_id     TEXT NOT NULL,
                prompt        TEXT NOT NULL,
                status        TEXT NOT NULL,
                last_event_id INTEGER NOT NULL DEFAULT 0,
                result_json   TEXT,
                error         TEXT,
                created_at    INTEGER NOT NULL,
                updated_at    INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tool_mutations (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id     TEXT NOT NULL,
                tool       TEXT NOT NULL,
                target     TEXT NOT NULL,
                ok         INTEGER NOT NULL,
                detail     TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_tool_mutations_job ON tool_mutations(job_id, id);

            CREATE TABLE IF NOT EXISTS gate_verifications (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id     TEXT NOT NULL,
                stage      TEXT NOT NULL,
                passed     INTEGER NOT NULL,
                signature  TEXT NOT NULL,
                detail     TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_gate_verifications_job ON gate_verifications(job_id, id);

            CREATE TABLE IF NOT EXISTS job_events (
                job_id       TEXT NOT NULL,
                seq          INTEGER NOT NULL,
                event_type   TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at   INTEGER NOT NULL,
                PRIMARY KEY (job_id, seq)
            );
            ",
        )
        .map_err(|e| format!("sqlite schema init failed: {e}"))?;

        Ok(Self {
            conn: Arc::new(Mutex::new(conn)),
            path: db_path.to_string(),
        })
    }

    pub fn journal_mode(&self) -> Result<String, String> {
        let guard = self.conn.lock().map_err(|_| "db mutex poisoned".to_string())?;
        guard
            .query_row("PRAGMA journal_mode;", [], |row| row.get::<_, String>(0))
            .map(|s| s.to_lowercase())
            .map_err(|e| format!("query journal_mode failed: {e}"))
    }

    pub fn ensure_thread(&self, thread_id: &str, title_hint: &str) -> Result<ThreadSummary, String> {
        let now = now_unix_ms();
        let clean_id = if thread_id.trim().is_empty() {
            "default"
        } else {
            thread_id.trim()
        };
        let title: String = {
            let trimmed = title_hint.trim();
            if trimmed.is_empty() {
                clean_id.to_string()
            } else {
                trimmed.chars().take(80).collect()
            }
        };

        let guard = self.conn.lock().map_err(|_| "db mutex poisoned".to_string())?;
        guard
            .execute(
                "INSERT INTO threads (thread_id, title, pinned, created_at, updated_at)
                 VALUES (?1, ?2, 0, ?3, ?3)
                 ON CONFLICT(thread_id) DO UPDATE SET updated_at = excluded.updated_at",
                params![clean_id, title, now],
            )
            .map_err(|e| format!("ensure_thread failed: {e}"))?;
        drop(guard);
        self.read_thread_summary(clean_id)
    }

    pub fn update_thread_meta(
        &self,
        thread_id: &str,
        title: Option<&str>,
        pinned: Option<bool>,
    ) -> Result<ThreadSummary, String> {
        self.ensure_thread(thread_id, title.unwrap_or(""))?;
        let now = now_unix_ms();
        let guard = self.conn.lock().map_err(|_| "db mutex poisoned".to_string())?;
        if let Some(t) = title {
            guard
                .execute(
                    "UPDATE threads SET title = ?2, updated_at = ?3 WHERE thread_id = ?1",
                    params![thread_id, t.trim(), now],
                )
                .map_err(|e| format!("update thread title failed: {e}"))?;
        }
        if let Some(p) = pinned {
            guard
                .execute(
                    "UPDATE threads SET pinned = ?2, updated_at = ?3 WHERE thread_id = ?1",
                    params![thread_id, if p { 1i64 } else { 0i64 }, now],
                )
                .map_err(|e| format!("update thread pinned failed: {e}"))?;
        }
        drop(guard);
        self.read_thread_summary(thread_id)
    }

    fn read_thread_summary(&self, thread_id: &str) -> Result<ThreadSummary, String> {
        let guard = self.conn.lock().map_err(|_| "db mutex poisoned".to_string())?;
        guard
            .query_row(
                "SELECT t.thread_id, t.title, t.pinned, t.created_at, t.updated_at,
                        (SELECT COUNT(*) FROM messages m WHERE m.thread_id = t.thread_id),
                        COALESCE((SELECT m.content FROM messages m WHERE m.thread_id = t.thread_id AND m.content IS NOT NULL ORDER BY m.id DESC LIMIT 1), '')
                 FROM threads t WHERE t.thread_id = ?1",
                params![thread_id],
                |row| {
                    let preview_raw: String = row.get(6)?;
                    Ok(ThreadSummary {
                        thread_id: row.get(0)?,
                        title: row.get(1)?,
                        pinned: row.get::<_, i64>(2)? != 0,
                        created_at: (row.get::<_, i64>(3)? as f64) / 1000.0,
                        updated_at: (row.get::<_, i64>(4)? as f64) / 1000.0,
                        message_count: row.get(5)?,
                        preview: preview_raw.chars().take(120).collect(),
                    })
                },
            )
            .map_err(|e| format!("read thread summary failed: {e}"))
    }

    pub fn list_threads(&self) -> Result<Vec<ThreadSummary>, String> {
        let guard = self.conn.lock().map_err(|_| "db mutex poisoned".to_string())?;
        let mut stmt = guard
            .prepare(
                "SELECT t.thread_id, t.title, t.pinned, t.created_at, t.updated_at,
                        (SELECT COUNT(*) FROM messages m WHERE m.thread_id = t.thread_id),
                        COALESCE((SELECT m.content FROM messages m WHERE m.thread_id = t.thread_id AND m.content IS NOT NULL ORDER BY m.id DESC LIMIT 1), '')
                 FROM threads t
                 ORDER BY t.pinned DESC, t.updated_at DESC",
            )
            .map_err(|e| format!("prepare list_threads failed: {e}"))?;
        let rows = stmt
            .query_map([], |row| {
                let preview_raw: String = row.get(6)?;
                Ok(ThreadSummary {
                    thread_id: row.get(0)?,
                    title: row.get(1)?,
                    pinned: row.get::<_, i64>(2)? != 0,
                    created_at: (row.get::<_, i64>(3)? as f64) / 1000.0,
                    updated_at: (row.get::<_, i64>(4)? as f64) / 1000.0,
                    message_count: row.get(5)?,
                    preview: preview_raw.chars().take(120).collect(),
                })
            })
            .map_err(|e| format!("query list_threads failed: {e}"))?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r.map_err(|e| format!("row decode failed: {e}"))?);
        }
        Ok(out)
    }

    pub fn append_message(&self, msg: &NewMessage) -> Result<i64, String> {
        let now = now_unix_ms();
        let hint = msg.content.as_deref().unwrap_or("");
        self.ensure_thread(&msg.thread_id, hint)?;
        let guard = self.conn.lock().map_err(|_| "db mutex poisoned".to_string())?;
        guard
            .execute(
                "INSERT INTO messages (thread_id, role, content, tool_calls_json, tool_call_id, name, created_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
                params![
                    msg.thread_id,
                    msg.role,
                    msg.content,
                    msg.tool_calls_json,
                    msg.tool_call_id,
                    msg.name,
                    now
                ],
            )
            .map_err(|e| format!("append_message failed: {e}"))?;
        Ok(guard.last_insert_rowid())
    }

    pub fn get_thread_messages(&self, thread_id: &str) -> Result<Vec<StoredMessage>, String> {
        let guard = self.conn.lock().map_err(|_| "db mutex poisoned".to_string())?;
        let mut stmt = guard
            .prepare(
                "SELECT id, thread_id, role, content, tool_calls_json, tool_call_id, name, created_at
                 FROM messages
                 WHERE thread_id = ?1
                 ORDER BY id ASC",
            )
            .map_err(|e| format!("prepare get_thread_messages failed: {e}"))?;
        let rows = stmt
            .query_map(params![thread_id], |row| {
                Ok(StoredMessage {
                    id: row.get(0)?,
                    thread_id: row.get(1)?,
                    role: row.get(2)?,
                    content: row.get(3)?,
                    tool_calls_json: row.get(4)?,
                    tool_call_id: row.get(5)?,
                    name: row.get(6)?,
                    created_at: (row.get::<_, i64>(7)? as f64) / 1000.0,
                })
            })
            .map_err(|e| format!("query get_thread_messages failed: {e}"))?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r.map_err(|e| format!("message decode failed: {e}"))?);
        }
        Ok(out)
    }

    pub fn search_messages(&self, query: &str, limit: usize) -> Result<Vec<serde_json::Value>, String> {
        let clean = query.trim();
        if clean.is_empty() {
            return Ok(Vec::new());
        }
        let guard = self.conn.lock().map_err(|_| "db mutex poisoned".to_string())?;
        let like_pat = format!("%{clean}%");
        let mut stmt = guard
            .prepare(
                "SELECT id, thread_id, role, COALESCE(content, ''), created_at
                 FROM messages
                 WHERE content LIKE ?1
                 ORDER BY id DESC
                 LIMIT ?2",
            )
            .map_err(|e| format!("prepare search_messages failed: {e}"))?;
        let rows = stmt
            .query_map(params![like_pat, limit as i64], |row| {
                let content: String = row.get(3)?;
                Ok(serde_json::json!({
                    "id": row.get::<_, i64>(0)?,
                    "thread_id": row.get::<_, String>(1)?,
                    "role": row.get::<_, String>(2)?,
                    "snippet": content.chars().take(180).collect::<String>(),
                    "created_at": (row.get::<_, i64>(4)? as f64) / 1000.0,
                    "rank": 1.0,
                }))
            })
            .map_err(|e| format!("query search_messages failed: {e}"))?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r.map_err(|e| format!("search row decode failed: {e}"))?);
        }
        Ok(out)
    }

    pub fn delete_thread(&self, thread_id: &str) -> Result<bool, String> {
        let guard = self.conn.lock().map_err(|_| "db mutex poisoned".to_string())?;
        guard
            .execute("DELETE FROM messages WHERE thread_id = ?1", params![thread_id])
            .map_err(|e| format!("delete messages failed: {e}"))?;
        let deleted = guard
            .execute("DELETE FROM threads WHERE thread_id = ?1", params![thread_id])
            .map_err(|e| format!("delete thread failed: {e}"))?;
        Ok(deleted > 0)
    }

    pub fn create_job(
        &self,
        job_id: &str,
        kind: &str,
        thread_id: &str,
        prompt: &str,
    ) -> Result<JobRecord, String> {
        let now = now_unix_ms();
        let guard = self.conn.lock().map_err(|_| "db mutex poisoned".to_string())?;
        guard
            .execute(
                "INSERT INTO jobs (job_id, kind, thread_id, prompt, status, last_event_id, created_at, updated_at)
                 VALUES (?1, ?2, ?3, ?4, 'running', 0, ?5, ?5)",
                params![job_id, kind, thread_id, prompt, now],
            )
            .map_err(|e| format!("create_job failed: {e}"))?;

        Ok(JobRecord {
            job_id: job_id.to_string(),
            kind: kind.to_string(),
            thread_id: thread_id.to_string(),
            prompt: prompt.to_string(),
            status: "running".to_string(),
            last_event_id: 0,
            result_json: None,
            error: None,
            created_at: now,
            updated_at: now,
        })
    }

    /// Post-tool audit row for a mutating Hive tool call.
    pub fn record_mutation(&self, job_id: &str, tool: &str, target: &str, ok: bool, detail: &str) -> Result<(), String> {
        let guard = self.conn.lock().map_err(|_| "db mutex poisoned".to_string())?;
        guard
            .execute(
                "INSERT INTO tool_mutations (job_id, tool, target, ok, detail, created_at) VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
                params![job_id, tool, target, ok as i64, detail, now_unix_ms()],
            )
            .map_err(|e| format!("record_mutation failed: {e}"))?;
        Ok(())
    }

    /// One finish-gate verdict (`stage` is the failing stage, or `PASS`).
    pub fn record_verification(&self, job_id: &str, stage: &str, passed: bool, signature: &str, detail: &str) -> Result<(), String> {
        let guard = self.conn.lock().map_err(|_| "db mutex poisoned".to_string())?;
        guard
            .execute(
                "INSERT INTO gate_verifications (job_id, stage, passed, signature, detail, created_at) VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
                params![job_id, stage, passed as i64, signature, detail, now_unix_ms()],
            )
            .map_err(|e| format!("record_verification failed: {e}"))?;
        Ok(())
    }

    /// `(tool, target, ok)` rows for a job, oldest first.
    pub fn list_mutations(&self, job_id: &str) -> Result<Vec<(String, String, bool)>, String> {
        let guard = self.conn.lock().map_err(|_| "db mutex poisoned".to_string())?;
        let mut st = guard
            .prepare("SELECT tool, target, ok FROM tool_mutations WHERE job_id = ?1 ORDER BY id")
            .map_err(|e| e.to_string())?;
        let rows = st
            .query_map(params![job_id], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?, r.get::<_, i64>(2)? != 0)))
            .map_err(|e| e.to_string())?;
        rows.collect::<Result<Vec<_>, _>>().map_err(|e| e.to_string())
    }

    /// `(stage, passed)` rows for a job, oldest first.
    pub fn list_verifications(&self, job_id: &str) -> Result<Vec<(String, bool)>, String> {
        let guard = self.conn.lock().map_err(|_| "db mutex poisoned".to_string())?;
        let mut st = guard
            .prepare("SELECT stage, passed FROM gate_verifications WHERE job_id = ?1 ORDER BY id")
            .map_err(|e| e.to_string())?;
        let rows = st
            .query_map(params![job_id], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)? != 0)))
            .map_err(|e| e.to_string())?;
        rows.collect::<Result<Vec<_>, _>>().map_err(|e| e.to_string())
    }

    pub fn append_job_event(
        &self,
        job_id: &str,
        seq: u64,
        event_type: &str,
        payload_json: &str,
    ) -> Result<(), String> {
        let now = now_unix_ms();
        let guard = self.conn.lock().map_err(|_| "db mutex poisoned".to_string())?;
        guard
            .execute(
                "INSERT OR REPLACE INTO job_events (job_id, seq, event_type, payload_json, created_at)
                 VALUES (?1, ?2, ?3, ?4, ?5)",
                params![job_id, seq as i64, event_type, payload_json, now],
            )
            .map_err(|e| format!("append_job_event failed: {e}"))?;
        guard
            .execute(
                "UPDATE jobs SET last_event_id = MAX(last_event_id, ?2), updated_at = ?3 WHERE job_id = ?1",
                params![job_id, seq as i64, now],
            )
            .map_err(|e| format!("update job last_event_id failed: {e}"))?;
        Ok(())
    }

    pub fn finish_job(
        &self,
        job_id: &str,
        status: &str,
        result_json: Option<&str>,
        error: Option<&str>,
    ) -> Result<(), String> {
        let now = now_unix_ms();
        let guard = self.conn.lock().map_err(|_| "db mutex poisoned".to_string())?;
        guard
            .execute(
                "UPDATE jobs SET status = ?2, result_json = ?3, error = ?4, updated_at = ?5 WHERE job_id = ?1",
                params![job_id, status, result_json, error, now],
            )
            .map_err(|e| format!("finish_job failed: {e}"))?;
        Ok(())
    }

    pub fn get_job(&self, job_id: &str) -> Result<Option<JobRecord>, String> {
        let guard = self.conn.lock().map_err(|_| "db mutex poisoned".to_string())?;
        guard
            .query_row(
                "SELECT job_id, kind, thread_id, prompt, status, last_event_id, result_json, error, created_at, updated_at
                 FROM jobs WHERE job_id = ?1",
                params![job_id],
                |row| {
                    Ok(JobRecord {
                        job_id: row.get(0)?,
                        kind: row.get(1)?,
                        thread_id: row.get(2)?,
                        prompt: row.get(3)?,
                        status: row.get(4)?,
                        last_event_id: row.get::<_, i64>(5)? as u64,
                        result_json: row.get(6)?,
                        error: row.get(7)?,
                        created_at: row.get(8)?,
                        updated_at: row.get(9)?,
                    })
                },
            )
            .optional()
            .map_err(|e| format!("get_job failed: {e}"))
    }

    pub fn list_job_events_after(
        &self,
        job_id: &str,
        after_seq: u64,
    ) -> Result<Vec<StoredJobEvent>, String> {
        let guard = self.conn.lock().map_err(|_| "db mutex poisoned".to_string())?;
        let mut stmt = guard
            .prepare(
                "SELECT job_id, seq, event_type, payload_json, created_at
                 FROM job_events
                 WHERE job_id = ?1 AND seq > ?2
                 ORDER BY seq ASC",
            )
            .map_err(|e| format!("prepare list_job_events_after failed: {e}"))?;
        let rows = stmt
            .query_map(params![job_id, after_seq as i64], |row| {
                Ok(StoredJobEvent {
                    job_id: row.get(0)?,
                    seq: row.get::<_, i64>(1)? as u64,
                    event_type: row.get(2)?,
                    payload_json: row.get(3)?,
                    created_at: row.get(4)?,
                })
            })
            .map_err(|e| format!("query list_job_events_after failed: {e}"))?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r.map_err(|e| format!("event decode failed: {e}"))?);
        }
        Ok(out)
    }

    pub fn stats(&self) -> DbStats {
        let guard = match self.conn.lock() {
            Ok(g) => g,
            Err(_) => {
                return DbStats {
                    path: self.path.clone(),
                    journal_mode: "unknown".to_string(),
                    threads: 0,
                    messages: 0,
                    jobs: 0,
                    job_events: 0,
                }
            }
        };
        let jm = guard
            .query_row("PRAGMA journal_mode;", [], |r| r.get::<_, String>(0))
            .unwrap_or_else(|_| "unknown".to_string())
            .to_lowercase();
        let count = |table: &str| -> i64 {
            let sql = format!("SELECT COUNT(*) FROM {table}");
            guard.query_row(&sql, [], |r| r.get::<_, i64>(0)).unwrap_or(0)
        };
        DbStats {
            path: self.path.clone(),
            journal_mode: jm,
            threads: count("threads"),
            messages: count("messages"),
            jobs: count("jobs"),
            job_events: count("job_events"),
        }
    }
}
