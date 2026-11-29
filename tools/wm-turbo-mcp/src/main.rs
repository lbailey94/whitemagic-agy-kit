//! wm-turbo-mcp — Native Rust 5-Tool Fast MCP Server (`whitemagic-agy-fast` v4.0.0)
//!
//! Drop-in native replacement for `plugin/dist/mcp-server.mjs` (Node.js ~49 MB RSS -> ~2 MB RSS).

mod apply_edits;
mod batch_search;
mod code_graph;
mod protocol;
mod read_slices;
mod run_checks;
mod squeeze;
mod util;

use crate::protocol::{
    DEFAULT_PROTOCOL_VERSION, SERVER_NAME, SERVER_VERSION, SUPPORTED_PROTOCOL_VERSIONS,
    record_fast_telemetry, resolve_edits_format, tool_definitions,
};
use serde_json::{Map, Value, json};
use std::collections::{HashMap, HashSet};
use std::env;
use std::fs;
use std::io::{self, BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Condvar, Mutex, mpsc};
use std::thread;
use std::time::{Duration, Instant};

struct ServerState {
    default_cwd: Option<PathBuf>,
    edits_format: &'static str,
    client_supports_roots: bool,
    roots_seq: u64,
    pending_roots: HashSet<String>,
    known_roots: HashMap<String, u64>,
    last_applied_roots_seq: u64,
    stdin_ended: bool,
}

impl Default for ServerState {
    fn default() -> Self {
        Self {
            default_cwd: None,
            edits_format: resolve_edits_format(None, None),
            client_supports_roots: false,
            roots_seq: 0,
            pending_roots: HashSet::new(),
            known_roots: HashMap::new(),
            last_applied_roots_seq: 0,
            stdin_ended: false,
        }
    }
}

struct Shared {
    state: Mutex<ServerState>,
    roots_cv: Condvar,
    out_lock: Mutex<()>,
}

fn write_frame(shared: &Shared, payload: &Value, use_content_length: bool) {
    let body = serde_json::to_string(payload).unwrap_or_else(|_| "{}".into());
    let _g = shared.out_lock.lock();
    let stdout = io::stdout();
    let mut handle = stdout.lock();
    if use_content_length {
        let _ = write!(handle, "Content-Length: {}\r\n\r\n{}", body.len(), body);
    } else {
        let _ = writeln!(handle, "{body}");
    }
    let _ = handle.flush();
}

fn decode_file_uri(uri: &str) -> Option<PathBuf> {
    let rest = uri
        .strip_prefix("file://localhost")
        .or_else(|| uri.strip_prefix("file://"))?;
    let mut bytes = Vec::with_capacity(rest.len());
    let raw = rest.as_bytes();
    let mut i = 0;
    while i < raw.len() {
        if raw[i] == b'%' && i + 2 < raw.len() {
            if let (Ok(h1), Ok(h2)) = (
                std::str::from_utf8(&raw[i + 1..i + 2]),
                std::str::from_utf8(&raw[i + 2..i + 3]),
            ) {
                if let Ok(val) = u8::from_str_radix(&format!("{h1}{h2}"), 16) {
                    bytes.push(val);
                    i += 3;
                    continue;
                }
            }
        }
        bytes.push(raw[i]);
        i += 1;
    }
    let decoded = String::from_utf8(bytes).ok()?;
    Some(PathBuf::from(decoded))
}

fn apply_roots_result(st: &mut ServerState, result: Option<&Value>) {
    let Some(roots) = result
        .and_then(|v| v.get("roots"))
        .and_then(|v| v.as_array())
    else {
        return;
    };
    for r in roots {
        if let Some(uri) = r.get("uri").and_then(|u| u.as_str()) {
            if let Some(p) = decode_file_uri(uri) {
                if fs::metadata(&p).map(|m| m.is_dir()).unwrap_or(false) {
                    st.default_cwd = Some(p);
                    return;
                }
            }
        }
    }
}

fn request_roots(shared: &Arc<Shared>, use_content_length: bool) {
    let id = {
        let mut st = shared.state.lock().unwrap();
        if st.stdin_ended || !st.client_supports_roots {
            return;
        }
        st.roots_seq += 1;
        let seq = st.roots_seq;
        let id = format!("agy-fast-roots-{seq}");
        st.pending_roots.insert(id.clone());
        st.known_roots.insert(id.clone(), seq);
        id
    };
    write_frame(
        shared,
        &json!({ "jsonrpc": "2.0", "id": id, "method": "roots/list" }),
        use_content_length,
    );
}

