use crate::compactor::{
    inspect_plan, stream_chat_with_stall_guard, validate_plan_complete, ContextCompactor,
    ToolCircuitBreaker, PLAN_REL_PATH,
};
use crate::diagnostics::run_post_edit_diagnostics;
use crate::llm::{ChatCompletionRequest, ChatMessage, LlamaClient};
use crate::sandbox::{
    canonicalize_worktree_root, create_worktree, ensure_target_repo, git_diff_summary,
    git_tree_state_hash, hash_file, is_magicd_greenfield_repo, promote_greenfield,
    resolve_jailed_path, rollback_worktree, run_bash, truncate_output, verify_lock,
};
use crate::shutdown::{ProcessGuard, ShutdownSignal};
use crate::sse::JobBroker;
use crate::tools::{
    builder_tool_definitions, core_tool_definitions, execute_core_tool, scout_tool_definitions,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use regex::Regex;
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

const MAX_VERIFIER_TURNS: usize = 6;
const MAX_SCOUT_TURNS: usize = 4;
const DEFAULT_MAX_BUILDER_TURNS: usize = 24;
/// `dotnet restore` + build + test of a fresh solution routinely exceeds 90 s.
const DOTNET_GATE_TIMEOUT_SECS: u64 = 300;

#[derive(Clone, Debug)]
pub struct HiveRunConfig {
    pub repo_root: PathBuf,
    pub model: String,
    pub context_window_tokens: usize,
    pub max_builder_turns: usize,
    pub gate_timeout_secs: u64,
    pub custom_test_cmd: Option<String>,
    pub regression_cmd: Option<String>,
    /// `repo_root` is a standalone (possibly not yet existing) target named by
    /// the spec or request, not the Magic repo: initialise it as its own git
    /// repo before branching, and fast-forward it on PASS if magicd created it.
    pub greenfield_target: bool,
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
            greenfield_target: false,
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

/// Build system of the tree under test. Detected from the worktree; an empty
/// greenfield tree falls back to the stacks the spec names.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ProjectKind {
    /// `entry` = the single root `.sln` (or root `.csproj`); `projects` = every
    /// `.csproj` within two levels, used when there is no single entry.
    Dotnet { entry: Option<String>, projects: Vec<String> },
    Cargo,
    Python,
    Go,
    Unknown,
}

const PROJECT_SCAN_SKIP: &[&str] = &[".git", ".magic", "bin", "obj", "target", "node_modules", "venv", ".venv"];

fn scan_dotnet(root: &Path) -> Option<(Option<String>, Vec<String>)> {
    let mut root_slns = Vec::new();
    let mut root_projs = Vec::new();
    let mut projects = Vec::new();
    let mut stack = vec![(root.to_path_buf(), 0usize)];
    while let Some((dir, depth)) = stack.pop() {
        let Ok(rd) = std::fs::read_dir(&dir) else { continue };
        for e in rd.flatten() {
            let p = e.path();
            let name = e.file_name().to_string_lossy().to_string();
            if p.is_dir() {
                if depth < 2 && !PROJECT_SCAN_SKIP.contains(&name.as_str()) {
                    stack.push((p, depth + 1));
                }
                continue;
            }
            let rel = p.strip_prefix(root).unwrap_or(&p).to_string_lossy().replace('\\', "/");
            if name.ends_with(".sln") || name.ends_with(".slnx") {
                if depth == 0 {
                    root_slns.push(rel);
                }
            } else if name.ends_with(".csproj") {
                if depth == 0 {
                    root_projs.push(rel.clone());
                }
                projects.push(rel);
            }
        }
    }
    if root_slns.is_empty() && projects.is_empty() {
        return None;
    }
    projects.sort();
    let entry = if root_slns.len() == 1 {
        root_slns.pop()
    } else if root_slns.is_empty() && root_projs.len() == 1 {
        root_projs.pop()
    } else {
        None
    };
    Some((entry, projects))
}

/// Detect the project type of `root`. `spec_hint` (greenfield only) lets an
/// empty tree take its kind from the stacks named in the spec.
pub fn detect_project_kind(
    root: &Path,
    locked_files: &BTreeMap<String, String>,
    spec_hint: Option<&str>,
) -> ProjectKind {
    if let Some((entry, projects)) = scan_dotnet(root) {
        return ProjectKind::Dotnet { entry, projects };
    }
    if locked_files.keys().any(|p| p.ends_with(".cs")) {
        return ProjectKind::Dotnet { entry: None, projects: Vec::new() };
    }
    if root.join("Cargo.toml").is_file() || locked_files.keys().any(|p| p.ends_with(".rs")) {
        return ProjectKind::Cargo;
    }
    if root.join("pyproject.toml").is_file() {
        return ProjectKind::Python;
    }
    if root.join("go.mod").is_file() || locked_files.keys().any(|p| p.ends_with(".go")) {
        return ProjectKind::Go;
    }
    if let Some(spec) = spec_hint {
        let stacks = crate::gates::detect_stacks(spec, None);
        let has = |t: &str| stacks.iter().any(|s| s == t);
        if has("dotnet") {
            return ProjectKind::Dotnet { entry: None, projects: Vec::new() };
        }
        if has("rust") {
            return ProjectKind::Cargo;
        }
        if has("python") {
            return ProjectKind::Python;
        }
        if has("go") {
            return ProjectKind::Go;
        }
    }
    ProjectKind::Unknown
}

fn sh_quote(s: &str) -> String {
    format!("'{}'", s.replace('\'', "'\"'\"'"))
}

/// `dotnet build -c Release` + `dotnet test` for the detected solution layout.
pub fn dotnet_gate_command(entry: Option<&str>, projects: &[String]) -> String {
    const B: &str = "-c Release -nologo -v q -clp:ErrorsOnly";
    const T: &str = "-c Release --no-build -nologo -v q";
    if let Some(e) = entry {
        let e = sh_quote(e);
        return format!("dotnet build {e} {B} && dotnet test {e} {T}");
    }
    if projects.is_empty() {
        return format!("dotnet build {B} && dotnet test {T}");
    }
    let mut parts: Vec<String> = projects.iter().map(|p| format!("dotnet build {} {B}", sh_quote(p))).collect();
    parts.extend(
        projects
            .iter()
            .filter(|p| p.to_lowercase().contains("test"))
            .map(|p| format!("dotnet test {} {T}", sh_quote(p))),
    );
    parts.join(" && ")
}

fn infer_default_test_command(
    worktree_root: &Path,
    locked_files: &BTreeMap<String, String>,
    kind: &ProjectKind,
) -> String {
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
    match kind {
        ProjectKind::Dotnet { entry, projects } => dotnet_gate_command(entry.as_deref(), projects),
        ProjectKind::Cargo => "cargo test --offline".to_string(),
        ProjectKind::Python => {
            if worktree_root.join("venv/bin/pytest").is_file() {
                "venv/bin/pytest -q --tb=short".to_string()
            } else if worktree_root.join(".venv/bin/pytest").is_file() {
                ".venv/bin/pytest -q --tb=short".to_string()
            } else {
                "python3 -m pytest -q --tb=short".to_string()
            }
        }
        ProjectKind::Go => "go test ./...".to_string(),
        ProjectKind::Unknown => "true".to_string(),
    }
}

/// Where the gate command came from: an explicit request override, the
/// Verifier's `TEST_CMD`, or inferred from the project kind (re-inferred at
/// finish time, since a greenfield tree has no project files at VERIFIER time).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum TestCmdSource {
    Custom,
    Verifier,
    Inferred,
}

