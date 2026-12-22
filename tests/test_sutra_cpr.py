"""Unit & integration tests for bin/wm-sutra-cpr and upgraded bin/wm-cpr-bridge."""
from __future__ import annotations

import hashlib
import hmac
import importlib.machinery
import importlib.util
import json
import math
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SUTRA_BIN = REPO_ROOT / "bin" / "wm-sutra-cpr"
BRIDGE_BIN = REPO_ROOT / "bin" / "wm-cpr-bridge"


def _load_module(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


sutra = _load_module("wm_sutra_cpr_test", SUTRA_BIN)
bridge = _load_module("wm_cpr_bridge_test", BRIDGE_BIN)


SAMPLE_RECORD = {
    "track": "c052",
    "lane": "lane2",
    "codon": "觀行證",
    "rw": ["bin/wm-sutra-cpr", "bin/wm-cpr-bridge"],
    "net": 0,
    "verdict": "PASS",
    "prev_hash": "deadbeef12345678",
    "policy_id": "kekkai/red-hold",
    "jj_change_id": "kzwx1234abcd",
    "jj_op_id": "9f8e7d6c5b4a",
    "v": {"tests": "18/18", "bytes": "210"},
    "ref_path": "tests/test_sutra_cpr.py",
    "artifact_digest": "sha256:abcdef0123456789",
    "delta": "added sutra-cpr v1.0 codec + bridge",
}


class TestLexicon:
    def test_canon_count_and_polarity_balance(self):
        assert len(sutra.LEXICON) == 24
        yang = [g for g in sutra.LEXICON if g.polarity == +1]
        yin = [g for g in sutra.LEXICON if g.polarity == -1]
        assert len(yang) == 12
        assert len(yin) == 12

    def test_polar_counterparts_are_involutions(self):
        for g in sutra.LEXICON:
            twin = sutra.GLYPH_BY_INDEX[g.counterpart]
            assert twin.counterpart == g.index
            assert twin.polarity == -g.polarity

    def test_workflow_codons_present(self):
        for ch in ("芽", "分", "辨", "擬"):
            assert ch in sutra.WORKFLOW_CODONS
            assert sutra.resolve_glyph(ch) is not None

    def test_lexicon_sha256_is_deterministic_64_hex(self):
        d1 = sutra.LEXICON_SHA256
        d2 = sutra._compute_lexicon_sha256()
        assert d1 == d2
        assert len(d1) == 64
        int(d1, 16)


class TestWireCodecAndLint:
    def test_roundtrip_with_jj(self):
        wire = sutra.encode_wire(SAMPLE_RECORD)
        lines = wire.strip().split("\n")
        assert len(lines) == 4
        assert lines[0].startswith("cpr:1 c052/lane2 觀行證·界[rw:bin/wm-sutra-cpr|bin/wm-cpr-bridge,net:0] PASS prev:deadbeef jj:kzwx1234@9f8e7d6c")
        assert lines[1].startswith("v: ")
        assert lines[2] == "ref: tests/test_sutra_cpr.py#sha256:abcdef01"
        assert lines[3].startswith("Δ: ")

        decoded = sutra.decode_wire(wire)
        assert decoded["track"] == "c052"
        assert decoded["lane"] == "lane2"
        assert decoded["codon"] == "觀行證"
        assert decoded["net"] == 0
        assert decoded["verdict"] == "PASS"
        assert decoded["prev_hash"] == "deadbeef"
        assert decoded["jj_change_id"] == "kzwx1234"
        assert decoded["jj_op_id"] == "9f8e7d6c"
        assert decoded["v"] == {"bytes": "210", "tests": "18/18"}
        assert decoded["ref_path"] == "tests/test_sutra_cpr.py"
        assert decoded["artifact_digest"] == "abcdef01"
        assert decoded["delta"] == "added sutra-cpr v1.0 codec + bridge"

        lint = sutra.lint_wire(wire)
        assert lint["valid"] is True
        assert lint["byte_size"] <= 350
        assert lint["errors"] == []

    def test_roundtrip_without_jj(self):
        rec = dict(SAMPLE_RECORD)
        rec.pop("jj_change_id")
        rec.pop("jj_op_id")
        wire = sutra.encode_wire(rec)
        assert "jj:" not in wire
        decoded = sutra.decode_wire(wire)
        assert decoded["jj_change_id"] == ""
        assert decoded["jj_op_id"] == ""

    def test_lint_fails_over_350_bytes(self):
        rec = dict(SAMPLE_RECORD)
        rec["delta"] = "x" * 340
        wire = sutra.encode_wire(rec)
        assert len(wire.encode("utf-8")) > 350
        lint = sutra.lint_wire(wire)
        assert lint["valid"] is False
        assert any("BYTE_BUDGET_EXCEEDED" in e for e in lint["errors"])

    def test_lint_fails_on_unknown_glyph_and_bad_verdict(self):
        bad_glyph = "cpr:1 t/l 觀?證·界[rw:-,net:0] PASS prev:00000000\nv: ok=1\nref: a#sha256:00000000\nΔ: bad\n"
        assert sutra.lint_wire(bad_glyph)["valid"] is False
        with pytest.raises(ValueError):
            sutra.encode_wire({**SAMPLE_RECORD, "verdict": "MAYBE"})

    def test_compact_cpr1b_deterministic_roundtrip_and_hmac(self):
        b1 = sutra.encode_compact(SAMPLE_RECORD)
        b2 = sutra.encode_compact(SAMPLE_RECORD)
        assert b1 == b2
        assert b1.startswith("cpr:1b:")
        dec = sutra.decode_compact(b1)
        assert dec["lexicon_sha256"] == sutra.LEXICON_SHA256
        assert dec["jj_change_id"] == "kzwx1234"
        assert dec["jj_op_id"] == "9f8e7d6c"
        assert dec["verdict"] == "PASS"

        signed = sutra.encode_compact(SAMPLE_RECORD, hmac_key="secret-k")
        dec_ok = sutra.decode_compact(signed, hmac_key="secret-k", require_hmac=True)
        assert dec_ok["sig_status"] == "verified"
        with pytest.raises(ValueError, match="HMAC-SHA256"):
            sutra.decode_compact(signed, hmac_key="wrong-k", require_hmac=True)

    def test_cose_payload_fields(self):
        p = sutra.to_cose_payload(SAMPLE_RECORD)
        for field in ("prev_hash", "policy_id", "verdict", "artifact_digest", "jj_change_id", "jj_op_id"):
            assert field in p
        assert p["ed25519_available"] is False


class TestWaveFingerprinting:
    def test_balanced_sequence_no_anomalies_and_fast(self):
        seq = ["觀行證", "芽分合", "擬辨鏡"]
        fp = sutra.fingerprint_sequence(seq)
        assert len(fp["vector"]) == 24
        mag = math.sqrt(sum(v * v for v in fp["vector"]))
        assert abs(mag - 1.0) < 1e-4
        assert fp["anomalies"] == []
        assert fp["elapsed_ms"] < 5.0

    def test_detects_exec_without_verify(self):
        fp = sutra.fingerprint_sequence(["行", "行", "行"])
        assert "EXCESS_EXEC_NO_VERIFY" in fp["anomalies"]

    def test_exec_reset_by_verify(self):
        fp = sutra.fingerprint_sequence(["行", "證", "行", "證"])
        assert "EXCESS_EXEC_NO_VERIFY" not in fp["anomalies"]

    def test_detects_fork_without_synth(self):
        fp = sutra.fingerprint_sequence(["芽", "分", "芽"])
        assert "FORK_WITHOUT_SYNTH" in fp["anomalies"]

    def test_fingerprint_accepts_wire_strings(self):
        w1 = sutra.encode_wire({**SAMPLE_RECORD, "codon": "行"})
        w2 = sutra.encode_wire({**SAMPLE_RECORD, "codon": "行"})
        fp = sutra.fingerprint_sequence([w1, w2])
        assert fp["steps"] == 2
        assert "EXCESS_EXEC_NO_VERIFY" in fp["anomalies"]


class TestBridgeIntegration:
    def test_bridge_verifies_raw_sutra_wire_and_jj(self, tmp_path: Path):
        wire = sutra.encode_wire(SAMPLE_RECORD)
        p = tmp_path / "rec.cpr"
        p.write_text(wire, encoding="utf-8")
        res = bridge.verify_receipt(p)
        assert res["valid"] is True
        assert res["schema"] == "sutra-cpr/1.0"
        assert res["jj_change_id"] == "kzwx1234"
        assert res["jj_op_id"] == "9f8e7d6c"
        assert res["warnings"] == []

        ptr = bridge.format_pointer(res["receipt"], res["sig_status"])
        assert len(ptr.encode("utf-8")) <= 350
        assert "jj:kzwx1234@9f8e7d6c" in ptr

    def test_bridge_warns_above_350_and_fails_above_600(self, tmp_path: Path):
        w_warn = sutra.encode_wire({**SAMPLE_RECORD, "delta": "d" * 260})
        assert 350 < len(w_warn.encode("utf-8")) <= 600
        pw = tmp_path / "warn.cpr"
        pw.write_text(w_warn, encoding="utf-8")
        rw = bridge.verify_receipt(pw)
        assert rw["valid"] is True
        assert any("EXCEEDS_SUTRA_350B_TARGET" in w for w in rw["warnings"])

        w_fail = sutra.encode_wire({**SAMPLE_RECORD, "delta": "d" * 620})
        pf = tmp_path / "fail.cpr"
        pf.write_text(w_fail, encoding="utf-8")
        rf = bridge.verify_receipt(pf)
        assert rf["valid"] is False

    def test_bridge_verifies_sutra_json_hmac_and_rejects_bad_lexicon(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv("WM_CPR_HMAC_KEY", "test-key-123")
        rec = {
            **SAMPLE_RECORD,
            "schema": "sutra-cpr/1.0",
            "lexicon_sha256": sutra.LEXICON_SHA256,
        }
        canon = json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        rec["hmac_sha256"] = "hmac-sha256:" + hmac.new(b"test-key-123", canon, hashlib.sha256).hexdigest()
        p = tmp_path / "sutra.json"
        p.write_text(json.dumps(rec), encoding="utf-8")
        res = bridge.verify_receipt(p)
        assert res["valid"] is True
        assert res["sig_status"] == "verified"

        bad = dict(rec, lexicon_sha256="0" * 64)
        pb = tmp_path / "bad_lex.json"
        pb.write_text(json.dumps(bad), encoding="utf-8")
        rb = bridge.verify_receipt(pb)
        assert rb["valid"] is False
        assert rb["sig_status"] == "tampered"

    def test_bridge_verifies_compact_cpr1b(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv("WM_CPR_HMAC_KEY", "compact-key")
        tok = sutra.encode_compact(SAMPLE_RECORD, hmac_key="compact-key")
        p = tmp_path / "rec.cpr1b"
        p.write_text(tok + "\n", encoding="utf-8")
        res = bridge.verify_receipt(p)
        assert res["valid"] is True
        assert res["sig_status"] == "verified"
        assert res["jj_change_id"] == "kzwx1234"

    def test_continuity_receipt_rust_verifier_untrusted_fails_closed(self, tmp_path: Path, monkeypatch):
        fake_rs = tmp_path / "continuity-receipt-verify-rs"
        fake_rs.write_text(
            "#!/usr/bin/env python3\nimport json\nprint(json.dumps({'verdict':'UNTRUSTED','errors':['bad sig']}))\n",
            encoding="utf-8",
        )
        fake_rs.chmod(fake_rs.stat().st_mode | stat.S_IXUSR)
        monkeypatch.setenv("WM_CPR_VERIFY_BIN", str(fake_rs))

        cont = {
            "spec": "continuity-receipt/0.5",
            "jj_change_id": "abcd1111",
            "jj_op_id": "efgh2222",
            "receipts": [{"type": "task.execution", "task_id": "t1"}],
        }
        p = tmp_path / "cont.json"
        p.write_text(json.dumps(cont), encoding="utf-8")
        res = bridge.verify_receipt(p)
        assert res["valid"] is False
        assert res["rust_verifier_available"] is True
        assert res["sig_status"] == "rust-untrusted"
        assert res["jj_change_id"] == "abcd1111"

    def test_continuity_receipt_reports_rust_unavailable_gracefully(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv("WM_CPR_VERIFY_BIN", str(tmp_path / "nonexistent-verifier"))
        monkeypatch.setattr(bridge.shutil, "which", lambda _name: None)
        monkeypatch.setattr(bridge.Path, "home", lambda: tmp_path)
        cont = {
            "spec": "continuity-receipt/0.5",
            "receipts": [{"type": "task.execution", "task_id": "t2"}],
        }
        p = tmp_path / "cont2.json"
        p.write_text(json.dumps(cont), encoding="utf-8")
        res = bridge.verify_receipt(p)
        assert res["valid"] is True
        assert res["rust_verifier_available"] is False
        assert res["verified_status"] == "fallback_python"


class TestCliAndPolicy:
    def test_cli_encode_lint_decode_lexicon(self):
        lex = subprocess.run([sys.executable, str(SUTRA_BIN), "lexicon"], capture_output=True, text=True, check=True)
        lex_data = json.loads(lex.stdout)
        assert lex_data["glyph_count"] == 24
        assert lex_data["lexicon_sha256"] == sutra.LEXICON_SHA256

        enc = subprocess.run(
            [sys.executable, str(SUTRA_BIN), "encode"],
            input=json.dumps(SAMPLE_RECORD),
            capture_output=True,
            text=True,
            check=True,
        )
        lint = subprocess.run(
            [sys.executable, str(SUTRA_BIN), "lint"],
            input=enc.stdout,
            capture_output=True,
            text=True,
            check=True,
        )
        assert json.loads(lint.stdout)["valid"] is True

        dec = subprocess.run(
            [sys.executable, str(SUTRA_BIN), "decode"],
            input=enc.stdout,
            capture_output=True,
            text=True,
            check=True,
        )
        assert json.loads(dec.stdout)["jj_change_id"] == "kzwx1234"

    def test_no_hardcoded_home_paths_in_owned_files(self):
        needle = "/home/" + "lucas"
        for p in (SUTRA_BIN, BRIDGE_BIN, Path(__file__)):
            assert needle not in p.read_text(encoding="utf-8"), f"Found hardcoded home path in {p}"
