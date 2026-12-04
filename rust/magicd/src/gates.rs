//! Adversarial & finish gates (native ports).
//!
//! * `build_lessons.py` -> [`detect_stacks`] / [`load_stack_lessons`]:
//!   stack-matched `lessons.md` guidance injected into the Builder prompt.
//! * `theme_verify.py` -> [`verify_theme_file`]: CSS brace balance, `@import`
//!   targets, `branding.xml` well-formedness + its `<CustomCss>` payload.
//! * `adversarial_gate.py::compute_error_signature` -> [`error_signature`].
//! * The Hive finish state machine: [`FinishProgress`] enforces
//!   PLAN -> LOCK -> DIFF -> GATE_1 -> GATE_2 -> GATE_3 with no skipping, and
//!   [`implementation_changes`] backs the DIFF stage (a build that changed
//!   nothing but tests / the plan cannot pass).

use regex::Regex;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

fn re(cell: &'static OnceLock<Regex>, pat: &str) -> &'static Regex {
    cell.get_or_init(|| Regex::new(pat).expect("static regex"))
}

// ===========================================================================
// Lessons (build_lessons.py)
// ===========================================================================

const CSS_GOAL_KEYWORDS: &[&str] = &[
    "css", "theme", "themes", "branding", "branding.xml", "customcss", "custom css", "stylesheet",
    "ui color", "ui colors", "ui colour", "ui colours", "accent color", "accent colour", "jellyfin-web",
];
const SKIP_DIRS: &[&str] = &[".git", "bin", "obj", "node_modules", "venv", ".venv", "target", "build", ".magic"];

/// Infer stack tags (`jellyfin`, `css`, `dotnet`, `docker`, `python`, `go`, `rust`, `c`, `cpp`).
pub fn detect_stacks(goal: &str, root: Option<&Path>) -> Vec<String> {
    static UI_COLOR: OnceLock<Regex> = OnceLock::new();
    let mut tags: Vec<String> = Vec::new();
    let mut add = |t: &str| {
        if !tags.iter().any(|x| x == t) {
            tags.push(t.to_string());
        }
    };
    let hay = goal.to_lowercase();
    let has = |ks: &[&str]| ks.iter().any(|k| hay.contains(k));
    let css_kw = has(CSS_GOAL_KEYWORDS)
        || re(&UI_COLOR, r"\bui\b.*\b(?:colou?rs?|themes?|palette)\b|\b(?:colou?rs?|themes?|palette)\b.*\bui\b").is_match(&hay);
    if css_kw {
        add("css");
        if has(&["branding.xml", "customcss", "custom css", "jellyfin-web"]) {
            add("jellyfin");
        }
    }
    if has(&["jellyfin", "emby", "ihaswebpages", "baseplugin", "linkedalternateversions", "branding.xml", "jellyfin-web"]) {
        add("jellyfin");
        if has(&["ihaswebpages", "baseplugin", "linkedalternateversions", "plugin"]) || !css_kw {
            add("dotnet");
        }
    }
    if has(&["dotnet", "c#", "csharp", ".csproj", "aspnet", "net9", "net8"]) {
        add("dotnet");
    }
    if has(&["docker", "compose", "container", "dockerfile", "unarr", "robofuse"]) {
        add("docker");
    }
    if has(&["python", "pytest", "pyproject", "fastapi", "flask"]) {
        add("python");
    }
    if has(&["golang", "go.mod", "go test", "go build"]) {
        add("go");
    }
    if has(&["rust", "cargo", "crate"]) {
        add("rust");
    }
    if has(&["cmake", "makefile", "gcc", "g++", "clang", "c++", "cpp"]) {
        add("c");
        add("cpp");
    }
    if let Some(root) = root.filter(|r| r.is_dir()) {
        let mut stack = vec![root.to_path_buf()];
        let mut seen = 0usize;
        while let Some(dir) = stack.pop() {
            let Ok(rd) = std::fs::read_dir(&dir) else { continue };
            for e in rd.flatten() {
                seen += 1;
                if seen > 20_000 {
                    break;
                }
                let p = e.path();
                let name = e.file_name().to_string_lossy().to_lowercase();
                if p.is_dir() {
                    if !SKIP_DIRS.contains(&name.as_str()) {
                        stack.push(p);
                    }
                    continue;
                }
                let head = || std::fs::read_to_string(&p).map(|t| t.chars().take(8000).collect::<String>().to_lowercase()).unwrap_or_default();
                if name.ends_with(".csproj") || name.ends_with(".cs") || name.ends_with(".sln") {
                    add("dotnet");
                    let t = head();
                    if t.contains("jellyfin") || t.contains("mediabrowser") {
                        add("jellyfin");
                    }
                } else if name.ends_with(".css") {
                    add("css");
                } else if name == "branding.xml" {
                    add("css");
                    let t = head();
                    if t.contains("customcss") || t.contains("jellyfin") || t.contains("brandingoptions") {
                        add("jellyfin");
                    }
                } else if name == "go.mod" || name.ends_with(".go") {
                    add("go");
                } else if name == "cargo.toml" || name.ends_with(".rs") {
                    add("rust");
                } else if name == "cmakelists.txt" || name == "makefile" || name.ends_with(".c") || name.ends_with(".h") {
                    add("c");
                } else if [".cpp", ".cc", ".cxx", ".hpp"].iter().any(|x| name.ends_with(x)) {
                    add("cpp");
                    add("c");
                } else if name == "pyproject.toml" || name == "requirements.txt" || name.ends_with(".py") {
                    add("python");
                } else if name == "dockerfile" || name.starts_with("docker-compose") || name == "compose.yaml" {
                    add("docker");
                }
            }
        }
    }
    tags
}

/// Matching `lessons.md` sections (most tag overlap first), capped at `max_chars`.
pub fn select_lessons(lessons_md: &str, stacks: &[String], max_chars: usize) -> String {
    static SECTION: OnceLock<Regex> = OnceLock::new();
    if stacks.is_empty() {
        return String::new();
    }
    let sec = re(&SECTION, r"(?m)^##\s+\[([^\]]+)\]\s*(.*?)\s*$");
    let heads: Vec<_> = sec.captures_iter(lessons_md).collect();
    let mut blocks: Vec<(usize, usize, String)> = Vec::new();
    for (i, c) in heads.iter().enumerate() {
        let tags: Vec<String> = c[1].split(',').map(|t| t.trim().to_lowercase()).filter(|t| !t.is_empty()).collect();
        let overlap = tags.iter().filter(|t| stacks.contains(t)).count();
        if overlap == 0 && !tags.iter().any(|t| t == "general") {
            continue;
        }
        let start = c.get(0).unwrap().start();
        let end = heads.get(i + 1).map(|n| n.get(0).unwrap().start()).unwrap_or(lessons_md.len());
        let block = lessons_md[start..end].trim();
        if !block.is_empty() {
            blocks.push((overlap, i, block.to_string()));
        }
    }
    blocks.sort_by(|a, b| b.0.cmp(&a.0).then(a.1.cmp(&b.1)));
    let combined = blocks.into_iter().map(|b| b.2).collect::<Vec<_>>().join("\n\n");
    let mut cut = combined.len().min(max_chars);
    while !combined.is_char_boundary(cut) {
        cut -= 1;
    }
    combined[..cut].trim().to_string()
}

/// Read `<magic_root>/lessons.md` and return the guidance for this build.
pub fn load_stack_lessons(magic_root: &Path, goal: &str, workspace: Option<&Path>) -> String {
    let stacks = detect_stacks(goal, workspace);
    match std::fs::read_to_string(magic_root.join("lessons.md")) {
        Ok(text) => select_lessons(&text, &stacks, 5000),
        Err(_) => String::new(),
    }
}

// ===========================================================================
// Theme verification (theme_verify.py)
// ===========================================================================

pub fn is_theme_file(rel: &str) -> bool {
    let low = rel.to_lowercase();
    low.ends_with(".css") || low.rsplit('/').next() == Some("branding.xml")
}

/// Balanced `{` / `}` outside comments and quoted strings.
pub fn check_css_braces(css: &str) -> Result<(), String> {
    let b = css.as_bytes();
    let (mut depth, mut line, mut i) = (0i64, 1usize, 0usize);
    let mut quote: Option<u8> = None;
    while i < b.len() {
        let c = b[i];
        if c == b'\n' {
            line += 1;
        }
        if let Some(q) = quote {
            if c == b'\\' {
                i += 2;
                continue;
            }
            if c == q {
                quote = None;
            }
        } else if c == b'/' && b.get(i + 1) == Some(&b'*') {
            match css[i + 2..].find("*/") {
                Some(end) => {
                    line += css[i..i + 2 + end].matches('\n').count();
                    i += end + 4;
                    continue;
                }
                None => return Err(format!("unterminated comment starting on line {line}")),
            }
        } else if c == b'"' || c == b'\'' {
            quote = Some(c);
        } else if c == b'{' {
            depth += 1;
        } else if c == b'}' {
            depth -= 1;
            if depth < 0 {
                return Err(format!("unexpected `}}` on line {line}"));
            }
        }
        i += 1;
    }
    if quote.is_some() {
        return Err("unterminated string".into());
    }
    if depth != 0 {
        return Err(format!("{depth} unclosed `{{`"));
    }
    Ok(())
}

/// `(line, url)` for every `@import` outside comments.
pub fn extract_css_imports(css: &str) -> Vec<(usize, String)> {
    static COMMENT: OnceLock<Regex> = OnceLock::new();
    static IMPORT: OnceLock<Regex> = OnceLock::new();
    let stripped = re(&COMMENT, r"(?s)/\*.*?\*/").replace_all(css, |c: &regex::Captures| "\n".repeat(c[0].matches('\n').count()));
    let mut out = Vec::new();
    for (i, l) in stripped.lines().enumerate() {
        for c in re(&IMPORT, r#"(?i)@import\s+(?:url\(\s*)?["']?([^"')\s;]*)["']?\s*\)?"#).captures_iter(l) {
            out.push((i + 1, c[1].trim().to_string()));
        }
    }
    out
}

/// Every `@import` is non-empty and resolvable: local files must exist
/// (relative to `base_dir`), remote URLs must answer with status < 400.
pub async fn check_css_imports(css: &str, base_dir: &Path) -> Result<(), String> {
    for (line, url) in extract_css_imports(css) {
        if url.is_empty() {
            return Err(format!("empty @import on line {line}"));
        }
        if url.starts_with("http://") || url.starts_with("https://") {
            let client = reqwest::Client::builder()
                .timeout(std::time::Duration::from_secs(8))
                .build()
                .map_err(|e| e.to_string())?;
            match client.get(&url).send().await {
                Ok(r) if r.status().as_u16() < 400 => {}
                Ok(r) => return Err(format!("@import {url} (line {line}) returned HTTP {}", r.status())),
                Err(e) => return Err(format!("@import {url} (line {line}) unreachable: {e}")),
            }
        } else if url.starts_with("data:") {
        } else if !base_dir.join(url.trim_start_matches("./")).is_file() {
            return Err(format!("@import {url} (line {line}) points to a missing local file"));
        }
    }
    Ok(())
}

fn xml_unescape(s: &str) -> String {
    s.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", "\"").replace("&apos;", "'").replace("&amp;", "&")
}

