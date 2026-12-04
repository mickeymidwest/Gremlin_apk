use crate::compactor::{
    inspect_plan, stream_chat_with_stall_guard, validate_plan_complete, ContextCompactor,
    ToolCircuitBreaker, PLAN_REL_PATH,
};
use crate::diagnostics::run_post_edit_diagnostics;
use crate::llm::{ChatCompletionRequest, ChatMessage, LlamaClient};
use crate::sandbox::{
    canonicalize_worktree_root, create_worktree, git_diff_summary, git_tree_state_hash, hash_file,
    resolve_jailed_path, rollback_worktree, run_bash, truncate_output, verify_lock,
};
use crate::shutdown::{ProcessGuard, ShutdownSignal};
use crate::sse::JobBroker;
use crate::tools::{
    builder_tool_definitions, core_tool_definitions, execute_core_tool, scout_tool_definitions,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};

const MAX_VERIFIER_TURNS: usize = 6;
const MAX_SCOUT_TURNS: usize = 4;
const DEFAULT_MAX_BUILDER_TURNS: usize = 24;

#[derive(Clone, Debug)]
pub struct HiveRunConfig {
    pub repo_root: PathBuf,
    pub model: String,
    pub context_window_tokens: usize,
    pub max_builder_turns: usize,
    pub gate_timeout_secs: u64,
    pub custom_test_cmd: Option<String>,
    pub regression_cmd: Option<String>,
}

