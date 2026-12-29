#!/usr/bin/env python3
"""
Portable (macOS + Linux) Unified AGY SessionStart Hook (v4.0.0):
Combines into ONE immutable Turn-0 <SYSTEM_MESSAGE> (<= 2550 bytes):
  1. Cached preflight brief (when present; zero volatile per-minute timestamps)
  2. Latest SIM lessons & failure count
  3. Latest wm-dream consolidation digest (when <7d old)
  4. Compact workspace snapshot (git status/log + manifests + 2-level layout),
     suppressing noisy $HOME listings when cwd == $HOME without .git.
Zero slow live probes; preserves Gemini 4 implicit prefix cache across turns.
"""

import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
PREFLIGHT_PATH = Path(
    os.environ.get("WM_PREFLIGHT_PATH", str(HOME / "SharedWorkspace" / "PREFLIGHT_BRIEF.md"))
)
DATA_DIR = HOME / ".local" / "share" / "whitemagic"
SIM_LEDGER = Path(os.environ.get("WM_SIM_LEDGER", str(DATA_DIR / "sim_ledger.jsonl")))
DREAM_DIGEST = Path(os.environ.get("WM_DREAM_DIGEST", str(DATA_DIR / "dream_digest.md")))

IGNORED_DIRS = {
    ".git", "node_modules", "target", "__pycache__", ".venv", "venv",
    "dist", "build", ".next", ".turbo", ".cache", ".pytest_cache",
}


def _trunc_word(text: str, limit: int) -> str:
    s = str(text or "").rstrip()
    if len(s) <= limit:
        return s
    if limit <= 4:
        return s[:limit]
    cut = s[: limit - 3]
    sp = cut.rfind(" ")
    if sp >= int((limit - 3) * 0.55):
        cut = cut[:sp]
    cut = cut.rstrip(" ,;:-")
    return cut + "..."