/// Minimal XML well-formedness: balanced tags, one root, no stray `&`.
pub fn check_xml_well_formed(xml: &str) -> Result<(), String> {
    static TAG: OnceLock<Regex> = OnceLock::new();
    static AMP: OnceLock<Regex> = OnceLock::new();
    let body = re(&AMP, r"(?s)<!--.*?-->|<!\[CDATA\[.*?\]\]>|<\?.*?\?>|<!DOCTYPE[^>]*>").replace_all(xml, "");
    let mut stack: Vec<String> = Vec::new();
    let mut roots = 0;
    let mut last = 0;
    for m in re(&TAG, r"<(/?)([A-Za-z_][\w.:-]*)([^>]*?)(/?)>").captures_iter(&body) {
        let whole = m.get(0).unwrap();
        let text = &body[last..whole.start()];
        if text.contains('<') {
            return Err("malformed tag".into());
        }
        if text.split('&').skip(1).any(|t| !["lt;", "gt;", "amp;", "quot;", "apos;", "#"].iter().any(|e| t.starts_with(e))) {
            return Err("unescaped `&` in text".into());
        }
        last = whole.end();
        let name = m[2].to_string();
        if &m[1] == "/" {
            match stack.pop() {
                Some(open) if open == name => {}
                Some(open) => return Err(format!("mismatched </{name}>, expected </{open}>")),
                None => return Err(format!("unexpected </{name}>")),
            }
        } else if &m[4] != "/" {
            if stack.is_empty() {
                roots += 1;
            }
            stack.push(name);
        } else if stack.is_empty() {
            roots += 1;
        }
    }
    if body[last..].contains('<') {
        return Err("malformed trailing markup".into());
    }
    if let Some(open) = stack.pop() {
        return Err(format!("unclosed <{open}>"));
    }
    if roots != 1 {
        return Err(format!("expected exactly one root element, found {roots}"));
    }
    Ok(())
}

