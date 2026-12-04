use crate::squeeze::try_run_with_wm_squeeze;
use crate::util::{
    CorruptedItem, DEFAULT_INLINE_MAX_BYTES, MCP_CALL_BUDGET_SEC, ParsedArray,
    append_lakshmi_trailer, clamp_int, describe_value_type, format_compact_command_output,
    format_corrupted_array_error, parse_maybe_json_array, read_text_file, relative_posix,
    resolve_path, run_shell_command, slice_safe_chars, truncate_with_byte_notice,
};
use regex::Regex;
use serde_json::{Map, Value};
use std::collections::{HashMap, HashSet};
use std::env;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

const MAX_NEARBY_LINES: usize = 5;
const MAX_FILES_PER_CALL: usize = 50;

#[derive(Clone)]
struct EditHunk {
    target: String,
    replacement: String,
    start_line: Option<i64>,
    end_line: Option<i64>,
    replace_all: bool,
    strict_window: Option<bool>,
}

struct MergedFileEdit {
    abs_path: PathBuf,
    write_target_path: PathBuf,
    rel_path: String,
    hunks: Vec<EditHunk>,
    create: Option<String>,
    overwrite: bool,
}

struct MatchSpan {
    start: usize,
    end: usize,
    replacement: String,
    hunk_index: usize,
}

struct PlannedWrite {
    write_target_path: PathBuf,
    rel_path: String,
    existed: bool,
    original_bytes: Option<Vec<u8>>,
    original_mode: Option<u32>,
    new_content: String,
    hunk_count: usize,
    line_delta: isize,
    created: bool,
    notes: Vec<String>,
}

struct VerifySpec {
    command: String,
    cwd: Option<String>,
    timeout_sec: Option<i64>,
}

fn compute_line_starts(text: &str) -> Vec<usize> {
    let mut starts = vec![0usize];
    for (i, b) in text.bytes().enumerate() {
        if b == b'\n' {
            starts.push(i + 1);
        }
    }
    starts
}

fn offset_to_line(line_starts: &[usize], offset: usize) -> usize {
    let mut lo = 0usize;
    let mut hi = line_starts.len().saturating_sub(1);
    while lo < hi {
        let mid = (lo + hi + 1) / 2;
        if line_starts[mid] <= offset {
            lo = mid;
        } else {
            hi = mid - 1;
        }
    }
    lo + 1
}

fn count_lines(text: &str) -> isize {
    if text.is_empty() {
        return 0;
    }
    let newlines = text.bytes().filter(|&b| b == b'\n').count();
    if text.ends_with('\n') {
        newlines as isize
    } else {
        (newlines + 1) as isize
    }
}

fn get_line_window_offsets(
    text: &str,
    line_starts: &[usize],
    start_line: Option<i64>,
    end_line: Option<i64>,
) -> Result<(usize, usize), String> {
    let total_lines = line_starts.len();
    let eff_start = match start_line {
        Some(s) if s < 1 => return Err(format!("startLine ({s}) must be >= 1")),
        Some(s) if (s as usize) > total_lines => {
            return Err(format!("startLine ({s}) exceeds file length ({total_lines} lines)"));
        }
        Some(s) => s as usize,
        None => 1,
    };
    let eff_end = match end_line {
        Some(e) if e < 1 => return Err(format!("endLine ({e}) must be >= 1")),
        Some(e) => (e as usize).min(total_lines),
        None => total_lines,
    };
    if eff_end < eff_start {
        return Err(format!("startLine ({eff_start}) > endLine ({eff_end})"));
    }
    let win_start = line_starts[eff_start - 1];
    let win_end = if eff_end < total_lines {
        line_starts[eff_end]
    } else {
        text.len()
    };
    Ok((win_start, win_end))
}

fn format_nearby_lines(content: &str, start_line: Option<i64>, end_line: Option<i64>) -> String {
    let lines: Vec<&str> = content.split('\n').collect();
    let total = lines.len();
    if total == 0 {
        return String::new();
    }
    let s = start_line.unwrap_or(1).max(1) as usize;
    let e = end_line.unwrap_or(total as i64).min(total as i64).max(1) as usize;
    let from = s.saturating_sub(1).max(1);
    let to = e.min(total).min(from + MAX_NEARBY_LINES - 1);
    let mut out = format!("\n  Actual lines L{from}-L{to} (within requested L{s}-L{e}):");
    for ln in from..=to {
        let raw = lines[ln - 1];
        let trimmed = if raw.chars().count() > 140 {
            format!("{}...", slice_safe_chars(raw, 140))
        } else {
            raw.to_string()
        };
        out.push_str(&format!("\n    {ln}: {trimmed}"));
    }
    out
}

fn extract_line_tokens(line: &str) -> HashSet<String> {
    let mut toks = HashSet::new();
    let mut cur = String::new();
    for ch in line.chars() {
        if ch.is_ascii_alphanumeric() || ch == '_' {
            cur.push(ch.to_ascii_lowercase());
        } else if !cur.is_empty() {
            if cur.len() >= 2 {
                toks.insert(std::mem::take(&mut cur));
            } else {
                cur.clear();
            }
        }
    }
    if cur.len() >= 2 {
        toks.insert(cur);
    }
    toks
}

fn compact_preview(s: &str, max_chars: usize) -> String {
    let t = s.trim();
    if t.chars().count() > max_chars {
        format!("{}...", slice_safe_chars(t, max_chars))
    } else {
        t.to_string()
    }
}

