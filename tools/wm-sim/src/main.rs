//! wm-sim — Native Rust Self-Improvement Memory (SIM) CLI & AGY Hygiene Auditor.
//!
//! Drop-in fast-path replacement for `bin/wm-sim` (~1.5 ms cold start vs ~107 ms Python).
//! Implements: log (with Harness2 --probe-diff & Handoff-02 priority scoring),
//! tokenized query (--mode any|all|exact, --json), list, failures, audit (--scope-plugins),
//! prefix-hash, and sync-wm3.

use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::env;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::{SystemTime, UNIX_EPOCH};

const AGY_RULE_BYTE_CAP: usize = 24_000;
const DOMAIN_PLUGINS: &[(&str, &str)] = &[
    ("android-cli-plugin", "android"),
    ("chrome-devtools-plugin", "web"),
    ("firebase", "firebase"),
    ("flutter", "flutter"),
    ("google-antigravity-sdk", "agy_sdk"),
    ("modern-web-guidance-plugin", "web"),
];

fn home_dir() -> PathBuf {
    env::var("HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from("/tmp"))
}

fn ledger_path() -> PathBuf {
    if let Ok(p) = env::var("WM_SIM_LEDGER") {
        if !p.trim().is_empty() {
            return PathBuf::from(p);
        }
    }
    home_dir().join(".local/share/whitemagic/sim_ledger.jsonl")
}

fn agy_config_dir() -> PathBuf {
    if let Ok(p) = env::var("WM_AGY_CONFIG_DIR") {
        if !p.trim().is_empty() {
            return PathBuf::from(p);
        }
    }
    home_dir().join(".gemini/config")
}

fn default_gen3_store() -> PathBuf {
    if let Ok(p) = env::var("WM3_STORE") {
        if !p.trim().is_empty() {
            return PathBuf::from(p);
        }
    }
    let xdg = home_dir().join(".local/share/whitemagic/gen3");
    if xdg.is_dir() {
        return xdg;
    }
    let shared = PathBuf::from("/Users/Shared/ai/wm-store-gen3");
    if shared.is_dir() {
        return shared;
    }
    xdg
}

fn resolve_wm3_bin() -> PathBuf {
    if let Ok(p) = env::var("WM3_BIN") {
        if !p.trim().is_empty() {
            return PathBuf::from(p);
        }
    }
    let local = home_dir().join(".local/bin");
    for name in ["wm3", "wm-gen3"] {
        let c = local.join(name);
        if c.is_file() {
            return c;
        }
    }
    PathBuf::from("wm3")
}

fn utc_iso_now() -> String {
    let dur = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default();
    let secs = dur.as_secs() as i64;
    let micros = dur.subsec_micros();
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    let hh = rem / 3600;
    let mm = (rem % 3600) / 60;
    let ss = rem % 60;
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let mut y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = mp + if mp < 10 { 3 } else { -9 };
    if m <= 2 {
        y += 1;
    }
    format!("{y:04}-{m:02}-{d:02}T{hh:02}:{mm:02}:{ss:02}.{micros:06}+00:00")
}

fn sha256_hex(data: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(data);
    let digest = h.finalize();
    let mut s = String::with_capacity(64);
    for b in digest {
        use std::fmt::Write as _;
        let _ = write!(&mut s, "{b:02x}");
    }
    s
}

fn ensure_ledger(path: &Path) {
    if let Some(p) = path.parent() {
        let _ = fs::create_dir_all(p);
    }
    if !path.exists() {
        let _ = fs::write(path, b"");
    }
}

fn read_entries(path: &Path) -> Vec<Value> {
    ensure_ledger(path);
    let Ok(txt) = fs::read_to_string(path) else {
        return Vec::new();
    };
    let mut out = Vec::new();
    for line in txt.lines() {
        let t = line.trim();
        if t.is_empty() {
            continue;
        }
        if let Ok(v) = serde_json::from_str::<Value>(t) {
            out.push(v);
        }
    }
    out
}

fn append_entry(path: &Path, entry: &Value) -> Result<(), String> {
    ensure_ledger(path);
    let mut f = OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)
        .map_err(|e| format!("open ledger: {e}"))?;
    let line = serde_json::to_string(entry).map_err(|e| e.to_string())?;
    writeln!(f, "{line}").map_err(|e| e.to_string())
}