/// `<CustomCss>` payload of a Jellyfin `branding.xml` (unescaped).
pub fn branding_custom_css(xml: &str) -> Option<String> {
    static CSS: OnceLock<Regex> = OnceLock::new();
    re(&CSS, r"(?s)<CustomCss>(.*?)</CustomCss>").captures(xml).map(|c| {
        let raw = c[1].trim();
        let raw = raw.strip_prefix("<![CDATA[").and_then(|r| r.strip_suffix("]]>")).unwrap_or(raw);
        xml_unescape(raw)
    })
}

/// Verify one theme file on disk (`*.css` or `branding.xml`).
pub async fn verify_theme_file(root: &Path, rel: &str) -> Result<(), String> {
    let path = root.join(rel);
    let text = std::fs::read_to_string(&path).map_err(|e| format!("{rel}: {e}"))?;
    let base = path.parent().map(Path::to_path_buf).unwrap_or_else(|| root.to_path_buf());
    let css = if rel.to_lowercase().ends_with(".css") {
        text
    } else {
        check_xml_well_formed(&text).map_err(|e| format!("{rel}: invalid XML: {e}"))?;
        match branding_custom_css(&text) {
            Some(c) => c,
            None => return Ok(()),
        }
    };
    check_css_braces(&css).map_err(|e| format!("{rel}: CSS {e}"))?;
    check_css_imports(&css, &base).await.map_err(|e| format!("{rel}: {e}"))
}