fn find_closest_region_snippet(
    content: &str,
    target: &str,
    range_start: Option<usize>,
    range_end: Option<usize>,
) -> String {
    let lines: Vec<&str> = content.split('\n').collect();
    if lines.is_empty() {
        return String::new();
    }
    let raw_target_lines: Vec<&str> = target.split('\n').collect();
    let target_lines: Vec<&str> = raw_target_lines
        .iter()
        .map(|l| l.trim())
        .filter(|l| !l.is_empty())
        .collect();
    if target_lines.is_empty() {
        return String::new();
    }

    let first_toks = extract_line_tokens(target_lines[0]);
    let target_line_toks: Vec<HashSet<String>> = target_lines
        .iter()
        .take(8)
        .map(|l| extract_line_tokens(l))
        .collect();
    let mut needle_tokens = HashSet::new();
    for tset in &target_line_toks {
        for t in tset {
            needle_tokens.insert(t.clone());
        }
    }
    if needle_tokens.is_empty() {
        return String::new();
    }

    let lo = range_start.unwrap_or(1).max(1) - 1;
    let hi = range_end.unwrap_or(lines.len()).min(lines.len());
    if lo >= hi {
        return String::new();
    }

    let line_toks: Vec<HashSet<String>> = lines[lo..hi]
        .iter()
        .map(|l| extract_line_tokens(l))
        .collect();
    let win_len = target_line_toks.len().max(1);

    let mut best_idx = lo;
    let mut best_score = 0usize;
    let mut best_target_shift = 0usize;
    let max_shift = if target_lines.len() >= 3 { 1 } else { 0 };
    for rel_idx in 0..line_toks.len() {
        let abs_idx = lo + rel_idx;
        let span_end = (rel_idx + win_len).min(line_toks.len());

        // Count distinct needle tokens present anywhere in this local window
        let mut matched_toks: HashSet<&String> = HashSet::new();
        let mut tok_score = 0usize;
        for fl_toks in &line_toks[rel_idx..span_end] {
            for t in fl_toks {
                if needle_tokens.contains(t) && matched_toks.insert(t) {
                    tok_score += 2;
                }
            }
        }
        let f_hits = line_toks[rel_idx]
            .iter()
            .filter(|t| first_toks.contains(*t))
            .count();

        // Check alignment starting at target_lines[0] and (if >=3 lines) target_lines[1]
        for shift in 0..=max_shift {
            if shift == 0 && max_shift > 0 && lines[abs_idx].trim() != target_lines[0] {
                // Only score shift=0 as an anchor if line 0 actually matches or shift=1 won't align
                if abs_idx + 1 < lines.len() && lines[abs_idx + 1].trim() == target_lines[1] {
                    continue;
                }
            }
            let mut score = tok_score + if shift == 0 { f_hits } else { 0 };
            for (offset, fl_idx) in (abs_idx..lines.len()).enumerate() {
                let tk = offset + shift;
                if tk >= target_lines.len() || offset >= 8 {
                    break;
                }
                if lines[fl_idx].trim() == target_lines[tk] {
                    score += 14;
                }
            }
            if score > best_score {
                best_score = score;
                best_idx = abs_idx;
                best_target_shift = shift;
            }
        }
    }
    if best_score == 0 {
        return String::new();
    }

    // Diagnose the exact diverging line inside the closest matching block
    let mut diverge_off = 0usize;
    let mut reason = String::new();
    for (offset, tl) in target_lines[best_target_shift..].iter().enumerate() {
        let k = offset + best_target_shift;
        let fi = best_idx + offset;
        if fi >= lines.len() {
            diverge_off = offset.saturating_sub(1);
            reason = format!(
                "file ends at L{} before target line #{} ({})",
                lines.len(),
                k + 1,
                compact_preview(tl, 56)
            );
            break;
        }
        let actual_trim = lines[fi].trim();
        if actual_trim != *tl {
            diverge_off = offset;
            reason = format!(
                "target line #{} diverged at L{} (expected `{}`, got `{}`)",
                k + 1,
                fi + 1,
                compact_preview(tl, 48),
                compact_preview(actual_trim, 48)
            );
            break;
        }
    }
    if reason.is_empty() {
        // Every non-empty trimmed line matched, so failure is whitespace/blank-line/strictWindow drift
        let raw_first_match = raw_target_lines
            .iter()
            .enumerate()
            .find(|(k, rl)| best_idx + k < lines.len() && lines[best_idx + k] != **rl);
        if let Some((k, _)) = raw_first_match {
            diverge_off = k;
            reason = format!(
                "indentation/whitespace differs at L{} (or strictWindow=true / ambiguous global match)",
                best_idx + k + 1
            );
        } else {
            reason = format!(
                "blank-line spacing or range drift near L{}",
                best_idx + 1
            );
        }
    }

    let anchor_line = (best_idx + diverge_off + 1).min(lines.len());
    let mut from = anchor_line.saturating_sub(2).max(1);
    let to = (from + MAX_NEARBY_LINES - 1).min(lines.len());
    from = to.saturating_sub(MAX_NEARBY_LINES - 1).max(1);

    let mut out = format!("\n  Reason: {reason}\n  Closest match L{from}-L{to}:");
    for ln in from..=to {
        let raw = lines[ln - 1];
        let trimmed = if raw.chars().count() > 140 {
            format!("{}...", slice_safe_chars(raw, 140))
        } else {
            raw.to_string()
        };
        out.push_str(&format!("\n    {ln}: {trimmed}"));
    }
    out
}

fn find_trailing_ws_unique_match(
    content: &str,
    target: &str,
    win_start: usize,
    win_end: usize,
) -> Option<(usize, usize)> {
    let target_lines: Vec<&str> = target.split('\n').map(|l| l.trim_end_matches([' ', '\t'])).collect();
    if target_lines.is_empty() {
        return None;
    }
    // Split content into (start_byte, end_byte, trimmed_text)
    let mut clines: Vec<(usize, usize, &str)> = Vec::new();
    let mut pos = 0usize;
    for part in content.split('\n') {
        let end = pos + part.len();
        clines.push((pos, end, part.trim_end_matches([' ', '\t'])));
        pos = end + 1;
    }
    let n = target_lines.len();
    if clines.len() < n {
        return None;
    }
    let mut matches: Vec<(usize, usize)> = Vec::new();
    for i in 0..=clines.len() - n {
        let span_start = clines[i].0;
        let span_end = clines[i + n - 1].1;
        if span_start < win_start || span_end > win_end {
            continue;
        }
        let mut ok = true;
        for k in 0..n {
            if clines[i + k].2 != target_lines[k] {
                ok = false;
                break;
            }
        }
        if ok {
            matches.push((span_start, span_end));
            if matches.len() > 1 {
                return None;
            }
        }
    }
    if matches.len() == 1 {
        Some(matches[0])
    } else {
        None
    }
}

fn leading_ws(line: &str) -> &str {
    let idx = line
        .bytes()
        .position(|b| b != b' ' && b != b'\t')
        .unwrap_or(line.len());
    &line[..idx]
}

