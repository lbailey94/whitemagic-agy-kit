//! wm-ocria — Native Rust $0 CPU OCR binary & persistent warm stdio worker for OCRia-nano-1.
//!
//! Uses `ort` with `load-dynamic` so zero heavy C++ ONNX Runtime libraries are statically linked;
//! dynamically locates `libonnxruntime.so` / `.dylib` at startup (via ORT_DYLIB_PATH, ~/.local/lib,
//! Python site-packages, or system paths). Eliminates Python PIL + BFS post-processing (~240x faster
//! connected-component labeling) while preserving 100% JSON protocol parity with `cua-ocr-helper.py`.

mod airlock;

use base64::Engine as _;
use image::imageops::FilterType;
use image::{DynamicImage, GenericImageView, GrayImage, RgbImage};
use ndarray::{Array2, Array4};
use ort::session::Session;
use ort::session::builder::GraphOptimizationLevel;
use ort::value::Tensor;
use serde::{Deserialize, Serialize};
use std::collections::VecDeque;
use std::env;
use std::fs;
use std::io::{self, BufRead, Write};
use std::path::{Path, PathBuf};
use std::time::Instant;

const IMAGENET_MEAN: [f32; 3] = [0.485, 0.456, 0.406];
const IMAGENET_STD: [f32; 3] = [0.229, 0.224, 0.225];
const REC_H: u32 = 32;
const BUCKET_W: usize = 128;
const MAX_W: u32 = 1280;

#[derive(Clone, Debug, Serialize)]
struct OcrLine {
    text: String,
    bbox: [i32; 4],
    center: [i32; 2],
    confidence: f32,
    det_score: f32,
}

#[derive(Clone, Debug, Serialize)]
struct TextMatch {
    text: String,
    matched: String,
    exact: bool,
    confidence: f32,
    line_bbox: [i32; 4],
    target_bbox: [i32; 4],
    center: [i32; 2],
}

#[derive(Debug, Serialize)]
struct OcrResponse {
    #[serde(skip_serializing_if = "Option::is_none")]
    id: Option<serde_json::Value>,
    ok: bool,
    engine: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    warm: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    error: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    image_size: Option<[u32; 2]>,
    #[serde(skip_serializing_if = "Option::is_none")]
    dark_mode_inverted: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    line_count: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    det_ms: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    rec_ms: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    boxes_ms: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    total_ms: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    lines: Option<Vec<OcrLine>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    find: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    matches: Option<Vec<TextMatch>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    best_match: Option<TextMatch>,
    #[serde(skip_serializing_if = "Option::is_none")]
    text: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    chars: Option<usize>,
}

#[derive(Debug, Deserialize)]
struct WorkerReq {
    id: Option<serde_json::Value>,
    cmd: Option<String>,
    image_path: Option<String>,
    image_b64: Option<String>,
    find: Option<String>,
    long_side: Option<u32>,
    crop: Option<[f64; 4]>,
}

