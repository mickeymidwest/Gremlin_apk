//! Read-only `web_lookup` tool for the Hive Builder (stuck-loop escape hatch).
//!
//! * `registry` -- exact published versions of a package:
//!   NuGet (`api.nuget.org/v3-flatcontainer/<id>/index.json`) or crates.io
//!   (`crates.io/api/v1/crates/<name>`).
//! * `search` -- top 5 DuckDuckGo HTML results (title / url / stripped
//!   snippet), the same backend Normal Mode uses (`magic_core/web_search.py`).
//!
//! Never mutates anything; every failure degrades to an `ERROR:` string.

use crate::llm::ToolDefinition;
use regex::Regex;
use serde_json::{json, Value};
use std::sync::OnceLock;
use std::time::Duration;

/// Lookups allowed per Hive build, so the Builder cannot loop on search.
pub const MAX_LOOKUPS_PER_BUILD: usize = 3;

const SEARCH_URL: &str = "https://html.duckduckgo.com/html/";
const UA: &str = "Mozilla/5.0 (X11; Linux x86_64) Magic/1.0";
/// crates.io rejects requests without an identifying User-Agent.
const CRATES_UA: &str = "magicd-hive-web-lookup (local build agent)";
const MAX_VERSIONS_SHOWN: usize = 25;

pub fn tool_definition() -> ToolDefinition {
    ToolDefinition::function(
        "web_lookup",
        "READ-ONLY lookup for when a build is stuck (max 3 per build). \
         mode=`registry`: exact published versions of a NuGet (`ecosystem: nuget`) or crates.io (`ecosystem: crates`) package -- use it for NU1101/NU1102/NU1603 or version errors. \
         mode=`search`: top 5 web results (stripped snippets) for an exact compiler error code + message or an API name.",
        json!({
            "type": "object",
            "properties": {
                "mode": { "type": "string", "enum": ["registry", "search"] },
                "package": { "type": "string", "description": "registry mode: package id, e.g. Jellyfin.Controller or serde" },
                "ecosystem": { "type": "string", "enum": ["nuget", "crates"], "description": "registry mode: package registry (defaults from the project type)" },
                "query": { "type": "string", "description": "search mode: exact error code + message, or API/type name" }
            },
            "required": ["mode"]
        }),
    )
}

fn client() -> Result<reqwest::Client, String> {
    reqwest::Client::builder()
        .timeout(Duration::from_secs(12))
        .build()
        .map_err(|e| format!("http client: {e}"))
}

/// Execute a `web_lookup` call. `default_ecosystem` comes from the detected project kind.
pub async fn run(args: &Value, default_ecosystem: &str) -> String {
    let mode = args.get("mode").and_then(|v| v.as_str()).unwrap_or("").trim().to_lowercase();
    match mode.as_str() {
        "registry" => {
            let Some(pkg) = args.get("package").and_then(|v| v.as_str()).map(str::trim).filter(|p| !p.is_empty()) else {
                return "ERROR: registry mode needs `package`".to_string();
            };
            let eco = args
                .get("ecosystem")
                .and_then(|v| v.as_str())
                .map(|s| s.trim().to_lowercase())
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| default_ecosystem.to_string());
            match eco.as_str() {
                "nuget" | "dotnet" | ".net" => nuget_versions(pkg).await,
                "crates" | "cargo" | "rust" | "crates.io" => crate_versions(pkg).await,
                other => format!("ERROR: unknown ecosystem '{other}' (use nuget or crates)"),
            }
        }
        "search" => {
            let Some(q) = args.get("query").and_then(|v| v.as_str()).map(str::trim).filter(|q| !q.is_empty()) else {
                return "ERROR: search mode needs `query`".to_string();
            };
            search(q).await
        }
        other => format!("ERROR: unknown mode '{other}' (use registry or search)"),
    }
}

fn valid_package_id(pkg: &str) -> bool {
    !pkg.is_empty()
        && pkg.len() <= 128
        && pkg.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '-' | '_'))
}

fn is_prerelease(v: &str) -> bool {
    v.contains('-')
}