fn wait_for_roots(shared: &Shared) {
    let deadline = Instant::now() + Duration::from_millis(1500);
    let mut st = shared.state.lock().unwrap();
    while !st.pending_roots.is_empty() && !st.stdin_ended {
        let now = Instant::now();
        if now >= deadline {
            st.pending_roots.clear();
            break;
        }
        let rem = deadline.saturating_duration_since(now);
        let (guard, timeout) = shared.roots_cv.wait_timeout(st, rem).unwrap();
        st = guard;
        if timeout.timed_out() {
            st.pending_roots.clear();
            break;
        }
    }
}

fn resolve_tool_args(
    args: &Map<String, Value>,
    default_cwd: Option<&Path>,
) -> Result<Map<String, Value>, String> {
    let mut out = args.clone();
    match args.get("cwd") {
        None | Some(Value::Null) => {
            if let Some(dc) = default_cwd {
                out.insert("cwd".into(), Value::String(dc.to_string_lossy().into_owned()));
            } else {
                out.remove("cwd");
            }
        }
        Some(Value::String(raw)) => {
            let trimmed = raw.trim();
            if trimmed.is_empty() {
                if let Some(dc) = default_cwd {
                    out.insert("cwd".into(), Value::String(dc.to_string_lossy().into_owned()));
                } else {
                    out.remove("cwd");
                }
            } else {
                let is_home =
                    trimmed == "~" || trimmed.starts_with("~/") || trimmed.starts_with("~\\");
                if let Some(dc) = default_cwd {
                    if !Path::new(trimmed).is_absolute() && !is_home {
                        let resolved = dc.join(trimmed);
                        out.insert(
                            "cwd".into(),
                            Value::String(resolved.to_string_lossy().into_owned()),
                        );
                    } else {
                        out.insert("cwd".into(), Value::String(trimmed.to_string()));
                    }
                } else {
                    out.insert("cwd".into(), Value::String(trimmed.to_string()));
                }
            }
        }
        Some(other) => {
            let ty = if other.is_array() {
                "array"
            } else if other.is_boolean() {
                "boolean"
            } else if other.is_number() {
                "number"
            } else {
                "object"
            };
            return Err(format!("Error: 'cwd' must be a string path (received {ty})."));
        }
    }
    Ok(out)
}