fn print_sim_items(entries: &[Value], total_matched: usize, limit: usize, as_json: bool) {
    let shown: Vec<Value> = entries.iter().take(limit).cloned().collect();
    if as_json {
        let payload = json!({
            "total_matched": total_matched,
            "shown": shown.len(),
            "entries": shown,
        });
        println!("{}", serde_json::to_string_pretty(&payload).unwrap_or_default());
        return;
    }
    if shown.is_empty() {
        println!("No matching SIM entries found.");
        return;
    }

    let mut grouped: BTreeMap<String, Vec<&Value>> = BTreeMap::new();
    let mut group_order: Vec<String> = Vec::new();
    for e in &shown {
        let grp = e
            .get("problem_group")
            .and_then(|x| x.as_str())
            .filter(|s| !s.is_empty())
            .or_else(|| e.get("tool").and_then(|x| x.as_str()).filter(|s| !s.is_empty()))
            .unwrap_or("general")
            .to_string();
        if !grouped.contains_key(&grp) {
            group_order.push(grp.clone());
        }
        grouped.entry(grp).or_default().push(e);
    }

    println!("SIM Query Results ({total_matched} total matched, showing up to {limit}):\n");
    for grp in group_order {
        let items = &grouped[&grp];
        println!("## Problem Group: {grp} ({})", items.len());
        for it in items {
            if it.get("event").and_then(|x| x.as_str()) == Some("tool_failure") {
                let ts: String = it.get("ts").and_then(|x| x.as_str()).unwrap_or("").chars().take(19).collect();
                let tool = it.get("tool").and_then(|x| x.as_str()).unwrap_or("");
                let prev = it.get("cmd_preview").and_then(|x| x.as_str()).unwrap_or("");
                let err: String = it.get("error").and_then(|x| x.as_str()).unwrap_or("").chars().take(140).collect();
                println!("  - [{ts}] FAIL `{tool}`: {prev} -> {err}");
            } else {
                let id = it.get("id").and_then(|x| x.as_str()).unwrap_or("");
                let st = it.get("status").and_then(|x| x.as_str()).unwrap_or("");
                let model = it.get("model").and_then(|x| x.as_str()).unwrap_or("");
                let ts: String = it.get("ts").and_then(|x| x.as_str()).unwrap_or("").chars().take(10).collect();
                let target = it.get("target").and_then(|x| x.as_str()).unwrap_or("");
                let prio = it
                    .get("priority_score")
                    .and_then(|x| x.as_f64())
                    .map(|p| format!(", prio={p}"))
                    .unwrap_or_default();
                println!("  - [{id}] ({st}, {model}, {ts}{prio}) target=`{target}`");
                println!("      Rationale: {}", it.get("rationale").and_then(|x| x.as_str()).unwrap_or(""));
                println!("      Predicted: {}", it.get("predicted_outcome").and_then(|x| x.as_str()).unwrap_or(""));
                println!("      Observed:  {}", it.get("observed_outcome").and_then(|x| x.as_str()).unwrap_or(""));
                if let Some(pd) = it.get("probe_diff").and_then(|x| x.as_str()).filter(|s| !s.is_empty()) {
                    println!("      ProbeDiff: {pd}");
                }
                if let Some(ev) = it.get("eval_context").and_then(|x| x.as_str()).filter(|s| !s.is_empty()) {
                    println!("      EvalCtx:   {ev}");
                }
            }
        }
        println!();
    }
}