/// Find a single unique whitespace-normalized (trim per line) match for a multi-line target
/// within `[win_start, win_end]`. Returns `(span_start, span_end, first_matched_line_indent)`
/// ONLY when `target` has at least 2 non-empty trimmed lines and matches at exactly 1 span.
fn find_whitespace_normalized_unique_match_in_range<'a>(
    content: &'a str,
    target: &str,
    win_start: usize,
    win_end: usize,
) -> Option<(usize, usize, &'a str)> {
    let (target_body, include_trailing_nl) = match target.strip_suffix('\n') {
        Some(b) => (b, true),
        None => (target, false),
    };
    let target_lines: Vec<&str> = target_body.split('\n').map(|l| l.trim()).collect();
    if target_lines.len() < 2 || target_lines.iter().filter(|l| !l.is_empty()).count() < 2 {
        return None;
    }

    let mut clines: Vec<(usize, usize, &str, &str)> = Vec::new();
    let mut pos = 0usize;
    for part in content.split('\n') {
        let end = pos + part.len();
        clines.push((pos, end, part.trim(), leading_ws(part)));
        pos = end + 1;
    }

    let n = target_lines.len();
    if clines.len() < n {
        return None;
    }

    let mut found: Option<(usize, usize, &'a str)> = None;
    for i in 0..=clines.len() - n {
        let span_start = clines[i].0;
        let mut span_end = clines[i + n - 1].1;
        if include_trailing_nl && span_end < content.len() {
            span_end += 1;
        }
        if span_start < win_start || clines[i + n - 1].1 > win_end {
            continue;
        }
        let mut ok = true;
        for k in 0..n {
            if clines[i + k].2 != target_lines[k] {
                ok = false;
                break;
            }
        }
        if ok {
            if found.is_some() {
                return None;
            }
            let file_indent = clines[i..i + n]
                .iter()
                .find(|c| !c.2.is_empty())
                .map(|c| c.3)
                .unwrap_or("");
            found = Some((span_start, span_end, file_indent));
        }
    }
    found
}

fn find_whitespace_normalized_unique_match<'a>(
    content: &'a str,
    target: &str,
) -> Option<(usize, usize, &'a str)> {
    find_whitespace_normalized_unique_match_in_range(content, target, 0, content.len())
}

fn adjust_normalized_replacement(
    norm_target: &str,
    norm_replacement: &str,
    file_indent: &str,
) -> String {
    if norm_replacement.is_empty() {
        return String::new();
    }
    let target_indent = norm_target
        .split('\n')
        .find(|l| !l.trim().is_empty())
        .map(leading_ws)
        .unwrap_or("");
    let repl_indent = norm_replacement
        .split('\n')
        .find(|l| !l.trim().is_empty())
        .map(leading_ws)
        .unwrap_or("");
    if target_indent == file_indent || repl_indent != target_indent {
        return norm_replacement.to_string();
    }
    let (body, trailing_nl) = match norm_replacement.strip_suffix('\n') {
        Some(b) => (b, true),
        None => (norm_replacement, false),
    };
    let lines: Vec<&str> = body.split('\n').collect();
    if !lines
        .iter()
        .all(|l| l.trim().is_empty() || l.starts_with(target_indent))
    {
        return norm_replacement.to_string();
    }
    let mut out = Vec::with_capacity(lines.len());
    for line in lines {
        if line.trim().is_empty() {
            out.push(String::new());
        } else {
            let rest = &line[target_indent.len()..];
            out.push(format!("{file_indent}{rest}"));
        }
    }
    let mut joined = out.join("\n");
    if trailing_nl {
        joined.push('\n');
    }
    joined
}