// ===========================================================================
// Error signature (adversarial_gate.py)
// ===========================================================================

/// Stable 16-hex fingerprint of a failure, ignoring paths, line numbers,
/// addresses, timestamps and durations, so repeats are recognisable.
pub fn error_signature(output: &str) -> String {
    static RULES: OnceLock<Vec<(Regex, &'static str)>> = OnceLock::new();
    let rules = RULES.get_or_init(|| {
        [
            (r"\x1b\[[0-9;]*m", ""),
            (r"\b\d{4}-\d{2}-\d{2}[T ][\d:.]+Z?\b", "<TS>"),
            (r"0x[0-9a-fA-F]+", "<ADDR>"),
            (r"(?:/[\w.@+-]+)+/([\w.@+-]+)", "<PATH>/$1"),
            (r"\bline \d+", "line <N>"),
            (r":\d+(:\d+)?\b", ":<N>"),
            (r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|seconds)\b", "<DUR>"),
            (r"\b[0-9a-f]{7,40}\b", "<HASH>"),
            (r"\b\d+\b", "<N>"),
            (r"[ \t]+", " "),
        ]
        .into_iter()
        .map(|(p, r)| (Regex::new(p).unwrap(), r))
        .collect()
    });
    let mut t = output.to_string();
    for (rx, rep) in rules {
        t = rx.replace_all(&t, *rep).to_string();
    }
    let lines: Vec<&str> = t.lines().map(str::trim).filter(|l| !l.is_empty()).collect();
    let mut h = Sha256::new();
    h.update(lines.join("\n").as_bytes());
    hex::encode(h.finalize())[..16].to_string()
}

// ===========================================================================
// Finish state machine
// ===========================================================================

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum FinishStage {
    Plan,
    Lock,
    Diff,
    Gate1,
    Gate2,
    Gate3,
}

impl FinishStage {
    pub const ORDER: [FinishStage; 6] = [Self::Plan, Self::Lock, Self::Diff, Self::Gate1, Self::Gate2, Self::Gate3];

    pub fn label(self) -> &'static str {
        match self {
            Self::Plan => "PLAN",
            Self::Lock => "LOCK_VERIFY",
            Self::Diff => "DIFF",
            Self::Gate1 => "GATE_1",
            Self::Gate2 => "GATE_2",
            Self::Gate3 => "GATE_3",
        }
    }
}