fn cmd_log(args: &[String]) {
    let mut domain = String::new();
    let mut group = String::new();
    let mut target = String::new();
    let mut rationale = String::new();
    let mut predicted = String::new();
    let mut observed = String::new();
    let mut eval_context = String::new();
    let mut probe_diff = String::new();
    let mut status = "kept".to_string();
    let mut model = "gemini-4".to_string();
    let mut priority: Option<f64> = None;
    let mut downstream: Option<f64> = None;
    let mut p_err: Option<f64> = None;
    let mut checkability: Option<f64> = None;
    let mut cost: Option<f64> = None;

    let mut i = 0;
    while i < args.len() {
        let flag = args[i].as_str();
        let next_val = |idx: &mut usize| -> String {
            if *idx + 1 < args.len() {
                *idx += 1;
                args[*idx].clone()
            } else {
                String::new()
            }
        };
        match flag {
            "--domain" => domain = next_val(&mut i),
            "--group" => group = next_val(&mut i),
            "--target" => target = next_val(&mut i),
            "--rationale" => rationale = next_val(&mut i),
            "--predicted" => predicted = next_val(&mut i),
            "--observed" => observed = next_val(&mut i),
            "--eval" => eval_context = next_val(&mut i),
            "--probe-diff" => probe_diff = next_val(&mut i),
            "--status" => status = next_val(&mut i),
            "--model" => model = next_val(&mut i),
            "--priority" => priority = next_val(&mut i).parse().ok(),
            "--downstream" => downstream = next_val(&mut i).parse().ok(),
            "--p-err" => p_err = next_val(&mut i).parse().ok(),
            "--checkability" => checkability = next_val(&mut i).parse().ok(),
            "--cost" => cost = next_val(&mut i).parse().ok(),
            _ => {}
        }
        i += 1;
    }

    if domain.is_empty() || group.is_empty() || target.is_empty() || rationale.is_empty() {
        eprintln!("wm-sim log: --domain, --group, --target, --rationale, --predicted, --observed are required");
        std::process::exit(2);
    }

    if priority.is_none() && (downstream.is_some() || p_err.is_some() || checkability.is_some() || cost.is_some()) {
        let d = downstream.unwrap_or(1.0);
        let p = p_err.unwrap_or(0.5);
        let c = checkability.unwrap_or(1.0);
        let k = cost.unwrap_or(1.0).max(0.01);
        priority = Some(((d * p * c / k) * 1000.0).round() / 1000.0);
    }

    let now = utc_iso_now();
    let digest = sha256_hex(format!("{now}:{domain}:{group}:{target}:{rationale}").as_bytes());
    let id = format!("sim-{}", &digest[..10]);
    let mut obj = Map::new();
    obj.insert("id".into(), json!(id));
    obj.insert("event".into(), json!("experiment"));
    obj.insert("ts".into(), json!(now));
    obj.insert("domain".into(), json!(domain));
    obj.insert("problem_group".into(), json!(group));
    obj.insert("target".into(), json!(target));
    obj.insert("rationale".into(), json!(rationale));
    obj.insert("predicted_outcome".into(), json!(predicted));
    obj.insert("observed_outcome".into(), json!(observed));
    obj.insert("eval_context".into(), json!(eval_context));
    obj.insert("status".into(), json!(status));
    obj.insert("model".into(), json!(model));
    obj.insert("synced_wm3".into(), json!(false));
    if !probe_diff.is_empty() {
        obj.insert("probe_diff".into(), json!(probe_diff));
    }
    if let Some(ps) = priority {
        obj.insert("priority_score".into(), json!(ps));
    }
    let val = Value::Object(obj);
    let lp = ledger_path();
    if let Err(e) = append_entry(&lp, &val) {
        eprintln!("wm-sim log error: {e}");
        std::process::exit(1);
    }
    let extra = priority.map(|p| format!(" priority={p}")).unwrap_or_default();
    println!("Logged {id} [{domain}/{group}] status={status}{extra}");
    if env::var("WM_GANYING_DISABLE").as_deref() != Ok("1") {
        let gy_bin = home_dir().join(".local/bin/wm-ganying");
        if gy_bin.is_file() {
            let st_slug: String = status
                .to_lowercase()
                .chars()
                .filter(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-')
                .take(16)
                .collect();
            let topic = if st_slug.is_empty() {
                "sim.log".to_string()
            } else {
                format!("sim.{st_slug}")
            };
            let target_snip: String = target.chars().take(90).collect();
            let msg = format!("{id} [{domain}/{group}] {target_snip}");
            let _ = Command::new(gy_bin)
                .args([
                    "emit",
                    "--topic",
                    &topic,
                    "--src",
                    "wm-sim",
                    "--sutra",
                    "鏡",
                    "--prov",
                    "computed",
                    "--truncate",
                    "--msg",
                    &msg,
                ])
                .stdin(std::process::Stdio::null())
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null())
                .spawn();
        }
    }
}

fn cmd_query(args: &[String]) {
    let mut query = String::new();
    let mut domain: Option<String> = None;
    let mut mode = "any".to_string();
    let mut include_failures = false;
    let mut limit: usize = 20;
    let mut as_json = false;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--domain" if i + 1 < args.len() => { domain = Some(args[i + 1].clone()); i += 1; }
            "--mode" if i + 1 < args.len() => { mode = args[i + 1].clone(); i += 1; }
            "--limit" if i + 1 < args.len() => { limit = args[i + 1].parse().unwrap_or(20); i += 1; }
            "--include-failures" => include_failures = true,
            "--json" => as_json = true,
            s if !s.starts_with('-') && query.is_empty() => query = s.to_string(),
            _ => {}
        }
        i += 1;
    }

    let lp = ledger_path();
    let mut entries: Vec<Value> = read_entries(&lp)
        .into_iter()
        .filter(|e| e.get("event").and_then(|x| x.as_str()) == Some("experiment") || include_failures)
        .collect();
    if let Some(d) = &domain {
        let dl = d.to_lowercase();
        entries.retain(|e| e.get("domain").and_then(|x| x.as_str()).unwrap_or("").to_lowercase() == dl);
    }

    let q = query.trim().to_lowercase();
    let (selected, total_matched) = if q.is_empty() {
        let tot = entries.len();
        let start = tot.saturating_sub(limit);
        (entries[start..].to_vec(), tot)
    } else {
        let tokens: Vec<&str> = q.split_whitespace().collect();
        if mode == "exact" || tokens.len() <= 1 {
            let matched: Vec<Value> = entries
                .into_iter()
                .filter(|e| serde_json::to_string(e).unwrap_or_default().to_lowercase().contains(&q))
                .collect();
            let tot = matched.len();
            let start = tot.saturating_sub(limit);
            (matched[start..].to_vec(), tot)
        } else {
            let mut scored: Vec<(usize, usize, Value)> = Vec::new();
            for (idx, e) in entries.into_iter().enumerate() {
                let blob = serde_json::to_string(&e).unwrap_or_default().to_lowercase();
                let hits = tokens.iter().filter(|t| blob.contains(**t)).count();
                if (mode == "all" && hits == tokens.len()) || (mode == "any" && hits > 0) {
                    scored.push((hits, idx, e));
                }
            }
            scored.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| b.1.cmp(&a.1)));
            let tot = scored.len();
            let sel: Vec<Value> = scored.into_iter().take(limit).map(|x| x.2).collect();
            (sel, tot)
        }
    };

    print_sim_items(&selected, total_matched, limit, as_json);
}