fn resolve_test_command(
    custom: Option<&str>,
    verifier: Option<&str>,
    worktree_root: &Path,
    locked_files: &BTreeMap<String, String>,
    kind: &ProjectKind,
) -> (String, TestCmdSource) {
    if let Some(c) = custom.filter(|c| !c.trim().is_empty()) {
        return (c.to_string(), TestCmdSource::Custom);
    }
    // .NET is always gated by the real `dotnet build -c Release` + `dotnet test`,
    // never a Verifier one-liner (which tends to be a bare `dotnet test`).
    let is_dotnet = matches!(kind, ProjectKind::Dotnet { .. });
    if let Some(v) = verifier.filter(|v| !v.trim().is_empty() && v.trim() != "true") {
        if !is_dotnet {
            return (v.to_string(), TestCmdSource::Verifier);
        }
    }
    (infer_default_test_command(worktree_root, locked_files, kind), TestCmdSource::Inferred)
}

fn gate_timeout_for(kind: &ProjectKind, base: u64) -> u64 {
    match kind {
        ProjectKind::Dotnet { .. } => base.max(DOTNET_GATE_TIMEOUT_SECS),
        _ => base,
    }
}

/// Compiler / NuGet / test-runner error lines pulled out of noisy build output
/// (deduplicated, project suffixes and worktree prefixes stripped), so the
/// Builder sees the actual errors first instead of a truncated log.
pub fn extract_build_errors(output: &str, strip_prefix: Option<&str>) -> Vec<String> {
    static ERR: OnceLock<Regex> = OnceLock::new();
    static SUFFIX: OnceLock<Regex> = OnceLock::new();
    let err = ERR.get_or_init(|| {
        Regex::new(
            r"(?x)
            \b(?:error|warning)\s+(?:CS|NU|MSB|NETSDK|CA|IDE)\d{3,5}\b   # dotnet compiler / NuGet / MSBuild
            | ^\s*error(?:\[E\d{4}\])?:\s                               # rustc / cargo
            | ^(?:FAILED|ERROR)\s                                       # pytest summary
            | ^E\s{2,}\S                                                # pytest assertion detail
            | \.go:\d+:\d+:\s                                           # go build / vet
            | ^\s*(?:Failed|\[FAIL\])\s+\S                              # dotnet test (xunit)
            | ^\s*(?:Assert\.\w+\(\)\s+Failure|Expected:|Actual:)       # xunit assertion detail
            ",
        )
        .expect("static regex")
    });
    let suffix = SUFFIX.get_or_init(|| Regex::new(r"\s*\[[^\]]*\.(?:csproj|sln|fsproj)(?:::[^\]]*)?\]\s*$").expect("static regex"));
    let mut seen = BTreeSet::new();
    let mut out = Vec::new();
    for line in output.lines() {
        if !err.is_match(line) {
            continue;
        }
        // NuGet "warning NU1603: ... resolved to a different version" etc. matter;
        // style / analyzer warnings do not.
        let low = line.to_ascii_lowercase();
        if low.contains("warning") && !low.contains("warning nu") {
            continue;
        }
        let mut l = suffix.replace(line.trim(), "").to_string();
        if let Some(pre) = strip_prefix {
            let pre = format!("{}/", pre.trim_end_matches('/'));
            l = l.replace(&pre, "");
        }
        if l.chars().count() > 300 {
            l = l.chars().take(300).collect::<String>() + "…";
        }
        if seen.insert(l.clone()) {
            out.push(l);
            if out.len() >= 25 {
                break;
            }
        }
    }
    out
}

fn nuget_cache_root() -> Option<PathBuf> {
    std::env::var("NUGET_PACKAGES")
        .map(PathBuf::from)
        .or_else(|_| std::env::var("HOME").map(|h| PathBuf::from(h).join(".nuget/packages")))
        .ok()
}

fn version_key(v: &str) -> Vec<u64> {
    v.split(|c: char| c == '.' || c == '-').map(|p| p.parse::<u64>().unwrap_or(0)).collect()
}

/// Newest cached version dir of a package id (lower-cased id dir).
fn latest_cached(cache: &Path, id_lower: &str) -> Option<PathBuf> {
    let rd = std::fs::read_dir(cache.join(id_lower)).ok()?;
    rd.flatten()
        .filter(|e| e.path().is_dir())
        .max_by_key(|e| version_key(&e.file_name().to_string_lossy()))
        .map(|e| e.path())
}