impl Default for HiveRunConfig {
    fn default() -> Self {
        Self {
            repo_root: PathBuf::from("."),
            model: "gemma4-26b-a4b".to_string(),
            context_window_tokens: 16_384,
            max_builder_turns: DEFAULT_MAX_BUILDER_TURNS,
            gate_timeout_secs: 90,
            custom_test_cmd: None,
            regression_cmd: None,
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct FinishGateReport {
    pub passed: bool,
    pub failed_stage: Option<String>,
    pub reason: String,
    pub gate1_output: String,
    pub gate2_output: String,
    pub gate3_output: String,
}

fn emit_stage(broker: &JobBroker, job_id: &str, stage: &str, detail: impl Into<String>, extra: Value) {
    let mut payload = if extra.is_object() { extra } else { json!({}) };
    if let Some(obj) = payload.as_object_mut() {
        obj.insert("stage".to_string(), json!(stage));
        obj.insert("detail".to_string(), json!(detail.into()));
    }
    let _ = broker.emit(job_id, "activity", payload);
}

fn infer_default_test_command(worktree_root: &Path, locked_files: &BTreeMap<String, String>) -> String {
    let py_tests: Vec<&String> = locked_files
        .keys()
        .filter(|p| p.ends_with(".py"))
        .collect();
    if !py_tests.is_empty() {
        let joined = py_tests
            .iter()
            .map(|s| format!("'{}'", s.replace('\'', "'\"'\"'")))
            .collect::<Vec<_>>()
            .join(" ");
        if worktree_root.join("venv/bin/pytest").is_file() {
            return format!("venv/bin/pytest -q --tb=short {joined}");
        }
        return format!("python3 -m pytest -q --tb=short {joined} || python3 -m unittest {joined}");
    }
    if locked_files.keys().any(|p| p.ends_with(".rs")) || worktree_root.join("Cargo.toml").is_file()
    {
        return "cargo test --offline".to_string();
    }
    if locked_files.keys().any(|p| p.ends_with(".go")) || worktree_root.join("go.mod").is_file() {
        return "go test ./...".to_string();
    }
    "true".to_string()
}

/// Stage 5 Fast-Fail Funnel:
/// 1. Verify `.magic/PLAN.md` exists and has 0 unchecked `- [ ]` items.
/// 2. Verify every locked Verifier test SHA-256 hash is intact (`sandbox::verify_lock`).
/// 3. `GATE_1`: Run static/syntax diagnostics on all modified files.
/// 4. `GATE_2`: Run the locked Verifier acceptance test command.
/// 5. `GATE_3`: Run optional regression command + final lock hash re-check.
pub async fn validate_finish_gates(
    worktree_root: &Path,
    locked_hashes: &BTreeMap<String, String>,
    modified_files: &BTreeSet<String>,
    test_cmd: &str,
    regression_cmd: Option<&str>,
    timeout_secs: u64,
    broker_ctx: Option<(&JobBroker, &str)>,
    proc_guard: Option<&ProcessGuard>,
    shutdown: Option<&ShutdownSignal>,
) -> FinishGateReport {
    let canon_root = match canonicalize_worktree_root(worktree_root) {
        Ok(r) => r,
        Err(e) => {
            return FinishGateReport {
                passed: false,
                failed_stage: Some("PLAN".to_string()),
                reason: e,
                gate1_output: String::new(),
                gate2_output: String::new(),
                gate3_output: String::new(),
            };
        }
    };

    // Explicit state machine: PLAN -> LOCK_VERIFY -> DIFF -> GATE_1 -> GATE_2 -> GATE_3.
    let mut progress = crate::gates::FinishProgress::new();
    macro_rules! advance {
        ($stage:expr) => {
            if let Err(e) = progress.pass($stage) {
                return FinishGateReport {
                    passed: false,
                    failed_stage: Some("STATE".to_string()),
                    reason: e,
                    gate1_output: String::new(),
                    gate2_output: String::new(),
                    gate3_output: String::new(),
                };
            }
        };
    }

    // Check 1: `.magic/PLAN.md` checklist must have zero open `- [ ]` items
    if let Err(plan_err) = validate_plan_complete(&canon_root) {
        if let Some((broker, job_id)) = broker_ctx {
            emit_stage(
                broker,
                job_id,
                "FINISH_REJECTED",
                &plan_err,
                json!({ "reason": "plan_incomplete" }),
            );
        }
        return FinishGateReport {
            passed: false,
            failed_stage: Some("PLAN".to_string()),
            reason: plan_err,
            gate1_output: String::new(),
            gate2_output: String::new(),
            gate3_output: String::new(),
        };
    }

    advance!(crate::gates::FinishStage::Plan);

    // Check 2: Locked Verifier test SHA-256 integrity
    for (rel_path, expected_sha) in locked_hashes {
        let target = match resolve_jailed_path(&canon_root, rel_path, false) {
            Ok((p, _)) => p,
            Err(e) => {
                let msg = format!("locked Verifier test '{rel_path}' missing or invalid: {e}");
                if let Some((broker, job_id)) = broker_ctx {
                    emit_stage(
                        broker,
                        job_id,
                        "FINISH_REJECTED",
                        &msg,
                        json!({ "reason": "locked_test_missing", "file": rel_path }),
                    );
                }
                return FinishGateReport {
                    passed: false,
                    failed_stage: Some("LOCK_VERIFY".to_string()),
                    reason: msg,
                    gate1_output: String::new(),
                    gate2_output: String::new(),
                    gate3_output: String::new(),
                };
            }
        };
        if let Err(lock_err) = verify_lock(&target, expected_sha) {
            if let Some((broker, job_id)) = broker_ctx {
                emit_stage(
                    broker,
                    job_id,
                    "FINISH_REJECTED",
                    &lock_err,
                    json!({ "reason": "locked_test_tampered", "file": rel_path }),
                );
            }
            return FinishGateReport {
                passed: false,
                failed_stage: Some("LOCK_VERIFY".to_string()),
                reason: lock_err,
                gate1_output: String::new(),
                gate2_output: String::new(),
                gate3_output: String::new(),
            };
        }
    }

    advance!(crate::gates::FinishStage::Lock);

    // Check 2b: DIFF — the build must change real implementation files, not
    // only tests / `.magic/` (a no-op "finish" can never pass).
    match crate::gates::implementation_changes(&canon_root, locked_hashes) {
        Ok(files) if files.is_empty() => {
            let msg = "DIFF: no implementation changes outside tests and `.magic/` -- write the actual code before calling `finish_task`".to_string();
            if let Some((broker, job_id)) = broker_ctx {
                emit_stage(broker, job_id, "FINISH_REJECTED", &msg, json!({ "reason": "empty_implementation_diff" }));
            }
            return FinishGateReport {
                passed: false,
                failed_stage: Some("DIFF".to_string()),
                reason: msg,
                gate1_output: String::new(),
                gate2_output: String::new(),
                gate3_output: String::new(),
            };
        }
        Ok(_) => {}
        Err(e) => {
            let msg = format!("DIFF: cannot inspect worktree changes ({e})");
            return FinishGateReport {
                passed: false,
                failed_stage: Some("DIFF".to_string()),
                reason: msg,
                gate1_output: String::new(),
                gate2_output: String::new(),
                gate3_output: String::new(),
            };
        }
    }
    advance!(crate::gates::FinishStage::Diff);

    // Check 3: GATE 1 — Fast post-edit static diagnostics across modified files
    if let Some((broker, job_id)) = broker_ctx {
        emit_stage(
            broker,
            job_id,
            "GATE_1",
            "Running static syntax and type diagnostics on modified files",
            json!({ "files": modified_files }),
        );
    }
    let mut gate1_diags = Vec::new();
    for rel in modified_files {
        if rel == PLAN_REL_PATH {
            continue;
        }
        let d = run_post_edit_diagnostics(&canon_root, rel, proc_guard, shutdown).await;
        if !d.trim().is_empty() {
            gate1_diags.push(d.trim().to_string());
        }
        if crate::gates::is_theme_file(rel) && canon_root.join(rel).is_file() {
            if let Err(e) = crate::gates::verify_theme_file(&canon_root, rel).await {
                gate1_diags.push(format!("theme verification failed: {e}"));
            }
        }
    }
    let gate1_out = gate1_diags.join("\n");
    if !gate1_out.is_empty() {
        let msg = format!("GATE_1 static diagnostics failed:\n{gate1_out}");
        if let Some((broker, job_id)) = broker_ctx {
            emit_stage(
                broker,
                job_id,
                "FINISH_REJECTED",
                "Gate 1 static diagnostics failed",
                json!({ "gate": "GATE_1", "diagnostics": gate1_out }),
            );
        }
        return FinishGateReport {
            passed: false,
            failed_stage: Some("GATE_1".to_string()),
            reason: msg,
            gate1_output: gate1_out,
            gate2_output: String::new(),
            gate3_output: String::new(),
        };
    }

    advance!(crate::gates::FinishStage::Gate1);

    // Check 4: GATE 2 — Locked Verifier acceptance test execution
    if let Some((broker, job_id)) = broker_ctx {
        emit_stage(
            broker,
            job_id,
            "GATE_2",
            format!("Running locked Verifier acceptance suite: {test_cmd}"),
            json!({ "command": test_cmd }),
        );
    }
    let gate2_out = if !test_cmd.trim().is_empty() {
        match run_bash(&canon_root, test_cmd, timeout_secs, proc_guard, shutdown).await {
            Ok(res) => {
                let combined = format!("{}\n{}", res.stdout.trim(), res.stderr.trim())
                    .trim()
                    .to_string();
                if res.timed_out || res.exit_code != 0 {
                    let msg = format!(
                        "GATE_2 Verifier tests failed (exit={}, timed_out={}):\n{}",
                        res.exit_code,
                        res.timed_out,
                        truncate_output(&combined, 4_000)
                    );
                    if let Some((broker, job_id)) = broker_ctx {
                        emit_stage(
                            broker,
                            job_id,
                            "FINISH_REJECTED",
                            "Gate 2 locked Verifier tests failed",
                            json!({ "gate": "GATE_2", "exit_code": res.exit_code }),
                        );
                    }
                    return FinishGateReport {
                        passed: false,
                        failed_stage: Some("GATE_2".to_string()),
                        reason: msg,
                        gate1_output: String::new(),
                        gate2_output: combined,
                        gate3_output: String::new(),
                    };
                }
                combined
            }
            Err(e) => {
                return FinishGateReport {
                    passed: false,
                    failed_stage: Some("GATE_2".to_string()),
                    reason: format!("GATE_2 execution error: {e}"),
                    gate1_output: String::new(),
                    gate2_output: e,
                    gate3_output: String::new(),
                };
            }
        }
    } else {
        String::new()
    };

    advance!(crate::gates::FinishStage::Gate2);

    // Check 5: GATE 3 — Regression suite (if configured) + final SHA-256 lock re-verification
    if let Some((broker, job_id)) = broker_ctx {
        emit_stage(
            broker,
            job_id,
            "GATE_3",
            "Running Gate 3 regression & lock integrity verification",
            json!({}),
        );
    }
    let mut gate3_out = String::new();
    if let Some(reg_cmd) = regression_cmd {
        if !reg_cmd.trim().is_empty() {
            match run_bash(&canon_root, reg_cmd, timeout_secs, proc_guard, shutdown).await {
                Ok(res) => {
                    gate3_out = format!("{}\n{}", res.stdout.trim(), res.stderr.trim())
                        .trim()
                        .to_string();
                    if res.timed_out || res.exit_code != 0 {
                        let msg = format!(
                            "GATE_3 regression suite failed (exit={}, timed_out={}):\n{}",
                            res.exit_code,
                            res.timed_out,
                            truncate_output(&gate3_out, 4_000)
                        );
                        if let Some((broker, job_id)) = broker_ctx {
                            emit_stage(
                                broker,
                                job_id,
                                "FINISH_REJECTED",
                                "Gate 3 regression suite failed",
                                json!({ "gate": "GATE_3", "exit_code": res.exit_code }),
                            );
                        }
                        return FinishGateReport {
                            passed: false,
                            failed_stage: Some("GATE_3".to_string()),
                            reason: msg,
                            gate1_output: String::new(),
                            gate2_output: gate2_out,
                            gate3_output: gate3_out,
                        };
                    }
                }
                Err(e) => {
                    return FinishGateReport {
                        passed: false,
                        failed_stage: Some("GATE_3".to_string()),
                        reason: format!("GATE_3 execution error: {e}"),
                        gate1_output: String::new(),
                        gate2_output: gate2_out,
                        gate3_output: e,
                    };
                }
            }
        }
    }

    // Re-check locked test hashes after Gate 2 & Gate 3 to catch any test-time self-mutation
    for (rel_path, expected_sha) in locked_hashes {
        if let Ok((target, _)) = resolve_jailed_path(&canon_root, rel_path, false) {
            if let Err(lock_err) = verify_lock(&target, expected_sha) {
                if let Some((broker, job_id)) = broker_ctx {
                    emit_stage(
                        broker,
                        job_id,
                        "FINISH_REJECTED",
                        &lock_err,
                        json!({ "gate": "GATE_3", "reason": "post_gate_lock_mismatch" }),
                    );
                }
                return FinishGateReport {
                    passed: false,
                    failed_stage: Some("GATE_3".to_string()),
                    reason: lock_err,
                    gate1_output: String::new(),
                    gate2_output: gate2_out,
                    gate3_output: gate3_out,
                };
            }
        }
    }

    advance!(crate::gates::FinishStage::Gate3);
    if !progress.passed_all() {
        return FinishGateReport {
            passed: false,
            failed_stage: Some("STATE".to_string()),
            reason: format!("finish gate incomplete: passed {:?}", progress.passed_labels()),
            gate1_output: gate1_out,
            gate2_output: gate2_out,
            gate3_output: gate3_out,
        };
    }

    FinishGateReport {
        passed: true,
        failed_stage: None,
        reason: format!("All Hive gates ({}) passed.", progress.passed_labels().join(", ")),
        gate1_output: gate1_out,
        gate2_output: gate2_out,
        gate3_output: gate3_out,
    }
}

/// Run the read-only `spawn_scout(task)` child ReAct loop capped at 4 turns.
async fn run_read_only_scout(
    worktree_root: &Path,
    task: &str,
    llm: &LlamaClient,
    model: &str,
    broker: &JobBroker,
    job_id: &str,
    proc_guard: &ProcessGuard,
    shutdown: &ShutdownSignal,
) -> String {
    emit_stage(
        broker,
        job_id,
        "SCOUT",
        format!("Running read-only scout (max {MAX_SCOUT_TURNS} turns): {task}"),
        json!({ "task": task }),
    );

    let tools = scout_tool_definitions();
    let empty_locks = BTreeMap::new();
    let mut msgs = vec![
        ChatMessage::system(
            "You are a fast read-only codebase scout. Use `read`, `ls`, `glob`, and `grep` to answer the task concisely with exact file paths and line numbers.",
        ),
        ChatMessage::user(task.to_string()),
    ];

    for _turn in 0..MAX_SCOUT_TURNS {
        if shutdown.is_triggered() {
            return "Scout aborted due to daemon shutdown.".to_string();
        }
        let req = ChatCompletionRequest {
            model: model.to_string(),
            messages: msgs.clone(),
            stream: true,
            tools: Some(tools.clone()),
            tool_choice: None,
            temperature: Some(0.2),
            max_tokens: Some(1024),
        };
        let Ok((turn_res, _, _)) = stream_chat_with_stall_guard(llm, req, None).await else {
            break;
        };
        if turn_res.tool_calls.is_empty() {
            return truncate_output(&turn_res.content.unwrap_or_default(), 3_000);
        }
        msgs.push(turn_res.to_assistant_message());
        for tc in turn_res.tool_calls {
            let name = tc.function.name.clone();
            let args = tc.parsed_arguments();
            let res = if matches!(name.as_str(), "read" | "ls" | "glob" | "grep") {
                execute_core_tool(
                    worktree_root,
                    &name,
                    &args,
                    &empty_locks,
                    Some(proc_guard),
                    Some(shutdown),
                )
                .await
                .output
            } else {
                format!("ERROR: tool '{name}' is not allowed in read-only scout")
            };
            msgs.push(ChatMessage::tool_result(tc.id, name, truncate_output(&res, 2_500)));
        }
    }

    // Final synthesis turn without tools if cap reached
    let final_req = ChatCompletionRequest {
        model: model.to_string(),
        messages: msgs,
        stream: true,
        tools: None,
        tool_choice: None,
        temperature: Some(0.2),
        max_tokens: Some(1024),
    };
    match stream_chat_with_stall_guard(llm, final_req, None).await {
        Ok((res, _, _)) => truncate_output(&res.content.unwrap_or_default(), 3_000),
        Err(e) => format!("Scout failed: {e}"),
    }
}

/// Stage 2 Verifier: generate spec-only acceptance test(s) and lock their SHA-256 hashes.
async fn run_verifier_stage(
    worktree_root: &Path,
    spec: &str,
    llm: &LlamaClient,
    model: &str,
    proc_guard: &ProcessGuard,
    shutdown: &ShutdownSignal,
) -> Result<(BTreeMap<String, String>, Option<String>), String> {
    let verifier_tools: Vec<_> = core_tool_definitions()
        .into_iter()
        .filter(|t| matches!(t.function.name.as_str(), "read" | "ls" | "glob" | "grep" | "write"))
        .collect();
    let empty_locks = BTreeMap::new();
    let mut written_files: BTreeSet<String> = BTreeSet::new();

    let mut msgs = vec![
        ChatMessage::system(
            "You are the adversarial Hive VERIFIER. Inspect the baseline repository using `ls`/`glob`/`read`, \
             then write a clean, focused acceptance test file via `write` that tests ONLY the requested specification. \
             Do NOT implement the feature itself. When finished writing the test file, reply with `TEST_CMD: <shell command to run the test>`.",
        ),
        ChatMessage::user(format!("Specification:\n{spec}")),
    ];

    let mut extracted_cmd: Option<String> = None;

    for _ in 0..MAX_VERIFIER_TURNS {
        if shutdown.is_triggered() {
            return Err("daemon shutting down during VERIFIER".to_string());
        }
        let req = ChatCompletionRequest {
            model: model.to_string(),
            messages: msgs.clone(),
            stream: true,
            tools: Some(verifier_tools.clone()),
            tool_choice: None,
            temperature: Some(0.2),
            max_tokens: Some(2048),
        };
        let (turn_res, _, _) = stream_chat_with_stall_guard(llm, req, None).await?;
        if let Some(ref text) = turn_res.content {
            for line in text.lines() {
                if let Some(cmd) = line.trim().strip_prefix("TEST_CMD:") {
                    let clean = cmd.trim().trim_matches('`').to_string();
                    if !clean.is_empty() {
                        extracted_cmd = Some(clean);
                    }
                }
            }
        }
        if turn_res.tool_calls.is_empty() {
            break;
        }
        msgs.push(turn_res.to_assistant_message());
        for tc in turn_res.tool_calls {
            let name = tc.function.name.clone();
            let args = tc.parsed_arguments();
            let res = execute_core_tool(
                worktree_root,
                &name,
                &args,
                &empty_locks,
                Some(proc_guard),
                Some(shutdown),
            )
            .await;
            if let Some(rel) = res.modified_file {
                written_files.insert(rel);
            }
            msgs.push(ChatMessage::tool_result(tc.id, name, res.output));
        }
    }

    let mut locked_hashes = BTreeMap::new();
    for rel in written_files {
        // Lock only test files; implementation stubs the Verifier wrote must stay editable by the Builder.
        let norm = rel.replace('\\', "/");
        let fname = norm.rsplit('/').next().unwrap_or("");
        let is_test = norm.starts_with("tests/")
            || norm.contains("/tests/")
            || (fname.starts_with("test_") && fname.ends_with(".py"))
            || fname.ends_with("_test.py")
            || fname == "conftest.py";
        if !is_test {
            continue;
        }
        if let Ok((abs_p, clean_rel)) = resolve_jailed_path(worktree_root, &rel, false) {
            if let Ok(sha) = hash_file(&abs_p) {
                locked_hashes.insert(clean_rel, sha);
            }
        }
    }
    Ok((locked_hashes, extracted_cmd))
}

/// Spawn and run the full 5-stage Hive Engine asynchronously for a `job_id`, streaming all
/// stage events (`WORKTREE`, `VERIFIER`, `RED`, `BUILDER`, `PLAN_UPDATE`, `COMPACT`,
/// `CIRCUIT_BREAKER`, `SCOUT`, `GATE_1`, `GATE_2`, `GATE_3`, `FINISH_REJECTED`, `PASS`, `ROLLBACK`)
/// through `JobBroker`.
pub fn spawn_hive_job(
    job_id: String,
    thread_id: String,
    spec: String,
    cfg: HiveRunConfig,
    llm: LlamaClient,
    broker: JobBroker,
    proc_guard: ProcessGuard,
    shutdown: ShutdownSignal,
) {
    tokio::spawn(async move {
        let outcome = run_hive_pipeline(
            &job_id,
            &spec,
            &cfg,
            &llm,
            &broker,
            &proc_guard,
            &shutdown,
        )
        .await;

        match outcome {
            Ok((wt_path, branch, summary, locked)) => {
                let _ = broker.emit(
                    &job_id,
                    "done",
                    json!({
                        "ok": true,
                        "action": "hive_build",
                        "action_ok": true,
                        "answer": summary,
                        "worktree_path": wt_path,
                        "branch": branch,
                        "locked_tests": locked,
                        "head": cfg.model,
                        "source": cfg.model,
                        "thread": thread_id,
                    }),
                );
            }
            Err(err_msg) => {
                let _ = broker.emit(
                    &job_id,
                    "done",
                    json!({
                        "ok": false,
                        "action": "hive_build",
                        "action_ok": false,
                        "answer": format!("Hive build rolled back: {err_msg}"),
                        "error": err_msg,
                        "head": cfg.model,
                        "source": cfg.model,
                        "thread": thread_id,
                    }),
                );
            }
        }
    });
}

pub async fn run_hive_pipeline(
    job_id: &str,
    spec: &str,
    cfg: &HiveRunConfig,
    llm: &LlamaClient,
    broker: &JobBroker,
    proc_guard: &ProcessGuard,
    shutdown: &ShutdownSignal,
) -> Result<(String, String, String, BTreeMap<String, String>), String> {
    // -----------------------------------------------------------------------
    // Stage 1: WORKTREE
    // -----------------------------------------------------------------------
    let wt = create_worktree(&cfg.repo_root, job_id, Some(proc_guard)).await?;
    let wt_root = wt.worktree_path.clone();
    emit_stage(
        broker,
        job_id,
        "WORKTREE",
        format!(
            "Created isolated git worktree at {} ({})",
            wt_root.display(),
            wt.branch_name
        ),
        json!({
            "worktree_path": wt_root.to_string_lossy(),
            "branch": wt.branch_name,
        }),
    );

    let pipeline_res: Result<String, String> = async {
        // -------------------------------------------------------------------
        // Stage 2: VERIFIER
        // -------------------------------------------------------------------
        emit_stage(
            broker,
            job_id,
            "VERIFIER",
            "Generating spec-only acceptance tests and locking SHA-256 hashes",
            json!({}),
        );
        let (locked_hashes, verifier_cmd) =
            run_verifier_stage(&wt_root, spec, llm, &cfg.model, proc_guard, shutdown).await?;

        let test_cmd = cfg
            .custom_test_cmd
            .clone()
            .or(verifier_cmd)
            .unwrap_or_else(|| infer_default_test_command(&wt_root, &locked_hashes));

        emit_stage(
            broker,
            job_id,
            "VERIFIER",
            format!("Locked {} acceptance test file(s)", locked_hashes.len()),
            json!({
                "locked_hashes": locked_hashes,
                "test_command": test_cmd,
            }),
        );

        // -------------------------------------------------------------------
        // Stage 3: RED (confirm locked acceptance tests fail against baseline)
        // -------------------------------------------------------------------
        let mut red_summary = String::new();
        if !locked_hashes.is_empty() && test_cmd != "true" {
            let red_out = run_bash(
                &wt_root,
                &test_cmd,
                cfg.gate_timeout_secs,
                Some(proc_guard),
                Some(shutdown),
            )
            .await?;
            red_summary = truncate_output(
                &format!(
                    "Baseline RED exit={}:\n{}\n{}",
                    red_out.exit_code,
                    red_out.stdout.trim(),
                    red_out.stderr.trim()
                ),
                2_500,
            );
            emit_stage(
                broker,
                job_id,
                "RED",
                format!(
                    "Baseline acceptance run completed (exit_code={})",
                    red_out.exit_code
                ),
                json!({
                    "exit_code": red_out.exit_code,
                    "confirmed_red": red_out.exit_code != 0,
                }),
            );
        } else {
            emit_stage(
                broker,
                job_id,
                "RED",
                "Skipped baseline RED run (no standalone pre-implementation test command)",
                json!({ "confirmed_red": false }),
            );
        }

        // -------------------------------------------------------------------
        // Stage 4: BUILDER (ReAct loop + PLAN.md + Compactor + CircuitBreaker + Scout)
        // -------------------------------------------------------------------
        emit_stage(
            broker,
            job_id,
            "BUILDER",
            "Starting Builder ReAct loop with OpenCode tools and reasoning controls",
            json!({ "max_turns": cfg.max_builder_turns }),
        );

        let builder_rules = "You are the Hive BUILDER agent.\n\
            Rules:\n\
            1. First create `.magic/PLAN.md` using `write` with a concise `- [ ]` checklist of steps.\n\
            2. Use `read`, `edit`, `write`, `ls`, `glob`, `grep`, `bash`, and `spawn_scout` to implement the spec.\n\
            3. Never modify locked Verifier test files.\n\
            4. Fix any `<diagnostics>` errors immediately.\n\
            5. Update `.magic/PLAN.md` items to `- [x]` as each step completes, run tests via `bash`, and only then call `finish_task(summary)`.";
        let lessons = crate::gates::load_stack_lessons(std::path::Path::new("."), spec, Some(&wt_root));
        let builder_sys = if lessons.is_empty() {
            builder_rules.to_string()
        } else {
            emit_stage(broker, job_id, "LESSONS", "Injected stack lessons into the Builder prompt", json!({ "chars": lessons.len() }));
            format!("{builder_rules}\n\n## Stack lessons (follow these)\n{lessons}")
        };

        let locked_list: Vec<String> = locked_hashes.keys().cloned().collect();
        let initial_user = format!(
            "## Task Specification\n{spec}\n\n\
             ## Locked Verifier Tests (read-only)\n{:?}\nTest Command: `{test_cmd}`\n\n\
             ## Baseline RED Failure Output\n{red_summary}",
            locked_list
        );

        let tools = builder_tool_definitions();
        let compactor = ContextCompactor::new(cfg.context_window_tokens);
        let mut breaker = ToolCircuitBreaker::new();
        let mut modified_files: BTreeSet<String> = BTreeSet::new();
        let mut last_reject_signature: Option<String> = None;
        let mut messages = vec![
            ChatMessage::system(builder_sys.clone()),
            ChatMessage::user(initial_user),
        ];

        for turn in 0..cfg.max_builder_turns {
            if shutdown.is_triggered() {
                return Err("daemon shutting down during BUILDER".to_string());
            }

            if compactor.should_compact(turn, &messages) {
                let plan_st = inspect_plan(&wt_root);
                let diff_txt = git_diff_summary(&wt_root, 5_000).await;
                let before_len = messages.len();
                messages = compactor.compact(
                    &builder_sys,
                    spec,
                    &red_summary,
                    &plan_st.raw_content,
                    &diff_txt,
                    &modified_files.iter().cloned().collect::<Vec<String>>(),
                    &messages,
                );
                emit_stage(
                    broker,
                    job_id,
                    "COMPACT",
                    format!(
                        "Compacted Builder history at turn {turn} ({before_len} -> {} messages)",
                        messages.len()
                    ),
                    json!({ "turn": turn, "messages_after": messages.len() }),
                );
            }

            let (delta_tx, mut delta_rx) = tokio::sync::mpsc::unbounded_channel();
            let broker_delta = broker.clone();
            let job_delta = job_id.to_string();
            let forward_handle = tokio::spawn(async move {
                while let Some(ev) = delta_rx.recv().await {
                    if let crate::llm::LlmStreamEvent::TextDelta(t) = ev {
                        let _ = broker_delta.emit(&job_delta, "delta", json!({ "text": t }));
                    }
                }
            });

            let req = ChatCompletionRequest {
                model: cfg.model.clone(),
                messages: messages.clone(),
                stream: true,
                tools: Some(tools.clone()),
                tool_choice: None,
                temperature: Some(0.3),
                max_tokens: Some(2048),
            };

            let (turn_res, retried_stall, used_temp) =
                stream_chat_with_stall_guard(llm, req, Some(delta_tx)).await?;
            let _ = forward_handle.await;

            if retried_stall {
                emit_stage(
                    broker,
                    job_id,
                    "BUILDER",
                    format!("Recovered from n-gram stall by bumping temperature to {used_temp:.2}"),
                    json!({ "stall_recovered": true, "temperature": used_temp }),
                );
            }

            messages.push(turn_res.to_assistant_message());

            if turn_res.tool_calls.is_empty() {
                emit_stage(
                    broker,
                    job_id,
                    "BUILDER_TURN",
                    format!(
                        "Turn {turn}: no tool call parsed; content head: {}",
                        truncate_output(&turn_res.content.clone().unwrap_or_default(), 300)
                    ),
                    json!({ "turn": turn, "tool_calls": 0 }),
                );
                messages.push(ChatMessage::user(
                    "Continue working with tools and call `finish_task(summary)` once `.magic/PLAN.md` is complete and tests pass.",
                ));
                continue;
            }

            let mut batch_tripped = false;
            for tc in turn_res.tool_calls {
                let tname = tc.function.name.clone();
                let targs = tc.parsed_arguments();
                if batch_tripped {
                    // Circuit breaker already tripped in this batch: skip the rest, but still answer
                    // every tool_call_id so the assistant/tool message invariants stay intact.
                    messages.push(ChatMessage::tool_result(
                        tc.id,
                        tname,
                        "SKIPPED: an earlier call in this batch tripped the circuit breaker. Emit ONE different tool call.".to_string(),
                    ));
                    continue;
                }
                emit_stage(
                    broker,
                    job_id,
                    "BUILDER_TURN",
                    format!(
                        "Turn {turn}: {tname} {}",
                        truncate_output(&targs.get("path").and_then(|v| v.as_str()).unwrap_or("").to_string(), 120)
                    ),
                    json!({ "turn": turn, "tool": tname }),
                );

                if tname == "finish_task" {
                    let summary = targs
                        .get("summary")
                        .and_then(|v| v.as_str())
                        .unwrap_or("Completed Hive build.")
                        .to_string();

                    let gate_report = validate_finish_gates(
                        &wt_root,
                        &locked_hashes,
                        &modified_files,
                        &test_cmd,
                        cfg.regression_cmd.as_deref(),
                        cfg.gate_timeout_secs,
                        Some((broker, job_id)),
                        Some(proc_guard),
                        Some(shutdown),
                    )
                    .await;

                    let stage = gate_report.failed_stage.clone().unwrap_or_else(|| "PASS".to_string());
                    let signature = crate::gates::error_signature(&gate_report.reason);
                    let detail: String = gate_report.reason.chars().take(2000).collect();
                    let _ = broker.db().record_verification(job_id, &stage, gate_report.passed, &signature, &detail);
                    if gate_report.passed {
                        return Ok(summary);
                    }
                    let repeat = last_reject_signature.as_deref() == Some(signature.as_str());
                    last_reject_signature = Some(signature.clone());

                    messages.push(ChatMessage::tool_result(
                        tc.id,
                        tname,
                        format!(
                            "FINISH_REJECTED ({stage}):\n{}\n{}Fix the issue and retry `finish_task` only when resolved.",
                            gate_report.reason,
                            if repeat {
                                "This is the SAME failure as your previous attempt -- change your approach instead of repeating it.\n"
                            } else {
                                ""
                            }
                        ),
                    ));
                    continue;
                }

                if tname == "spawn_scout" {
                    let scout_task = targs
                        .get("task")
                        .and_then(|v| v.as_str())
                        .unwrap_or("Summarize repository layout");
                    let report = run_read_only_scout(
                        &wt_root,
                        scout_task,
                        llm,
                        &cfg.model,
                        broker,
                        job_id,
                        proc_guard,
                        shutdown,
                    )
                    .await;
                    messages.push(ChatMessage::tool_result(tc.id, tname, report));
                    continue;
                }

                // Circuit breaker check before executing core tool
                let tree_hash = git_tree_state_hash(&wt_root).await;
                if let Err(cb_warn) = breaker.check_and_record(&tname, &targs, &tree_hash) {
                    emit_stage(
                        broker,
                        job_id,
                        "CIRCUIT_BREAKER",
                        &cb_warn,
                        json!({ "tool": tname }),
                    );
                    messages.push(ChatMessage::tool_result(tc.id, tname, cb_warn));
                    batch_tripped = true;
                    continue;
                }

                let exec_res = execute_core_tool(
                    &wt_root,
                    &tname,
                    &targs,
                    &locked_hashes,
                    Some(proc_guard),
                    Some(shutdown),
                )
                .await;
                crate::hooks::record_post_tool(broker.db(), job_id, &tname, &targs, &exec_res);

                if let Some(ref rel) = exec_res.modified_file {
                    modified_files.insert(rel.clone());
                    if rel == PLAN_REL_PATH {
                        let pst = inspect_plan(&wt_root);
                        emit_stage(
                            broker,
                            job_id,
                            "PLAN_UPDATE",
                            format!(
                                "Updated .magic/PLAN.md ({} checked, {} open)",
                                pst.checked_count, pst.unchecked_count
                            ),
                            json!({
                                "checked": pst.checked_count,
                                "unchecked": pst.unchecked_count,
                            }),
                        );
                    }
                }

                messages.push(ChatMessage::tool_result(tc.id, tname, exec_res.output));
            }
        }

        Err(format!(
            "Builder exhausted max_turns ({}) without passing finish gates",
            cfg.max_builder_turns
        ))
    }
    .await;

    match pipeline_res {
        Ok(summary) => {
            // Unregister worktree from rollback-on-shutdown so verified worktree branch persists
            proc_guard.unregister_worktree(&wt_root.to_string_lossy());
            emit_stage(
                broker,
                job_id,
                "PASS",
                format!("All 5 Hive stages passed on branch {}", wt.branch_name),
                json!({
                    "worktree_path": wt_root.to_string_lossy(),
                    "branch": wt.branch_name,
                    "summary": summary,
                }),
            );
            // Collect locked hashes snapshot if any
            Ok((
                wt_root.to_string_lossy().to_string(),
                wt.branch_name,
                summary,
                BTreeMap::new(),
            ))
        }
        Err(err) => {
            emit_stage(
                broker,
                job_id,
                "ROLLBACK",
                format!("Rolling back isolated worktree: {err}"),
                json!({ "error": err }),
            );
            let _ = rollback_worktree(&wt_root, Some(proc_guard)).await;
            Err(err)
        }
    }
}