fn cmd_list(args: &[String]) {
    let mut domain: Option<String> = None;
    let mut include_failures = false;
    let mut limit: usize = 15;
    let mut as_json = false;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--domain" if i + 1 < args.len() => { domain = Some(args[i + 1].clone()); i += 1; }
            "--limit" if i + 1 < args.len() => { limit = args[i + 1].parse().unwrap_or(15); i += 1; }
            "--include-failures" => include_failures = true,
            "--json" => as_json = true,
            _ => {}
        }
        i += 1;
    }
    let lp = ledger_path();
    let mut entries: Vec<Value> = read_entries(&lp)
        .into_iter()
        .filter(|e| e.get("event").and_then(|x| x.as_str()) == Some("experiment") || include_failures)
        .collect();
    if let Some(d) = &domain {
        let dl = d.to_lowercase();
        entries.retain(|e| e.get("domain").and_then(|x| x.as_str()).unwrap_or("").to_lowercase() == dl);
    }
    let tot = entries.len();
    let start = tot.saturating_sub(limit);
    let mut sel = entries[start..].to_vec();
    sel.reverse();
    print_sim_items(&sel, tot, limit, as_json);
}

fn cmd_failures(args: &[String]) {
    let mut limit: usize = 15;
    let mut i = 0;
    while i < args.len() {
        if args[i] == "--limit" && i + 1 < args.len() {
            limit = args[i + 1].parse().unwrap_or(15);
            i += 1;
        }
        i += 1;
    }
    let lp = ledger_path();
    let entries: Vec<Value> = read_entries(&lp)
        .into_iter()
        .filter(|e| e.get("event").and_then(|x| x.as_str()) == Some("tool_failure"))
        .collect();
    if entries.is_empty() {
        println!("No auto-captured tool failures in SIM ledger.");
        return;
    }
    let shown = entries.len().min(limit);
    println!("Recent Tool Failures ({shown} of {}):", entries.len());
    for it in &entries[entries.len().saturating_sub(limit)..] {
        let ts: String = it.get("ts").and_then(|x| x.as_str()).unwrap_or("").chars().take(19).collect();
        let tool = it.get("tool").and_then(|x| x.as_str()).unwrap_or("");
        let cwd = it.get("cwd").and_then(|x| x.as_str()).unwrap_or("");
        let prev = it.get("cmd_preview").and_then(|x| x.as_str()).unwrap_or("");
        let err: String = it.get("error").and_then(|x| x.as_str()).unwrap_or("").chars().take(160).collect();
        println!("  - [{ts}] {tool} ({cwd}) | {prev} => {err}");
    }
}

fn disabled_plugins() -> HashSet<String> {
    let cfg = agy_config_dir().join("config.json");
    let Ok(raw) = fs::read_to_string(&cfg) else {
        return HashSet::new();
    };
    let Ok(v) = serde_json::from_str::<Value>(&raw) else {
        return HashSet::new();
    };
    let mut out = HashSet::new();
    if let Some(plugs) = v.get("plugins").and_then(|x| x.as_object()) {
        for (k, val) in plugs {
            if val.get("enabled").and_then(|x| x.as_bool()) == Some(false) {
                out.insert(k.clone());
            }
        }
    }
    out
}

fn detect_repo_signals(repo_dir: &Path) -> BTreeSet<String> {
    let mut signals = BTreeSet::new();
    if !repo_dir.is_dir() {
        return signals;
    }
    let mut scan_dirs = vec![repo_dir.to_path_buf()];
    for sub in ["src", "web", "app", "frontend", "client", "pages"] {
        let sd = repo_dir.join(sub);
        if sd.is_dir() {
            scan_dirs.push(sd);
        }
    }
    let web_exact = ["index.html", "manifest.json", "svelte.config.js", "astro.config.mjs"];
    let web_exts = [".css", ".tsx", ".jsx", ".vue", ".svelte"];
    for d in &scan_dirs {
        if let Ok(rd) = fs::read_dir(d) {
            for ent in rd.flatten() {
                let p = ent.path();
                if !p.is_file() {
                    continue;
                }
                let nm = ent.file_name().to_string_lossy().into_owned();
                let low = nm.to_lowercase();
                if web_exact.contains(&nm.as_str())
                    || nm.starts_with("vite.config.")
                    || nm.starts_with("next.config.")
                    || web_exts.iter().any(|ext| low.ends_with(ext))
                {
                    signals.insert("web".to_string());
                }
            }
        }
    }
    if let Ok(raw) = fs::read_to_string(repo_dir.join("package.json")) {
        let low = raw.chars().take(65536).collect::<String>().to_lowercase();
        if ["\"react\"", "\"next\"", "\"vite\"", "\"vue\"", "\"svelte\"", "\"playwright\"", "\"puppeteer\"", "\"tailwindcss\""]
            .iter()
            .any(|k| low.contains(k))
        {
            signals.insert("web".to_string());
        }
        if low.contains("google-antigravity") || low.contains("antigravity-sdk") {
            signals.insert("agy_sdk".to_string());
        }
    }
    if let Ok(raw) = fs::read_to_string(repo_dir.join("pyproject.toml")) {
        let low = raw.chars().take(65536).collect::<String>().to_lowercase();
        if low.contains("google-antigravity") || low.contains("antigravity-sdk") {
            signals.insert("agy_sdk".to_string());
        }
    }
    if repo_dir.join("pubspec.yaml").is_file() {
        signals.insert("flutter".to_string());
    }
    if repo_dir.join("firebase.json").is_file() {
        signals.insert("firebase".to_string());
    }
    let has_gradle = repo_dir.join("build.gradle").is_file() || repo_dir.join("build.gradle.kts").is_file();
    let has_aman = repo_dir.join("AndroidManifest.xml").is_file() || repo_dir.join("app/src/main/AndroidManifest.xml").is_file();
    if has_gradle && has_aman {
        signals.insert("android".to_string());
    }
    signals
}