fn plan_hunks_for_content(
    normalized_content: &str,
    hunks: &[EditHunk],
    display_path: &str,
    default_strict_window: bool,
) -> (String, usize, Vec<String>, Vec<String>) {
    let line_starts = compute_line_starts(normalized_content);
    let mut spans: Vec<MatchSpan> = Vec::new();
    let mut notes: Vec<String> = Vec::new();
    let mut errors: Vec<String> = Vec::new();

    for (idx, hunk) in hunks.iter().enumerate() {
        if hunk.target.is_empty() {
            errors.push(format!(
                "{display_path} hunk #{}: 'target' must be a non-empty string",
                idx + 1
            ));
            continue;
        }
        let norm_target = hunk.target.replace("\r\n", "\n");
        let norm_replacement = hunk.replacement.replace("\r\n", "\n");
        let strict_win = hunk.strict_window.unwrap_or(default_strict_window);

        let (win_start, win_end) = match get_line_window_offsets(
            normalized_content,
            &line_starts,
            hunk.start_line,
            hunk.end_line,
        ) {
            Ok(w) => w,
            Err(e) => {
                errors.push(format!("{display_path} hunk #{}: {e}", idx + 1));
                continue;
            }
        };

        let mut found_offsets = Vec::new();
        let mut pos = win_start;
        while pos + norm_target.len() <= win_end {
            if let Some(rel) = normalized_content[pos..win_end].find(&norm_target) {
                let abs = pos + rel;
                found_offsets.push(abs);
                pos = abs + norm_target.len().max(1);
            } else {
                break;
            }
        }

        if found_offsets.is_empty() {
            let has_range = hunk.start_line.is_some() || hunk.end_line.is_some();
            let range_note = if has_range {
                format!(
                    " within lines {}-{}",
                    hunk.start_line.unwrap_or(1),
                    hunk.end_line.unwrap_or(line_starts.len() as i64)
                )
            } else {
                String::new()
            };

            let mut global_offsets = Vec::new();
            let mut gpos = 0usize;
            while gpos + norm_target.len() <= normalized_content.len() && global_offsets.len() < 5 {
                if let Some(rel) = normalized_content[gpos..].find(&norm_target) {
                    let abs = gpos + rel;
                    global_offsets.push(abs);
                    gpos = abs + norm_target.len().max(1);
                } else {
                    break;
                }
            }

            if has_range && !strict_win && global_offsets.len() == 1 {
                let actual_off = global_offsets[0];
                let actual_line = offset_to_line(&line_starts, actual_off);
                spans.push(MatchSpan {
                    start: actual_off,
                    end: actual_off + norm_target.len(),
                    replacement: norm_replacement,
                    hunk_index: idx,
                });
                notes.push(format!(
                    "hunk #{} auto-relocated L{}-{} -> L{actual_line}",
                    idx + 1,
                    hunk.start_line.unwrap_or(1),
                    hunk.end_line.unwrap_or(line_starts.len() as i64)
                ));
                continue;
            }

            if !strict_win && global_offsets.is_empty() {
                let tw = find_trailing_ws_unique_match(
                    normalized_content,
                    &norm_target,
                    win_start,
                    win_end,
                )
                .or_else(|| {
                    if has_range {
                        find_trailing_ws_unique_match(
                            normalized_content,
                            &norm_target,
                            0,
                            normalized_content.len(),
                        )
                    } else {
                        None
                    }
                });
                if let Some((ts, te)) = tw {
                    let actual_line = offset_to_line(&line_starts, ts);
                    spans.push(MatchSpan {
                        start: ts,
                        end: te,
                        replacement: norm_replacement,
                        hunk_index: idx,
                    });
                    notes.push(format!(
                        "hunk #{} trailing-ws normalized at L{actual_line}",
                        idx + 1
                    ));
                    continue;
                }
                if !hunk.replace_all {
                    let ws_hit = if has_range {
                        find_whitespace_normalized_unique_match_in_range(
                            normalized_content,
                            &norm_target,
                            win_start,
                            win_end,
                        )
                        .or_else(|| {
                            find_whitespace_normalized_unique_match(
                                normalized_content,
                                &norm_target,
                            )
                        })
                    } else {
                        find_whitespace_normalized_unique_match(normalized_content, &norm_target)
                    };
                    if let Some((ws_s, ws_e, file_indent)) = ws_hit {
                        let actual_line = offset_to_line(&line_starts, ws_s);
                        let adjusted_repl = adjust_normalized_replacement(
                            &norm_target,
                            &norm_replacement,
                            file_indent,
                        );
                        spans.push(MatchSpan {
                            start: ws_s,
                            end: ws_e,
                            replacement: adjusted_repl,
                            hunk_index: idx,
                        });
                        notes.push(format!(
                            "hunk #{} whitespace normalized at L{actual_line}",
                            idx + 1
                        ));
                        continue;
                    }
                }
            }

            let hint = if has_range {
                if !global_offsets.is_empty() {
                    let hit_lines: Vec<String> = global_offsets
                        .iter()
                        .map(|&o| format!("L{}", offset_to_line(&line_starts, o)))
                        .collect();
                    format!(
                        " Exact match found outside range at {} — adjust startLine/endLine or omit them.",
                        hit_lines.join(", ")
                    )
                } else {
                    let eff_s = hunk.start_line.unwrap_or(1).max(1) as usize;
                    let eff_e = hunk
                        .end_line
                        .unwrap_or(line_starts.len() as i64)
                        .min(line_starts.len() as i64)
                        .max(1) as usize;
                    let s1 = find_closest_region_snippet(
                        normalized_content,
                        &norm_target,
                        Some(eff_s),
                        Some(eff_e),
                    );
                    if !s1.is_empty() {
                        s1
                    } else {
                        let s2 = find_closest_region_snippet(
                            normalized_content,
                            &norm_target,
                            None,
                            None,
                        );
                        if !s2.is_empty() {
                            s2
                        } else {
                            format_nearby_lines(
                                normalized_content,
                                Some(eff_s as i64),
                                Some(eff_e as i64),
                            )
                        }
                    }
                }
            } else {
                let s_whole = find_closest_region_snippet(
                    normalized_content,
                    &norm_target,
                    None,
                    None,
                );
                if !s_whole.is_empty() {
                    s_whole
                } else {
                    format_nearby_lines(normalized_content, Some(1), Some(5))
                }
            };

            errors.push(format!(
                "{display_path} hunk #{}: target text not found{range_note}.{hint}",
                idx + 1
            ));
            continue;
        }

        if found_offsets.len() > 1 && !hunk.replace_all {
            let lines: Vec<String> = found_offsets
                .iter()
                .take(10)
                .map(|&o| offset_to_line(&line_starts, o).to_string())
                .collect();
            let file_lines: Vec<&str> = normalized_content.split('\n').collect();
            let mut preview = String::new();
            for &off in found_offsets.iter().take(2) {
                let ln = offset_to_line(&line_starts, off);
                if let Some(ctx_line) = file_lines.get(ln.saturating_sub(1)) {
                    preview.push_str(&format!("\n    L{ln}: {}", compact_preview(ctx_line, 100)));
                }
            }
            errors.push(format!(
                "{display_path} hunk #{}: target matched {} times (lines: {}). Provide startLine/endLine, more surrounding context, or set replaceAll: true.{preview}",
                idx + 1,
                found_offsets.len(),
                lines.join(", ")
            ));
            continue;
        }

        for start in found_offsets {
            spans.push(MatchSpan {
                start,
                end: start + norm_target.len(),
                replacement: norm_replacement.clone(),
                hunk_index: idx,
            });
        }
    }

    if !errors.is_empty() {
        return (normalized_content.to_string(), 0, Vec::new(), errors);
    }

    spans.sort_by_key(|s| (s.start, s.end));
    for i in 1..spans.len() {
        if spans[i].start < spans[i - 1].end {
            let line = offset_to_line(&line_starts, spans[i].start);
            errors.push(format!(
                "{display_path}: hunk #{} and hunk #{} overlap near line {line}.",
                spans[i - 1].hunk_index + 1,
                spans[i].hunk_index + 1
            ));
        }
    }
    if !errors.is_empty() {
        return (normalized_content.to_string(), 0, Vec::new(), errors);
    }

    let mut out = String::with_capacity(normalized_content.len() + 64);
    let mut cursor = 0usize;
    for sp in &spans {
        out.push_str(&normalized_content[cursor..sp.start]);
        out.push_str(&sp.replacement);
        cursor = sp.end;
    }
    out.push_str(&normalized_content[cursor..]);
    (out, spans.len(), notes, Vec::new())
}

fn commit_planned_writes(plans: &[PlannedWrite]) -> Result<(), String> {
    let mut committed: Vec<&PlannedWrite> = Vec::new();
    let pid = std::process::id();

    for (idx, p) in plans.iter().enumerate() {
        if let Some(parent) = p.write_target_path.parent() {
            if let Err(e) = fs::create_dir_all(parent) {
                rollback(&committed);
                return Err(format!("Failed creating parent dir for {}: {e}", p.rel_path));
            }
        }
        let file_name = p
            .write_target_path
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_else(|| "file".into());
        let tmp_path = p
            .write_target_path
            .with_file_name(format!(".{file_name}.wm-tmp.{pid}.{idx}"));

        if let Err(e) = fs::write(&tmp_path, p.new_content.as_bytes()) {
            let _ = fs::remove_file(&tmp_path);
            rollback(&committed);
            return Err(format!("Failed writing temp file for {}: {e}", p.rel_path));
        }
        if let Some(mode) = p.original_mode {
            let _ = fs::set_permissions(&tmp_path, fs::Permissions::from_mode(mode));
        }
        if let Err(e) = fs::rename(&tmp_path, &p.write_target_path) {
            let _ = fs::remove_file(&tmp_path);
            rollback(&committed);
            return Err(format!("Failed renaming temp file for {}: {e}", p.rel_path));
        }
        committed.push(p);
    }
    Ok(())
}

fn rollback(committed: &[&PlannedWrite]) {
    for p in committed.iter().rev() {
        if p.existed {
            if let Some(ref orig) = p.original_bytes {
                let _ = fs::write(&p.write_target_path, orig);
            }
            if let Some(mode) = p.original_mode {
                let _ = fs::set_permissions(&p.write_target_path, fs::Permissions::from_mode(mode));
            }
        } else {
            let _ = fs::remove_file(&p.write_target_path);
        }
    }
}