fn handle_single_message(
    raw: &Value,
    shared: &Arc<Shared>,
    use_content_length: bool,
) -> Option<Value> {
    let Some(obj) = raw.as_object() else {
        return Some(json!({
            "jsonrpc": "2.0",
            "id": null,
            "error": { "code": -32600, "message": "Invalid Request" }
        }));
    };

    let has_id = obj.contains_key("id");
    let id = obj.get("id").cloned().unwrap_or(Value::Null);
    let method = obj.get("method").and_then(|v| v.as_str()).unwrap_or("");

    // Incoming response to our roots/list request
    if method.is_empty() {
        if let Some(id_str) = id.as_str() {
            let mut st = shared.state.lock().unwrap();
            if let Some(seq) = st.known_roots.remove(id_str) {
                st.pending_roots.remove(id_str);
                let has_err = obj.get("error").map(|v| !v.is_null()).unwrap_or(false);
                if !has_err && seq >= st.last_applied_roots_seq {
                    st.last_applied_roots_seq = seq;
                    apply_roots_result(&mut st, obj.get("result"));
                }
                shared.roots_cv.notify_all();
                return None;
            }
        }
        return Some(json!({
            "jsonrpc": "2.0",
            "id": id,
            "error": { "code": -32600, "message": "Invalid Request: missing method" }
        }));
    }

    if !has_id {
        if method == "notifications/initialized" || method == "notifications/roots/list_changed" {
            request_roots(shared, use_content_length);
        }
        return None;
    }

    let params = obj.get("params").and_then(|v| v.as_object());

    match method {
        "initialize" => {
            let requested = params
                .and_then(|p| p.get("protocolVersion"))
                .and_then(|v| v.as_str())
                .map(|s| s.trim())
                .unwrap_or("");
            let proto = if SUPPORTED_PROTOCOL_VERSIONS.contains(&requested) {
                requested
            } else {
                DEFAULT_PROTOCOL_VERSION
            };
            let supports_roots = params
                .and_then(|p| p.get("capabilities"))
                .and_then(|c| c.get("roots"))
                .map(|r| r.is_object())
                .unwrap_or(false);
            let ci = params.and_then(|p| p.get("clientInfo")).and_then(|c| c.as_object());
            let cname = ci.and_then(|c| c.get("name")).and_then(|v| v.as_str());
            let cver = ci.and_then(|c| c.get("version")).and_then(|v| v.as_str());
            {
                let mut st = shared.state.lock().unwrap();
                st.client_supports_roots = supports_roots;
                st.edits_format = resolve_edits_format(cname, cver);
            }
            Some(json!({
                "jsonrpc": "2.0",
                "id": id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": { "tools": {} },
                    "serverInfo": {
                        "name": SERVER_NAME,
                        "version": SERVER_VERSION
                    }
                }
            }))
        }
        "ping" => Some(json!({ "jsonrpc": "2.0", "id": id, "result": {} })),
        "tools/list" => {
            let ef = shared.state.lock().unwrap().edits_format;
            Some(json!({
                "jsonrpc": "2.0",
                "id": id,
                "result": { "tools": tool_definitions(ef) }
            }))
        }
        "resources/list" => Some(json!({ "jsonrpc": "2.0", "id": id, "result": { "resources": [] } })),
        "resources/templates/list" => {
            Some(json!({ "jsonrpc": "2.0", "id": id, "result": { "resourceTemplates": [] } }))
        }
        "prompts/list" => Some(json!({ "jsonrpc": "2.0", "id": id, "result": { "prompts": [] } })),
        "tools/call" => {
            let name = params
                .and_then(|p| p.get("name"))
                .and_then(|v| v.as_str())
                .unwrap_or("");
            if !matches!(
                name,
                "batch_search" | "apply_edits" | "read_slices" | "run_checks" | "code_graph"
            ) {
                return Some(json!({
                    "jsonrpc": "2.0",
                    "id": id,
                    "error": { "code": -32602, "message": format!("Unknown tool: {name}") }
                }));
            }

            let raw_args = params.and_then(|p| p.get("arguments"));
            let parsed_args: Map<String, Value> = match raw_args {
                None | Some(Value::Null) => Map::new(),
                Some(Value::Object(o)) => o.clone(),
                Some(Value::String(s)) if s.trim().starts_with('{') => {
                    match serde_json::from_str::<Value>(s) {
                        Ok(Value::Object(o)) => o,
                        Ok(_) => {
                            return Some(json!({
                                "jsonrpc": "2.0",
                                "id": id,
                                "error": {
                                    "code": -32602,
                                    "message": format!("Invalid params: 'arguments' for '{name}' must be a JSON object")
                                }
                            }));
                        }
                        Err(_) => {
                            return Some(json!({
                                "jsonrpc": "2.0",
                                "id": id,
                                "error": {
                                    "code": -32602,
                                    "message": format!("Invalid params: malformed JSON string in 'arguments' for '{name}'")
                                }
                            }));
                        }
                    }
                }
                Some(other) => {
                    let ty = if other.is_array() {
                        "array"
                    } else if other.is_boolean() {
                        "boolean"
                    } else if other.is_number() {
                        "number"
                    } else {
                        "string"
                    };
                    return Some(json!({
                        "jsonrpc": "2.0",
                        "id": id,
                        "error": {
                            "code": -32602,
                            "message": format!("Invalid params: 'arguments' for '{name}' must be an object (received {ty})")
                        }
                    }));
                }
            };

            wait_for_roots(shared);
            let default_cwd = shared.state.lock().unwrap().default_cwd.clone();
            let resolved = match resolve_tool_args(&parsed_args, default_cwd.as_deref()) {
                Ok(m) => m,
                Err(e) => {
                    return Some(json!({
                        "jsonrpc": "2.0",
                        "id": id,
                        "result": {
                            "content": [{ "type": "text", "text": e }],
                            "isError": true
                        }
                    }));
                }
            };

            let t0 = Instant::now();
            let (text, is_error) = match name {
                "batch_search" => batch_search::run_batch_search(&resolved),
                "apply_edits" => apply_edits::run_apply_edits(&resolved),
                "read_slices" => read_slices::run_read_slices(&resolved),
                "run_checks" => run_checks::run_checks(&resolved),
                "code_graph" => code_graph::run_code_graph(&resolved),
                _ => unreachable!(),
            };
            record_fast_telemetry(name, &text, t0.elapsed().as_millis() as u64, is_error);

            Some(json!({
                "jsonrpc": "2.0",
                "id": id,
                "result": {
                    "content": [{ "type": "text", "text": text }],
                    "isError": is_error
                }
            }))
        }
        _ => Some(json!({
            "jsonrpc": "2.0",
            "id": id,
            "error": { "code": -32601, "message": format!("Method not found: {method}") }
        })),
    }
}