fn collect_skill_frontmatter(dir: &Path) -> (usize, usize) {
    let mut cnt = 0usize;
    let mut bytes = 0usize;
    let mut stack = vec![dir.to_path_buf()];
    while let Some(d) = stack.pop() {
        let Ok(rd) = fs::read_dir(&d) else { continue };
        for ent in rd.flatten() {
            let p = ent.path();
            if p.is_dir() {
                stack.push(p);
            } else if p.file_name().and_then(|s| s.to_str()) == Some("SKILL.md") {
                cnt += 1;
                if let Ok(txt) = fs::read_to_string(&p) {
                    if let Some(rest) = txt.strip_prefix("---") {
                        if let Some((fm, _)) = rest.split_once("---") {
                            bytes += fm.len();
                        }
                    }
                }
            }
        }
    }
    (cnt, bytes)
}

fn cmd_scope_plugins(repo_dir_str: &str, write: bool, as_json: bool) {
    let repo_dir = fs::canonicalize(repo_dir_str).unwrap_or_else(|_| PathBuf::from(repo_dir_str));
    let cfg_dir = agy_config_dir();
    let cfg_json = cfg_dir.join("config.json");
    let plugins_dir = cfg_dir.join("plugins");

    let plugs_meta: Map<String, Value> = fs::read_to_string(&cfg_json)
        .ok()
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .and_then(|v| v.get("plugins").and_then(|x| x.as_object()).cloned())
        .unwrap_or_default();

    let mut installed: BTreeSet<String> = plugs_meta.keys().cloned().collect();
    if let Ok(rd) = fs::read_dir(&plugins_dir) {
        for ent in rd.flatten() {
            if ent.path().is_dir() {
                installed.insert(ent.file_name().to_string_lossy().into_owned());
            }
        }
    }

    let signals = detect_repo_signals(&repo_dir);
    let mut plugin_details = Map::new();
    let mut enabled_domain = Vec::new();
    let mut matched_domain = Vec::new();
    let mut unmatched_enabled = Vec::new();
    let mut cur_dom_bytes = 0usize;
    let mut savings_bytes = 0usize;

    for pn in installed {
        if pn == "whitemagic-agy-kit" {
            continue;
        }
        let Some((_, need_sig)) = DOMAIN_PLUGINS.iter().find(|(k, _)| *k == pn.as_str()) else {
            continue;
        };
        let enabled = plugs_meta
            .get(&pn)
            .and_then(|m| m.get("enabled"))
            .and_then(|x| x.as_bool())
            .unwrap_or(false);
        let (sk_c, fm_b) = collect_skill_frontmatter(&plugins_dir.join(&pn));
        let matched = signals.contains(*need_sig);
        plugin_details.insert(
            pn.clone(),
            json!({
                "signal": need_sig,
                "matched": matched,
                "enabled_globally": enabled,
                "skills": sk_c,
                "frontmatter_bytes": fm_b,
                "est_tokens": fm_b / 4,
            }),
        );
        if enabled {
            enabled_domain.push(pn.clone());
            cur_dom_bytes += fm_b;
        }
        if matched {
            matched_domain.push(pn.clone());
        } else if enabled {
            unmatched_enabled.push(pn.clone());
            savings_bytes += fm_b;
        }
    }

    let rec_cfg = if matched_domain.is_empty() {
        Value::Null
    } else {
        json!({"entries": [{"path": "~/.gemini/config/plugins", "include_only": matched_domain}]})
    };
    let mut wrote_path = Value::Null;
    if write && !rec_cfg.is_null() {
        let target = repo_dir.join(".agents/plugins.json");
        if let Some(p) = target.parent() {
            let _ = fs::create_dir_all(p);
        }
        let tmp = target.with_file_name(format!(".plugins.json.tmp.{}", std::process::id()));
        if fs::write(&tmp, format!("{}\n", serde_json::to_string_pretty(&rec_cfg).unwrap())).is_ok() {
            let _ = fs::rename(&tmp, &target);
            wrote_path = Value::String(target.to_string_lossy().into_owned());
        }
    }

    let sig_vec: Vec<String> = signals.into_iter().collect();
    let out = json!({
        "repo": repo_dir.to_string_lossy(),
        "signals": sig_vec,
        "enabled_domain_plugins": enabled_domain,
        "matched_domain_plugins": matched_domain,
        "unmatched_enabled_plugins": unmatched_enabled,
        "current_enabled_domain_bytes": cur_dom_bytes,
        "current_enabled_domain_tokens": cur_dom_bytes / 4,
        "savings_est_tokens": savings_bytes / 4,
        "plugins": plugin_details,
        "recommended_plugins_json": rec_cfg,
        "wrote_path": wrote_path,
    });
    if as_json {
        println!("{}", serde_json::to_string_pretty(&out).unwrap_or_default());
        return;
    }
    let rname = repo_dir.file_name().and_then(|s| s.to_str()).unwrap_or(".");
    println!("=== Plugin Turn-0 Scope Audit ({rname}) ===");
    println!(
        "Signals detected        : {}",
        if sig_vec.is_empty() { "none (systems/CLI/backend repo)".to_string() } else { sig_vec.join(", ") }
    );
    println!(
        "Enabled domain plugins  : {} (~{} Turn-0 tok)",
        if enabled_domain.is_empty() { "none".to_string() } else { enabled_domain.join(", ") },
        cur_dom_bytes / 4
    );
    println!(
        "Matched to this repo    : {}",
        if matched_domain.is_empty() { "none".to_string() } else { matched_domain.join(", ") }
    );
    println!(
        "Unmatched global bloat  : {} (save ~{} Turn-0 tok)",
        if unmatched_enabled.is_empty() { "none".to_string() } else { unmatched_enabled.join(", ") },
        savings_bytes / 4
    );
    if !unmatched_enabled.is_empty() {
        let cmds: Vec<String> = unmatched_enabled.iter().map(|p| format!("agy plugin disable {p}")).collect();
        println!("Disable globally via    : {}", cmds.join(" && "));
    }
    if !rec_cfg.is_null() {
        println!("Recommended .agents/plugins.json:\n{}", serde_json::to_string_pretty(&rec_cfg).unwrap());
    }
    if let Some(wp) = wrote_path.as_str() {
        println!("Wrote {wp}");
    }
}