fn check_destructive_verify(cmd: &str) -> Option<&'static str> {
    static PATS: OnceLock<Vec<(Regex, &'static str)>> = OnceLock::new();
    let pats = PATS.get_or_init(|| {
        vec![
            (Regex::new(r"(?i)\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+(/|~|\$HOME)\b").unwrap(), "destructive recursive rm"),
            (Regex::new(r"(?i)\brm\s+-[a-z]*f[a-z]*r[a-z]*\s+(/|~|\$HOME)\b").unwrap(), "destructive recursive rm"),
            (Regex::new(r"(?i)\bgit\s+reset\s+--hard\b").unwrap(), "destructive git reset --hard"),
            (Regex::new(r"(?i)\bgit\s+push\s+.*--force\b").unwrap(), "destructive git push --force"),
            (Regex::new(r"(?i)\bmkfs\.").unwrap(), "destructive mkfs"),
            (Regex::new(r"(?i)\bdd\s+if=").unwrap(), "destructive dd"),
        ]
    });
    for (re, reason) in pats {
        if re.is_match(cmd) {
            return Some(reason);
        }
    }
    None
}

fn validate_verify(v: Option<&Value>) -> Result<Option<VerifySpec>, String> {
    match v {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(s)) => {
            let t = s.trim();
            if t.is_empty() {
                Ok(None)
            } else {
                Ok(Some(VerifySpec {
                    command: t.to_string(),
                    cwd: None,
                    timeout_sec: None,
                }))
            }
        }
        Some(Value::Object(o)) => {
            let cmd = o
                .get("command")
                .and_then(|x| x.as_str())
                .map(|s| s.trim())
                .unwrap_or("");
            if cmd.is_empty() {
                return Err("Error: 'verify.command' must be a non-empty string.".into());
            }
            let cwd = match o.get("cwd") {
                None | Some(Value::Null) => None,
                Some(Value::String(s)) if !s.trim().is_empty() => Some(s.trim().to_string()),
                Some(Value::String(_)) => None,
                _ => return Err("Error: 'verify.cwd' must be a string path.".into()),
            };
            let timeout_sec = o.get("timeoutSec").and_then(|x| x.as_i64());
            Ok(Some(VerifySpec {
                command: cmd.to_string(),
                cwd,
                timeout_sec,
            }))
        }
        _ => Err("Error: 'verify' must be a command string or object ({ command, cwd?, timeoutSec? }).".into()),
    }
}