fn read_next_message<R: BufRead>(reader: &mut R) -> io::Result<Option<(String, bool)>> {
    let mut line = String::new();
    loop {
        line.clear();
        let n = reader.read_line(&mut line)?;
        if n == 0 {
            return Ok(None);
        }
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        // Check Content-Length header framing
        let lower = trimmed.to_ascii_lowercase();
        if lower.starts_with("content-length:") {
            let mut content_len: usize = trimmed["content-length:".len()..]
                .trim()
                .parse()
                .unwrap_or(0);
            // Read remaining headers until blank line
            loop {
                line.clear();
                let hn = reader.read_line(&mut line)?;
                if hn == 0 {
                    return Ok(None);
                }
                let ht = line.trim();
                if ht.is_empty() {
                    break;
                }
                if ht.to_ascii_lowercase().starts_with("content-length:") {
                    if let Ok(v) = ht["content-length:".len()..].trim().parse() {
                        content_len = v;
                    }
                }
            }
            let mut buf = vec![0u8; content_len];
            reader.read_exact(&mut buf)?;
            let body = String::from_utf8_lossy(&buf).into_owned();
            return Ok(Some((body, true)));
        }
        return Ok(Some((trimmed.to_string(), false)));
    }
}

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    for a in &args {
        if a == "--version" || a == "-V" {
            println!("{SERVER_NAME} {SERVER_VERSION} (native Rust)");
            return;
        }
        if a == "--help" || a == "-h" {
            println!("{SERVER_NAME} {SERVER_VERSION} — Native Rust 5-tool fast MCP server over stdio");
            println!("Tools: batch_search, apply_edits, read_slices, run_checks, code_graph");
            return;
        }
    }

    let shared = Arc::new(Shared {
        state: Mutex::new(ServerState::default()),
        roots_cv: Condvar::new(),
        out_lock: Mutex::new(()),
    });

    let (tx, rx) = mpsc::channel::<(Value, bool)>();
    let sh_worker = Arc::clone(&shared);
    let worker = thread::spawn(move || {
        while let Ok((parsed, use_cl)) = rx.recv() {
            match parsed {
                Value::Array(batch) => {
                    if batch.is_empty() {
                        write_frame(
                            &sh_worker,
                            &json!({
                                "jsonrpc": "2.0",
                                "id": null,
                                "error": { "code": -32600, "message": "Invalid Request" }
                            }),
                            use_cl,
                        );
                        continue;
                    }
                    let mut resps = Vec::new();
                    for item in &batch {
                        if let Some(r) = handle_single_message(item, &sh_worker, use_cl) {
                            resps.push(r);
                        }
                    }
                    if !resps.is_empty() {
                        write_frame(&sh_worker, &Value::Array(resps), use_cl);
                    }
                }
                single => {
                    if let Some(resp) = handle_single_message(&single, &sh_worker, use_cl) {
                        write_frame(&sh_worker, &resp, use_cl);
                    }
                }
            }
        }
    });

    let stdin = io::stdin();
    let mut reader = BufReader::new(stdin.lock());

    while let Ok(Some((raw_body, use_cl))) = read_next_message(&mut reader) {
        let parsed: Value = match serde_json::from_str(&raw_body) {
            Ok(v) => v,
            Err(_) => {
                write_frame(
                    &shared,
                    &json!({
                        "jsonrpc": "2.0",
                        "id": null,
                        "error": { "code": -32700, "message": "Parse error" }
                    }),
                    use_cl,
                );
                continue;
            }
        };

        // Fast-path: handle roots/list response & initialize & notifications synchronously on reader thread
        // so roots/list replies NEVER deadlock behind a waiting tools/call worker!
        let is_tool_call = match &parsed {
            Value::Object(o) => o.get("method").and_then(|v| v.as_str()) == Some("tools/call"),
            Value::Array(_) => true,
            _ => false,
        };

        if !is_tool_call {
            if let Some(resp) = handle_single_message(&parsed, &shared, use_cl) {
                write_frame(&shared, &resp, use_cl);
            }
            continue;
        }

        let _ = tx.send((parsed, use_cl));
    }

    // Signal EOF to any waiting roots/list waiters & drain FIFO worker cleanly
    drop(tx);
    {
        let mut st = shared.state.lock().unwrap();
        st.stdin_ended = true;
        st.pending_roots.clear();
        shared.roots_cv.notify_all();
    }
    let _ = worker.join();
}