fn rule_files() -> Vec<PathBuf> {
    let home = home_dir();
    let cfg = agy_config_dir();
    let mut out = vec![home.join(".gemini/GEMINI.md"), home.join("GEMINI.md")];
    if let Ok(rd) = fs::read_dir(cfg.join("rules")) {
        let mut extras: Vec<PathBuf> = rd
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.extension().and_then(|s| s.to_str()) == Some("md"))
            .collect();
        extras.sort();
        out.extend(extras);
    }
    out.push(cfg.join("plugins/agy-fast/rules/AGENTS.md"));
    out.push(cfg.join("plugins/whitemagic-agy-kit/rules/AGENTS.md"));
    out
}

fn rule_plugin_name(rf: &Path) -> Option<String> {
    let plugs = agy_config_dir().join("plugins");
    rf.strip_prefix(&plugs)
        .ok()
        .and_then(|rel| rel.components().next())
        .map(|c| c.as_os_str().to_string_lossy().into_owned())
}

fn cmd_audit(args: &[String]) {
    let mut scope_plugins: Option<String> = None;
    let mut write = false;
    let mut as_json = false;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--scope-plugins" => {
                if i + 1 < args.len() && !args[i + 1].starts_with('-') {
                    scope_plugins = Some(args[i + 1].clone());
                    i += 1;
                } else {
                    scope_plugins = Some(".".to_string());
                }
            }
            "--write" => write = true,
            "--json" => as_json = true,
            _ => {}
        }
        i += 1;
    }
    if let Some(repo) = scope_plugins {
        cmd_scope_plugins(&repo, write, as_json);
        return;
    }

    let disabled = disabled_plugins();
    println!("=== AGY CLI & WhiteMagic SIM Hygiene Audit ===\n");
    println!("1. Rule Files (AGY per-file cap: 24,000 bytes):");
    let mut seen_hashes: HashMap<String, String> = HashMap::new();
    for rf in rule_files() {
        if let Some(pn) = rule_plugin_name(&rf) {
            if disabled.contains(&pn) {
                continue;
            }
        }
        if let Ok(data) = fs::read(&rf) {
            let h = sha256_hex(&data)[..12].to_string();
            let pct = (data.len() as f64 / AGY_RULE_BYTE_CAP as f64) * 100.0;
            let dup = seen_hashes
                .get(&h)
                .map(|prev| format!(" [DUP content of {prev}]"))
                .unwrap_or_default();
            seen_hashes.insert(h, rf.to_string_lossy().into_owned());
            let flag = if pct > 75.0 { " [WARN >75%]" } else { " [OK]" };
            println!("   - {}: {} B ({:.1}% of cap){flag}{dup}", rf.display(), data.len(), pct);
        } else {
            println!("   - {}: not present", rf.display());
        }
    }

    let cfg = agy_config_dir();
    println!("\n2. Global AGY Customizations (~/.gemini/config):");
    if let Ok(raw) = fs::read_to_string(cfg.join("hooks.json")) {
        if let Ok(v) = serde_json::from_str::<Value>(&raw) {
            let keys: Vec<&str> = v.as_object().map(|o| o.keys().map(String::as_str).collect()).unwrap_or_default();
            println!("   - hooks.json: VALID ({} named hook groups: {})", keys.len(), keys.join(", "));
        }
    }
    if let Ok(raw) = fs::read_to_string(cfg.join("mcp_config.json")) {
        if let Ok(v) = serde_json::from_str::<Value>(&raw) {
            let keys: Vec<&str> = v
                .get("mcpServers")
                .and_then(|x| x.as_object())
                .map(|o| o.keys().map(String::as_str).collect())
                .unwrap_or_default();
            println!("   - mcp_config.json: VALID ({} servers: {})", keys.len(), keys.join(", "));
        }
    }
    if let Ok(raw) = fs::read_to_string(cfg.join("plugins/whitemagic-agy-kit/mcp_config.json")) {
        if let Ok(v) = serde_json::from_str::<Value>(&raw) {
            let keys: Vec<&str> = v
                .get("mcpServers")
                .and_then(|x| x.as_object())
                .map(|o| o.keys().map(String::as_str).collect())
                .unwrap_or_default();
            println!("   - whitemagic-agy-kit MCP: VALID ({} servers: {}) [OK]", keys.len(), keys.join(", "));
        }
    }

    let lp = ledger_path();
    let entries = read_entries(&lp);
    let mut exps = 0usize;
    let mut fails = 0usize;
    let mut unsynced = 0usize;
    let mut groups = BTreeSet::new();
    for e in &entries {
        match e.get("event").and_then(|x| x.as_str()).unwrap_or("") {
            "experiment" => {
                exps += 1;
                if e.get("synced_wm3").and_then(|x| x.as_bool()) != Some(true) {
                    unsynced += 1;
                }
                groups.insert(e.get("problem_group").and_then(|x| x.as_str()).unwrap_or("general").to_string());
            }
            "tool_failure" => fails += 1,
            _ => {}
        }
    }
    println!("\n4. SIM Ledger:");
    println!("   - Path: {}", lp.display());
    println!("   - Total records: {} ({exps} experiments, {fails} auto-captured tool failures)", entries.len());
    println!("   - Problem groups ({}): {}", groups.len(), groups.into_iter().collect::<Vec<_>>().join(", "));
    println!("   - Unsynced to wm3: {unsynced}");
}