/// Records passed stages; only the next stage in [`FinishStage::ORDER`] may
/// be passed, and `passed_all` is true only after every stage.
#[derive(Debug, Default)]
pub struct FinishProgress {
    passed: Vec<FinishStage>,
}

impl FinishProgress {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn expected(&self) -> Option<FinishStage> {
        FinishStage::ORDER.get(self.passed.len()).copied()
    }

    pub fn pass(&mut self, stage: FinishStage) -> Result<(), String> {
        match self.expected() {
            Some(exp) if exp == stage => {
                self.passed.push(stage);
                Ok(())
            }
            Some(exp) => Err(format!("finish gate out of order: {} before {}", stage.label(), exp.label())),
            None => Err(format!("finish gate already complete; {} passed twice", stage.label())),
        }
    }

    pub fn passed_all(&self) -> bool {
        self.passed.len() == FinishStage::ORDER.len()
    }

    pub fn passed_labels(&self) -> Vec<&'static str> {
        self.passed.iter().map(|s| s.label()).collect()
    }
}

/// Test / harness paths that never count as an implementation change.
pub fn is_test_or_meta_path(rel: &str, locked: &BTreeMap<String, String>) -> bool {
    let r = rel.trim_start_matches("./");
    if locked.contains_key(r) || r.starts_with(".magic/") {
        return true;
    }
    let name = r.rsplit('/').next().unwrap_or(r);
    let in_test_dir = r.split('/').any(|seg| matches!(seg, "tests" | "test" | "__tests__" | "spec"));
    in_test_dir
        || name.starts_with("test_")
        || name.ends_with("_test.py")
        || name.ends_with("_test.go")
        || name.ends_with("_test.rs")
        || name.contains(".test.")
        || name.contains(".spec.")
        || name == "conftest.py"
}

/// Files changed in the worktree (tracked + untracked) that are real
/// implementation, i.e. not tests, locked files or `.magic/`.
pub fn implementation_changes(root: &Path, locked: &BTreeMap<String, String>) -> Result<Vec<String>, String> {
    let out = std::process::Command::new("git")
        .args(["status", "--porcelain=v1", "--untracked-files=all", "-z"])
        .current_dir(root)
        .output()
        .map_err(|e| format!("git status failed: {e}"))?;
    if !out.status.success() {
        return Err(format!("git status failed: {}", String::from_utf8_lossy(&out.stderr).trim()));
    }
    let raw = String::from_utf8_lossy(&out.stdout);
    let mut files = Vec::new();
    let mut entries = raw.split('\0').filter(|e| !e.is_empty());
    while let Some(e) = entries.next() {
        if e.len() < 4 {
            continue;
        }
        let (code, path) = e.split_at(3);
        if code.starts_with('R') || code.starts_with('C') {
            entries.next(); // rename source
        }
        let path = path.trim().to_string();
        if !is_test_or_meta_path(&path, locked) {
            files.push(path);
        }
    }
    files.sort();
    files.dedup();
    Ok(files)
}

/// SHA-256 of a file (lowercase hex).
pub fn sha256_file(path: &Path) -> Result<String, String> {
    let bytes = std::fs::read(path).map_err(|e| format!("{}: {e}", path.display()))?;
    Ok(hex::encode(Sha256::digest(&bytes)))
}