/// PackageReference ids in the worktree's `.csproj` files plus their nuspec
/// dependencies (two levels), resolved against the local NuGet cache.
fn referenced_package_dirs(root: &Path, cache: &Path) -> Vec<(String, PathBuf)> {
    static PKG: OnceLock<Regex> = OnceLock::new();
    static DEP: OnceLock<Regex> = OnceLock::new();
    let pkg = PKG.get_or_init(|| Regex::new(r#"(?i)<PackageReference\s+Include="([^"]+)""#).expect("static regex"));
    let dep = DEP.get_or_init(|| Regex::new(r#"<dependency id="([^"]+)""#).expect("static regex"));
    let mut frontier: Vec<String> = Vec::new();
    if let Some((_, projects)) = scan_dotnet(root) {
        for p in projects {
            if let Ok(t) = std::fs::read_to_string(root.join(&p)) {
                frontier.extend(pkg.captures_iter(&t).map(|c| c[1].to_string()));
            }
        }
    }
    let mut seen: BTreeSet<String> = BTreeSet::new();
    let mut out = Vec::new();
    for _depth in 0..3 {
        let mut next = Vec::new();
        for id in frontier.drain(..) {
            let low = id.to_lowercase();
            if !seen.insert(low.clone()) || out.len() >= 40 {
                continue;
            }
            let Some(dir) = latest_cached(cache, &low) else { continue };
            if let Ok(spec) = std::fs::read_to_string(dir.join(format!("{low}.nuspec"))) {
                next.extend(dep.captures_iter(&spec).map(|c| c[1].to_string()));
            }
            out.push((id, dir));
        }
        frontier = next;
    }
    out
}

/// For "type or namespace not found" errors (CS0246 / CS0234), look the type
/// up in the XML docs of the referenced NuGet packages and say which
/// namespace / package really defines it.
pub fn dotnet_symbol_hints(errs: &[String], root: &Path, cache: Option<&Path>) -> Vec<String> {
    dotnet_symbol_hints_locked(errs, root, cache, &BTreeMap::new())
}

/// Namespace of every `class`/`interface`/`record`/`struct`/`enum` declared in
/// the worktree's own `.cs` files (file-scoped or block namespaces).
fn local_type_namespaces(root: &Path) -> BTreeMap<String, (String, String)> {
    static NS: OnceLock<Regex> = OnceLock::new();
    static TY: OnceLock<Regex> = OnceLock::new();
    let ns_re = NS.get_or_init(|| Regex::new(r"(?m)^\s*namespace\s+([\w.]+)").expect("static regex"));
    let ty_re = TY.get_or_init(|| {
        Regex::new(r"(?m)\b(?:class|interface|record|struct|enum)\s+([A-Za-z_]\w*)").expect("static regex")
    });
    let mut out = BTreeMap::new();
    let mut stack = vec![(root.to_path_buf(), 0usize)];
    while let Some((dir, depth)) = stack.pop() {
        let Ok(rd) = std::fs::read_dir(&dir) else { continue };
        for e in rd.flatten() {
            let p = e.path();
            let name = e.file_name().to_string_lossy().to_string();
            if p.is_dir() {
                if depth < 4 && !PROJECT_SCAN_SKIP.contains(&name.as_str()) {
                    stack.push((p, depth + 1));
                }
            } else if name.ends_with(".cs") {
                let Ok(t) = std::fs::read_to_string(&p) else { continue };
                let Some(ns) = ns_re.captures(&t).map(|c| c[1].to_string()) else { continue };
                let rel = p.strip_prefix(root).unwrap_or(&p).to_string_lossy().replace('\\', "/");
                let proj = rel.split('/').next().unwrap_or("").to_string();
                for c in ty_re.captures_iter(&t) {
                    out.entry(c[1].to_string()).or_insert((ns.clone(), proj.clone()));
                }
            }
        }
    }
    out
}

/// Like [`dotnet_symbol_hints`]; errors raised inside a locked Verifier test
/// get the fix the Builder is allowed to make (a `global using` in the test
/// project's `GlobalUsings.cs` + a `ProjectReference`).
pub fn dotnet_symbol_hints_locked(
    errs: &[String],
    root: &Path,
    cache: Option<&Path>,
    locked: &BTreeMap<String, String>,
) -> Vec<String> {
    static MISSING: OnceLock<Regex> = OnceLock::new();
    let missing = MISSING.get_or_init(|| {
        Regex::new(r"error CS02(?:46|34): The type or namespace name '([A-Za-z_]\w*)(?:<(,*)>)?'").expect("static regex")
    });
    // (type name, generic arity, locked test project dir the error came from)
    let mut wanted: Vec<(String, usize, Option<String>)> = Vec::new();
    for e in errs {
        if let Some(c) = missing.captures(e) {
            let arity = c.get(2).map(|m| m.as_str().len() + 1).unwrap_or(0);
            let file = e.split('(').next().unwrap_or("").trim();
            let locked_proj = locked
                .keys()
                .find(|k| file == k.as_str())
                .and_then(|k| k.rsplit_once('/').map(|(d, _)| d.to_string()));
            let name = c[1].to_string();
            // `[Fact]` reports both `FactAttribute` and `Fact`; keep one.
            if wanted.iter().any(|w| w.0 == name || w.0 == format!("{name}Attribute")) {
                continue;
            }
            wanted.push((name, arity, locked_proj));
        }
    }
    if wanted.is_empty() {
        return Vec::new();
    }
    let local = local_type_namespaces(root);
    let pkgs = match cache.map(Path::to_path_buf).or_else(nuget_cache_root) {
        Some(c) => referenced_package_dirs(root, &c),
        None => Vec::new(),
    };
    let mut docs: Vec<(String, String)> = Vec::new();
    for (id, dir) in &pkgs {
        let Ok(libs) = std::fs::read_dir(dir.join("lib")) else { continue };
        for tfm in libs.flatten() {
            let Ok(files) = std::fs::read_dir(tfm.path()) else { continue };
            for f in files.flatten() {
                if f.path().extension().and_then(|x| x.to_str()) == Some("xml") {
                    if let Ok(t) = std::fs::read_to_string(f.path()) {
                        docs.push((id.clone(), t));
                    }
                }
            }
        }
    }
    let mut hints = Vec::new();
    for (name, arity, locked_proj) in wanted.iter().take(8) {
        let shown = if *arity > 0 { format!("{name}<{}>", ",".repeat(arity - 1)) } else { name.clone() };
        let mut found: Option<(String, String)> = None;
        if let Some((ns, proj)) = local.get(name) {
            found = Some((format!("{ns}.{name}"), format!("project {proj}")));
        }
        let candidates = [name.clone(), format!("{name}Attribute")];
        'outer: for cand in candidates.iter() {
            if found.is_some() {
                break;
            }
            let needle = if *arity > 0 { format!(".{cand}`{arity}\"") } else { format!(".{cand}\"") };
            for (id, text) in &docs {
                for (idx, _) in text.match_indices(&needle) {
                    if let Some(st) = text[..idx].rfind("\"T:").map(|i| i + 3) {
                        let full = &text[st..idx];
                        if !full.contains('"') && !full.contains(' ') {
                            found = Some((format!("{full}.{cand}"), format!("package {id}")));
                            break 'outer;
                        }
                    }
                }
            }
        }
        hints.push(match found {
            Some((full, origin)) => {
                let ns = full.rsplit_once('.').map(|(n, _)| n.to_string()).unwrap_or_default();
                match locked_proj {
                    Some(tp) => format!(
                        "`{shown}` is defined in namespace `{ns}` ({origin}). The failing file is a LOCKED test: add `global using {ns};` to `{tp}/GlobalUsings.cs`{}",
                        if origin.starts_with("project ") {
                            format!(" and make sure `{tp}` has a <ProjectReference> to that project")
                        } else {
                            format!(" and make sure `{tp}`'s .csproj references that package")
                        }
                    ),
                    None => format!("`{shown}` is defined in namespace `{ns}` ({origin}) -> add `using {ns};`"),
                }
            }
            None if pkgs.is_empty() && local.is_empty() => {
                format!("`{shown}`: no PackageReference or local type found -- add the package/project that defines it")
            }
            None => format!(
                "`{shown}`: not declared in this repo nor in the referenced packages' docs -- create it (with the exact name the code uses) or fix the spelling"
            ),
        });
    }
    hints
}

/// Read-only probing that never fixes a build (the `dotnet list package | grep`
/// loop): file reads/searches and shell inspection commands.
pub fn is_inspection_call(tool: &str, args: &Value) -> bool {
    match tool {
        "read" | "ls" | "glob" | "grep" => true,
        "bash" => {
            let cmd = args.get("command").and_then(|v| v.as_str()).unwrap_or("").trim();
            let first = cmd.split(|c: char| c == ';' || c == '|' || c == '&').next().unwrap_or("").trim();
            let inspect = ["dotnet list", "dotnet --", "dotnet nuget list", "grep", "rg ", "find ", "ls", "cat ", "head ", "tail ", "tree", "pwd", "which ", "echo "];
            inspect.iter().any(|p| first.starts_with(p)) && !cmd.contains("dotnet build") && !cmd.contains("dotnet test")
        }
        _ => false,
    }
}

/// The first real `error` line of an extracted set (falls back to the first line).
pub fn primary_error(errs: &[String]) -> &str {
    errs.iter()
        .find(|e| e.to_ascii_lowercase().contains("error"))
        .or_else(|| errs.first())
        .map(String::as_str)
        .unwrap_or("")
}

fn parse_sdk_majors(list_sdks: &str) -> Vec<(u32, String)> {
    list_sdks
        .lines()
        .filter_map(|l| {
            let ver = l.split_whitespace().next()?;
            let major = ver.split('.').next()?.parse::<u32>().ok()?;
            Some((major, ver.to_string()))
        })
        .collect()
}

/// Target framework + matching `Jellyfin.Controller` line for the installed SDKs.
/// Jellyfin 10.11.x targets net9.0, 10.10.x targets net8.0.
pub fn dotnet_target_for(list_sdks: &str) -> Option<(String, &'static str)> {
    let sdks = parse_sdk_majors(list_sdks);
    let has = |m: u32| sdks.iter().any(|(mj, _)| *mj == m);
    if has(9) || sdks.iter().any(|(mj, _)| *mj > 9) {
        Some(("net9.0".to_string(), "10.11.*"))
    } else if has(8) {
        Some(("net8.0".to_string(), "10.10.*"))
    } else {
        sdks.iter().map(|(m, _)| *m).max().map(|m| (format!("net{m}.0"), "10.11.*"))
    }
}

fn cached_nuget_versions(id: &str) -> Vec<String> {
    let base = std::env::var("NUGET_PACKAGES")
        .map(PathBuf::from)
        .or_else(|_| std::env::var("HOME").map(|h| PathBuf::from(h).join(".nuget/packages")));
    let Ok(base) = base else { return Vec::new() };
    let mut v: Vec<String> = std::fs::read_dir(base.join(id))
        .map(|rd| rd.flatten().map(|e| e.file_name().to_string_lossy().to_string()).collect())
        .unwrap_or_default();
    v.sort();
    v
}

async fn host_dotnet_sdks() -> String {
    let fut = tokio::process::Command::new("dotnet").arg("--list-sdks").output();
    match tokio::time::timeout(std::time::Duration::from_secs(15), fut).await {
        Ok(Ok(o)) if o.status.success() => String::from_utf8_lossy(&o.stdout).to_string(),
        _ => String::new(),
    }
}

/// Toolchain facts for the Verifier and Builder prompts.
async fn stack_context(kind: &ProjectKind, spec: &str, target_repo: &Path, greenfield: bool, test_cmd: &str) -> String {
    let mut lines = Vec::new();
    if greenfield {
        lines.push(format!(
            "- Target repo: `{}`. Your working directory is an isolated git worktree OF that repo: use RELATIVE paths only \
             (the absolute target path is outside the jail and will be blocked). Files written here are merged into the target when every gate passes.",
            target_repo.display()
        ));
    }
    if let ProjectKind::Dotnet { .. } = kind {
        let sdks = host_dotnet_sdks().await;
        let installed: Vec<String> = parse_sdk_majors(&sdks).into_iter().map(|(_, v)| v).collect();
        lines.push(format!(
            "- Project type: C# / .NET. Installed .NET SDKs: {}.",
            if installed.is_empty() { "NONE FOUND (dotnet missing?)".to_string() } else { installed.join(", ") }
        ));
        if let Some((tfm, jf)) = dotnet_target_for(&sdks) {
            let cached = cached_nuget_versions("jellyfin.controller");
            lines.push(format!(
                "- Use `<TargetFramework>{tfm}</TargetFramework>` in EVERY .csproj. For Jellyfin plugins reference `Jellyfin.Controller` and `Jellyfin.Model` with Version=\"{jf}\" \
                 (10.11.x requires net9.0, 10.10.x requires net8.0 -- mismatching them is a NuGet/compile error).{}",
                if cached.is_empty() { String::new() } else { format!(" Locally cached Jellyfin.Controller: {}.", cached.join(", ")) }
            ));
        }
        let test_pkgs: Vec<String> = [("xunit", "xunit"), ("xunit.runner.visualstudio", "xunit.runner.visualstudio"), ("Microsoft.NET.Test.Sdk", "microsoft.net.test.sdk")]
            .iter()
            .filter_map(|(name, id)| cached_nuget_versions(id).last().map(|v| format!("{name} {v}")))
            .collect();
        if !test_pkgs.is_empty() {
            lines.push(format!("- Cached test packages (prefer these exact versions): {}.", test_pkgs.join(", ")));
        }
        lines.push(
            "- ASP.NET Core types (`ControllerBase`, `ActionResult`, `[ApiController]`, `Microsoft.AspNetCore.*`) come from \
             `<FrameworkReference Include=\"Microsoft.AspNetCore.App\" />` in the .csproj (plugin AND test project). \
             NEVER add a NuGet `Microsoft.AspNetCore.Mvc*` PackageReference: no 9.x of those exists on NuGet (NU1102)."
                .to_string(),
        );
        if crate::gates::detect_stacks(spec, None).iter().any(|t| t == "jellyfin") {
            lines.push(
                "- Jellyfin plugin skeleton (exact APIs, do not invent interfaces): \
                 `using MediaBrowser.Common.Configuration; using MediaBrowser.Common.Plugins; using MediaBrowser.Model.Plugins; using MediaBrowser.Model.Serialization;` \
                 `public class Plugin : BasePlugin<PluginConfiguration>, IHasWebPages { public Plugin(IApplicationPaths applicationPaths, IXmlSerializer xmlSerializer) : base(applicationPaths, xmlSerializer) { Instance = this; } \
                 public override string Name => \"...\"; public override Guid Id => Guid.Parse(\"<fixed guid>\"); public static Plugin? Instance { get; private set; } \
                 public IEnumerable<PluginPageInfo> GetPages() => new[] { new PluginPageInfo { Name = Name, EmbeddedResourcePath = $\"{GetType().Namespace}.Configuration.configPage.html\" } }; }` \
                 and `public class PluginConfiguration : BasePluginConfiguration { ... }`. Reference Jellyfin.Controller and Jellyfin.Model as \
                 plain PackageReferences (no ExcludeAssets/PrivateAssets) so the test project can load them at test time."
                    .to_string(),
            );
        }
        lines.push(
            "- Keep ONE `.sln` at the repo root containing every project (`dotnet new sln`, `dotnet sln add`). \
             The test project must `<ProjectReference>` the plugin project. Pass `timeout: 300` to bash for dotnet restore/build/test."
                .to_string(),
        );
        lines.push(
            "- When `dotnet build` fails, read the `error CS…`/`error NU…` lines and EDIT the named file or .csproj. \
             Do not loop on `dotnet list package` or other read-only inspection; if the same error repeats, \
             use `web_lookup` (registry for package versions, search for an error code)."
                .to_string(),
        );
    }
    if !test_cmd.trim().is_empty() && test_cmd != "true" {
        lines.push(format!("- The finish gate runs `{test_cmd}` in the repo root; it must exit 0."));
    }
    if lines.is_empty() {
        String::new()
    } else {
        format!("## Host toolchain & target (detected)\n{}", lines.join("\n"))
    }
}

/// An absolute path in a `/build` spec that names a NEW standalone project
/// (e.g. "Create a ... repository at `/home/me/foo`"), outside the Magic repo.
///
/// Only greenfield-shaped targets qualify -- a path that does not exist yet, an
/// empty directory, or a repo magicd itself initialised -- so a spec that merely
/// mentions some existing directory never re-targets the build at it.
pub fn target_repo_from_spec(spec: &str, magic_root: &Path) -> Option<PathBuf> {
    static PATH_RE: OnceLock<Regex> = OnceLock::new();
    static VERB_RE: OnceLock<Regex> = OnceLock::new();
    let path_re = PATH_RE.get_or_init(|| Regex::new(r#"(?:^|[\s`'"(])((?:/home/|/srv/|/opt/|/tmp/|~/)[A-Za-z0-9._@+/-]+)"#).expect("static regex"));
    let verb_re = VERB_RE.get_or_init(|| {
        Regex::new(r"(?i)\b(create|scaffold|new|init(?:iali[sz]e)?|bootstrap|generate|set\s+up|start)\b").expect("static regex")
    });
    if !verb_re.is_match(spec) {
        return None;
    }
    let home = std::env::var("HOME").unwrap_or_default();
    let magic_canon = std::fs::canonicalize(magic_root).unwrap_or_else(|_| magic_root.to_path_buf());
    for cap in path_re.captures_iter(spec) {
        let raw = cap[1].trim_end_matches(|c: char| matches!(c, '.' | ',' | ';' | ':' | ')' | '/'));
        if raw.is_empty() {
            continue;
        }
        let expanded = match raw.strip_prefix("~/") {
            Some(rest) if !home.is_empty() => PathBuf::from(&home).join(rest),
            Some(_) => continue,
            None => PathBuf::from(raw),
        };
        let comps: Vec<String> = expanded
            .components()
            .map(|c| c.as_os_str().to_string_lossy().to_string())
            .collect();
        // Hidden dirs, traversal and file-looking leaves are never project roots.
        if comps.iter().any(|c| c == ".." || (c.starts_with('.') && c != "/")) {
            continue;
        }
        if comps.len() < 3 {
            continue;
        }
        if expanded.starts_with(magic_root) || expanded.starts_with(&magic_canon) {
            continue;
        }
        if expanded.is_file() {
            continue;
        }
        let leaf = comps.last().cloned().unwrap_or_default();
        if !expanded.exists() {
            if leaf.contains('.') && !leaf.ends_with(".git") {
                continue; // looks like a file name (`Plugin.cs`), not a repo dir
            }
            return Some(expanded);
        }
        if expanded.is_dir() {
            let empty = std::fs::read_dir(&expanded).map(|mut rd| rd.next().is_none()).unwrap_or(false);
            if empty || is_magicd_greenfield_repo(&expanded) {
                return Some(expanded);
            }
        }
    }
    None
}

/// Rewrite the absolute greenfield target out of the spec so the jailed
/// Verifier/Builder write relative paths instead of being blocked.
fn localize_spec(spec: &str, target: &Path) -> String {
    let t = target.to_string_lossy().trim_end_matches('/').to_string();
    if t.is_empty() {
        return spec.to_string();
    }
    let mut out = spec.replace(&format!("{t}/"), "");
    out = out.replace(&t, ".");
    if let Ok(home) = std::env::var("HOME") {
        if let Some(rest) = t.strip_prefix(&format!("{}/", home.trim_end_matches('/'))) {
            out = out.replace(&format!("~/{rest}/"), "").replace(&format!("~/{rest}"), ".");
        }
    }
    format!("{out}\n\n(Target repo `{t}` == `.`, the root of your worktree.)")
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
                    let errs = extract_build_errors(&combined, Some(&canon_root.to_string_lossy()));
                    let msg = format!(
                        "GATE_2 Verifier tests failed (exit={}, timed_out={}):\n{}{}",
                        res.exit_code,
                        res.timed_out,
                        if errs.is_empty() {
                            String::new()
                        } else {
                            format!("Errors:\n{}\n\nFull output:\n", errs.join("\n"))
                        },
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
    stack_ctx: &str,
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
        ChatMessage::user(if stack_ctx.is_empty() {
            format!("Specification:\n{spec}")
        } else {
            format!(
                "Specification:\n{spec}\n\n{stack_ctx}\n\
                 For C#: write xUnit test `.cs` file(s) only (under the `*.Tests/` project dir named in the spec), \
                 exercising only public types/members the spec names. Use plain xUnit `Assert` only: NO Moq/NSubstitute/FakeItEasy or other \
                 mocking libraries. Do NOT reference any `MediaBrowser.*` or `Jellyfin.*` framework type, and do not construct `Plugin` (it needs host services): \
                 test only the project's OWN types -- e.g. `PluginConfiguration` defaults/round-trip, and controller actions constructed with `new` \
                 and plain arguments. Every type you use must be in the spec's own namespace or `System.*`. \
                 Do not write any `.csproj`/`.sln` -- the Builder creates them."
            )
        }),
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
        let in_dotnet_test_proj = norm
            .split('/')
            .rev()
            .skip(1)
            .any(|seg| seg.ends_with(".Tests") || seg.ends_with(".Test") || seg == "Tests");
        let is_test = norm.starts_with("tests/")
            || norm.contains("/tests/")
            || (fname.starts_with("test_") && fname.ends_with(".py"))
            || fname.ends_with("_test.py")
            || fname == "conftest.py"
            || (fname.ends_with(".cs") && (in_dotnet_test_proj || fname.ends_with("Tests.cs") || fname.ends_with("Test.cs")));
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
    if cfg.greenfield_target {
        let created = ensure_target_repo(&cfg.repo_root).await?;
        emit_stage(
            broker,
            job_id,
            "WORKTREE",
            if created {
                format!("Initialised standalone git repo at {}", cfg.repo_root.display())
            } else {
                format!("Using standalone target repo {}", cfg.repo_root.display())
            },
            json!({ "target_repo": cfg.repo_root.to_string_lossy(), "initialised": created }),
        );
    }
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

    let target_repo = std::fs::canonicalize(&cfg.repo_root).unwrap_or_else(|_| cfg.repo_root.clone());
    let localized_spec;
    let spec: &str = if cfg.greenfield_target {
        localized_spec = localize_spec(spec, &target_repo);
        &localized_spec
    } else {
        spec
    };
    let spec_hint = if cfg.greenfield_target { Some(spec) } else { None };

    let pipeline_res: Result<String, String> = async {
        let pre_kind = detect_project_kind(&wt_root, &BTreeMap::new(), spec_hint);
        let verifier_ctx = stack_context(&pre_kind, spec, &target_repo, cfg.greenfield_target, "").await;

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
            run_verifier_stage(&wt_root, spec, &verifier_ctx, llm, &cfg.model, proc_guard, shutdown).await?;

        let kind = detect_project_kind(&wt_root, &locked_hashes, spec_hint);
        let (mut test_cmd, test_src) = resolve_test_command(
            cfg.custom_test_cmd.as_deref(),
            verifier_cmd.as_deref(),
            &wt_root,
            &locked_hashes,
            &kind,
        );
        let mut gate_timeout = gate_timeout_for(&kind, cfg.gate_timeout_secs);

        emit_stage(
            broker,
            job_id,
            "VERIFIER",
            format!("Locked {} acceptance test file(s)", locked_hashes.len()),
            json!({
                "locked_hashes": locked_hashes,
                "test_command": test_cmd,
                "project_kind": format!("{kind:?}"),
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
                gate_timeout,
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
        let mut builder_sys = if lessons.is_empty() {
            builder_rules.to_string()
        } else {
            emit_stage(broker, job_id, "LESSONS", "Injected stack lessons into the Builder prompt", json!({ "chars": lessons.len() }));
            format!("{builder_rules}\n\n## Stack lessons (follow these)\n{lessons}")
        };
        let builder_ctx = stack_context(&kind, spec, &target_repo, cfg.greenfield_target, &test_cmd).await;
        if !builder_ctx.is_empty() {
            emit_stage(
                broker,
                job_id,
                "TOOLCHAIN",
                "Injected detected host toolchain into the Builder prompt",
                json!({ "project_kind": format!("{kind:?}"), "context": builder_ctx }),
            );
            builder_sys = format!("{builder_sys}\n\n{builder_ctx}");
        }

        let locked_list: Vec<String> = locked_hashes.keys().cloned().collect();
        let initial_user = format!(
            "## Task Specification\n{spec}\n\n\
             ## Locked Verifier Tests (read-only)\n{:?}\nTest Command: `{test_cmd}`\n\n\
             ## Baseline RED Failure Output\n{red_summary}",
            locked_list
        );

        let mut tools = builder_tool_definitions();
        tools.push(crate::web_lookup::tool_definition());
        let lookup_ecosystem = if matches!(kind, ProjectKind::Cargo) { "crates" } else { "nuget" };
        let mut lookups_used = 0usize;
        let compactor = ContextCompactor::new(cfg.context_window_tokens);
        let mut breaker = ToolCircuitBreaker::new();
        let mut modified_files: BTreeSet<String> = BTreeSet::new();
        let mut last_reject_signature: Option<String> = None;
        // 2-strike stall detector: signature of the last failed build/test command's
        // normalised errors, and how many failed runs in a row produced it.
        let mut last_fail_sig: Option<String> = None;
        let mut fail_streak = 0usize;
        // Errors of the last failed build and how many tool calls since then
        // changed nothing (the "inspect forever instead of fixing" loop).
        let mut open_errors: Vec<String> = Vec::new();
        let mut idle_since_fail = 0usize;
        let wt_prefix = canonicalize_worktree_root(&wt_root)
            .map(|p| p.to_string_lossy().to_string())
            .unwrap_or_else(|_| wt_root.to_string_lossy().to_string());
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
            let mut stall_hint: Option<String> = None;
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

                    // The project layout exists now even if it did not at VERIFIER time.
                    if test_src == TestCmdSource::Inferred {
                        let k = detect_project_kind(&wt_root, &locked_hashes, spec_hint);
                        let fresh = infer_default_test_command(&wt_root, &locked_hashes, &k);
                        gate_timeout = gate_timeout_for(&k, cfg.gate_timeout_secs);
                        if fresh != test_cmd {
                            emit_stage(
                                broker,
                                job_id,
                                "GATE_2",
                                format!("Gate command re-inferred from the built tree: {fresh}"),
                                json!({ "command": fresh, "project_kind": format!("{k:?}") }),
                            );
                            test_cmd = fresh;
                        }
                    }
                    let gate_report = validate_finish_gates(
                        &wt_root,
                        &locked_hashes,
                        &modified_files,
                        &test_cmd,
                        cfg.regression_cmd.as_deref(),
                        gate_timeout,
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

                if tname == "web_lookup" {
                    let out = if lookups_used >= crate::web_lookup::MAX_LOOKUPS_PER_BUILD {
                        format!(
                            "LOOKUP CAP REACHED ({0}/{0} used this build). No more web lookups -- apply what you already found and `edit` the code.",
                            crate::web_lookup::MAX_LOOKUPS_PER_BUILD
                        )
                    } else {
                        lookups_used += 1;
                        let res = crate::web_lookup::run(&targs, lookup_ecosystem).await;
                        emit_stage(
                            broker,
                            job_id,
                            "WEB_LOOKUP",
                            format!(
                                "web_lookup {}/{}: {}",
                                lookups_used,
                                crate::web_lookup::MAX_LOOKUPS_PER_BUILD,
                                truncate_output(&targs.to_string(), 200)
                            ),
                            json!({ "args": targs, "used": lookups_used }),
                        );
                        format!(
                            "{}\n\n(web_lookup {}/{} used. Now EDIT the code/.csproj using this.)",
                            truncate_output(&res, 3_000),
                            lookups_used,
                            crate::web_lookup::MAX_LOOKUPS_PER_BUILD
                        )
                    };
                    messages.push(ChatMessage::tool_result(tc.id, tname, out));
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

                // Anti-loop hard stop: a failed build has gone 6+ calls without a fix,
                // so inspection-only calls are refused until something is edited/rebuilt.
                if !open_errors.is_empty() && idle_since_fail >= 6 && is_inspection_call(&tname, &targs) {
                    idle_since_fail += 1;
                    emit_stage(
                        broker,
                        job_id,
                        "STALL",
                        format!("Blocked inspection call `{tname}` ({idle_since_fail} idle calls since the failed build)"),
                        json!({ "tool": tname, "blocked": true }),
                    );
                    messages.push(ChatMessage::tool_result(
                        tc.id,
                        tname,
                        format!(
                            "BLOCKED (anti-loop): {idle_since_fail} calls since the last failed build and nothing was changed. \
                             Inspection is disabled until you `edit`/`write` a fix (or rebuild, or use `web_lookup`). Open errors:\n{}",
                            open_errors.iter().take(8).cloned().collect::<Vec<_>>().join("\n")
                        ),
                    ));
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
                let mut exec_res = exec_res;
                if tname == "bash" && !exec_res.ok {
                    let errs = extract_build_errors(&exec_res.output, Some(&wt_prefix));
                    if !errs.is_empty() {
                        // Keyed on the primary (first `error`) line, normalised (paths / line
                        // numbers / hashes stripped), so a rerun that drops a secondary
                        // error still counts as the same stall.
                        let sig = crate::gates::error_signature(primary_error(&errs));
                        if last_fail_sig.as_deref() == Some(sig.as_str()) {
                            fail_streak += 1;
                        } else {
                            last_fail_sig = Some(sig);
                            fail_streak = 1;
                        }
                        emit_stage(
                            broker,
                            job_id,
                            "BUILD_FAIL",
                            format!("Turn {turn}: build/test failed with {} error line(s) (streak {fail_streak})", errs.len()),
                            json!({ "turn": turn, "errors": errs.iter().take(10).collect::<Vec<_>>(), "streak": fail_streak }),
                        );
                        open_errors = errs.clone();
                        idle_since_fail = 0;
                        let sym_hints = if matches!(kind, ProjectKind::Dotnet { .. }) {
                            dotnet_symbol_hints_locked(&errs, &wt_root, None, &locked_hashes)
                        } else {
                            Vec::new()
                        };
                        if !sym_hints.is_empty() {
                            emit_stage(
                                broker,
                                job_id,
                                "SYMBOL_LOOKUP",
                                format!("Resolved {} missing type(s) from local NuGet docs", sym_hints.len()),
                                json!({ "hints": sym_hints }),
                            );
                        }
                        let header = if fail_streak >= 2 {
                            let lookups_left = crate::web_lookup::MAX_LOOKUPS_PER_BUILD.saturating_sub(lookups_used);
                            emit_stage(
                                broker,
                                job_id,
                                "STALL",
                                format!("Same build error {fail_streak}x in a row; {lookups_left} web_lookup(s) left"),
                                json!({ "repeats": fail_streak, "errors": errs, "lookups_left": lookups_left }),
                            );
                            let in_locked = locked_hashes.keys().any(|k| primary_error(&errs).starts_with(k.as_str()));
                            let locked_note = if in_locked {
                                " NOTE: the failing line is inside a LOCKED Verifier test you cannot edit -- fix it from the \
                                 implementation side: give your types the exact names/namespaces/signatures the test uses, \
                                 or add a `GlobalUsings.cs` (`global using ...;`) to the test project for missing namespaces."
                            } else {
                                ""
                            };
                            stall_hint = Some(if lookups_left > 0 {
                                format!(
                                    "[SYSTEM HINT] STALL DETECTED: the identical build error came back {fail_streak} times in a row. \
                                     Before editing code again, call `web_lookup` with the exact error code or package name{} \
                                     ({lookups_left} lookup(s) left this build), then fix the file/.csproj it points to.{locked_note}",
                                    crate::web_lookup::suggest_lookup(&errs)
                                        .map(|s| format!(", e.g. {s}"))
                                        .unwrap_or_default()
                                )
                            } else {
                                format!("[SYSTEM HINT] STALL DETECTED and web lookups are used up. Re-running or inspecting will not change \
                                 the result: your next call must `edit`/`write` the file or .csproj named in the errors.{locked_note}"
                                )
                            });
                            format!("REPEATED BUILD ERROR (identical errors {fail_streak}x in a row):")
                        } else {
                            "BUILD ERRORS (extracted from the output below):".to_string()
                        };
                        let sym_block = if sym_hints.is_empty() {
                            String::new()
                        } else {
                            format!("\n\nSYMBOL LOOKUP (from the referenced NuGet packages' docs):\n{}", sym_hints.join("\n"))
                        };
                        exec_res.output = format!("{header}\n{}{sym_block}\n\n{}", errs.join("\n"), exec_res.output);
                    }
                }
                if !open_errors.is_empty() {
                    let cmd = targs.get("command").and_then(|v| v.as_str()).unwrap_or("");
                    let build_ok = tname == "bash" && exec_res.ok && (cmd.contains("build") || cmd.contains("test"));
                    if exec_res.modified_file.is_some() || build_ok {
                        open_errors.clear();
                        idle_since_fail = 0;
                    } else if !(tname == "bash" && !exec_res.ok && exec_res.output.starts_with("BUILD ERRORS")
                        || exec_res.output.starts_with("REPEATED BUILD ERROR"))
                    {
                        idle_since_fail += 1;
                        if idle_since_fail % 3 == 0 && stall_hint.is_none() {
                            let lookups_left = crate::web_lookup::MAX_LOOKUPS_PER_BUILD.saturating_sub(lookups_used);
                            emit_stage(
                                broker,
                                job_id,
                                "STALL",
                                format!("{idle_since_fail} tool calls since the last failed build without changing any file"),
                                json!({ "idle_calls": idle_since_fail, "lookups_left": lookups_left }),
                            );
                            stall_hint = Some(format!(
                                "[SYSTEM HINT] STALL DETECTED: {idle_since_fail} calls since the last failed build and no file changed. \
                                 Inspection will not fix it. The open errors are:\n{}\n{}",
                                open_errors.join("\n"),
                                if lookups_left > 0 {
                                    format!(
                                        "If you do not know the fix, call `web_lookup`{} ({lookups_left} left); otherwise `edit` the named file/.csproj now.",
                                        crate::web_lookup::suggest_lookup(&open_errors)
                                            .map(|s| format!(", e.g. {s}"))
                                            .unwrap_or_default()
                                    )
                                } else {
                                    "Your next call must `edit`/`write` the named file/.csproj.".to_string()
                                }
                            ));
                        }
                    }
                }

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
            if let Some(hint) = stall_hint {
                // User-role so local chat templates that only accept a leading
                // system message (gemma) do not reject the request.
                messages.push(ChatMessage::user(hint));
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
            if cfg.greenfield_target {
                match promote_greenfield(&target_repo, &wt_root, &wt.branch_name, &summary).await {
                    Ok(head) => emit_stage(
                        broker,
                        job_id,
                        "PROMOTE",
                        format!("Fast-forwarded {} to verified build {head}", target_repo.display()),
                        json!({ "target_repo": target_repo.to_string_lossy(), "head": head }),
                    ),
                    Err(e) => emit_stage(
                        broker,
                        job_id,
                        "PROMOTE",
                        format!("Verified build kept on branch {} ({e})", wt.branch_name),
                        json!({ "target_repo": target_repo.to_string_lossy(), "error": e }),
                    ),
                }
            }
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

#[cfg(test)]
mod tests {
    use super::*;

    fn scratch(name: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("magicd-hive-test-{}-{name}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    #[test]
    fn spec_target_picks_new_external_path_only() {
        let magic = Path::new("/home/mickey/Downloads/gremlin");
        let spec = "Create a standalone C# Jellyfin plugin repository at `/home/mickey/jf-test-nonexistent-xyz` targeting net9.0";
        assert_eq!(
            target_repo_from_spec(spec, magic),
            Some(PathBuf::from("/home/mickey/jf-test-nonexistent-xyz"))
        );
        // Inside the Magic repo -> stays on Magic.
        assert_eq!(target_repo_from_spec("Create a helper at /home/mickey/Downloads/gremlin/foo", magic), None);
        // File-looking leaf, hidden dir, no creation verb -> no retarget.
        assert_eq!(target_repo_from_spec("Create /home/mickey/nope-xyz/Plugin.cs", magic), None);
        assert_eq!(target_repo_from_spec("Create config in /home/mickey/.config/newthing-xyz", magic), None);
        assert_eq!(target_repo_from_spec("Fix the bug described in /home/mickey/notes-xyz", magic), None);
    }

    #[test]
    fn spec_target_rejects_existing_nonempty_dir() {
        let d = scratch("nonempty");
        std::fs::write(d.join("keep.txt"), "x").unwrap();
        let spec = format!("Create a new project at {}", d.display());
        assert_eq!(target_repo_from_spec(&spec, Path::new("/nonexistent-magic")), None);
        let e = scratch("empty");
        let spec = format!("Create a new project at {}", e.display());
        assert_eq!(target_repo_from_spec(&spec, Path::new("/nonexistent-magic")), Some(e.clone()));
        let _ = std::fs::remove_dir_all(&d);
        let _ = std::fs::remove_dir_all(&e);
    }

    #[test]
    fn project_kind_detection() {
        let d = scratch("kind");
        let none = BTreeMap::new();
        assert_eq!(detect_project_kind(&d, &none, None), ProjectKind::Unknown);
        assert!(matches!(
            detect_project_kind(&d, &none, Some("Create a C# Jellyfin plugin")),
            ProjectKind::Dotnet { entry: None, .. }
        ));
        std::fs::create_dir_all(d.join("A")).unwrap();
        std::fs::write(d.join("A/A.csproj"), "<Project/>").unwrap();
        std::fs::create_dir_all(d.join("A.Tests")).unwrap();
        std::fs::write(d.join("A.Tests/A.Tests.csproj"), "<Project/>").unwrap();
        match detect_project_kind(&d, &none, None) {
            ProjectKind::Dotnet { entry, projects } => {
                assert_eq!(entry, None);
                assert_eq!(projects, vec!["A.Tests/A.Tests.csproj".to_string(), "A/A.csproj".to_string()]);
                let cmd = dotnet_gate_command(None, &projects);
                assert!(cmd.contains("dotnet build 'A/A.csproj' -c Release"));
                assert!(cmd.contains("dotnet test 'A.Tests/A.Tests.csproj'"));
                assert!(!cmd.contains("dotnet test 'A/A.csproj'"));
            }
            k => panic!("expected dotnet, got {k:?}"),
        }
        std::fs::write(d.join("A.sln"), "").unwrap();
        assert!(matches!(
            detect_project_kind(&d, &none, None),
            ProjectKind::Dotnet { entry: Some(ref e), .. } if e == "A.sln"
        ));
        assert_eq!(
            dotnet_gate_command(Some("A.sln"), &[]),
            "dotnet build 'A.sln' -c Release -nologo -v q -clp:ErrorsOnly && dotnet test 'A.sln' -c Release --no-build -nologo -v q"
        );
        let c = scratch("cargo");
        std::fs::write(c.join("Cargo.toml"), "").unwrap();
        assert_eq!(detect_project_kind(&c, &none, None), ProjectKind::Cargo);
        assert_eq!(infer_default_test_command(&c, &none, &ProjectKind::Cargo), "cargo test --offline");
        let p = scratch("py");
        std::fs::write(p.join("pyproject.toml"), "").unwrap();
        assert_eq!(detect_project_kind(&p, &none, None), ProjectKind::Python);
        for x in [d, c, p] {
            let _ = std::fs::remove_dir_all(x);
        }
    }

    #[test]
    fn dotnet_overrides_verifier_cmd_but_not_custom() {
        let d = scratch("cmd");
        let none = BTreeMap::new();
        let k = ProjectKind::Dotnet { entry: Some("X.sln".into()), projects: vec![] };
        let (cmd, src) = resolve_test_command(None, Some("dotnet test"), &d, &none, &k);
        assert_eq!(src, TestCmdSource::Inferred);
        assert!(cmd.starts_with("dotnet build 'X.sln' -c Release"));
        let (cmd, src) = resolve_test_command(Some("make check"), Some("dotnet test"), &d, &none, &k);
        assert_eq!((cmd.as_str(), src), ("make check", TestCmdSource::Custom));
        let (cmd, src) = resolve_test_command(None, Some("pytest -q"), &d, &none, &ProjectKind::Unknown);
        assert_eq!((cmd.as_str(), src), ("pytest -q", TestCmdSource::Verifier));
        assert_eq!(gate_timeout_for(&k, 90), DOTNET_GATE_TIMEOUT_SECS);
        assert_eq!(gate_timeout_for(&ProjectKind::Cargo, 90), 90);
        let _ = std::fs::remove_dir_all(d);
    }

    #[test]
    fn inspection_calls_are_classified() {
        let b = |c: &str| json!({ "command": c });
        assert!(is_inspection_call("bash", &b("dotnet list package --include-transitive | grep -i Base")));
        assert!(is_inspection_call("bash", &b("grep -r BasePlugin .")));
        assert!(is_inspection_call("read", &json!({ "path": "a.cs" })));
        assert!(!is_inspection_call("bash", &b("dotnet build -c Release")));
        assert!(!is_inspection_call("bash", &b("ls; dotnet test")));
        assert!(!is_inspection_call("bash", &b("dotnet add package Moq")));
        assert!(!is_inspection_call("write", &json!({ "path": "a.cs" })));
        assert!(!is_inspection_call("web_lookup", &json!({ "mode": "search" })));
    }

    #[test]
    fn symbol_hints_resolve_from_nuget_docs() {
        let root = scratch("sym-root");
        let cache = scratch("sym-cache");
        std::fs::create_dir_all(root.join("P")).unwrap();
        std::fs::write(
            root.join("P/P.csproj"),
            r#"<Project><ItemGroup><PackageReference Include="Jellyfin.Controller" Version="10.11.*" /></ItemGroup></Project>"#,
        )
        .unwrap();
        let ctl = cache.join("jellyfin.controller/10.11.11");
        std::fs::create_dir_all(ctl.join("lib/net9.0")).unwrap();
        std::fs::write(ctl.join("jellyfin.controller.nuspec"), r#"<dependency id="Jellyfin.Common" version="10.11.11" />"#).unwrap();
        let com = cache.join("jellyfin.common/10.11.11/lib/net9.0");
        std::fs::create_dir_all(&com).unwrap();
        std::fs::write(
            com.join("MediaBrowser.Common.xml"),
            r#"<member name="T:MediaBrowser.Common.Plugins.BasePlugin`1"></member><member name="T:MediaBrowser.Common.Configuration.IApplicationPaths"></member>"#,
        )
        .unwrap();
        let errs = vec![
            "P/Plugin.cs(8,23): error CS0246: The type or namespace name 'BasePlugin<>' could not be found".to_string(),
            "P/Plugin.cs(9,1): error CS0246: The type or namespace name 'IApplicationPaths' could not be found".to_string(),
            "P/Plugin.cs(9,1): error CS0246: The type or namespace name 'Nope' could not be found".to_string(),
        ];
        let h = dotnet_symbol_hints(&errs, &root, Some(&cache));
        assert_eq!(h.len(), 3);
        assert!(h[0].contains("`BasePlugin<>` is defined in namespace `MediaBrowser.Common.Plugins` (package Jellyfin.Common)"), "{h:?}");
        assert!(h[1].contains("`MediaBrowser.Common.Configuration`"));
        assert!(h[2].contains("not declared"));
        // Local types + attribute suffix + locked-test guidance.
        std::fs::write(root.join("P/PluginConfiguration.cs"), "namespace Acme.Plugin.Configuration;\npublic class PluginConfiguration {}").unwrap();
        let tdir = cache.join("xunit.extensibility.core/2.9.2/lib/netstandard1.1");
        std::fs::create_dir_all(&tdir).unwrap();
        std::fs::write(tdir.join("xunit.core.xml"), r#"<member name="T:Xunit.FactAttribute"></member>"#).unwrap();
        std::fs::write(
            root.join("P/P.csproj"),
            r#"<Project><ItemGroup><PackageReference Include="Jellyfin.Controller" Version="10.11.*" /><PackageReference Include="xunit.extensibility.core" /></ItemGroup></Project>"#,
        )
        .unwrap();
        let mut locked = BTreeMap::new();
        locked.insert("P.Tests/PluginTests.cs".to_string(), "x".to_string());
        let errs = vec![
            "P.Tests/PluginTests.cs(10,10): error CS0246: The type or namespace name 'FactAttribute' could not be found".to_string(),
            "P.Tests/PluginTests.cs(10,10): error CS0246: The type or namespace name 'Fact' could not be found".to_string(),
            "P.Tests/PluginTests.cs(13,30): error CS0246: The type or namespace name 'PluginConfiguration' could not be found".to_string(),
        ];
        let h = dotnet_symbol_hints_locked(&errs, &root, Some(&cache), &locked);
        assert_eq!(h.len(), 2, "{h:?}");
        assert!(h[0].contains("`Xunit`") && h[0].contains("global using Xunit;") && h[0].contains("P.Tests/GlobalUsings.cs"), "{h:?}");
        assert!(h[1].contains("`Acme.Plugin.Configuration` (project P)") && h[1].contains("<ProjectReference>"), "{h:?}");
        assert!(dotnet_symbol_hints(&["error CS1002: ; expected".to_string()], &root, Some(&cache)).is_empty());
        let _ = std::fs::remove_dir_all(root);
        let _ = std::fs::remove_dir_all(cache);
    }

    #[test]
    fn primary_error_skips_noise() {
        let e = vec![
            "Foo.csproj : error NU1102: Unable to find package X with version (>= 9.0.0)".to_string(),
            "Failed to restore Foo.csproj (in 1.2 sec).".to_string(),
        ];
        assert!(primary_error(&e).contains("NU1102"));
        let e2 = vec![e[0].clone(), "Foo.csproj : error NU1605: downgrade".to_string()];
        assert_eq!(
            crate::gates::error_signature(primary_error(&e)),
            crate::gates::error_signature(primary_error(&e2))
        );
        assert_eq!(primary_error(&[]), "");
    }

    #[test]
    fn sdk_to_framework_mapping() {
        assert_eq!(dotnet_target_for("9.0.123 [/usr/share/dotnet/sdk]\n"), Some(("net9.0".into(), "10.11.*")));
        assert_eq!(dotnet_target_for("8.0.400 [/usr/share/dotnet/sdk]\n"), Some(("net8.0".into(), "10.10.*")));
        assert_eq!(
            dotnet_target_for("8.0.400 [/x]\n9.0.100 [/x]\n"),
            Some(("net9.0".into(), "10.11.*"))
        );
        assert_eq!(dotnet_target_for(""), None);
    }

    #[test]
    fn build_errors_are_extracted_and_deduped() {
        let out = "\
  Determining projects to restore...
/wt/Foo/Plugin.cs(12,5): error CS0246: The type or namespace name 'BasePlugin<>' could not be found [/wt/Foo/Foo.csproj]
/wt/Foo/Plugin.cs(12,5): error CS0246: The type or namespace name 'BasePlugin<>' could not be found [/wt/Foo/Foo.csproj::TargetFramework=net9.0]
/wt/Foo/Foo.csproj : error NU1102: Unable to find package Jellyfin.Controller with version (>= 10.12.0)
/wt/Foo/Api.cs(3,1): warning CS8618: Non-nullable property
/wt/Foo/Foo.csproj : warning NU1603: Jellyfin.Model 10.11.0 depends on X (>= 1.0) but X 1.0 was not found
Build FAILED.";
        let errs = extract_build_errors(out, Some("/wt"));
        assert_eq!(
            errs,
            vec![
                "Foo/Plugin.cs(12,5): error CS0246: The type or namespace name 'BasePlugin<>' could not be found".to_string(),
                "Foo/Foo.csproj : error NU1102: Unable to find package Jellyfin.Controller with version (>= 10.12.0)".to_string(),
                "Foo/Foo.csproj : warning NU1603: Jellyfin.Model 10.11.0 depends on X (>= 1.0) but X 1.0 was not found".to_string(),
            ]
        );
        assert!(extract_build_errors("all good\nBuild succeeded.", None).is_empty());
        let rust = extract_build_errors("error[E0308]: mismatched types\n  --> src/a.rs:1:1", None);
        assert_eq!(rust, vec!["error[E0308]: mismatched types".to_string()]);
    }

    #[test]
    fn spec_is_localized_to_worktree() {
        let s = localize_spec(
            "Create a repo at `/home/mickey/jf` with `/home/mickey/jf/Plugin.cs`.",
            Path::new("/home/mickey/jf"),
        );
        assert!(s.starts_with("Create a repo at `.` with `Plugin.cs`."));
        assert!(s.contains("Target repo `/home/mickey/jf` == `.`"));
    }
}
