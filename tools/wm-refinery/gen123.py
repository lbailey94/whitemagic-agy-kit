"""WhiteMagic Gen1 (Holographic), Gen2 (Wu Xing / Resonance), and Gen3 (Bitemporal / Landlock / Crystal) primitives."""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .cpr import emit_ganying_event
from .vcs import VCSAdapter, run_cmd

WU_XING_PHASES: tuple[dict[str, str], ...] = (
    {"element": "wood", "phase": "scout", "sutra": "芽", "role": "Discover worktrees, manifests & symbol conflicts"},
    {"element": "fire", "phase": "build", "sutra": "行", "role": "Isolated jj/git staging rebase/megamerge & $0 verify"},
    {"element": "earth", "phase": "verify", "sutra": "合", "role": "Catuskoti 4-valued gate & <=600B CPR cryptographic lint"},
    {"element": "metal", "phase": "land", "sutra": "證", "role": "Atomic local landing, op-log anchor & Gan Ying emit"},
    {"element": "water", "phase": "compost", "sutra": "息", "role": "Non-destructive worktree pruning & bitemporal archive"},
)


def _canon_hash(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# ---------------------------------------------------------------------------
# Gen1 (Holographic / Akashic): Content-Addressed Constellation Manifests
# ---------------------------------------------------------------------------


def build_constellation_manifest(
    vcs: VCSAdapter,
    *,
    base: str,
    branches: list[str],
    state_dir: Path,
    write: bool = True,
) -> dict[str, Any]:
    """Gen1 Akashic manifest: content-addressed branch/file constellation & lineage seed."""
    manifests_dir = state_dir / "manifests"
    latest_link = manifests_dir / "latest.json"
    parent_seed = ""
    if latest_link.is_file():
        try:
            prev = json.loads(latest_link.read_text(encoding="utf-8"))
            parent_seed = str(prev.get("manifest_sha256") or "")
        except (OSError, json.JSONDecodeError):
            parent_seed = ""

    base_sha = vcs.resolve_ref(base)
    branch_entries: list[dict[str, Any]] = []
    for br in branches:
        br_sha = vcs.resolve_ref(br)
        files = vcs.changed_files(base, br)
        file_hashes: dict[str, str] = {}
        for rel in files:
            r = run_cmd(["git", "rev-parse", f"{br}:{rel}"], cwd=vcs.repo_root, timeout_sec=10)
            if r["exit_code"] == 0 and r["stdout"].strip():
                file_hashes[rel] = r["stdout"].strip()
            else:
                file_hashes[rel] = "deleted_or_untracked"
        branch_entries.append(
            {
                "branch": br,
                "commit_sha": br_sha,
                "changed_count": len(files),
                "file_blobs": file_hashes,
                "lineage_seed": _canon_hash({"base": base_sha, "branch": br, "commit": br_sha, "blobs": file_hashes})[:16],
            }
        )

    core = {
        "schema": "refinery.constellation/1.0",
        "backend": vcs.backend,
        "base_branch": base,
        "base_sha": base_sha,
        "parent_seed_sha256": parent_seed,
        "branches": branch_entries,
    }
    manifest_sha = _canon_hash(core)
    manifest = {**core, "manifest_sha256": manifest_sha, "created_at": datetime.now(timezone.utc).isoformat()}

    if write:
        manifests_dir.mkdir(parents=True, exist_ok=True)
        out_path = manifests_dir / f"{manifest_sha[:12]}.json"
        rendered = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
        out_path.write_text(rendered, encoding="utf-8")
        latest_link.write_text(rendered, encoding="utf-8")
        manifest["manifest_path"] = str(out_path)

    return manifest


# ---------------------------------------------------------------------------
# Gen2 (Resonance / Wu Xing): Phase Cadence & Non-Destructive Composting
# ---------------------------------------------------------------------------


def emit_wuxing_phase(
    phase_name: str,
    *,
    msg: str,
    cpr: str = "",
    ganying_db: Path | None = None,
) -> dict[str, Any]:
    """Emit a Wu Xing cadence signal onto Gan Ying v2."""
    spec = next((p for p in WU_XING_PHASES if p["phase"] == phase_name), WU_XING_PHASES[0])
    topic = f"refinery.{spec['phase']}"
    return emit_ganying_event(
        topic=topic,
        src="wm-refinery",
        msg=f"[{spec['element']}] {msg}",
        sutra=spec["sutra"],
        prov="computed",
        cpr=cpr,
        db_path=ganying_db,
    )


def compost_worktrees(
    vcs: VCSAdapter,
    *,
    prefixes: tuple[str, ...] = ("wm-refinery-stage-", "wm_ref_"),
    dry_run: bool = False,
) -> dict[str, Any]:
    """Gen2 Water/息 Compost: safely prune stale refinery staging worktrees/workspaces."""
    cleaned: list[str] = []
    if vcs.backend == "jj" and vcs.jj_bin:
        for ws in vcs.list_worktrees():
            name = ws.get("name", "")
            if any(name.startswith(pref) for pref in prefixes):
                cleaned.append(name)
                if not dry_run:
                    run_cmd([vcs.jj_bin, "workspace", "forget", name], cwd=vcs.repo_root, timeout_sec=20)
    else:
        for wt in vcs.list_worktrees():
            wpath = wt.get("worktree", "")
            if wpath and any(pref in Path(wpath).name for pref in prefixes):
                cleaned.append(wpath)
                if not dry_run:
                    run_cmd(["git", "worktree", "remove", "--force", wpath], cwd=vcs.repo_root, timeout_sec=20)
        if not dry_run:
            run_cmd(["git", "worktree", "prune"], cwd=vcs.repo_root, timeout_sec=20)
    return {"ok": True, "dry_run": dry_run, "composted": cleaned}


# ---------------------------------------------------------------------------
# Gen3 (Bitemporal / Crystal / Landlock Sandbox)
# ---------------------------------------------------------------------------


def pin_turn0_crystal(crystal_path: str | Path, expected_sha256: str | None = None) -> dict[str, Any]:
    """Gen3 Turn-0 crystal pinning: verify crystal file integrity before landing."""
    cp = Path(crystal_path).expanduser()
    if not cp.is_file():
        return {"ok": False, "error": f"Turn-0 crystal not found: {cp}", "sha256": ""}
    raw = cp.read_text(encoding="utf-8", errors="replace")
    body = raw.split("\n\n`crystal_sha256=", 1)[0] if "\n\n`crystal_sha256=" in raw else raw
    full_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
    if expected_sha256:
        clean_exp = expected_sha256.removeprefix("sha256:").lower()
        if not full_sha.startswith(clean_exp):
            return {
                "ok": False,
                "error": f"Turn-0 crystal SHA mismatch: expected={clean_exp}, got={full_sha[:len(clean_exp)]}",
                "sha256": full_sha,
            }
    return {"ok": True, "path": str(cp), "sha256": full_sha, "short_sha": full_sha[:12]}


def append_bitemporal_receipt(
    state_dir: Path,
    *,
    landing_id: str,
    valid_time: str,
    tx_time: str,
    backend: str,
    base_branch: str,
    branches: list[str],
    op_id: str,
    pre_land_sha: str,
    landed_sha: str,
    cpr_digest: str,
    crystal_sha256: str = "",
) -> dict[str, Any]:
    """Append an immutable hash-chained bitemporal receipt entry."""
    chain_path = state_dir / "bitemporal_chain.jsonl"
    chain_path.parent.mkdir(parents=True, exist_ok=True)
    prev_sha = "0" * 64
    if chain_path.is_file():
        lines = [ln.strip() for ln in chain_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        if lines:
            try:
                prev_sha = str(json.loads(lines[-1]).get("entry_sha256") or prev_sha)
            except json.JSONDecodeError:
                pass
    entry = {
        "schema": "refinery.bitemporal/1.0",
        "landing_id": landing_id,
        "valid_time": valid_time,
        "tx_time": tx_time,
        "backend": backend,
        "base_branch": base_branch,
        "branches": branches,
        "op_id": op_id,
        "pre_land_sha": pre_land_sha,
        "landed_sha": landed_sha,
        "cpr_digest": cpr_digest,
        "turn0_crystal_sha256": crystal_sha256,
        "prev_chain_sha256": prev_sha,
    }
    entry_sha = _canon_hash(entry)
    entry["entry_sha256"] = entry_sha
    with chain_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, separators=(",", ":"), ensure_ascii=False) + "\n")
    return entry