/// Compact version listing: newest last, prereleases dropped unless there is nothing else.
pub fn format_versions(registry: &str, pkg: &str, versions: &[String], latest_stable: Option<&str>) -> String {
    if versions.is_empty() {
        return format!("{registry}: package '{pkg}' exists but lists no versions");
    }
    let stable: Vec<&String> = versions.iter().filter(|v| !is_prerelease(v)).collect();
    let pool: Vec<&String> = if stable.is_empty() { versions.iter().collect() } else { stable };
    let latest = latest_stable
        .map(str::to_string)
        .unwrap_or_else(|| pool.last().map(|v| v.to_string()).unwrap_or_default());
    let shown: Vec<String> = pool.iter().rev().take(MAX_VERSIONS_SHOWN).rev().map(|v| v.to_string()).collect();
    format!(
        "{registry} `{pkg}`: {} versions published ({} shown, stable only). Latest stable: {latest}\n{}",
        versions.len(),
        shown.len(),
        shown.join(", ")
    )
}

async fn nuget_versions(pkg: &str) -> String {
    if !valid_package_id(pkg) {
        return format!("ERROR: invalid NuGet package id '{pkg}'");
    }
    let url = format!("https://api.nuget.org/v3-flatcontainer/{}/index.json", pkg.to_lowercase());
    let cl = match client() {
        Ok(c) => c,
        Err(e) => return format!("ERROR: {e}"),
    };
    let resp = match cl.get(&url).header("User-Agent", UA).send().await {
        Ok(r) => r,
        Err(e) => return format!("ERROR: NuGet request failed: {e}"),
    };
    if resp.status() == reqwest::StatusCode::NOT_FOUND {
        return format!("NuGet: package '{pkg}' NOT FOUND (check the exact id)");
    }
    if !resp.status().is_success() {
        return format!("ERROR: NuGet HTTP {}", resp.status());
    }
    let body: Value = match resp.json().await {
        Ok(v) => v,
        Err(e) => return format!("ERROR: NuGet response not JSON: {e}"),
    };
    let versions: Vec<String> = body
        .get("versions")
        .and_then(|v| v.as_array())
        .map(|a| a.iter().filter_map(|x| x.as_str().map(str::to_string)).collect())
        .unwrap_or_default();
    format_versions("NuGet", pkg, &versions, None)
}

async fn crate_versions(pkg: &str) -> String {
    if !valid_package_id(pkg) {
        return format!("ERROR: invalid crate name '{pkg}'");
    }
    let url = format!("https://crates.io/api/v1/crates/{pkg}");
    let cl = match client() {
        Ok(c) => c,
        Err(e) => return format!("ERROR: {e}"),
    };
    let resp = match cl.get(&url).header("User-Agent", CRATES_UA).send().await {
        Ok(r) => r,
        Err(e) => return format!("ERROR: crates.io request failed: {e}"),
    };
    if resp.status() == reqwest::StatusCode::NOT_FOUND {
        return format!("crates.io: crate '{pkg}' NOT FOUND (check the exact name)");
    }
    if !resp.status().is_success() {
        return format!("ERROR: crates.io HTTP {}", resp.status());
    }
    let body: Value = match resp.json().await {
        Ok(v) => v,
        Err(e) => return format!("ERROR: crates.io response not JSON: {e}"),
    };
    // API lists newest first; flip to oldest-first like NuGet, dropping yanked.
    let mut versions: Vec<String> = body
        .get("versions")
        .and_then(|v| v.as_array())
        .map(|a| {
            a.iter()
                .filter(|x| !x.get("yanked").and_then(|y| y.as_bool()).unwrap_or(false))
                .filter_map(|x| x.get("num").and_then(|n| n.as_str()).map(str::to_string))
                .collect()
        })
        .unwrap_or_default();
    versions.reverse();
    let latest = body
        .pointer("/crate/max_stable_version")
        .and_then(|v| v.as_str())
        .map(str::to_string);
    format_versions("crates.io", pkg, &versions, latest.as_deref())
}

fn html_unescape(s: &str) -> String {
    static ENT: OnceLock<Regex> = OnceLock::new();
    let ent = ENT.get_or_init(|| Regex::new(r"&(#x[0-9a-fA-F]+|#[0-9]+|[a-zA-Z]+);").expect("static regex"));
    ent.replace_all(s, |c: &regex::Captures| {
        let e = &c[1];
        let ch = if let Some(h) = e.strip_prefix("#x").or_else(|| e.strip_prefix("#X")) {
            u32::from_str_radix(h, 16).ok().and_then(char::from_u32)
        } else if let Some(d) = e.strip_prefix('#') {
            d.parse::<u32>().ok().and_then(char::from_u32)
        } else {
            match e {
                "amp" => Some('&'),
                "lt" => Some('<'),
                "gt" => Some('>'),
                "quot" => Some('"'),
                "apos" => Some('\''),
                "nbsp" => Some(' '),
                _ => None,
            }
        };
        ch.map(|c| c.to_string()).unwrap_or_else(|| c[0].to_string())
    })
    .to_string()
}