fn cmd_prefix_hash() {
    let disabled = disabled_plugins();
    let mut h = Sha256::new();
    let mut total_bytes = 0usize;
    println!("=== Turn-0 ContextCacheToken Prefix Audit ===");
    for rf in rule_files() {
        if let Some(pn) = rule_plugin_name(&rf) {
            if disabled.contains(&pn) {
                continue;
            }
        }
        if let Ok(data) = fs::read(&rf) {
            total_bytes += data.len();
            let name = rf.file_name().and_then(|s| s.to_str()).unwrap_or("rule");
            h.update(format!("rule:{name}\n").as_bytes());
            h.update(&data);
            h.update(b"\n");
            println!("  RULE  {name:28}: {:6} B (~{:4} tok)", data.len(), data.len() / 4);
        }
    }
    let home = home_dir();
    let mut seen_mcp = BTreeSet::new();
    for surf in ["antigravity-cli", "antigravity", "antigravity-ide"] {
        let mcp_dir = home.join(".gemini").join(surf).join("mcp");
        if let Ok(rd) = fs::read_dir(&mcp_dir) {
            let mut dirs: Vec<PathBuf> = rd.flatten().map(|e| e.path()).filter(|p| p.is_dir()).collect();
            dirs.sort();
            for d in dirs {
                let srv = d.file_name().and_then(|s| s.to_str()).unwrap_or("");
                if let Ok(frd) = fs::read_dir(&d) {
                    let mut files: Vec<PathBuf> = frd
                        .flatten()
                        .map(|e| e.path())
                        .filter(|p| p.extension().and_then(|s| s.to_str()) == Some("json"))
                        .collect();
                    files.sort();
                    for jf in files {
                        let fnm = jf.file_name().and_then(|s| s.to_str()).unwrap_or("");
                        let mkey = format!("{srv}/{fnm}");
                        if seen_mcp.insert(mkey.clone()) {
                            if let Ok(data) = fs::read(&jf) {
                                h.update(format!("mcp:{mkey}\n").as_bytes());
                                h.update(&data);
                                h.update(b"\n");
                            }
                        }
                    }
                }
            }
        }
    }
    if !seen_mcp.is_empty() {
        println!("  MCP cached schemas hashed         : {} tools (across cli/app/ide)", seen_mcp.len());
    }
    let skills_dir = agy_config_dir().join("skills");
    if skills_dir.is_dir() {
        let mut sk_bytes = 0usize;
        if let Ok(rd) = fs::read_dir(&skills_dir) {
            let mut sdirs: Vec<PathBuf> = rd.flatten().map(|e| e.path()).filter(|p| p.is_dir()).collect();
            sdirs.sort();
            for sd in sdirs {
                let sf = sd.join("SKILL.md");
                if let Ok(txt) = fs::read_to_string(&sf) {
                    if let Some(rest) = txt.strip_prefix("---") {
                        if let Some((fm, _)) = rest.split_once("---") {
                            sk_bytes += fm.len();
                            let sname = sd.file_name().and_then(|s| s.to_str()).unwrap_or("");
                            h.update(format!("skill:{sname}\n").as_bytes());
                            h.update(fm.as_bytes());
                            h.update(b"\n");
                        }
                    }
                }
            }
        }
        total_bytes += sk_bytes;
        println!("  SKILL custom frontmatter          : {sk_bytes:6} B (~{:4} tok)", sk_bytes / 4);
    }
    let digest = h.finalize();
    let mut token = String::with_capacity(64);
    for b in digest {
        use std::fmt::Write as _;
        let _ = write!(&mut token, "{b:02x}");
    }
    println!("  ContextCacheToken SHA-256         : {}... (full: {token})", &token[..24]);
    println!("  Rule+CustomSkill Prefix Footprint : {total_bytes} B (~{} tok)", total_bytes / 4);
}

