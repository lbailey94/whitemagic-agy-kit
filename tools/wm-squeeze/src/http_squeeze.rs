//! Stateless HTTP/1.1 `/v1/squeeze` token-arbitrage endpoint (zero-dependency stdlib).
//!
//! Strict invariants:
//!   * ZERO disk writes (never calls `spill_raw`)
//!   * ZERO payload retention (receipt stores SHA-256 commitments + timing only)
//!   * Hard max body cap: 1 MiB (1_048_576 bytes) -> HTTP 413 Payload Too Large

use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::time::{Duration, Instant};

use crate::{
    clamp_line, compress_cargo, compress_generic, compress_git, compress_gotest, compress_linter,
    compress_pytest, compress_rg, dedup_consecutive, json_escape, normalize_terminal,
    parse_json_usize_key, sha256_hex, slice_utf8_prefix, slice_utf8_suffix,
    Kind, MAX_LINE_CHARS, PIPE_DEFAULT_MAX_BYTES,
};

fn parse_json_str_unescaped(raw: &str, key: &str) -> Option<String> {
    let needle = format!("\"{}\"", key);
    let idx = raw.find(&needle)?;
    let rest = &raw[idx + needle.len()..];
    let colon = rest.find(':')?;
    let after = rest[colon + 1..].trim_start();
    if !after.starts_with('"') {
        return None;
    }
    let mut out = String::new();
    let mut chars = after[1..].chars();
    while let Some(ch) = chars.next() {
        match ch {
            '\\' => match chars.next()? {
                '"' => out.push('"'),
                '\\' => out.push('\\'),
                '/' => out.push('/'),
                'b' => out.push('\u{0008}'),
                'f' => out.push('\u{000c}'),
                'n' => out.push('\n'),
                'r' => out.push('\r'),
                't' => out.push('\t'),
                'u' => {
                    let mut hex = String::with_capacity(4);
                    for _ in 0..4 {
                        hex.push(chars.next()?);
                    }
                    if let Ok(code) = u32::from_str_radix(&hex, 16) {
                        if let Some(c) = char::from_u32(code) {
                            out.push(c);
                        }
                    }
                }
                other => out.push(other),
            },
            '"' => return Some(out),
            other => out.push(other),
        }
    }
    None
}

pub const MAX_HTTP_BODY_BYTES: usize = 1_048_576; // 1 MiB hard cap
const MAX_HEADER_BYTES: usize = 16_384;

fn kind_name(k: Kind) -> &'static str {
    match k {
        Kind::Cargo => "cargo",
        Kind::Pytest => "pytest",
        Kind::GoTest => "gotest",
        Kind::Linter => "linter",
        Kind::Git => "git",
        Kind::Rg => "rg",
        Kind::Ls => "ls",
        Kind::Generic => "generic",
    }
}

fn parse_kind_opt(s: &str, raw: &str) -> Kind {
    match s.to_ascii_lowercase().as_str() {
        "cargo" => Kind::Cargo,
        "pytest" => Kind::Pytest,
        "gotest" | "go" => Kind::GoTest,
        "linter" | "lint" | "ruff" | "eslint" | "mypy" | "tsc" => Kind::Linter,
        "git" => Kind::Git,
        "rg" | "ripgrep" | "grep" => Kind::Rg,
        "ls" => Kind::Ls,
        "generic" => Kind::Generic,
        _ => infer_kind_stateless(raw),
    }
}

pub fn infer_kind_stateless(raw: &str) -> Kind {
    let head = if raw.len() > 4096 {
        slice_utf8_prefix(raw, 4096)
    } else {
        raw
    };
    if head.contains("Compiling ") || head.contains("test result: ") && head.contains("filtered out")
    {
        Kind::Cargo
    } else if head.contains("test session starts")
        || (head.contains("passed") && (head.contains("pytest") || head.contains("===")))
    {
        Kind::Pytest
    } else if head.contains("=== RUN   ") || head.contains("--- PASS:") || head.contains("--- FAIL:") {
        Kind::GoTest
    } else if head.contains("diff --git ") || head.contains("commit ") && head.contains("Author: ") {
        Kind::Git
    } else if head.contains("error TS") || head.contains("Found ") && head.contains("error in ") {
        Kind::Linter
    } else {
        Kind::Generic
    }
}