def _fit_utf8_lines(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    lines = text.splitlines()
    kept = []
    for ln in lines:
        cand = "\n".join(kept + [ln])
        if len(cand.encode("utf-8")) <= max_bytes:
            kept.append(ln)
        else:
            break
    if kept:
        return "\n".join(kept)
    return _trunc_word(text, max_bytes - 4)


def _resolve_local_wm3_store():
    explicit = os.environ.get("WM3_STORE", "").strip()
    if explicit:
        p = Path(explicit).expanduser()
        return p if p.is_dir() else None
    for cand in (HOME / ".local" / "share" / "whitemagic" / "gen3", Path("/Users/Shared/ai/wm-store-gen3")):
        if cand.is_dir():
            return cand
    return None


def _probe_local_gen3_records(store_path):
    if not store_path or os.environ.get("WM_SESSION_START_SKIP_GEN3") == "1":
        return None
    wm_bin = (
        os.environ.get("WM3_BIN")
        or shutil.which("wm-gen3")
        or shutil.which("wm3")
        or next(
            (str(p) for p in (HOME / ".local" / "bin" / "wm-gen3", HOME / ".local" / "bin" / "wm3") if p.is_file()),
            None,
        )
    )
    if wm_bin:
        try:
            res = subprocess.run(
                [wm_bin, "status", "--store", str(store_path)],
                capture_output=True,
                text=True,
                timeout=0.5,
            )
            if res.returncode == 0:
                m = re.search(r"Records Count:\s*([\d,]+)", res.stdout)
                if m:
                    return int(m.group(1).replace(",", ""))
        except Exception:
            pass
    uidx = store_path / "uuid_index.jsonl"
    if uidx.is_file():
        try:
            with uidx.open("rb") as fh:
                return sum(1 for _ in fh)
        except Exception:
            pass
    return None


def _parse_int_env(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = int(float(raw))
        return val if val > 0 else default
    except ValueError:
        return default


def _probe_shared_ls_rss() -> tuple[float, float, int]:
    """Fast (<15ms, fail-open) /proc scan for Antigravity LS / agy server RSS in MiB."""
    proc_root = (os.environ.get("WM_PROC_ROOT") or "").strip() or "/proc"
    if not os.path.isdir(proc_root):
        return 0.0, 0.0, 0
    try:
        page_size = os.sysconf("SC_PAGESIZE")
    except (AttributeError, ValueError, OSError):
        page_size = 4096

    self_pid = os.getpid()
    total_mb = 0.0
    max_mb = 0.0
    count = 0
    try:
        for entry in os.scandir(proc_root):
            name = entry.name
            if not name.isdigit():
                continue
            pid = int(name)
            if pid == self_pid:
                continue
            pid_dir = f"{proc_root}/{name}"
            try:
                fd = os.open(f"{pid_dir}/comm", os.O_RDONLY)
                try:
                    comm = os.read(fd, 128).decode("utf-8", "replace").strip().lower()
                finally:
                    os.close(fd)
                if not (comm.startswith("language_server") or comm in ("agy", "agy-server", "antigravity-server", "agy_server")):
                    continue

                fd_c = os.open(f"{pid_dir}/cmdline", os.O_RDONLY)
                try:
                    raw_cmd = os.read(fd_c, 4096)
                finally:
                    os.close(fd_c)
                if not raw_cmd:
                    continue
                parts = [p.decode("utf-8", "replace") for p in raw_cmd.split(b"\x00") if p]
                if not parts:
                    continue
                cmd_l = " ".join(parts).lower()
                if "wm-shared-server" in cmd_l or "pytest" in cmd_l:
                    continue
                exe_base = Path(parts[0]).name.lower()

                matched = False
                if comm.startswith("language_server") or exe_base.startswith("language_server"):
                    matched = any(tok in cmd_l for tok in ("antigravity", "agy", "--app_data_dir", "--cloud_code_endpoint"))
                elif comm in ("agy-server", "antigravity-server", "agy_server") or exe_base.startswith(
                    ("agy-server", "antigravity-server", "agy_server")
                ):
                    matched = True
                elif comm == "agy" or exe_base == "agy":
                    args_l = [a.lower() for a in parts[1:]]
                    if not any(a in ("help", "--help", "-h", "--version", "-v", "changelog") for a in args_l):
                        matched = any(
                            a in ("server", "--server", "shared-server", "--shared-server", "acp", "remote-control")
                            or a.startswith("--shared-server")
                            for a in args_l
                        )
                if not matched:
                    continue

                rss_mb = None
                try:
                    fd_s = os.open(f"{pid_dir}/statm", os.O_RDONLY)
                    try:
                        s_parts = os.read(fd_s, 128).decode("utf-8", "replace").split()
                    finally:
                        os.close(fd_s)
                    if len(s_parts) >= 2:
                        rss_mb = (int(s_parts[1]) * page_size) / (1024.0 * 1024.0)
                except (OSError, ValueError):
                    pass
                if rss_mb is None:
                    try:
                        fd_st = os.open(f"{pid_dir}/status", os.O_RDONLY)
                        try:
                            st_txt = os.read(fd_st, 4096).decode("utf-8", "replace")
                        finally:
                            os.close(fd_st)
                        for ln in st_txt.splitlines():
                            if ln.startswith("VmRSS:"):
                                rss_mb = int(ln.split()[1]) / 1024.0
                                break
                    except (OSError, ValueError, IndexError):
                        pass
                if rss_mb is None:
                    continue
                total_mb += rss_mb
                if rss_mb > max_mb:
                    max_mb = rss_mb
                count += 1
            except OSError:
                continue
    except Exception:
        return 0.0, 0.0, 0
    return round(total_mb, 1), round(max_mb, 1), count


def _local_host_telemetry():
    """Fast (<50ms) local disk & Gen3 store line rounded for Turn-0 prefix stability."""
    if os.environ.get("WM_LOCAL_TELEMETRY_OFF") == "1":
        return "", None, None
    host = socket.gethostname().split(".")[0] or "localhost"
    free_gb = None
    disk_part = ""
    try:
        du = shutil.disk_usage(str(HOME))
        free_gb = du.free / (1024 ** 3)
        used_pct = int(round((du.used / du.total) * 100)) if du.total else 0
        warn = " [LOW DISK]" if (free_gb < 15.0 or used_pct >= 90) else ""
        disk_part = f"Disk: {free_gb:.1f} GiB free ({used_pct}% used){warn}"
    except Exception:
        pass
    store = _resolve_local_wm3_store()
    gen3_cnt = _probe_local_gen3_records(store) if store else None
    gen3_part = ""
    if store is not None and gen3_cnt is not None:
        gen3_part = f"Gen3: {gen3_cnt:,} records ({store})"
    elif store is not None:
        gen3_part = f"Gen3: {store}"

    ls_part = ""
    shared_on = os.environ.get("AGY_ENABLE_SHARED_SERVER", "").strip() == "1"
    warn_mb = _parse_int_env("WM_AGY_RSS_WARN_MB", 2048)
    ls_total_mb, ls_max_mb, _ = _probe_shared_ls_rss()
    ls_high = max(ls_total_mb, ls_max_mb) >= warn_mb
    if ls_high or shared_on:
        rss_i = int(round(ls_total_mb))
        if shared_on and ls_high:
            ls_part = f"SharedLS: on | SharedLS RSS WARN: {rss_i} MiB"
        elif ls_high:
            ls_part = f"SharedLS RSS WARN: {rss_i} MiB"
        else:
            ls_part = f"SharedLS: on (RSS {rss_i} MiB)"

    parts = [p for p in (host, disk_part, gen3_part, ls_part) if p]
    return (f"[Local Host | {' | '.join(parts)}]" if parts else ""), free_gb, gen3_cnt


def _is_remote_preflight(raw_text, local_free_gb, local_gen3_cnt):
    flag = os.environ.get("WM_PREFLIGHT_IS_LOCAL", "").strip()
    if flag == "1":
        return False
    if flag == "0":
        return True
    # Detect synced brief authored on another OS/user host (e.g. ThinkPad Linux -> macOS Syncthing)
    if sys.platform == "darwin" and ("/home/" in raw_text or "home-lucas-" in raw_text):
        return True
    if "home-" in raw_text and HOME.name and f"home-{HOME.name}-" not in raw_text and "home-lucas-" in raw_text:
        return True
    head_block = "\n".join(raw_text.splitlines()[:6])
    if local_free_gb is not None:
        m_disk = re.search(r"Disk:\s*\*{0,2}([\d.]+)\s*GiB free", head_block)
        if m_disk:
            try:
                if abs(float(m_disk.group(1)) - local_free_gb) >= 5.0:
                    return True
            except ValueError:
                pass
    if local_gen3_cnt is not None:
        m_rec = re.search(r"Gen3 Primary Store:\s*\*{0,2}([\d,]+)\s*records", head_block)
        if m_rec:
            try:
                remote_cnt = int(m_rec.group(1).replace(",", ""))
                if abs(remote_cnt - local_gen3_cnt) > max(500, int(local_gen3_cnt * 0.25)):
                    return True
            except ValueError:
                pass
    return False


def _read_active_waterfall_and_ganying(conv_id: str = ""):
    if os.environ.get("WM_SESSION_START_SKIP_WATERFALL") == "1":
        return []
    if (
        "WM_PREFLIGHT_PATH" in os.environ
        and "WM_WATERFALL_ROOT" not in os.environ
        and "WM_WATERFALL_DIR" not in os.environ
        and "WM_GANYING_DB" not in os.environ
    ):
        return []

    out = []
    wf_root = Path(
        os.environ.get("WM_WATERFALL_ROOT")
        or os.environ.get("WM_WATERFALL_DIR")
        or str(DATA_DIR / "waterfall")
    )
    active_track = ""
    if wf_root.is_dir():
        best_cfile = None
        best_mtime = -1.0
        try:
            for cfile in wf_root.glob("*/LATEST_TURN0_CRYSTAL.md"):
                # Skip ephemeral tempfile test tracks (e.g., tmpXXXXXXXX) so local test runs
                # never hijack Turn-0 track selection.
                if re.fullmatch(r"tmp[a-z0-9_]{6,}", cfile.parent.name):
                    continue
                try:
                    mt = cfile.stat().st_mtime
                    if mt > best_mtime:
                        best_mtime = mt
                        best_cfile = cfile
                except OSError:
                    continue
        except OSError:
            best_cfile = None

        if best_cfile is not None:
            track_dir = best_cfile.parent
            active_track = track_dir.name
            pool_seq = None
            spine_sha = ""
            next_action = ""
            inv_keys = []

            chain_file = track_dir / "chain.jsonl"
            if chain_file.is_file():
                try:
                    for raw_ln in reversed(chain_file.read_text(encoding="utf-8", errors="replace").splitlines()):
                        raw_ln = raw_ln.strip()
                        if not raw_ln:
                            continue
                        rec = json.loads(raw_ln)
                        pool_seq = rec.get("pool_seq")
                        spine_sha = str(rec.get("epoch_spine_sha256") or "")[:12]
                        next_action = str(rec.get("next_action") or "").strip()
                        invs = rec.get("invariants")
                        if isinstance(invs, dict):
                            inv_keys = [str(k).split()[0][:24] for k in list(invs.keys())[:3]]
                        break
                except Exception:
                    pass

            if pool_seq is None or not spine_sha:
                try:
                    ctext = best_cfile.read_text(encoding="utf-8", errors="replace")
                    m_pool = re.search(r"Pool\s*`?#(\d+)`?", ctext)
                    if m_pool and pool_seq is None:
                        pool_seq = int(m_pool.group(1))
                    m_sha = re.search(r"Spine SHA\s*`([0-9a-fA-F]+)`", ctext)
                    if m_sha and not spine_sha:
                        spine_sha = m_sha.group(1)[:12]
                    if not next_action:
                        m_next = re.search(r"###\s*Immediate Next Action\s*\n+(.+?)(?:\n###|\n---|\Z)", ctext, re.S)
                        if m_next:
                            next_action = m_next.group(1).strip()
                    if not inv_keys:
                        inv_keys = re.findall(r"^- `([A-Za-z0-9_.-]+)`", ctext, re.M)[:3]
                except Exception:
                    pass

            wf_parts = [f"[Waterfall] {active_track}"]
            if pool_seq is not None:
                wf_parts.append(f"pool=#{pool_seq}")
            if spine_sha:
                wf_parts.append(f"spine={spine_sha}")
            if inv_keys:
                wf_parts.append(f"pins={','.join(inv_keys)}")
            out.append(" ".join(wf_parts))
            if next_action:
                next_one = " ".join(next_action.split())
                out.append(f"Next: {_trunc_word(next_one, 110)}")

    gy_db = Path(os.environ.get("WM_GANYING_DB") or str(DATA_DIR / "ganying_v2.db"))
    if gy_db.is_file():
        con = None
        try:
            con = sqlite3.connect(f"file:{gy_db}?mode=ro", uri=True, timeout=0.05)
            rows = con.execute(
                "SELECT seq, topic, src, msg FROM events ORDER BY seq DESC LIMIT 3"
            ).fetchall()
            if rows:
                ev_snips = []
                for seq, topic, _src, msg in rows:
                    clean_msg = _trunc_word(" ".join(str(msg or "").split()), 34)
                    ev_snips.append(f"#{seq} {topic}: {clean_msg}")
                out.append(_trunc_word(f"[GanYing] {' | '.join(ev_snips)}", 165))
        except Exception:
            pass
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass

    if out:
        cid8 = re.sub(r"[^a-zA-Z0-9_-]", "", str(conv_id or ""))[:8] or "<cid8>"
        trk = active_track or "<track>"
        out.append(
            f"Self-rollover (native run_command w/ ANTIGRAVITY_LS_ADDRESS): "
            f"wm-sangha-dispatch self-rollover --source {cid8} --track {trk}"
        )
    return out


def _read_citta_engrams(query_text: str = "", max_items: int = 3, max_bytes: int = 260) -> list[str]:
    """Query zodiac_state.db engram_anchors for compact Turn-0 Citta recall and record reuse hits."""
    if os.environ.get("WM_SESSION_START_SKIP_CITTA") == "1":
        return []
    zdb_env = os.environ.get("WM_ZODIAC_DB", "").strip()
    zdb = Path(zdb_env).expanduser() if zdb_env else (DATA_DIR / "zodiac_state.db")
    if not zdb.is_file():
        return []
    writable = os.environ.get("WM_ENGRAM_READONLY") != "1" and (
        bool(zdb_env)
        or (not _is_whitemagic_readonly() and not os.environ.get("PYTEST_CURRENT_TEST"))
    )
    toks = [t for t in re.findall(r"[a-zA-Z0-9_]{3,}", (query_text or "").lower()) if t not in {"the", "and", "for", "from", "with", "pool", "track"}][:8]
    con = None
    try:
        con = sqlite3.connect(f"file:{zdb}?mode=ro", uri=True, timeout=0.05)
        rows = con.execute(
            "SELECT prefix_hex, key_text, source, hits, cpr_ref, gate, gana_opcode, sutra "
            "FROM engram_anchors WHERE source IN "
            "('waterfall_invariant','sim_lesson','waterfall_antipattern','curiosity_resolved','sim_failure','citta_sync_blocker','citta_sync_discovery') "
            "LIMIT 250"
        ).fetchall()
    except Exception:
        return []
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    if not rows:
        return []
    scored = []
    for pfx, kt, src, hits, cpr_ref, gate, gana_op, sutra in rows:
        low = str(kt or "").lower()
        ov = sum(1 for t in toks if t in low)
        sc = ov * 3.0 + (1.5 if src in ("waterfall_antipattern", "sim_failure", "citta_sync_blocker") else 1.0)
        scored.append((sc, pfx, str(kt or "").strip(), str(src), str(cpr_ref or ""), str(gate or "fermentation"), int(gana_op or 9), str(sutra or "鏡")))
    scored.sort(key=lambda x: x[0], reverse=True)
    picked = scored[:max_items]
    snips = []
    used = 0
    for _sc, _pfx, kt, src, _cpr, _gate, _go, _su in picked:
        short_src = src.replace("waterfall_", "wf_").replace("citta_sync_", "cs_")
        s = _trunc_word(f"{short_src}:{kt}", 72)
        if used + len(s.encode("utf-8")) + 3 > max_bytes:
            break
        snips.append(s)
        used += len(s.encode("utf-8")) + 3
    if not snips:
        return []
    if writable:
        wcon = None
        try:
            import hashlib as _hl
            now_ms = int(time.time() * 1000)
            wcon = sqlite3.connect(str(zdb), timeout=0.08)
            for _sc, pfx, kt, src, cpr_r, gate, gana_op, sutra in picked:
                wcon.execute("UPDATE engram_anchors SET hits = hits + 1 WHERE prefix_hex = ?", (pfx,))
                norm = " ".join(kt.lower().split())[:120]
                kh = _hl.sha256(norm.encode("utf-8")).hexdigest()[:16]
                wcon.execute(
                    "INSERT INTO engram_reuse(key_hash,key_text,source,reuse_count,cpr_ref,gate,gana_opcode,sutra,promoted,updated_ms) "
                    "VALUES(?,?,?,1,?,?,?,?,0,?) "
                    "ON CONFLICT(key_hash) DO UPDATE SET reuse_count = engram_reuse.reuse_count + 1, updated_ms = excluded.updated_ms",
                    (kh, norm, src, cpr_r, gate, gana_op, sutra, now_ms),
                )
            wcon.commit()
        except Exception:
            pass
        finally:
            if wcon is not None:
                try:
                    wcon.close()
                except Exception:
                    pass
    return [_trunc_word(f"[Citta] {' | '.join(snips)}", max_bytes + 12)]


def _sangha_db_path():
    for env_key in ("WM_SANGHA_DB", "WM_SANGHA_IDE_DB", "SANGHA_IDE_DB"):
        explicit = (os.environ.get(env_key) or "").strip()
        if explicit:
            return Path(explicit)
    xdg_state = (os.environ.get("XDG_STATE_HOME") or "").strip()
    base = Path(xdg_state) if xdg_state else (HOME / ".local" / "state")
    return base / "sangha" / "ide_chat.db"


def _parse_ts_epoch(val):
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        pass
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _read_fleet_discoveries(max_items: int = 6, max_bytes: int = 600, max_lines: int = 4):
    """Pure read-only query against ide_chat.db fleet_discoveries -> <=4-line, <=600B block."""
    if os.environ.get("WM_SESSION_START_SKIP_DISCOVERIES") == "1":
        return []
    if (
        "WM_PREFLIGHT_PATH" in os.environ
        and "WM_SANGHA_DB" not in os.environ
        and "WM_SANGHA_IDE_DB" not in os.environ
        and "SANGHA_IDE_DB" not in os.environ
        and "XDG_STATE_HOME" not in os.environ
    ):
        return []

    db_path = _sangha_db_path()
    if not db_path.is_file():
        return []

    con = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.05)
        con.row_factory = sqlite3.Row
        cols = {str(r[1]) for r in con.execute("PRAGMA table_info(fleet_discoveries)").fetchall()}
        if not cols or "status" not in cols:
            return []
        order_col = next((c for c in ("updated_at", "created_at", "id") if c in cols), "rowid")
        rows = con.execute(
            f"SELECT rowid AS _rowid, * FROM fleet_discoveries "
            f"WHERE lower(COALESCE(status, '')) = 'verified' "
            f"ORDER BY {order_col} DESC, rowid DESC LIMIT 48"
        ).fetchall()
    except Exception:
        return []
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass

    now_epoch = time.time()
    items = []
    seen_keys = set()
    for row in rows:
        rd = dict(row)
        if str(rd.get("status") or "").strip().lower() != "verified":
            continue
        exp_ep = _parse_ts_epoch(rd.get("expires_at"))
        if exp_ep is not None and exp_ep <= now_epoch:
            continue
        if exp_ep is None and rd.get("ttl_h") not in (None, ""):
            try:
                ttl_h = float(rd["ttl_h"])
                if ttl_h > 0:
                    base_ep = _parse_ts_epoch(rd.get("updated_at")) or _parse_ts_epoch(rd.get("created_at"))
                    if base_ep is not None and (base_ep + ttl_h * 3600.0) <= now_epoch:
                        continue
            except (TypeError, ValueError):
                pass
        key = _trunc_word(" ".join(str(rd.get("key") or rd.get("_rowid") or "").split()), 32)
        fact = _trunc_word(" ".join(str(rd.get("fact") or "").split()), 64)
        domain = _trunc_word(" ".join(str(rd.get("domain") or "").split()), 20)
        if not key or not fact or key in seen_keys:
            continue
        seen_keys.add(key)
        label = f"{key}({domain})" if domain else key
        items.append(f"{label}: {fact}")
        if len(items) >= max(1, max_items):
            break

    if not items:
        return []

    header = f"[Fleet Discoveries] ({len(items)} verified)"
    max_body_lines = max(1, max_lines - 1)
    body_lines = []
    if len(items) <= max_body_lines:
        for it in items:
            body_lines.append(f"  - {_trunc_word(it, 140)}")
    else:
        for i in range(0, len(items), 2):
            pair = items[i : i + 2]
            if len(pair) == 2:
                line = f"  - {_trunc_word(pair[0], 78)} | {_trunc_word(pair[1], 78)}"
            else:
                line = f"  - {_trunc_word(pair[0], 140)}"
            body_lines.append(line)
            if len(body_lines) >= max_body_lines:
                break

    block = [header]
    for bl in body_lines:
        cand_block = "\n".join(block + [bl])
        if len(cand_block.encode("utf-8")) <= max_bytes:
            block.append(bl)
        elif len(block) == 1:
            hdr_bytes = len(header.encode("utf-8")) + 1
            rem_b = max(24, max_bytes - hdr_bytes - 4)
            trimmed = _trunc_word(bl, rem_b)
            while len((header + "\n" + trimmed).encode("utf-8")) > max_bytes and len(trimmed) > 10:
                trimmed = _trunc_word(trimmed, len(trimmed) - 8)
            if len((header + "\n" + trimmed).encode("utf-8")) <= max_bytes:
                block.append(trimmed)
            break
        else:
            break
    return block if len(block) > 1 else []


def _is_whitemagic_readonly() -> bool:
    """Return True if env or whitemagic MCP config indicates read-only mode."""
    env_ro = str(os.environ.get("WM_READ_ONLY") or "").strip().lower()
    if env_ro in ("1", "true", "yes", "on"):
        return True
    cfg_path = Path(
        os.environ.get("WM_MCP_CONFIG_PATH") or str(HOME / ".gemini" / "config" / "mcp_config.json")
    )
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        return False
    wm_cfg = next(
        (v for k, v in servers.items() if str(k).strip().lower() == "whitemagic" and isinstance(v, dict)),
        None,
    )
    if not isinstance(wm_cfg, dict):
        return False
    ro_tokens = ("--read-only", "--readonly", "read-only", "readonly")
    if any(tok in str(wm_cfg.get("command") or "").lower() for tok in ro_tokens):
        return True
    raw_args = wm_cfg.get("args")
    if isinstance(raw_args, list):
        for a in raw_args:
            al = str(a or "").strip().lower()
            if al in ro_tokens or al.startswith("wm_read_only=1") or al.startswith("wm_read_only=true"):
                return True
            if any(tok in al for tok in ("--read-only", "--readonly")):
                return True
    srv_env = wm_cfg.get("env")
    if isinstance(srv_env, dict):
        if str(srv_env.get("WM_READ_ONLY") or "").strip().lower() in ("1", "true", "yes", "on"):
            return True
    return False


def build_brief(conv_id: str = ""):
    preflight_lines = []
    if _is_whitemagic_readonly():
        preflight_lines.append("[Capabilities] READ_ONLY=1 (skip session_checkpoint/memory_remember)")
    local_line, local_free_gb, local_gen3_cnt = _local_host_telemetry()
    if local_line:
        preflight_lines.append(local_line)

    if PREFLIGHT_PATH.exists():
        raw_text = PREFLIGHT_PATH.read_text(encoding="utf-8", errors="replace")
        lines = raw_text.splitlines()
        is_remote = _is_remote_preflight(raw_text, local_free_gb, local_gen3_cnt)
        if not (is_remote and os.environ.get("WM_PREFLIGHT_INCLUDE_REMOTE") == "0"):
            header = [l.strip() for l in lines[:4] if l.strip()]
            claims = [l.strip() for l in lines if "Claim:" in l or "Release:" in l][:2]
            if is_remote:
                preflight_lines.append(f"[Remote Estate Brief (Syncthing) | source={PREFLIGHT_PATH}]")
                # Filter out remote host's Disk / Gen3 Primary Store line so it is never confused with localhost
                filtered_hdr = [
                    h for h in header
                    if not ("Disk:" in h and ("Gen3 Primary Store:" in h or "Compiled in" in h))
                ]
                preflight_lines.extend(_trunc_word(h, 180) for h in filtered_hdr[:2])
            else:
                preflight_lines.append(f"[SessionStart Cached Brief | source={PREFLIGHT_PATH}]")
                preflight_lines.extend(_trunc_word(h, 180) for h in header[:3])
            if claims:
                preflight_lines.append("Recent Sangha Claims/Releases:")
                preflight_lines.extend(f"  {_trunc_word(c, 115)}" for c in claims)

    wf_gy_lines = _read_active_waterfall_and_ganying(conv_id=conv_id)
    citta_lines = _read_citta_engrams(query_text=" ".join(wf_gy_lines))
    discovery_lines = _read_fleet_discoveries()

    sim_header = ""
    sim_lines = []
    if SIM_LEDGER.exists():
        recent_exps = []
        recent_fails = 0
        for raw in SIM_LEDGER.read_text(encoding="utf-8", errors="replace").splitlines()[-50:]:
            raw = raw.strip()
            if not raw:
                continue
            try:
                e = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if e.get("event") == "experiment":
                recent_exps.append(e)
            elif e.get("event") == "tool_failure":
                recent_fails += 1
        if recent_exps or recent_fails:
            sim_header = f"SIM Ledger ({len(recent_exps)} recent lessons, {recent_fails} recent failures; query with `wm-sim query`):"
            for e in reversed(recent_exps[-3:]):
                outcome = _trunc_word(e.get("observed_outcome", ""), 95)
                sim_lines.append(
                    f"  - [{e.get('domain')}/{e.get('problem_group')}] ({e.get('status')}) {e.get('target')}: {outcome}"
                )

    dream_lines = []
    if DREAM_DIGEST.exists():
        try:
            age_days = (time.time() - DREAM_DIGEST.stat().st_mtime) / 86400.0
            if age_days <= 7.0:
                dtxt = DREAM_DIGEST.read_text(encoding="utf-8", errors="replace").strip()
                if dtxt:
                    dream_lines = [_trunc_word(ln.rstrip(), 180) for ln in dtxt.splitlines() if ln.strip()]
        except Exception:
            pass

    if not preflight_lines and not wf_gy_lines and not discovery_lines and not sim_header and not dream_lines:
        return ""

    if local_line or PREFLIGHT_PATH.exists():
        preflight_lines.append(
            "[Routing] Helium-first: $0 Tricameral -> helium-medium(build)/low(verify)/high(<100k) -> Neon<=30%; NO_CLAUDE=1 NO_GROK=1"
        )

    # Assemble within 1450-byte budget cleanly on whole-line boundaries (Dream Digest preserved intact)
    out_lines = list(preflight_lines)
    dream_block = "\n".join(dream_lines)
    reserve_dream = len(dream_block.encode("utf-8")) + (1 if dream_block else 0)
    for wl in wf_gy_lines:
        cand_w = "\n".join(out_lines + [wl])
        if len(cand_w.encode("utf-8")) + reserve_dream <= 1450:
            out_lines.append(wl)
    for cl in citta_lines:
        cand_c = "\n".join(out_lines + [cl])
        if len(cand_c.encode("utf-8")) + reserve_dream <= 1450:
            out_lines.append(cl)
    if len(discovery_lines) >= 2:
        disc_hdr = discovery_lines[0]
        disc_added = []
        for dl_item in discovery_lines[1:]:
            probe_lines = out_lines + [disc_hdr] + disc_added + [dl_item]
            if len("\n".join(probe_lines).encode("utf-8")) + reserve_dream <= 1450:
                disc_added.append(dl_item)
        if disc_added:
            out_lines.append(disc_hdr)
            out_lines.extend(disc_added)
    if sim_header:
        cand_h = "\n".join(out_lines + [sim_header])
        if len(cand_h.encode("utf-8")) + reserve_dream <= 1450:
            out_lines.append(sim_header)
            for sl in sim_lines:
                cand_s = "\n".join(out_lines + [sl])
                if len(cand_s.encode("utf-8")) + reserve_dream <= 1450:
                    out_lines.append(sl)

    for dl in dream_lines:
        cand_d = "\n".join(out_lines + [dl])
        if len(cand_d.encode("utf-8")) <= 1450:
            out_lines.append(dl)

    text = "\n".join(out_lines)
    return _fit_utf8_lines(text, 1450)


def _run_git(cwd_path, args):
    try:
        res = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
            cwd=str(cwd_path),
            capture_output=True,
            text=True,
            timeout=0.8,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except Exception:
        pass
    return ""


def build_workspace_snapshot(workspace_dir):
    if not workspace_dir:
        return ""
    try:
        ws = Path(workspace_dir).expanduser().resolve()
        if not ws.is_dir():
            return ""
    except Exception:
        return ""

    # Suppress noisy $HOME folder listing when launched from home directory without .git
    try:
        if ws == HOME.resolve() and not (ws / ".git").exists():
            return "[Workspace] ~ (home dir; pass explicit repo cwd to batch_search/code_graph)"
    except Exception:
        pass

    lines = [f"[Workspace Snapshot] {ws}"]

    # Git summary (fast, <= 0.8s)
    if (ws / ".git").exists() or _run_git(ws, ["rev-parse", "--is-inside-work-tree"]) == "true":
        status = _run_git(ws, ["status", "--short", "--branch"])
        if status:
            st_lines = status.splitlines()
            branch_line = st_lines[0]
            dirty = st_lines[1:6]
            more = len(st_lines) - 1 - len(dirty)
            lines.append(f"Git: {branch_line}")
            if dirty:
                lines.append("Dirty: " + "; ".join(d.strip() for d in dirty) + (f" (+{more} more)" if more > 0 else ""))
        log = _run_git(ws, ["log", "-n", "3", "--oneline"])
        if log:
            lines.append("Commits: " + " | ".join(l[:64] for l in log.splitlines()[:3]))

    # Manifests
    manifests = []
    pkg = ws / "package.json"
    if pkg.is_file():
        try:
            pdata = json.loads(pkg.read_text(encoding="utf-8", errors="replace"))
            scripts = list((pdata.get("scripts") or {}).keys())[:6]
            manifests.append(f"package.json(scripts:{','.join(scripts)})" if scripts else "package.json")
        except Exception:
            manifests.append("package.json")
    for mname in ("Cargo.toml", "pyproject.toml", "go.mod", "Makefile"):
        if (ws / mname).is_file():
            manifests.append(mname)
    if manifests:
        lines.append("Manifests: " + ", ".join(manifests))

    # Compact 2-level layout
    try:
        entries = sorted(
            [e for e in ws.iterdir() if e.name not in IGNORED_DIRS and not e.name.startswith(".")],
            key=lambda p: (not p.is_dir(), p.name.lower()),
        )
        top_items = []
        for e in entries[:14]:
            if e.is_dir():
                try:
                    subs = sorted(
                        [s.name + ("/" if s.is_dir() else "") for s in e.iterdir() if s.name not in IGNORED_DIRS and not s.name.startswith(".")]
                    )[:4]
                    top_items.append(f"{e.name}/({','.join(subs)})" if subs else f"{e.name}/")
                except Exception:
                    top_items.append(f"{e.name}/")
            else:
                top_items.append(e.name)
        if len(entries) > 14:
            top_items.append(f"+{len(entries) - 14} more")
        if top_items:
            lines.append("Layout: " + ", ".join(top_items))
    except Exception:
        pass

    text = "\n".join(lines)
    if len(text) > 1000:
        text = text[:997] + "..."
    return text


def extract_workspace_dir(payload):
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return cwd.strip()
    for key in ("workspacePaths", "workspace_paths", "workspaceRoots", "workspace_roots"):
        val = payload.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    return item.strip()
    return ""


def _publish_ls_endpoint(cid: str) -> None:
    """Best-effort publish of the runtime Language-Server endpoint (loopback only).

    Writes ~/.local/state/sangha/ls_endpoints.json (chmod 600, atomic). The CSRF
    token is stored in that 0600 file only and is NEVER printed or logged.
    Zero heavy imports; fails silently.
    """
    try:
        addr = (os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
        if not addr:
            return
        hp = addr.split("://", 1)[-1].split("/", 1)[0]
        if hp.startswith("["):
            host = hp.split("]", 1)[0] + "]"
        else:
            host = hp.rsplit(":", 1)[0] if ":" in hp else hp
        if host.lower() not in ("127.0.0.1", "localhost", "[::1]"):
            return
        import time

        now = int(time.time())
        g = os.environ.get
        cid = str(cid or "").strip()
        entry = {
            "address": addr,
            "csrf_token": g("ANTIGRAVITY_CSRF_TOKEN") or "",
            "agentapi_exe": g("ANTIGRAVITY_AGENTAPI_EXE") or "",
            "ls_version": g("ANTIGRAVITY_LS_VERSION") or "",
            "app_data_dir": g("ANTIGRAVITY_APP_DATA_DIR") or "",
            "project_id": g("ANTIGRAVITY_PROJECT_ID") or "",
            "cid": cid,
            "pid": os.getpid(),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "updated_epoch": now,
        }
        base = g("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
        sdir = os.path.join(base, "sangha")
        os.makedirs(sdir, mode=0o700, exist_ok=True)
        target = os.path.join(sdir, "ls_endpoints.json")
        data = {}
        try:
            with open(target, "r", encoding="utf-8") as fh:
                data = json.loads(fh.read())
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}

        def _fresh(e) -> bool:
            try:
                return isinstance(e, dict) and (now - int(e.get("updated_epoch") or 0)) < 86400
            except Exception:
                return False

        def _prune(m) -> dict:
            return {k: v for k, v in m.items() if _fresh(v)} if isinstance(m, dict) else {}

        by_cid = _prune(data.get("by_cid"))
        by_addr = _prune(data.get("by_address"))
        prev = by_cid.get(cid) if cid else by_addr.get(addr)
        if isinstance(prev, dict) and (now - int(prev.get("updated_epoch") or 0)) < 30:
            same = all(prev.get(k) == entry[k] for k in ("address", "csrf_token", "agentapi_exe", "ls_version", "app_data_dir", "project_id", "pid"))
            if same and isinstance(data.get("latest"), dict) and data["latest"].get("cid") == cid:
                return
        if cid:
            by_cid[cid] = entry
        by_addr[addr] = entry
        out = {"latest": entry, "by_cid": by_cid, "by_address": by_addr}
        tmp = f"{target}.tmp.{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(out, fh)
            os.replace(tmp, target)
        except Exception:
            try:
                os.unlink(tmp)
            except Exception:
                pass
    except Exception:
        pass


def main():
    host = "agy"
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == "--host" and i + 1 < len(args):
            host = args[i + 1].strip().lower()
        elif a.startswith("--host="):
            host = a.split("=", 1)[1].strip().lower()

    if os.environ.get("WM_AGY_BENCH_VANILLA") == "1":
        sys.stdout.write("{}")
        sys.stdout.flush()
        return
    payload = {}
    try:
        raw = sys.stdin.read()
        if raw and raw.strip():
            payload = json.loads(raw)
    except Exception:
        payload = {}

    conv_id = str(payload.get("conversationId") or payload.get("conversation_id") or "")
    _publish_ls_endpoint(conv_id)
    brief = build_brief(conv_id=conv_id)
    snap = build_workspace_snapshot(extract_workspace_dir(payload))
    msg = "\n\n".join(p for p in (brief, snap) if p)

    if not msg:
        sys.stdout.write("{}")
        sys.stdout.flush()
        return

    if len(msg.encode("utf-8")) > 2550:
        msg = _fit_utf8_lines(msg, 2550)

    if host == "cursor":
        out = {"additional_context": msg}
    else:
        out = {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": msg
                    }
                }
            ]
        }
    sys.stdout.write(json.dumps(out))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