def resolve_sandbox_bin(explicit: str | Path | None = None) -> str | None:
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(Path(explicit).expanduser())
    env_b = (os.environ.get("WM_SANDBOX_BIN") or "").strip()
    if env_b:
        candidates.append(Path(env_b).expanduser())
    w = shutil.which("wm-sandbox")
    if w:
        candidates.append(Path(w))
    candidates.append(Path.home() / ".local" / "bin" / "wm-sandbox")
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def wrap_with_sandbox(
    cmd: list[str],
    *,
    staging_dir: Path,
    repo_root: Path,
    sandbox_bin: str | Path | None = None,
    require_sandbox: bool = False,
) -> tuple[list[str], dict[str, Any]]:
    """Gen3 Landlock confinement wrapper for `$0` verifier commands via `wm-sandbox`."""
    sbin = resolve_sandbox_bin(sandbox_bin)
    if not sbin:
        if require_sandbox:
            raise RuntimeError("wm-sandbox binary not found (--require-sandbox)")
        return cmd, {"sandboxed": False, "reason": "wm-sandbox_not_found"}

    rw_list = [str(staging_dir), "/tmp", "."]
    if staging_dir.parent != Path("/tmp"):
        rw_list.append(str(staging_dir.parent))
    wrapped = [
        sbin,
        "--rw",
        ":".join(rw_list),
        "--",
        *cmd,
    ]
    return wrapped, {"sandboxed": True, "bin": sbin, "cmd_preview": " ".join(shlex.quote(x) for x in wrapped[:6])}