fn clean(s: &str) -> String {
    static TAG: OnceLock<Regex> = OnceLock::new();
    static WS: OnceLock<Regex> = OnceLock::new();
    let tag = TAG.get_or_init(|| Regex::new(r#"<(?:"[^"]*"|'[^']*'|[^>"'])*>"#).expect("static regex"));
    let ws = WS.get_or_init(|| Regex::new(r"\s+").expect("static regex"));
    ws.replace_all(&html_unescape(&tag.replace_all(s, " ")), " ").trim().to_string()
}

fn percent_decode(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'%' && i + 2 < b.len() {
            let hex = |c: u8| (c as char).to_digit(16);
            if let (Some(h), Some(l)) = (hex(b[i + 1]), hex(b[i + 2])) {
                out.push((h * 16 + l) as u8);
                i += 3;
                continue;
            }
        }
        out.push(if b[i] == b'+' { b' ' } else { b[i] });
        i += 1;
    }
    String::from_utf8_lossy(&out).to_string()
}

fn unwrap_ddg_redirect(href: &str) -> String {
    static UDDG: OnceLock<Regex> = OnceLock::new();
    let re = UDDG.get_or_init(|| Regex::new(r"uddg=([^&]+)").expect("static regex"));
    if let Some(c) = re.captures(href) {
        return percent_decode(&c[1]);
    }
    if href.starts_with("http") {
        href.to_string()
    } else {
        format!("https:{href}")
    }
}

/// Parse DuckDuckGo's HTML results page into `(title, url, snippet)`, pairing
/// each snippet with its own result block.
pub fn parse_ddg_html(body: &str, limit: usize) -> Vec<(String, String, String)> {
    static RESULT: OnceLock<Regex> = OnceLock::new();
    static SNIPPET: OnceLock<Regex> = OnceLock::new();
    let result = RESULT.get_or_init(|| {
        Regex::new(r#"(?s)<a rel="nofollow" class="result__a" href="([^"]+)"[^>]*>(.*?)</a>"#).expect("static regex")
    });
    let snippet = SNIPPET.get_or_init(|| Regex::new(r#"(?s)<a class="result__snippet"[^>]*>(.*?)</a>"#).expect("static regex"));
    let matches: Vec<regex::Captures> = result.captures_iter(body).collect();
    let mut out = Vec::new();
    for (i, m) in matches.iter().take(limit).enumerate() {
        let whole = m.get(0).unwrap();
        let seg_end = matches.get(i + 1).map(|n| n.get(0).unwrap().start()).unwrap_or(body.len());
        let snip = snippet
            .captures(&body[whole.end()..seg_end])
            .map(|c| clean(&c[1]))
            .unwrap_or_default();
        out.push((clean(&m[2]), unwrap_ddg_redirect(&html_unescape(&m[1])), snip));
    }
    out
}

async fn search(query: &str) -> String {
    let q: String = query.chars().take(300).collect();
    let cl = match client() {
        Ok(c) => c,
        Err(e) => return format!("ERROR: {e}"),
    };
    let resp = match cl
        .post(SEARCH_URL)
        .header("User-Agent", UA)
        .form(&[("q", q.as_str())])
        .send()
        .await
    {
        Ok(r) => r,
        Err(e) => return format!("ERROR: web search failed: {e}"),
    };
    if !resp.status().is_success() {
        return format!("ERROR: web search HTTP {}", resp.status());
    }
    let body = match resp.text().await {
        Ok(b) => b,
        Err(e) => return format!("ERROR: web search body: {e}"),
    };
    let hits = parse_ddg_html(&body, 5);
    if hits.is_empty() {
        return format!("No web results for: {q}");
    }
    let mut out = format!("Top {} web results for: {q}\n", hits.len());
    for (i, (title, url, snip)) in hits.iter().enumerate() {
        let snip: String = snip.chars().take(400).collect();
        out.push_str(&format!("{}. {title}\n   {url}\n   {snip}\n", i + 1));
    }
    out
}

/// The most useful thing to look up for a set of extracted build errors: a
/// NuGet package id named by an `NU1xxx` error (registry), else the first
/// error code with its message (search).
pub fn suggest_lookup(errors: &[String]) -> Option<String> {
    static NU_PKG: OnceLock<Regex> = OnceLock::new();
    static CODE: OnceLock<Regex> = OnceLock::new();
    let nu_pkg = NU_PKG.get_or_init(|| {
        Regex::new(r"error NU1\d{3}:.*?(?:package|find)\s+'?([A-Za-z][A-Za-z0-9._-]+?)'?\s+(?:with|\(|version|[0-9])")
            .expect("static regex")
    });
    let code = CODE.get_or_init(|| Regex::new(r"\b((?:error|warning)\s+(?:CS|NU|MSB|NETSDK)\d{3,5}|error\[E\d{4}\])\s*:?\s*(.*)$").expect("static regex"));
    for e in errors {
        if let Some(c) = nu_pkg.captures(e) {
            return Some(format!("web_lookup(mode=\"registry\", ecosystem=\"nuget\", package=\"{}\")", &c[1]));
        }
    }
    for e in errors {
        if let Some(c) = code.captures(e) {
            let code_id = c[1].split_whitespace().last().unwrap_or(&c[1]).to_string();
            let msg: String = c[2].chars().take(120).collect();
            return Some(format!("web_lookup(mode=\"search\", query=\"{code_id} {}\")", msg.replace('"', "'")));
        }
    }
    errors
        .first()
        .map(|e| format!("web_lookup(mode=\"search\", query=\"{}\")", e.chars().take(140).collect::<String>().replace('"', "'")))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ddg_html_parsing_pairs_snippets_and_unwraps_redirects() {
        let html = r#"
<a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Flearn.microsoft.com%2Fcs0246&amp;rut=x">CS0246 &amp; <b>friends</b></a>
<a class="result__snippet" href="x">The type or namespace <b>could not</b> be found</a>
<a rel="nofollow" class="result__a" href="https://example.com/b">No snippet</a>
<a rel="nofollow" class="result__a" href="https://example.com/c">Third</a>
<a class="result__snippet" href="y">third snippet</a>"#;
        let hits = parse_ddg_html(html, 5);
        assert_eq!(hits.len(), 3);
        assert_eq!(hits[0].0, "CS0246 & friends");
        assert_eq!(hits[0].1, "https://learn.microsoft.com/cs0246");
        assert_eq!(hits[0].2, "The type or namespace could not be found");
        assert_eq!(hits[1].2, "", "snippet must not leak from the next block");
        assert_eq!(hits[2].2, "third snippet");
        assert_eq!(parse_ddg_html(html, 1).len(), 1);
    }

    #[test]
    fn version_formatting_prefers_stable() {
        let v: Vec<String> = ["10.10.0", "10.11.0-rc1", "10.11.0", "10.11.11"].iter().map(|s| s.to_string()).collect();
        let s = format_versions("NuGet", "Jellyfin.Controller", &v, None);
        assert!(s.contains("Latest stable: 10.11.11"));
        assert!(s.contains("10.10.0, 10.11.0, 10.11.11"));
        assert!(!s.contains("rc1"));
    }

    #[test]
    fn package_ids_are_validated() {
        assert!(valid_package_id("Jellyfin.Controller"));
        assert!(valid_package_id("serde_json"));
        assert!(!valid_package_id("../etc"));
        assert!(!valid_package_id("a/b"));
        assert!(!valid_package_id(""));
    }

    #[test]
    fn lookup_suggestion_from_errors() {
        let nu = vec!["Foo.csproj : error NU1102: Unable to find package Jellyfin.Controller with version (>= 10.12.0)".to_string()];
        assert_eq!(
            suggest_lookup(&nu).unwrap(),
            "web_lookup(mode=\"registry\", ecosystem=\"nuget\", package=\"Jellyfin.Controller\")"
        );
        let cs = vec!["Plugin.cs(3,1): error CS0246: The type or namespace name 'IHasWebPages' could not be found".to_string()];
        let s = suggest_lookup(&cs).unwrap();
        assert!(s.starts_with("web_lookup(mode=\"search\", query=\"CS0246 The type or namespace name 'IHasWebPages'"));
        assert_eq!(suggest_lookup(&[]), None);
    }

    #[test]
    fn entities_and_percent_decoding() {
        assert_eq!(html_unescape("a &lt;b&gt; &#39;c&#x27; &amp;"), "a <b> 'c' &");
        assert_eq!(percent_decode("https%3A%2F%2Fx.org%2Fa%20b"), "https://x.org/a b");
    }
}