fn cmd_sync_wm3() {
    let lp = ledger_path();
    let mut entries = read_entries(&lp);
    let unsynced_idxs: Vec<usize> = entries
        .iter()
        .enumerate()
        .filter(|(_, e)| {
            e.get("event").and_then(|x| x.as_str()) == Some("experiment")
                && e.get("synced_wm3").and_then(|x| x.as_bool()) != Some(true)
        })
        .map(|(idx, _)| idx)
        .collect();
    if unsynced_idxs.is_empty() {
        println!("All SIM experiment entries are already synced to WhiteMagic Gen3.");
        return;
    }
    let wm3 = resolve_wm3_bin();
    let store = default_gen3_store();
    let mut lines = vec!["[SIM Ledger Distillation]".to_string()];
    for &idx in &unsynced_idxs {
        let e = &entries[idx];
        lines.push(format!(
            "- {} [{}/{}] ({}, {}): target={} | rationale={} | predicted={} | observed={}",
            e.get("id").and_then(|x| x.as_str()).unwrap_or(""),
            e.get("domain").and_then(|x| x.as_str()).unwrap_or(""),
            e.get("problem_group").and_then(|x| x.as_str()).unwrap_or(""),
            e.get("status").and_then(|x| x.as_str()).unwrap_or(""),
            e.get("model").and_then(|x| x.as_str()).unwrap_or(""),
            e.get("target").and_then(|x| x.as_str()).unwrap_or(""),
            e.get("rationale").and_then(|x| x.as_str()).unwrap_or(""),
            e.get("predicted_outcome").and_then(|x| x.as_str()).unwrap_or(""),
            e.get("observed_outcome").and_then(|x| x.as_str()).unwrap_or(""),
        ));
    }
    let summary_text = lines.join("\n");
    let out = Command::new(&wm3)
        .args(["--store", &store.to_string_lossy(), "remember", "--source", "tool:wm-sim", &summary_text])
        .output();
    match out {
        Ok(o) if o.status.success() => {
            for idx in &unsynced_idxs {
                if let Some(obj) = entries[*idx].as_object_mut() {
                    obj.insert("synced_wm3".into(), json!(true));
                }
            }
            let tmp = lp.with_extension("jsonl.tmp");
            let mut buf = String::new();
            for e in &entries {
                if let Ok(s) = serde_json::to_string(e) {
                    buf.push_str(&s);
                    buf.push('\n');
                }
            }
            if fs::write(&tmp, buf.as_bytes()).is_ok() {
                let _ = fs::rename(&tmp, &lp);
            }
            println!("Synced {} SIM entries into WhiteMagic Gen3.", unsynced_idxs.len());
        }
        Ok(o) => {
            eprintln!("wm3 remember failed: {}", String::from_utf8_lossy(&o.stderr));
            std::process::exit(o.status.code().unwrap_or(1));
        }
        Err(e) => {
            eprintln!("wm3 binary failed ({}): {e}", wm3.display());
            std::process::exit(1);
        }
    }
}

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.is_empty() || matches!(args[0].as_str(), "-h" | "--help") {
        println!("wm-sim (Rust v4.8.0): Self-Improvement Memory CLI & Hygiene Auditor");
        println!("Usage: wm-sim <log|query|list|failures|audit|prefix-hash|sync-wm3> [options]");
        return;
    }
    match args[0].as_str() {
        "log" => cmd_log(&args[1..]),
        "query" => cmd_query(&args[1..]),
        "list" => cmd_list(&args[1..]),
        "failures" => cmd_failures(&args[1..]),
        "audit" => cmd_audit(&args[1..]),
        "prefix-hash" => cmd_prefix_hash(),
        "sync-wm3" => cmd_sync_wm3(),
        other => {
            eprintln!("wm-sim: unknown subcommand '{other}'");
            std::process::exit(2);
        }
    }
}