pub fn run_apply_edits(args: &Map<String, Value>) -> (String, bool) {
    let parsed_edits = parse_maybe_json_array(args.get("edits"));
    let raw_edits = match parsed_edits {
        ParsedArray::Ok(v) => v,
        ParsedArray::CorruptedLiteral(lit) => {
            return (
                format_corrupted_array_error(
                    "Atomic edit aborted (0 files modified)",
                    "apply_edits",
                    &[CorruptedItem {
                        label: "edits".into(),
                        value_desc: describe_value_type(Some(&lit)),
                        expected: "a JSON array of file edits".into(),
                    }],
                    "pass 'edits' as a JSON array string or fall back to built-in edit_file.",
                ),
                true,
            );
        }
        ParsedArray::WrongType
            if matches!(args.get("edits"), Some(Value::Bool(_)) | Some(Value::Null)) =>
        {
            return (
                format_corrupted_array_error(
                    "Atomic edit aborted (0 files modified)",
                    "apply_edits",
                    &[CorruptedItem {
                        label: "edits".into(),
                        value_desc: describe_value_type(args.get("edits")),
                        expected: "a JSON array of file edits".into(),
                    }],
                    "pass 'edits' as a JSON array string or fall back to built-in edit_file.",
                ),
                true,
            );
        }
        ParsedArray::InvalidJson(detail) => {
            return (
                format!("Error: 'edits' JSON string is invalid ({detail})."),
                true,
            );
        }
        _ => {
            return (
                "Error: 'edits' must be a non-empty array of file edit entries.".into(),
                true,
            );
        }
    };

    if raw_edits.is_empty() {
        return (
            format_corrupted_array_error(
                "Atomic edit aborted (0 files modified)",
                "apply_edits",
                &[CorruptedItem {
                    label: "edits".into(),
                    value_desc: "array (len=0)".into(),
                    expected: "a non-empty array of file edits".into(),
                }],
                "pass 'edits' as a JSON array string or fall back to built-in edit_file.",
            ),
            true,
        );
    }
    if raw_edits.len() > MAX_FILES_PER_CALL {
        return (
            format!("Error: 'edits' supports at most {MAX_FILES_PER_CALL} entries per call."),
            true,
        );
    }

    let mut corrupted = Vec::new();
    for (i, item) in raw_edits.iter().enumerate() {
        let Some(obj) = item.as_object() else {
            corrupted.push(CorruptedItem {
                label: format!("edits[{i}]"),
                value_desc: describe_value_type(Some(item)),
                expected: "a file edit object ({ path, hunks?, create?, overwrite? })".into(),
            });
            continue;
        };
        if let Some(hval) = obj.get("hunks") {
            if let Some(harr) = hval.as_array() {
                for (j, h) in harr.iter().enumerate() {
                    if !h.is_object() {
                        corrupted.push(CorruptedItem {
                            label: format!("edits[{i}].hunks[{j}]"),
                            value_desc: describe_value_type(Some(h)),
                            expected: "a hunk object ({ target, replacement })".into(),
                        });
                    }
                }
            } else if !hval.is_null() {
                corrupted.push(CorruptedItem {
                    label: format!("edits[{i}].hunks"),
                    value_desc: describe_value_type(Some(hval)),
                    expected: "an array of hunk objects".into(),
                });
            }
        }
    }
    if !corrupted.is_empty() {
        return (
            format_corrupted_array_error(
                "Atomic edit aborted (0 files modified)",
                "apply_edits",
                &corrupted,
                "pass 'edits' as a JSON array string or fall back to built-in edit_file.",
            ),
            true,
        );
    }

    let validated_verify = match validate_verify(args.get("verify")) {
        Ok(v) => v,
        Err(e) => return (e, true),
    };

    let base_cwd = match args.get("cwd").and_then(|v| v.as_str()) {
        Some(c) if !c.trim().is_empty() => resolve_path(c, None),
        _ => env::current_dir().unwrap_or_else(|_| PathBuf::from(".")),
    };

    let mut merged_order: Vec<PathBuf> = Vec::new();
    let mut merged_by_path: HashMap<PathBuf, MergedFileEdit> = HashMap::new();
    let mut errors: Vec<String> = Vec::new();

    for (i, item) in raw_edits.iter().enumerate() {
        let obj = item.as_object().unwrap();
        let raw_path = obj
            .get("path")
            .and_then(|v| v.as_str())
            .map(|s| s.trim())
            .unwrap_or("");
        if raw_path.is_empty() {
            errors.push(format!("edits[{i}]: 'path' must be a non-empty string"));
            continue;
        }
        let abs_path = resolve_path(raw_path, Some(&base_cwd));
        let rel_path = relative_posix(&base_cwd, &abs_path);

        // Follow existing symlink target if present & valid
        let write_target_path = match fs::canonicalize(&abs_path) {
            Ok(real) => real,
            Err(_) => abs_path.clone(),
        };

        let create_content = match obj.get("create") {
            None | Some(Value::Null) => None,
            Some(Value::String(s)) => Some(s.clone()),
            Some(other) => {
                errors.push(format!(
                    "{rel_path}: 'create' must be a string (got {})",
                    describe_value_type(Some(other))
                ));
                continue;
            }
        };
        let overwrite = obj.get("overwrite").and_then(|v| v.as_bool()).unwrap_or(false);

        let mut parsed_hunks: Vec<EditHunk> = Vec::new();
        if let Some(harr) = obj.get("hunks").and_then(|v| v.as_array()) {
            for (j, hv) in harr.iter().enumerate() {
                let ho = hv.as_object().unwrap();
                let Some(target) = ho.get("target").and_then(|v| v.as_str()) else {
                    errors.push(format!(
                        "{rel_path} hunk #{}: 'target' must be a non-empty string",
                        j + 1
                    ));
                    continue;
                };
                if target.is_empty() {
                    errors.push(format!(
                        "{rel_path} hunk #{}: 'target' must be a non-empty string",
                        j + 1
                    ));
                    continue;
                }
                let Some(replacement) = ho.get("replacement").and_then(|v| v.as_str()) else {
                    errors.push(format!(
                        "{rel_path} hunk #{}: 'replacement' must be a string",
                        j + 1
                    ));
                    continue;
                };
                parsed_hunks.push(EditHunk {
                    target: target.to_string(),
                    replacement: replacement.to_string(),
                    start_line: ho.get("startLine").and_then(|v| v.as_i64()),
                    end_line: ho.get("endLine").and_then(|v| v.as_i64()),
                    replace_all: ho.get("replaceAll").and_then(|v| v.as_bool()).unwrap_or(false),
                    strict_window: ho.get("strictWindow").and_then(|v| v.as_bool()),
                });
            }
        }

        if create_content.is_some() && !parsed_hunks.is_empty() {
            errors.push(format!(
                "{rel_path}: cannot specify both 'create' and 'hunks' for the same file"
            ));
            continue;
        }
        if create_content.is_none() && parsed_hunks.is_empty() {
            errors.push(format!(
                "{rel_path}: must provide either 'hunks' (non-empty) or 'create'"
            ));
            continue;
        }

        if let Some(existing) = merged_by_path.get_mut(&abs_path) {
            if create_content.is_some() || existing.create.is_some() {
                errors.push(format!(
                    "{rel_path}: duplicate entry mixes 'create' with another edit"
                ));
                continue;
            }
            existing.hunks.extend(parsed_hunks);
        } else {
            merged_order.push(abs_path.clone());
            merged_by_path.insert(
                abs_path.clone(),
                MergedFileEdit {
                    abs_path,
                    write_target_path,
                    rel_path,
                    hunks: parsed_hunks,
                    create: create_content,
                    overwrite,
                },
            );
        }
    }

    let dry_run = args.get("dryRun").and_then(|v| v.as_bool()).unwrap_or(false);
    let best_effort = args.get("bestEffort").and_then(|v| v.as_bool()).unwrap_or(false);
    let default_strict = args.get("strictWindow").and_then(|v| v.as_bool()).unwrap_or(false);

    let mut plans: Vec<PlannedWrite> = Vec::new();
    for key in &merged_order {
        let item = &merged_by_path[key];
        if let Some(ref create_text) = item.create {
            // Check symlink_metadata for dangling symlink protection
            let lmeta = fs::symlink_metadata(&item.abs_path);
            let exists_stat = fs::metadata(&item.abs_path);
            if let Ok(lm) = &lmeta {
                if lm.file_type().is_symlink() && exists_stat.is_err() {
                    errors.push(format!(
                        "{}: refusing to overwrite dangling symlink without explicit removal",
                        item.rel_path
                    ));
                    continue;
                }
            }
            let exists = exists_stat.is_ok();
            if exists && !item.overwrite {
                errors.push(format!(
                    "{}: file already exists (set overwrite: true to replace)",
                    item.rel_path
                ));
                continue;
            }
            let (orig_bytes, orig_mode, old_lines) = if exists {
                let b = fs::read(&item.write_target_path).ok();
                let m = fs::metadata(&item.write_target_path)
                    .ok()
                    .map(|md| md.permissions().mode() & 0o7777);
                let ol = b
                    .as_ref()
                    .map(|raw| count_lines(&String::from_utf8_lossy(raw).replace("\r\n", "\n")))
                    .unwrap_or(0);
                (b, m, ol)
            } else {
                (None, None, 0)
            };
            let new_lines = count_lines(&create_text.replace("\r\n", "\n"));
            plans.push(PlannedWrite {
                write_target_path: item.write_target_path.clone(),
                rel_path: item.rel_path.clone(),
                existed: exists,
                original_bytes: orig_bytes,
                original_mode: orig_mode,
                new_content: create_text.clone(),
                hunk_count: 1,
                line_delta: new_lines - old_lines,
                created: !exists,
                notes: Vec::new(),
            });
            continue;
        }

        let file_data = match read_text_file(&item.write_target_path, 10 * 1024 * 1024) {
            Ok(d) => d,
            Err(e) => {
                errors.push(format!("{}: {e}", item.rel_path));
                continue;
            }
        };
        let norm_orig = file_data.content.replace("\r\n", "\n");
        let (new_norm, applied_matches, notes, plan_errs) =
            plan_hunks_for_content(&norm_orig, &item.hunks, &item.rel_path, default_strict);
        if !plan_errs.is_empty() {
            errors.extend(plan_errs);
            continue;
        }
        let final_content = if file_data.eol == "\r\n" {
            new_norm.replace('\n', "\r\n")
        } else {
            new_norm.clone()
        };
        let line_delta = count_lines(&new_norm) - count_lines(&norm_orig);
        plans.push(PlannedWrite {
            write_target_path: item.write_target_path.clone(),
            rel_path: item.rel_path.clone(),
            existed: true,
            original_bytes: Some(file_data.raw_bytes),
            original_mode: Some(file_data.mode),
            new_content: final_content,
            hunk_count: applied_matches,
            line_delta,
            created: false,
            notes,
        });
    }

    if !errors.is_empty() && (!best_effort || plans.is_empty()) {
        let prefix = if best_effort {
            "Edit aborted (0 files modified):"
        } else {
            "Atomic edit aborted (0 files modified):"
        };
        return (
            truncate_with_byte_notice(
                &format!("{prefix}\n- {}", errors.join("\n- ")),
                DEFAULT_INLINE_MAX_BYTES,
            ),
            true,
        );
    }

    if !dry_run {
        if let Err(e) = commit_planned_writes(&plans) {
            return (format!("Write failed (changes rolled back): {e}"), true);
        }
    }

    let summary_lines: Vec<String> = plans
        .iter()
        .map(|p| {
            let delta = if p.line_delta >= 0 {
                format!("+{}", p.line_delta)
            } else {
                p.line_delta.to_string()
            };
            let note_str = if p.notes.is_empty() {
                String::new()
            } else {
                format!("; {}", p.notes.join("; "))
            };
            let action = if p.created {
                "created".to_string()
            } else {
                format!(
                    "updated ({} match{}{note_str})",
                    p.hunk_count,
                    if p.hunk_count == 1 { "" } else { "es" }
                )
            };
            format!("- {}: {action}, lines {delta}", p.rel_path)
        })
        .collect();

    if best_effort && !errors.is_empty() {
        let total_files = merged_by_path.len();
        let failed_file_cnt = total_files.saturating_sub(plans.len()).max(1);
        let partial_header = if dry_run {
            format!(
                "Partial dry-run ({}/{total_files} file(s) valid; {failed_file_cnt} file(s) failed):",
                plans.len()
            )
        } else {
            format!(
                "Partial edit applied ({}/{total_files} file(s) written; {failed_file_cnt} file(s) failed — do NOT re-send applied files):",
                plans.len()
            )
        };
        let mut parts = vec![
            partial_header,
            format!("Applied:\n{}", summary_lines.join("\n")),
            format!("Failed (fix only these):\n- {}", errors.join("\n- ")),
        ];
        if !dry_run && validated_verify.is_some() {
            parts.push(
                "Verify skipped because failed file(s) remain; fix only the failed file(s) and re-run verify."
                    .into(),
            );
        }
        return (
            truncate_with_byte_notice(&parts.join("\n\n"), DEFAULT_INLINE_MAX_BYTES),
            true,
        );
    }

    let header = if dry_run {
        format!("Dry run validated {} file(s) (0 files modified):", plans.len())
    } else {
        format!("Applied edits to {} file(s):", plans.len())
    };
    let mut parts = vec![format!("{header}\n{}", summary_lines.join("\n"))];

    if !dry_run {
        if let Some(vspec) = validated_verify {
            let verify_cwd = match vspec.cwd {
                Some(ref c) => resolve_path(c, Some(&base_cwd)),
                None => base_cwd.clone(),
            };
            let raw_to = vspec.timeout_sec.unwrap_or_else(|| {
                clamp_int(
                    args.get("verifyTimeoutSec"),
                    1,
                    MCP_CALL_BUDGET_SEC as i64,
                    60,
                )
            });
            let timeout_ms = (raw_to.clamp(1, MCP_CALL_BUDGET_SEC as i64) as u64) * 1000;
            let max_verify_chars = clamp_int(args.get("maxVerifyChars"), 300, 7_500, 4000) as usize;

            if let Some(reason) = check_destructive_verify(&vspec.command) {
                parts.push(format!(
                    "\nVerify [BLOCKED]: {reason} in verify command `{}`.",
                    vspec.command
                ));
                return (
                    truncate_with_byte_notice(&parts.join("\n"), DEFAULT_INLINE_MAX_BYTES),
                    true,
                );
            }

            if let Some(res) =
                try_run_with_wm_squeeze(&vspec.command, &verify_cwd, timeout_ms, max_verify_chars)
            {
                let status = if res.timed_out {
                    "TIMEOUT".to_string()
                } else if res.exit_code == Some(0) {
                    "PASS".to_string()
                } else {
                    format!(
                        "FAIL (exit {})",
                        res.exit_code
                            .map(|c| c.to_string())
                            .unwrap_or_else(|| "err".into())
                    )
                };
                let st = res.stdout.trim();
                let se = res.stderr.trim();
                let comb = match (st.is_empty(), se.is_empty()) {
                    (true, true) => String::new(),
                    (false, true) => st.to_string(),
                    (true, false) => se.to_string(),
                    (false, false) => format!("{st}\n{se}"),
                };
                let sq_tag = if comb.contains("cache-hit") {
                    "squeezed+cached"
                } else {
                    "squeezed"
                };
                let formatted = slice_safe_chars(
                    if comb.is_empty() { "(no output)" } else { &comb },
                    max_verify_chars,
                );
                parts.push(format!(
                    "\nVerify [{status}, {sq_tag} in {}ms] `{}`:\n{formatted}",
                    res.duration_ms, vspec.command
                ));
            } else {
                let res = run_shell_command(&vspec.command, &verify_cwd, timeout_ms);
                let status = if res.timed_out {
                    "TIMEOUT".to_string()
                } else if res.exit_code == Some(0) {
                    "PASS".to_string()
                } else {
                    format!(
                        "FAIL (exit {})",
                        res.exit_code
                            .map(|c| c.to_string())
                            .unwrap_or_else(|| "err".into())
                    )
                };
                let formatted = format_compact_command_output(
                    &res.stdout,
                    &res.stderr,
                    res.exit_code,
                    res.timed_out,
                    res.error.as_deref(),
                    max_verify_chars,
                );
                parts.push(format!(
                    "\nVerify [{status} in {}ms] `{}`:\n{formatted}",
                    res.duration_ms, vspec.command
                ));
            }
        }
    }

    let _ = Path::new(".");
    let out = truncate_with_byte_notice(&parts.join("\n"), DEFAULT_INLINE_MAX_BYTES);
    (append_lakshmi_trailer(out, DEFAULT_INLINE_MAX_BYTES), false)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mk_hunk(target: &str, replacement: &str, strict_window: Option<bool>) -> EditHunk {
        EditHunk {
            target: target.to_string(),
            replacement: replacement.to_string(),
            start_line: None,
            end_line: None,
            replace_all: false,
            strict_window,
        }
    }

    #[test]
    fn test_whitespace_normalized_unique_match_succeeds() {
        let content = concat!(
            "fn outer() {\n",
            "    if ready {\n",
            "        let x = 1;  \n",
            "        let y = 2;\n",
            "    }\n",
            "}\n"
        );
        // Target omits the 8-space indent and adds extra inner/trailing spaces
        let hunks = vec![mk_hunk(
            "  let x = 1;\n  let y = 2;   ",
            "  let x = 10;\n  let y = 20;",
            None,
        )];
        let (updated, count, notes, errs) =
            plan_hunks_for_content(content, &hunks, "demo.rs", false);
        assert!(errs.is_empty(), "unexpected errors: {errs:?}");
        assert_eq!(count, 1);
        assert!(notes.iter().any(|n| n.contains("whitespace normalized at L3")));
        assert_eq!(
            updated,
            concat!(
                "fn outer() {\n",
                "    if ready {\n",
                "        let x = 10;\n",
                "        let y = 20;\n",
                "    }\n",
                "}\n"
            )
        );

        // If replacement already matches file indentation, do not double-indent
        let hunks_preindented = vec![mk_hunk(
            "let x = 1;\nlet y = 2;",
            "        let x = 30;\n        let y = 40;",
            Some(false),
        )];
        let (updated2, count2, _, errs2) =
            plan_hunks_for_content(content, &hunks_preindented, "demo.rs", false);
        assert!(errs2.is_empty(), "unexpected errors: {errs2:?}");
        assert_eq!(count2, 1);
        assert!(updated2.contains("        let x = 30;\n        let y = 40;\n"));
    }

    #[test]
    fn test_whitespace_normalized_ambiguous_or_strict_fails_closed() {
        let content = concat!(
            "fn a() {\n",
            "    let x = 1;\n",
            "    let y = 2;\n",
            "}\n",
            "fn b() {\n",
            "        let x = 1;\n",
            "        let y = 2;\n",
            "}\n"
        );
        let hunks = vec![mk_hunk(
            "let x = 1;\nlet y = 2;",
            "let x = 9;\nlet y = 9;",
            None,
        )];
        let (unchanged, count, _, errs) =
            plan_hunks_for_content(content, &hunks, "dup.rs", false);
        assert_eq!(count, 0);
        assert_eq!(unchanged, content);
        assert_eq!(errs.len(), 1);
        assert!(errs[0].contains("target text not found"));

        // strict_window = true also disables whitespace-normalized fallback even on unique match
        let unique_content = "    let alpha = 1;\n    let beta = 2;\n";
        let strict_hunks = vec![mk_hunk(
            "let alpha = 1;\nlet beta = 2;",
            "let alpha = 3;\nlet beta = 4;",
            Some(true),
        )];
        let (_, strict_count, _, strict_errs) =
            plan_hunks_for_content(unique_content, &strict_hunks, "strict.rs", false);
        assert_eq!(strict_count, 0);
        assert_eq!(strict_errs.len(), 1);

        // Single-line target with different leading indent must not trigger multi-line fallback
        let single_hunks = vec![mk_hunk("        let alpha = 1;", "        let alpha = 9;", None)];
        let (_, single_count, _, single_errs) =
            plan_hunks_for_content(unique_content, &single_hunks, "single.rs", false);
        assert_eq!(single_count, 0);
        assert_eq!(single_errs.len(), 1);
    }

    #[test]
    fn test_range_scoped_whitespace_normalized_fallback_disambiguates() {
        let content = concat!(
            "fn a() {\n",
            "    let x = 1;\n",
            "    let y = 2;\n",
            "}\n",
            "fn b() {\n",
            "        let x = 1;\n",
            "        let y = 2;\n",
            "}\n"
        );
        let hunks = vec![EditHunk {
            target: "let x = 1;\nlet y = 2;".to_string(),
            replacement: "let x = 9;\nlet y = 9;".to_string(),
            start_line: Some(5),
            end_line: Some(8),
            replace_all: false,
            strict_window: None,
        }];
        let (updated, count, notes, errs) =
            plan_hunks_for_content(content, &hunks, "scoped.rs", false);
        assert!(errs.is_empty(), "unexpected errors: {errs:?}");
        assert_eq!(count, 1);
        assert!(notes.iter().any(|n| n.contains("whitespace normalized at L6")));
        assert!(updated.contains("    let x = 1;\n    let y = 2;\n"));
        assert!(updated.contains("        let x = 9;\n        let y = 9;\n"));
    }

    #[test]
    fn test_closest_region_diagnostic_is_compact_5_lines_with_exact_reason() {
        let content = concat!(
            "use std::io::Read;\n",
            "use std::io::Write;\n",
            "fn helper_one() {\n",
            "    let a = 1;\n",
            "}\n",
            "fn target_block() {\n",
            "    let alpha = compute_value();\n",
            "    let beta = actual_drift_here();\n",
            "    let gamma = 3;\n",
            "    let delta = 4;\n",
            "    let epsilon = 5;\n",
            "}\n"
        );
        let hunks = vec![mk_hunk(
            "use std::io::Read;\nfn target_block() {\n    let alpha = compute_value();\n    let beta = wrong_call();\n    let gamma = 3;\n}",
            "fn target_block() {}",
            None,
        )];
        let (_, count, _, errs) = plan_hunks_for_content(content, &hunks, "diag.rs", false);
        assert_eq!(count, 0);
        assert_eq!(errs.len(), 1);
        let err = &errs[0];
        assert!(err.contains("Reason:"), "missing exact Reason in: {err}");
        assert!(err.contains("Closest match L"), "missing Closest match window in: {err}");
        assert!(err.contains("actual_drift_here"), "picked wrong region: {err}");
        let shown_lines = err
            .lines()
            .filter(|l| l.starts_with("    ") && l.contains(": "))
            .count();
        assert!(
            shown_lines <= 5 && shown_lines >= 1,
            "expected compact <=5 line snippet, got {shown_lines} lines in:\n{err}"
        );
    }

    #[test]
    fn test_ambiguous_multi_match_includes_line_previews() {
        let content = "let v = 1;\nlet a = 2;\nlet v = 1;\n";
        let hunks = vec![mk_hunk("let v = 1;", "let v = 2;", None)];
        let (_, count, _, errs) = plan_hunks_for_content(content, &hunks, "multi.rs", false);
        assert_eq!(count, 0);
        assert_eq!(errs.len(), 1);
        assert!(errs[0].contains("target matched 2 times (lines: 1, 3)"));
        assert!(errs[0].contains("L1: let v = 1;"));
        assert!(errs[0].contains("L3: let v = 1;"));
    }
}