fn home_dir() -> PathBuf {
    env::var("HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from("/tmp"))
}

fn default_model_dir() -> PathBuf {
    if let Ok(p) = env::var("WM_OCRIA_MODEL_DIR") {
        if !p.trim().is_empty() {
            return PathBuf::from(p);
        }
    }
    home_dir().join(".local/share/whitemagic/models/ocria-nano-1")
}

fn find_ort_dylib() -> Option<PathBuf> {
    if let Ok(explicit) = env::var("ORT_DYLIB_PATH") {
        let p = PathBuf::from(explicit.trim());
        if p.is_file() {
            return Some(p);
        }
    }
    let home = home_dir();
    let direct_cands = [
        home.join(".local/lib/libonnxruntime.so"),
        home.join(".local/lib/libonnxruntime.dylib"),
        PathBuf::from("/usr/local/lib/libonnxruntime.so"),
        PathBuf::from("/usr/lib/libonnxruntime.so"),
        PathBuf::from("/opt/homebrew/lib/libonnxruntime.dylib"),
    ];
    for c in &direct_cands {
        if c.is_file() {
            return Some(c.clone());
        }
    }
    // Probe ~/.local/lib/python*/site-packages/onnxruntime/capi/libonnxruntime.so*
    let local_lib = home.join(".local/lib");
    if let Ok(entries) = fs::read_dir(&local_lib) {
        for ent in entries.flatten() {
            let nm = ent.file_name().to_string_lossy().into_owned();
            if nm.starts_with("python") {
                let capi = ent.path().join("site-packages/onnxruntime/capi");
                if let Ok(cfiles) = fs::read_dir(&capi) {
                    let mut matches: Vec<PathBuf> = cfiles
                        .flatten()
                        .map(|e| e.path())
                        .filter(|p| {
                            let bn = p.file_name().and_then(|s| s.to_str()).unwrap_or("");
                            bn.starts_with("libonnxruntime.so")
                                || bn.starts_with("libonnxruntime.") && bn.ends_with(".dylib")
                        })
                        .collect();
                    matches.sort();
                    if let Some(best) = matches.pop() {
                        return Some(best);
                    }
                }
            }
        }
    }
    None
}

fn round1(v: f64) -> f64 {
    (v * 10.0).round() / 10.0
}

fn round3(v: f32) -> f32 {
    (v * 1000.0).round() / 1000.0
}

fn connected_boxes(prob: &[f32], h: usize, w: usize, thresh: f32) -> Vec<(i32, i32, i32, i32, f32)> {
    let n = h * w;
    let mut visited = vec![0u8; n];
    let mut queue: VecDeque<usize> = VecDeque::with_capacity(2048);
    let mut boxes = Vec::new();

    for sy in 0..h {
        let row_off = sy * w;
        for sx in 0..w {
            let start = row_off + sx;
            if visited[start] != 0 || prob[start] <= thresh {
                continue;
            }
            visited[start] = 1;
            queue.clear();
            queue.push_back(start);
            let mut min_x = sx;
            let mut max_x = sx;
            let mut min_y = sy;
            let mut max_y = sy;
            let mut score_sum = 0.0f64;
            let mut count = 0usize;

            while let Some(cur) = queue.pop_front() {
                let cy = cur / w;
                let cx = cur % w;
                score_sum += prob[cur] as f64;
                count += 1;
                if cx < min_x { min_x = cx; }
                if cx > max_x { max_x = cx; }
                if cy < min_y { min_y = cy; }
                if cy > max_y { max_y = cy; }

                if cy > 0 {
                    let ni = cur - w;
                    if visited[ni] == 0 && prob[ni] > thresh {
                        visited[ni] = 1;
                        queue.push_back(ni);
                    }
                }
                if cy + 1 < h {
                    let ni = cur + w;
                    if visited[ni] == 0 && prob[ni] > thresh {
                        visited[ni] = 1;
                        queue.push_back(ni);
                    }
                }
                if cx > 0 {
                    let ni = cur - 1;
                    if visited[ni] == 0 && prob[ni] > thresh {
                        visited[ni] = 1;
                        queue.push_back(ni);
                    }
                }
                if cx + 1 < w {
                    let ni = cur + 1;
                    if visited[ni] == 0 && prob[ni] > thresh {
                        visited[ni] = 1;
                        queue.push_back(ni);
                    }
                }
            }
            if count >= 4 {
                let mean = (score_sum / count as f64) as f32;
                if mean >= thresh {
                    boxes.push((min_x as i32, min_y as i32, (max_x + 1) as i32, (max_y + 1) as i32, mean));
                }
            }
        }
    }
    boxes
}

fn merge_line_boxes(mut boxes: Vec<(i32, i32, i32, i32, f32)>) -> Vec<(i32, i32, i32, i32, f32)> {
    if boxes.len() <= 1 {
        return boxes;
    }
    boxes.sort_by_key(|b| ((b.1 + b.3) / 2, b.0));
    let mut merged: Vec<(i32, i32, i32, i32, f32)> = Vec::with_capacity(boxes.len());
    for (x1, y1, x2, y2, sc) in boxes {
        let cy = 0.5 * (y1 + y2) as f32;
        let bh = ((y2 - y1) as f32).max(1.0);
        let mut attached = false;
        for m in &mut merged {
            let mcy = 0.5 * (m.1 + m.3) as f32;
            let mh = ((m.3 - m.1) as f32).max(1.0);
            let ov_y = y2.min(m.3) - y1.max(m.1);
            let gap_x = (x1 - m.2).max(m.0 - x2).max(0) as f32;
            let max_h = bh.max(mh);
            if (ov_y > 0 || (cy - mcy).abs() <= 0.45 * max_h) && gap_x <= 2.2 * max_h {
                m.0 = m.0.min(x1);
                m.1 = m.1.min(y1);
                m.2 = m.2.max(x2);
                m.3 = m.3.max(y2);
                m.4 = m.4.max(sc);
                attached = true;
                break;
            }
        }
        if !attached {
            merged.push((x1, y1, x2, y2, sc));
        }
    }
    merged.sort_by_key(|b| (b.1, b.0));
    merged
}

fn find_text_matches(lines: &[OcrLine], query: &str) -> Vec<TextMatch> {
    let q_raw = query.trim();
    if q_raw.is_empty() {
        return Vec::new();
    }
    let q_low = q_raw.to_lowercase();
    let mut matches = Vec::new();

    for ln in lines {
        let low = ln.text.to_lowercase();
        let (exact, byte_idx, match_chars) = if let Some(pos) = low.find(&q_low) {
            (true, pos, q_raw.chars().count())
        } else {
            let toks: Vec<&str> = q_low.split_whitespace().collect();
            if toks.is_empty() || !toks.iter().all(|t| low.contains(t)) {
                continue;
            }
            let first = low.find(toks[0]).unwrap_or(0);
            let last_tok = toks[toks.len() - 1];
            let last_end = low.rfind(last_tok).unwrap_or(first) + last_tok.len();
            let span_c = low[first..last_end.min(low.len())].chars().count();
            (false, first, span_c.max(q_raw.chars().count()))
        };

        let char_idx = low[..byte_idx.min(low.len())].chars().count();
        let n_chars = ln.text.chars().count().max(1);
        let frac_start = (char_idx as f64 / n_chars as f64).clamp(0.0, 1.0);
        let frac_end = ((char_idx + match_chars) as f64 / n_chars as f64).clamp(frac_start, 1.0);
        let [gx1, gy1, gx2, gy2] = ln.bbox;
        let span_w = (gx2 - gx1).max(1) as f64;
        let sx1 = (gx1 as f64 + frac_start * span_w).round() as i32;
        let sx2 = ((gx1 as f64 + frac_end * span_w).round() as i32).max(sx1 + 2);
        matches.push(TextMatch {
            text: ln.text.clone(),
            matched: q_raw.to_string(),
            exact,
            confidence: ln.confidence,
            line_bbox: [gx1, gy1, gx2, gy2],
            target_bbox: [sx1, gy1, sx2, gy2],
            center: [(sx1 + sx2) / 2, (gy1 + gy2) / 2],
        });
    }
    matches.sort_by(|a, b| {
        a.exact
            .cmp(&b.exact)
            .reverse()
            .then_with(|| {
                b.confidence
                    .partial_cmp(&a.confidence)
                    .unwrap_or(std::cmp::Ordering::Equal)
            })
            .then_with(|| a.text.len().cmp(&b.text.len()))
    });
    matches
}

struct OcriaEngine {
    det: Session,
    rec: Session,
    charset: Vec<String>,
    thresh: f32,
}

impl OcriaEngine {
    fn load(model_dir: &Path, intra_threads: usize) -> Result<Self, String> {
        let dylib = find_ort_dylib()
            .ok_or_else(|| "libonnxruntime shared library not found (set ORT_DYLIB_PATH)".to_string())?;
        let dylib_str = dylib.to_string_lossy().into_owned();
        ort::init_from(&dylib_str)
            .commit()
            .map_err(|e| format!("ort::init_from({dylib_str}) failed: {e}"))?;

        let det = Session::builder()
            .map_err(|e| format!("det builder: {e}"))?
            .with_optimization_level(GraphOptimizationLevel::Level3)
            .map_err(|e| format!("det opt: {e}"))?
            .with_intra_threads(intra_threads)
            .map_err(|e| format!("det threads: {e}"))?
            .commit_from_file(model_dir.join("det.onnx"))
            .map_err(|e| format!("load det.onnx: {e}"))?;

        let rec = Session::builder()
            .map_err(|e| format!("rec builder: {e}"))?
            .with_optimization_level(GraphOptimizationLevel::Level3)
            .map_err(|e| format!("rec opt: {e}"))?
            .with_intra_threads(intra_threads)
            .map_err(|e| format!("rec threads: {e}"))?
            .commit_from_file(model_dir.join("rec_latin.onnx"))
            .map_err(|e| format!("load rec_latin.onnx: {e}"))?;

        let cs_raw = fs::read_to_string(model_dir.join("rec_latin.charset.json"))
            .map_err(|e| format!("read charset: {e}"))?;
        let charset: Vec<String> = serde_json::from_str(&cs_raw)
            .map_err(|e| format!("parse charset: {e}"))?;

        let thresh = fs::read_to_string(model_dir.join("det.meta.json"))
            .ok()
            .and_then(|s| serde_json::from_str::<serde_json::Value>(&s).ok())
            .and_then(|v| v.get("thresh").and_then(|x| x.as_f64()))
            .map(|f| f as f32)
            .unwrap_or(0.55);

        Ok(Self { det, rec, charset, thresh })
    }

    fn ocr_dynamic_image(
        &mut self,
        img: DynamicImage,
        long_side: u32,
        crop: Option<[f64; 4]>,
        find: Option<&str>,
    ) -> Result<OcrResponse, String> {
        let t0 = Instant::now();
        let (full_w, full_h) = img.dimensions();
        let (work_img, ox, oy) = if let Some([cx, cy, cw, ch]) = crop {
            let x = (cx.round() as i32).max(0) as u32;
            let y = (cy.round() as i32).max(0) as u32;
            let w = (cw.round() as u32).max(1).min(full_w.saturating_sub(x).max(1));
            let h = (ch.round() as u32).max(1).min(full_h.saturating_sub(y).max(1));
            (img.crop_imm(x, y, w, h), x as i32, y as i32)
        } else {
            (img, 0, 0)
        };

        let mut rgb: RgbImage = work_img.to_rgb8();
        let (orig_w, orig_h) = rgb.dimensions();

        // Fast dark-mode median luminance probe (sample grid <= 32x32)
        let step_x = (orig_w / 32).max(1) as usize;
        let step_y = (orig_h / 32).max(1) as usize;
        let mut lums = Vec::with_capacity(1024);
        let raw_rgb = rgb.as_raw();
        let mut y = 0usize;
        while y < orig_h as usize {
            let mut x = 0usize;
            while x < orig_w as usize {
                let p = (y * orig_w as usize + x) * 3;
                let lum = (raw_rgb[p] as u32 * 77 + raw_rgb[p + 1] as u32 * 150 + raw_rgb[p + 2] as u32 * 29) >> 8;
                lums.push(lum as u8);
                x += step_x;
            }
            y += step_y;
        }
        lums.sort_unstable();
        let med_lum = lums.get(lums.len() / 2).copied().unwrap_or(255);
        let dark_mode_inverted = (med_lum as f32 / 255.0) < 0.42;
        if dark_mode_inverted {
            for b in rgb.as_mut().iter_mut() {
                *b = 255 - *b;
            }
        }

        let scale = (long_side as f32 / orig_w.max(orig_h).max(1) as f32).min(1.0);
        let det_w = (((orig_w as f32 * scale / 32.0).round() as u32) * 32).max(32);
        let det_h = (((orig_h as f32 * scale / 32.0).round() as u32) * 32).max(32);
        let det_img = image::imageops::resize(&rgb, det_w, det_h, FilterType::Triangle);

        let dw = det_w as usize;
        let dh = det_h as usize;
        let mut det_in = Array4::<f32>::zeros((1, 3, dh, dw));
        let det_raw = det_img.as_raw();
        for yy in 0..dh {
            for xx in 0..dw {
                let idx = (yy * dw + xx) * 3;
                det_in[[0, 0, yy, xx]] = (det_raw[idx] as f32 / 255.0 - IMAGENET_MEAN[0]) / IMAGENET_STD[0];
                det_in[[0, 1, yy, xx]] = (det_raw[idx + 1] as f32 / 255.0 - IMAGENET_MEAN[1]) / IMAGENET_STD[1];
                det_in[[0, 2, yy, xx]] = (det_raw[idx + 2] as f32 / 255.0 - IMAGENET_MEAN[2]) / IMAGENET_STD[2];
            }
        }

        let t_det0 = Instant::now();
        let det_tensor = Tensor::from_array(det_in).map_err(|e| format!("det tensor: {e}"))?;
        let det_outputs = self.det.run(ort::inputs!["x" => det_tensor]).map_err(|e| format!("det run: {e}"))?;
        let (prob_shape, prob_data) = det_outputs[0]
            .try_extract_tensor::<f32>()
            .map_err(|e| format!("det extract: {e}"))?;
        let det_ms = t_det0.elapsed().as_secs_f64() * 1000.0;

        let ph = prob_shape[2] as usize;
        let pw = prob_shape[3] as usize;

        let t_box0 = Instant::now();
        let raw_boxes = connected_boxes(prob_data, ph, pw, self.thresh);
        let boxes = merge_line_boxes(raw_boxes);
        let boxes_ms = t_box0.elapsed().as_secs_f64() * 1000.0;

        let sx = orig_w as f32 / pw.max(1) as f32;
        let sy = orig_h as f32 / ph.max(1) as f32;
        let gray_full: GrayImage = DynamicImage::ImageRgb8(rgb).to_luma8();

        let mut crops: Vec<GrayImage> = Vec::with_capacity(boxes.len());
        let mut bboxes: Vec<([i32; 4], f32)> = Vec::with_capacity(boxes.len());
        for (bx1, by1, bx2, by2, det_sc) in boxes {
            let bh = ((by2 - by1) as f32).max(2.0);
            let pad_y = (bh * 0.45).max(2.0);
            let pad_x = (bh * 0.65).max(3.0);
            let x1 = (((bx1 as f32 - pad_x) * sx).round() as i32).max(0);
            let y1 = (((by1 as f32 - pad_y) * sy).round() as i32).max(0);
            let x2 = (((bx2 as f32 + pad_x) * sx).round() as i32).min(orig_w as i32);
            let y2 = (((by2 as f32 + pad_y) * sy).round() as i32).min(orig_h as i32);
            if x2 - x1 < 6 || y2 - y1 < 6 {
                continue;
            }
            let cw = (x2 - x1) as u32;
            let ch = (y2 - y1) as u32;
            let sub = image::imageops::crop_imm(&gray_full, x1 as u32, y1 as u32, cw, ch).to_image();
            let nw = ((cw as f32 * REC_H as f32 / ch.max(1) as f32).round() as u32).clamp(8, MAX_W);
            let resized = image::imageops::resize(&sub, nw, REC_H, FilterType::CatmullRom);
            crops.push(resized);
            bboxes.push(([x1 + ox, y1 + oy, x2 + ox, y2 + oy], det_sc));
        }

        let t_rec0 = Instant::now();
        let mut lines_out: Vec<OcrLine> = Vec::with_capacity(crops.len());
        if !crops.is_empty() {
            let max_cw = crops.iter().map(|c| c.width() as usize).max().unwrap_or(BUCKET_W);
            let pad_w = max_cw.div_ceil(BUCKET_W).max(1) * BUCKET_W;
            let n_crops = crops.len();
            let mut batch = Array4::<f32>::from_elem((n_crops, 1, REC_H as usize, pad_w), 1.0f32);
            for (i, c) in crops.iter().enumerate() {
                let cw = c.width() as usize;
                let raw = c.as_raw();
                for yy in 0..(REC_H as usize) {
                    let row = yy * cw;
                    for xx in 0..cw {
                        batch[[i, 0, yy, xx]] = (raw[row + xx] as f32 / 255.0 - 0.5) / 0.5;
                    }
                }
            }

            let rec_tensor = Tensor::from_array(batch).map_err(|e| format!("rec tensor: {e}"))?;
            let rec_outputs = self.rec.run(ort::inputs!["x" => rec_tensor]).map_err(|e| format!("rec run: {e}"))?;
            let (id_shape, id_data) = rec_outputs[0]
                .try_extract_tensor::<i64>()
                .map_err(|e| format!("rec ids: {e}"))?;
            let (_, conf_data) = rec_outputs[1]
                .try_extract_tensor::<f32>()
                .map_err(|e| format!("rec conf: {e}"))?;
            let t_steps = id_shape[1] as usize;
            let ids_2d = Array2::from_shape_vec((n_crops, t_steps), id_data.to_vec())
                .map_err(|e| format!("ids reshape: {e}"))?;
            let conf_2d = Array2::from_shape_vec((n_crops, t_steps), conf_data.to_vec())
                .map_err(|e| format!("conf reshape: {e}"))?;

            for (i, (bbox, det_sc)) in bboxes.into_iter().enumerate() {
                let mut text = String::new();
                let mut cf_sum = 0.0f32;
                let mut cf_n = 0usize;
                let mut prev = -1i64;
                for t in 0..t_steps {
                    let tok = ids_2d[[i, t]];
                    if tok > 0 && tok != prev {
                        let cidx = (tok - 1) as usize;
                        if let Some(ch) = self.charset.get(cidx) {
                            text.push_str(ch);
                            cf_sum += conf_2d[[i, t]];
                            cf_n += 1;
                        }
                    }
                    prev = tok;
                }
                let trimmed = text.trim().to_string();
                if trimmed.is_empty() {
                    continue;
                }
                let mean_cf = round3(cf_sum / cf_n.max(1) as f32);
                lines_out.push(OcrLine {
                    text: trimmed,
                    bbox,
                    center: [(bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2],
                    confidence: mean_cf,
                    det_score: round3(det_sc),
                });
            }
        }
        let rec_ms = t_rec0.elapsed().as_secs_f64() * 1000.0;
        let total_ms = t0.elapsed().as_secs_f64() * 1000.0;

        let joined = lines_out.iter().map(|l| l.text.as_str()).collect::<Vec<_>>().join("\n");
        let chars = joined.len();
        let (find_out, matches_out, best_out) = if let Some(q) = find.map(str::trim).filter(|s| !s.is_empty()) {
            let m = find_text_matches(&lines_out, q);
            let best = m.first().cloned();
            (Some(q.to_string()), Some(m), best)
        } else {
            (None, None, None)
        };

        Ok(OcrResponse {
            id: None,
            ok: true,
            engine: "wm-ocria-rust-ort",
            warm: None,
            error: None,
            image_size: Some([full_w, full_h]),
            dark_mode_inverted: Some(dark_mode_inverted),
            line_count: Some(lines_out.len()),
            det_ms: Some(round1(det_ms)),
            rec_ms: Some(round1(rec_ms)),
            boxes_ms: Some(round1(boxes_ms)),
            total_ms: Some(round1(total_ms)),
            lines: Some(lines_out),
            find: find_out,
            matches: matches_out,
            best_match: best_out,
            text: Some(joined),
            chars: Some(chars),
        })
    }
}

fn error_resp(id: Option<serde_json::Value>, msg: String) -> OcrResponse {
    OcrResponse {
        id,
        ok: false,
        engine: "wm-ocria-rust-ort",
        warm: None,
        error: Some(msg),
        image_size: None,
        dark_mode_inverted: None,
        line_count: None,
        det_ms: None,
        rec_ms: None,
        boxes_ms: None,
        total_ms: None,
        lines: None,
        find: None,
        matches: None,
        best_match: None,
        text: None,
        chars: None,
    }
}

fn load_image_from_req(req: &WorkerReq) -> Result<DynamicImage, String> {
    if let Some(b64) = &req.image_b64 {
        let bytes = base64::engine::general_purpose::STANDARD
            .decode(b64.trim())
            .map_err(|e| format!("base64 decode: {e}"))?;
        image::load_from_memory(&bytes).map_err(|e| format!("decode image bytes: {e}"))
    } else if let Some(p) = &req.image_path {
        image::open(p).map_err(|e| format!("open image {p}: {e}"))
    } else {
        Err("Missing image_path or image_b64".to_string())
    }
}

fn run_worker(model_dir: &Path, threads: usize) -> Result<(), String> {
    let t0 = Instant::now();
    let mut engine = OcriaEngine::load(model_dir, threads)?;
    let boot_ms = round1(t0.elapsed().as_secs_f64() * 1000.0);
    let ready = serde_json::json!({
        "ready": true,
        "engine": "wm-ocria-rust-ort",
        "model_dir": model_dir.to_string_lossy(),
        "boot_ms": boot_ms,
    });
    let mut stdout = io::stdout().lock();
    writeln!(stdout, "{ready}").map_err(|e| e.to_string())?;
    stdout.flush().map_err(|e| e.to_string())?;

    let stdin = io::stdin().lock();
    for line_res in stdin.lines() {
        let line = match line_res {
            Ok(l) => l,
            Err(_) => break,
        };
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let req: WorkerReq = match serde_json::from_str(trimmed) {
            Ok(r) => r,
            Err(e) => {
                let err = error_resp(None, format!("invalid json: {e}"));
                let _ = writeln!(stdout, "{}", serde_json::to_string(&err).unwrap_or_default());
                let _ = stdout.flush();
                continue;
            }
        };
        if req.cmd.as_deref() == Some("ping") {
            let pong = serde_json::json!({"id": req.id, "ok": true, "pong": true});
            let _ = writeln!(stdout, "{pong}");
            let _ = stdout.flush();
            continue;
        }
        if req.cmd.as_deref() == Some("quit") {
            let bye = serde_json::json!({"id": req.id, "ok": true, "bye": true});
            let _ = writeln!(stdout, "{bye}");
            let _ = stdout.flush();
            break;
        }
        let resp = match load_image_from_req(&req) {
            Ok(img) => match engine.ocr_dynamic_image(
                img,
                req.long_side.unwrap_or(960),
                req.crop,
                req.find.as_deref(),
            ) {
                Ok(mut r) => {
                    r.id = req.id;
                    r.warm = Some(true);
                    r
                }
                Err(e) => error_resp(req.id, e),
            },
            Err(e) => error_resp(req.id, e),
        };
        let _ = writeln!(stdout, "{}", serde_json::to_string(&resp).unwrap_or_default());
        let _ = stdout.flush();
    }
    Ok(())
}

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    let mut model_dir = default_model_dir();
    let mut worker = false;
    let mut airlock_mode = false;
    let mut dom_text: Option<String> = None;
    let mut find = String::new();
    let mut long_side: u32 = 960;
    let mut threads: usize = 4;
    let mut image_path: Option<String> = None;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--worker" => worker = true,
            "--airlock" => airlock_mode = true,
            "--dom-text" if i + 1 < args.len() => {
                dom_text = Some(args[i + 1].clone());
                i += 1;
            }
            "--model-dir" if i + 1 < args.len() => {
                model_dir = PathBuf::from(&args[i + 1]);
                i += 1;
            }
            "--find" if i + 1 < args.len() => {
                find = args[i + 1].clone();
                i += 1;
            }
            "--long-side" if i + 1 < args.len() => {
                long_side = args[i + 1].parse().unwrap_or(960);
                i += 1;
            }
            "--threads" if i + 1 < args.len() => {
                threads = args[i + 1].parse().unwrap_or(4).max(1);
                i += 1;
            }
            "--json" => {}
            "-h" | "--help" => {
                println!("Usage: wm-ocria [--worker] [--airlock [--dom-text TEXT]] [--model-dir DIR] [--find TEXT] [--long-side 960] [--threads 4] [image.png]");
                return;
            }
            s if !s.starts_with('-') && image_path.is_none() => {
                image_path = Some(s.to_string());
            }
            _ => {}
        }
        i += 1;
    }

    if worker {
        if let Err(e) = run_worker(&model_dir, threads) {
            eprintln!("wm-ocria worker error: {e}");
            std::process::exit(1);
        }
        return;
    }

    let Some(img_p) = image_path else {
        eprintln!("Usage: wm-ocria [--worker] [--airlock [--dom-text TEXT]] [--model-dir DIR] [--find TEXT] <image.png>");
        std::process::exit(2);
    };

    if airlock_mode {
        let img = match image::open(&img_p) {
            Ok(im) => im,
            Err(e) => {
                let fallback = airlock::canonicalize_image(
                    &DynamicImage::new_rgb8(1, 1),
                    airlock::MAX_CANONICAL_LONG_SIDE,
                );
                let err_msg = format!("open {img_p}: {e}");
                let verdict = airlock::evaluate_airlock(
                    &fallback,
                    airlock::AirlockInput {
                        ocr_error: Some(&err_msg),
                        ..Default::default()
                    },
                );
                println!("{}", serde_json::to_string_pretty(&verdict).unwrap());
                std::process::exit(1);
            }
        };
        let canon = airlock::canonicalize_image(&img, long_side.min(airlock::MAX_CANONICAL_LONG_SIDE));
        let verdict = airlock::evaluate_airlock(
            &canon,
            airlock::AirlockInput {
                dom_text: dom_text.as_deref(),
                ..Default::default()
            },
        );
        println!("{}", serde_json::to_string_pretty(&verdict).unwrap());
        if verdict.blocked {
            std::process::exit(3);
        }
        return;
    }

    let mut engine = match OcriaEngine::load(&model_dir, threads) {
        Ok(e) => e,
        Err(e) => {
            println!("{}", serde_json::to_string_pretty(&error_resp(None, e)).unwrap());
            std::process::exit(1);
        }
    };
    let img = match image::open(&img_p) {
        Ok(im) => im,
        Err(e) => {
            println!("{}", serde_json::to_string_pretty(&error_resp(None, format!("open {img_p}: {e}"))).unwrap());
            std::process::exit(1);
        }
    };
    match engine.ocr_dynamic_image(img, long_side, None, if find.is_empty() { None } else { Some(&find) }) {
        Ok(resp) => println!("{}", serde_json::to_string_pretty(&resp).unwrap()),
        Err(e) => {
            println!("{}", serde_json::to_string_pretty(&error_resp(None, e)).unwrap());
            std::process::exit(1);
        }
    }
}