/// Stateless equivalent of `squeeze()`: reuses the exact CoACT compressors with ZERO disk I/O.
pub fn squeeze_stateless(raw: &str, kind: Kind, max_bytes: usize) -> (String, bool) {
    let norm = normalize_terminal(raw);
    let body = match kind {
        Kind::Cargo => compress_cargo(&norm),
        Kind::Pytest => compress_pytest(&norm),
        Kind::GoTest => compress_gotest(&norm),
        Kind::Linter => compress_linter(&norm, max_bytes),
        Kind::Git => compress_git(&norm, max_bytes),
        Kind::Rg => compress_rg(&norm, max_bytes),
        Kind::Ls => dedup_consecutive(
            norm.lines()
                .map(|l| clamp_line(l, MAX_LINE_CHARS))
                .collect(),
        )
        .join("\n"),
        Kind::Generic => compress_generic(&norm),
    };

    if body.len() <= max_bytes {
        return (body, false);
    }

    let omitted_lines = body.lines().count();
    let footer = format!(
        "\n[wm-squeeze: {:.1}KB -> ~{:.1}KB (-{:.0}%) | {} lines | stateless: no spill]",
        raw.len() as f64 / 1024.0,
        max_bytes as f64 / 1024.0,
        (raw.len().saturating_sub(max_bytes)) as f64 * 100.0 / raw.len().max(1) as f64,
        omitted_lines
    );
    let mid_sep = "\n... [middle omitted; errors/summary preserved below] ...\n";
    let avail = max_bytes.saturating_sub(footer.len() + mid_sep.len() + 16);
    let head_budget = (avail * 55) / 100;
    let tail_budget = avail.saturating_sub(head_budget);
    let head = slice_utf8_prefix(&body, head_budget);
    let tail = slice_utf8_suffix(&body, tail_budget);
    (format!("{}{}{}{}", head, mid_sep, tail, footer), true)
}

pub fn handle_squeeze_json(body_bytes: &[u8]) -> (u16, &'static str, String) {
    if body_bytes.len() > MAX_HTTP_BODY_BYTES {
        return (
            413,
            "Payload Too Large",
            format!(
                r#"{{"error":"payload_too_large","max_body_bytes":{},"received_bytes":{}}}"#,
                MAX_HTTP_BODY_BYTES,
                body_bytes.len()
            ),
        );
    }

    let raw_str = match std::str::from_utf8(body_bytes) {
        Ok(s) => s.trim(),
        Err(_) => {
            return (
                400,
                "Bad Request",
                r#"{"error":"invalid_utf8"}"#.to_string(),
            );
        }
    };

    if !raw_str.starts_with('{') || !raw_str.ends_with('}') {
        return (
            400,
            "Bad Request",
            r#"{"error":"invalid_json","hint":"JSON object required"}"#.to_string(),
        );
    }

    let text = match parse_json_str_unescaped(raw_str, "text") {
        Some(t) => t,
        None => {
            return (
                400,
                "Bad Request",
                r#"{"error":"missing_field","field":"text"}"#.to_string(),
            );
        }
    };

    let kind_str = parse_json_str_unescaped(raw_str, "kind").unwrap_or_else(|| "auto".to_string());
    let max_bytes = parse_json_usize_key(raw_str, "max_bytes")
        .unwrap_or(PIPE_DEFAULT_MAX_BYTES)
        .clamp(128, MAX_HTTP_BODY_BYTES);
    let kind = parse_kind_opt(&kind_str, &text);

    let t0 = Instant::now();
    let (compressed, truncated) = squeeze_stateless(&text, kind, max_bytes);
    let elapsed_us = t0.elapsed().as_micros() as u64;

    let orig_bytes = text.len();
    let out_bytes = compressed.len();
    let saved_bytes = orig_bytes.saturating_sub(out_bytes);
    let est_tokens_saved = saved_bytes / 4;

    let input_sha256 = sha256_hex(text.as_bytes());
    let output_sha256 = sha256_hex(compressed.as_bytes());

    let resp = format!(
        r#"{{"compressed_text":"{}","orig_bytes":{},"out_bytes":{},"est_tokens_saved":{},"truncated":{},"kind":"{}","receipt":{{"alg":"sha256","input_sha256":"sha256:{}","output_sha256":"sha256:{}","elapsed_us":{},"stateless":true,"payload_retained":false}}}}"#,
        json_escape(&compressed),
        orig_bytes,
        out_bytes,
        est_tokens_saved,
        if truncated { "true" } else { "false" },
        kind_name(kind),
        input_sha256,
        output_sha256,
        elapsed_us
    );
    (200, "OK", resp)
}