/// Every locked file still exists with its exact digest.
pub fn verify_locked_hashes(root: &Path, locked: &BTreeMap<String, String>) -> Result<(), String> {
    for (rel, expected) in locked {
        let p: PathBuf = root.join(rel);
        let actual = sha256_file(&p).map_err(|e| format!("locked test '{rel}' missing or unreadable: {e}"))?;
        if !actual.eq_ignore_ascii_case(expected) {
            return Err(format!("locked test '{rel}' was modified (sha256 {actual} != {expected})"));
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stacks_and_lessons() {
        let tags = detect_stacks("fix the Jellyfin branding.xml custom css accent color", None);
        assert!(tags.contains(&"css".to_string()) && tags.contains(&"jellyfin".to_string()));
        assert!(!tags.contains(&"dotnet".to_string()));
        let tags = detect_stacks("write a pytest suite", None);
        assert_eq!(tags, vec!["python".to_string()]);
        let md = "# L\n\n## [python] Py\n1. py rule\n\n## [rust] Rs\n1. rust rule\n\n## [general] All\n1. always\n";
        let out = select_lessons(md, &["python".into()], 5000);
        assert!(out.contains("py rule") && out.contains("always") && !out.contains("rust rule"));
        assert!(out.find("py rule") < out.find("always"));
        assert_eq!(select_lessons(md, &[], 5000), "");
        assert!(select_lessons(md, &["python".into()], 10).len() <= 10);
    }

    #[test]
    fn real_lessons_file_has_python_section() {
        let root = Path::new(concat!(env!("CARGO_MANIFEST_DIR"), "/../.."));
        if root.join("lessons.md").is_file() {
            let l = load_stack_lessons(root, "add a pytest test", None);
            assert!(l.contains("[python]"), "{l}");
        }
    }

    #[test]
    fn css_and_branding_checks() {
        assert!(check_css_braces(".a { color: red; } /* } */ .b { content: \"}\"; }").is_ok());
        assert!(check_css_braces(".a { color: red;").is_err());
        assert!(check_css_braces(".a } {").is_err());
        let imports = extract_css_imports("@import url('theme.css');\n/* @import 'x.css'; */\n@import \"https://e.x/a.css\";");
        assert_eq!(imports, vec![(1, "theme.css".into()), (3, "https://e.x/a.css".into())]);
        let xml = "<?xml version=\"1.0\"?>\n<BrandingOptions><CustomCss>.x &gt; .y { color: red; }</CustomCss><SplashscreenEnabled>false</SplashscreenEnabled></BrandingOptions>";
        assert!(check_xml_well_formed(xml).is_ok());
        assert_eq!(branding_custom_css(xml).unwrap(), ".x > .y { color: red; }");
        assert!(check_xml_well_formed("<a><b></a></b>").is_err());
        assert!(check_xml_well_formed("<a>x & y</a>").is_err());
        assert!(check_xml_well_formed("<a/><b/>").is_err());
        assert!(is_theme_file("web/branding.xml") && is_theme_file("x/Theme.CSS") && !is_theme_file("a.py"));
    }

    #[tokio::test]
    async fn theme_file_on_disk() {
        let dir = std::env::temp_dir().join(format!("magicd-theme-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("base.css"), "body{}").unwrap();
        std::fs::write(dir.join("ok.css"), "@import 'base.css';\n.a{}").unwrap();
        std::fs::write(dir.join("bad.css"), "@import 'missing.css';\n.a{}").unwrap();
        assert!(verify_theme_file(&dir, "ok.css").await.is_ok());
        assert!(verify_theme_file(&dir, "bad.css").await.unwrap_err().contains("missing"));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn error_signature_ignores_noise() {
        let a = error_signature("FAILED /tmp/wt-1/tests/test_x.py:12 AssertionError at 0x7ffd12 after 1.52s");
        let b = error_signature("FAILED /home/m/wt-9/tests/test_x.py:48 AssertionError at 0x5ab after 0.3s");
        let c = error_signature("FAILED /tmp/wt-1/tests/test_x.py:12 KeyError");
        assert_eq!(a, b);
        assert_ne!(a, c);
        assert_eq!(a.len(), 16);
    }

    #[test]
    fn finish_state_machine_enforces_order() {
        let mut p = FinishProgress::new();
        assert!(p.pass(FinishStage::Gate2).is_err(), "cannot jump to tests");
        for s in FinishStage::ORDER {
            assert!(!p.passed_all());
            p.pass(s).unwrap();
        }
        assert!(p.passed_all());
        assert!(p.pass(FinishStage::Gate3).is_err());
        assert_eq!(p.passed_labels(), vec!["PLAN", "LOCK_VERIFY", "DIFF", "GATE_1", "GATE_2", "GATE_3"]);
    }

    #[test]
    fn test_and_meta_paths() {
        let mut locked = BTreeMap::new();
        locked.insert("acceptance_check.py".to_string(), "x".to_string());
        for p in ["tests/test_a.py", "pkg/foo_test.go", "conftest.py", ".magic/PLAN.md", "acceptance_check.py", "web/app.spec.ts"] {
            assert!(is_test_or_meta_path(p, &locked), "{p}");
        }
        for p in ["src/app.py", "first_line.py", "contest.py", "latest.rs"] {
            assert!(!is_test_or_meta_path(p, &locked), "{p}");
        }
    }
}