fn write_http_response(stream: &mut TcpStream, status: u16, reason: &str, json_body: &str) {
    let header = format!(
        "HTTP/1.1 {} {}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\nX-Content-Type-Options: nosniff\r\nX-Wm-Squeeze-Stateless: true\r\n\r\n",
        status,
        reason,
        json_body.len()
    );
    let _ = stream.write_all(header.as_bytes());
    let _ = stream.write_all(json_body.as_bytes());
    let _ = stream.flush();
}

pub fn handle_connection(mut stream: TcpStream) {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(5)));

    let mut buf = Vec::with_capacity(4096);
    let mut tmp = [0u8; 4096];
    let header_end: usize;

    loop {
        match stream.read(&mut tmp) {
            Ok(0) => return,
            Ok(n) => {
                buf.extend_from_slice(&tmp[..n]);
                if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
                    header_end = pos + 4;
                    break;
                }
                if buf.len() > MAX_HEADER_BYTES {
                    write_http_response(
                        &mut stream,
                        431,
                        "Request Header Fields Too Large",
                        r#"{"error":"headers_too_large"}"#,
                    );
                    return;
                }
            }
            Err(_) => return,
        }
    }

    let header_text = match std::str::from_utf8(&buf[..header_end]) {
        Ok(s) => s,
        Err(_) => {
            write_http_response(&mut stream, 400, "Bad Request", r#"{"error":"bad_headers"}"#);
            return;
        }
    };

    let mut lines = header_text.split("\r\n");
    let request_line = match lines.next() {
        Some(l) => l,
        None => return,
    };
    let mut parts = request_line.split_whitespace();
    let method = parts.next().unwrap_or("");
    let path = parts.next().unwrap_or("").split('?').next().unwrap_or("");

    if path == "/health" && method == "GET" {
        let body = format!(
            r#"{{"status":"ok","service":"wm-squeeze-http","stateless":true,"max_body_bytes":{}}}"#,
            MAX_HTTP_BODY_BYTES
        );
        write_http_response(&mut stream, 200, "OK", &body);
        return;
    }

    if path != "/v1/squeeze" {
        write_http_response(&mut stream, 404, "Not Found", r#"{"error":"not_found"}"#);
        return;
    }
    if method != "POST" {
        write_http_response(
            &mut stream,
            405,
            "Method Not Allowed",
            r#"{"error":"method_not_allowed"}"#,
        );
        return;
    }

    let mut content_length: Option<usize> = None;
    for line in lines {
        if let Some((k, v)) = line.split_once(':') {
            if k.trim().eq_ignore_ascii_case("content-length") {
                match v.trim().parse::<usize>() {
                    Ok(n) => content_length = Some(n),
                    Err(_) => {
                        write_http_response(
                            &mut stream,
                            400,
                            "Bad Request",
                            r#"{"error":"invalid_content_length"}"#,
                        );
                        return;
                    }
                }
            }
        }
    }

    let body_len = match content_length {
        Some(n) => n,
        None => {
            write_http_response(
                &mut stream,
                411,
                "Length Required",
                r#"{"error":"content_length_required"}"#,
            );
            return;
        }
    };

    if body_len > MAX_HTTP_BODY_BYTES {
        let err = format!(
            r#"{{"error":"payload_too_large","max_body_bytes":{},"received_bytes":{}}}"#,
            MAX_HTTP_BODY_BYTES, body_len
        );
        write_http_response(&mut stream, 413, "Payload Too Large", &err);
        return;
    }

    let mut body = Vec::with_capacity(body_len);
    let already = &buf[header_end..];
    body.extend_from_slice(&already[..already.len().min(body_len)]);
    while body.len() < body_len {
        let remaining = body_len - body.len();
        let to_read = remaining.min(tmp.len());
        match stream.read(&mut tmp[..to_read]) {
            Ok(0) => break,
            Ok(n) => body.extend_from_slice(&tmp[..n]),
            Err(_) => return,
        }
    }

    let (status, reason, json_body) = handle_squeeze_json(&body);
    write_http_response(&mut stream, status, reason, &json_body);
}

pub fn run_http_server(bind_addr: &str) {
    let listener = TcpListener::bind(bind_addr).unwrap_or_else(|e| {
        eprintln!("wm-squeeze --serve: failed to bind {}: {}", bind_addr, e);
        std::process::exit(1);
    });
    eprintln!("wm-squeeze-http listening on http://{} (stateless, max_body={})", bind_addr, MAX_HTTP_BODY_BYTES);
    for incoming in listener.incoming() {
        if let Ok(stream) = incoming {
            handle_connection(stream);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::thread;

    fn sample_pytest_output(lines: usize) -> String {
        let mut s = String::from("============================= test session starts ==============================\n");
        for i in 0..lines {
            s.push_str(&format!("tests/test_sample.py::test_case_{} PASSED\n", i));
        }
        s.push_str(&format!(
            "============================== {} passed in 0.42s ===============================\n",
            lines
        ));
        s
    }

    #[test]
    fn stateless_squeeze_compresses_and_writes_no_files() {
        let raw = sample_pytest_output(250);
        let (out, truncated) = squeeze_stateless(&raw, Kind::Pytest, 1024);
        assert!(out.len() < raw.len(), "expected compression savings");
        assert!(!truncated || out.contains("stateless: no spill"));
        assert!(!out.contains("/tmp/wm-squeeze"));
    }

    #[test]
    fn stateless_squeeze_truncation_avoids_spill_dir() {
        let mut raw = String::new();
        for i in 0..500 {
            raw.push_str(&format!("ERROR item {} something unique {}\n", i, i * 17));
        }
        let (out, truncated) = squeeze_stateless(&raw, Kind::Generic, 512);
        assert!(truncated);
        assert!(out.contains("stateless: no spill"));
        assert!(!out.contains("/tmp/wm-squeeze"));
    }

    #[test]
    fn handler_rejects_oversized_and_bad_json() {
        let big = vec![b'a'; MAX_HTTP_BODY_BYTES + 1];
        let (code, _, body) = handle_squeeze_json(&big);
        assert_eq!(code, 413);
        assert!(body.contains("payload_too_large"));

        let (code2, _, body2) = handle_squeeze_json(br#"{"not":"text"}"#);
        assert_eq!(code2, 400);
        assert!(body2.contains("missing_field"));

        let (code3, _, body3) = handle_squeeze_json(b"not-json");
        assert_eq!(code3, 400);
        assert!(body3.contains("invalid_json"));
    }

    #[test]
    fn handler_http_roundtrip_and_latency_p99() {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind ephemeral");
        let addr = listener.local_addr().unwrap();

        let sample = sample_pytest_output(200);
        let req_json = format!(r#"{{"text":"{}","kind":"pytest"}}"#, json_escape(&sample));

        let server = thread::spawn(move || {
            // Serve 1 health + 1 bad + 1 oversized + 10 squeeze requests
            for _ in 0..13 {
                if let Ok((stream, _)) = listener.accept() {
                    handle_connection(stream);
                }
            }
        });

        let send = |method: &str, path: &str, body: &str, declared_len: Option<usize>| -> String {
            let mut stream = TcpStream::connect(addr).expect("connect");
            let len = declared_len.unwrap_or(body.len());
            let req = if method == "GET" {
                format!("GET {} HTTP/1.1\r\nHost: localhost\r\n\r\n", path)
            } else {
                format!(
                    "{} {} HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{}",
                    method, path, len, body
                )
            };
            stream.write_all(req.as_bytes()).unwrap();
            let mut resp = String::new();
            stream.read_to_string(&mut resp).unwrap();
            resp
        };

        let h = send("GET", "/health", "", None);
        assert!(h.starts_with("HTTP/1.1 200 OK"));
        assert!(h.contains(r#""stateless":true"#));

        let bad = send("POST", "/v1/squeeze", "{bad", None);
        assert!(bad.starts_with("HTTP/1.1 400 Bad Request"));

        let over = send("POST", "/v1/squeeze", "", Some(MAX_HTTP_BODY_BYTES + 10));
        assert!(over.starts_with("HTTP/1.1 413 Payload Too Large"));

        let mut micros = Vec::with_capacity(10);
        for _ in 0..10 {
            let t0 = Instant::now();
            let ok = send("POST", "/v1/squeeze", &req_json, None);
            micros.push(t0.elapsed().as_micros());
            assert!(ok.starts_with("HTTP/1.1 200 OK"));
            assert!(ok.contains(r#""stateless":true"#));
            assert!(ok.contains(r#""payload_retained":false"#));
            assert!(ok.contains(r#""input_sha256":"sha256:"#));
            assert!(ok.contains(r#""est_tokens_saved":"#));
        }
        micros.sort_unstable();
        let p99_us = micros[micros.len() - 1];
        assert!(
            p99_us < 10_000,
            "expected <10ms p99 latency, got {} us",
            p99_us
        );

        server.join().unwrap();
    }
}
