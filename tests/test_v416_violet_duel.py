#!/usr/bin/env python3
"""Unit & integration tests for v4.16.0 `wm-violet-duel` CLI."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
DUEL_BIN = KIT / "bin" / "wm-violet-duel"
INSTALL_SH = KIT / "install.sh"


def _load_duel_module():
    loader = SourceFileLoader("wm_violet_duel_mod", str(DUEL_BIN))
    spec = importlib.util.spec_from_loader("wm_violet_duel_mod", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _make_git_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(root), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test User"], check=True, capture_output=True)
    src_dir = root / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    routes_ts = src_dir / "routes.ts"
    routes_ts.write_text(
        "\n".join(
            [
                "// Header comment",
                'export const generateOptions = createAuthEndpoint("/passkey/generate-register-options", {',
                '  method: "GET",',
                "  use: [freshSessionMiddleware],",
                "}, async (ctx) => {",
                "  return ctx.json({ ok: true });",
                "});",
                "",
                'export const changePassword = createAuthEndpoint("/change-password", {',
                '  method: "POST",',
                "  use: [sensitiveSessionMiddleware],",
                "}, async (ctx) => {",
                "  return createSession(ctx.user.id, undefined, undefined);",
                "});",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(root), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "commit", "-m", "initial"], check=True, capture_output=True)
    sha = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return sha


class V416VioletDuelTests(unittest.TestCase):
    def test_01_arg_parsing_and_install_wiring(self) -> None:
        mod = _load_duel_module()
        parser = mod.build_parser()
        args = parser.parse_args(
            [
                "--advisory",
                "adv.md",
                "--repo",
                "owner/repo@8c5c68010b1b",
                "--github-repo",
                "owner/repo",
                "--output-dir",
                "/tmp/out",
                "--preset",
                "dataset",
                "--model",
                "grok-4.7-low",
                "--judge-mode",
                "hybrid",
                "--dry-run",
                "--offline-mock",
                "mock.json",
                "--json",
            ]
        )
        self.assertEqual(args.advisory, "adv.md")
        self.assertEqual(args.repo, "owner/repo@8c5c68010b1b")
        self.assertEqual(args.github_repo, "owner/repo")
        self.assertEqual(args.preset, "dataset")
        self.assertEqual(args.model, "grok-4.7-low")
        self.assertEqual(args.judge_mode, "hybrid")
        self.assertTrue(args.dry_run)
        self.assertTrue(args.json)

        self.assertTrue(DUEL_BIN.is_file())
        self.assertTrue(os.access(DUEL_BIN, os.X_OK))
        install_txt = INSTALL_SH.read_text(encoding="utf-8")
        self.assertIn("wm-violet-duel", install_txt)

    def test_02_claim_and_citation_slice_extraction(self) -> None:
        mod = _load_duel_module()
        with tempfile.TemporaryDirectory(prefix="v416-slice-") as tmp:
            td = Path(tmp)
            repo = td / "repo"
            _make_git_repo(repo)
            (repo / "bin").mkdir()
            (repo / "bin" / "helper").write_text(
                "\n".join(f"line_{i} = {i}" for i in range(1, 31)) + "\n",
                encoding="utf-8",
            )
            adv = td / "advisory.md"
            adv_text = (
                "# Test Advisory\n\n"
                "## Executive Summary\n"
                "1. **Freshness Bypass:** `src/routes.ts:9-14` calls `createSession` without preserving `createdAt`.\n"
                "2. **Passkey Registration:** See `file://"
                f"{repo / 'src' / 'routes.ts'}#L2-L7` and `bin/helper:10-12`.\n\n"
                "## Technical Root Cause\n"
                "In `src/routes.ts`:\n"
                "- L3 sets GET method\n"
                "- Lines 10-13 use `sensitiveSessionMiddleware`\n"
            )
            adv.write_text(adv_text, encoding="utf-8")

            claims = mod.extract_claims(adv_text)
            self.assertEqual([c["id"] for c in claims], ["C1", "C2"])
            self.assertIn("Freshness Bypass", claims[0]["title"])

            repo_meta = {"mode": "local_dir", "local_path": str(repo), "is_git": True}
            citations = mod.parse_citations(adv_text, repo_meta)
            self.assertIn("src/routes.ts", citations)
            self.assertIn("bin/helper", citations)
            self.assertIn((10, 12), citations["bin/helper"])

            slices, files_by_path = mod.extract_source_slices(
                citations, repo_meta, cache_dir=td / "cache", context_lines=5
            )
            self.assertTrue(files_by_path["src/routes.ts"]["ok"])
            self.assertTrue(files_by_path["bin/helper"]["ok"])
            helper_slices = [s for s in slices if s["path"] == "bin/helper"]
            self.assertEqual(len(helper_slices), 1)
            self.assertEqual(helper_slices[0]["slice_start"], 5)
            self.assertEqual(helper_slices[0]["slice_end"], 17)
            self.assertIn("0010: line_10 = 10", helper_slices[0]["numbered_text"])
            expected_sha = hashlib.sha256(helper_slices[0]["numbered_text"].encode("utf-8")).hexdigest()
            self.assertEqual(helper_slices[0]["sha256"], expected_sha)

    def test_03_local_git_sha_and_github_sha_resolution_with_cache(self) -> None:
        mod = _load_duel_module()
        with tempfile.TemporaryDirectory(prefix="v416-repo-") as tmp:
            td = Path(tmp)
            repo = td / "git_repo"
            sha = _make_git_repo(repo)

            # 1. Local git SHA (`<dir>@<sha>`)
            meta_local = mod.resolve_repo_target(
                f"{repo}@{sha}", github_repo=None, advisory_text="", wm_fleet_bin=None
            )
            self.assertEqual(meta_local["mode"], "local_git_sha")
            self.assertEqual(meta_local["commit_sha"], sha)
            f_local = mod.fetch_source_file("src/routes.ts", meta_local, cache_dir=td / "cache_local")
            self.assertTrue(f_local["ok"])
            self.assertIn("createAuthEndpoint", f_local["text"])
            self.assertTrue(f_local["origin"].startswith("git:"))

            # 2. Bare SHA with inferred GitHub owner/repo from advisory
            adv_txt = f"Target: https://github.com/acme/demo/blob/{sha}/src/app.ts#L1-L3"
            meta_gh = mod.resolve_repo_target(
                sha, github_repo=None, advisory_text=adv_txt, wm_fleet_bin=None
            )
            self.assertEqual(meta_gh["mode"], "github_sha")
            self.assertEqual(meta_gh["github_repo"], "acme/demo")

            class _FakeResp(io.BytesIO):
                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

            gh_cache = td / "cache_gh"
            with mock.patch("urllib.request.urlopen", return_value=_FakeResp(b"const x = 1;\nconst y = 2;\n")) as m_url:
                f_gh1 = mod.fetch_source_file("src/app.ts", meta_gh, cache_dir=gh_cache)
                self.assertTrue(f_gh1["ok"])
                self.assertEqual(m_url.call_count, 1)
                self.assertTrue(Path(f_gh1["cached_path"]).is_file())

                # Second read hits local cache without another HTTP call
                f_gh2 = mod.fetch_source_file("src/app.ts", meta_gh, cache_dir=gh_cache)
                self.assertTrue(f_gh2["ok"])
                self.assertEqual(m_url.call_count, 1)
                self.assertTrue(f_gh2["origin"].startswith("cache:"))

    def test_04_blind_two_worker_prompt_isolation_and_empty_cwd_fleet_call(self) -> None:
        mod = _load_duel_module()
        with tempfile.TemporaryDirectory(prefix="v416-blind-") as tmp:
            td = Path(tmp)
            repo = td / "repo"
            _make_git_repo(repo)
            adv = td / "adv.md"
            adv.write_text(
                "## Claims\n"
                "1. **C1:** `POST /api/auth/change-password` at `src/routes.ts:9-14` calls `createSession`.\n",
                encoding="utf-8",
            )

            # Stub wm-fleet and wm-grok-fleet that record exact invocations & assert --empty-cwd
            stub_log = td / "stub_calls.json"
            stub_fleet = td / "stub-wm-fleet"
            stub_fleet.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "print(json.dumps({'ok': True, 'battlefield_map': '# Stub Map', 'map_sha256': 'abc123'}))\n",
                encoding="utf-8",
            )
            stub_fleet.chmod(0o755)

            stub_grok = td / "stub-wm-grok-fleet"
            stub_grok.write_text(
                f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
log_path = Path({str(stub_log)!r})
calls = json.loads(log_path.read_text()) if log_path.is_file() else []
calls.append(sys.argv[1:])
log_path.write_text(json.dumps(calls, indent=2))
cmd = sys.argv[1]
if cmd == "enqueue":
    man = Path(sys.argv[sys.argv.index("--manifest") + 1])
    rows = [json.loads(l) for l in man.read_text().splitlines() if l.strip()]
    sd = Path(sys.argv[sys.argv.index("--state-dir") + 1])
    sd.mkdir(parents=True, exist_ok=True)
    (sd / "rows.json").write_text(json.dumps(rows))
    print(json.dumps({{"ok": True}}))
elif cmd == "run":
    assert "--empty-cwd" in sys.argv
    assert "--no-tools-guard" in sys.argv
    assert "--max-tool-calls" in sys.argv
    assert sys.argv[sys.argv.index("--max-tool-calls") + 1] == "0"
    print(json.dumps({{"ok": True}}))
elif cmd == "export":
    sd = Path(sys.argv[sys.argv.index("--state-dir") + 1])
    out_p = Path(sys.argv[sys.argv.index("--out") + 1])
    rows = json.loads((sd / "rows.json").read_text())
    jobs = []
    for r in rows:
        txt_out = sd / f"{{r['id']}}_out.json"
        payload = {{
            "role": r["id"],
            "overall_assessment": "SURVIVES",
            "summary": f"Independent {{r['id']}} review",
            "claims": [{{
                "claim_id": "C1",
                "stance": "SURVIVED",
                "argument": "Verified in src/routes.ts:9-14",
                "evidence_refs": ["src/routes.ts:9-14"],
                "http_endpoints": ["POST /api/auth/change-password"],
                "symbols": ["createSession", "sensitiveSessionMiddleware"],
                "severity_assessment": "Medium"
            }}],
            "hardening_recommendations": ["Forward prior session into createSession"]
        }}
        txt_out.write_text(json.dumps(payload))
        jobs.append({{"id": r["id"], "status": "done", "model": "grok-4.7-low", "wall_s": 1.2, "tool_calls": 0, "output_path": str(txt_out)}})
    out_p.write_text(json.dumps({{"jobs": jobs, "summary": {{"total_jobs": 2}}}}))
    print(json.dumps({{"ok": True}}))
""",
                encoding="utf-8",
            )
            stub_grok.chmod(0o755)

            out_dir = td / "duel_out"
            rc = mod.main(
                [
                    "--advisory",
                    str(adv),
                    "--repo",
                    str(repo),
                    "--output-dir",
                    str(out_dir),
                    "--preset",
                    "dataset",
                    "--wm-fleet-bin",
                    str(stub_fleet),
                    "--grok-fleet-bin",
                    str(stub_grok),
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)
            calls = json.loads(stub_log.read_text(encoding="utf-8"))
            self.assertEqual([c[0] for c in calls], ["enqueue", "run", "export"])
            self.assertIn("--empty-cwd", calls[1])

            sk_prompt = (out_dir / "prompts" / "skeptic_prompt.txt").read_text(encoding="utf-8")
            rd_prompt = (out_dir / "prompts" / "red_prompt.txt").read_text(encoding="utf-8")
            self.assertIn("ROLE: GROK SKEPTIC", sk_prompt)
            self.assertIn("ROLE: GROK RED", rd_prompt)
            self.assertNotIn("GROK RED", sk_prompt)
            self.assertNotIn("GROK SKEPTIC", rd_prompt)
            self.assertIn("0009:", sk_prompt)
            self.assertIn("0009:", rd_prompt)

            receipt = json.loads((out_dir / "violet_duel_receipt.json").read_text(encoding="utf-8"))
            self.assertTrue(receipt["duel"]["empty_cwd"])
            self.assertEqual(receipt["verdict"], "SURVIVES")

    def test_05_judge_crosscheck_catches_verb_mismatch_oor_lines_and_ungrounded_symbols(self) -> None:
        mod = _load_duel_module()
        with tempfile.TemporaryDirectory(prefix="v416-judge-") as tmp:
            td = Path(tmp)
            repo = td / "repo"
            _make_git_repo(repo)
            adv = td / "adv.md"
            adv.write_text(
                "## Claims\n"
                "1. **C1:** `GET /passkey/generate-register-options` at `src/routes.ts:2-7` enforces `freshSessionMiddleware`.\n"
                "2. **C2:** `POST /change-password` at `src/routes.ts:9-14` calls `createSession`.\n",
                encoding="utf-8",
            )
            mock_json = td / "mock.json"
            mock_json.write_text(
                json.dumps(
                    {
                        "skeptic": {
                            "role": "skeptic",
                            "overall_assessment": "NEEDS_STRENGTHENING",
                            "summary": "Passkey endpoint requires fresh session",
                            "claims": [
                                {
                                    "claim_id": "C1",
                                    "stance": "SURVIVED",
                                    "argument": "Confirmed at src/routes.ts:2-7",
                                    "evidence_refs": ["src/routes.ts:2-7"],
                                    "http_endpoints": ["GET /passkey/generate-register-options"],
                                    "symbols": ["freshSessionMiddleware"],
                                },
                                {
                                    "claim_id": "C2",
                                    "stance": "WEAKENED",
                                    "argument": "Requires currentPassword; see src/routes.ts:999-1010",
                                    "evidence_refs": ["src/routes.ts:999-1010"],
                                    "http_endpoints": ["POST /change-password"],
                                    "symbols": ["createSession"],
                                },
                            ],
                            "hardening_recommendations": ["Tighten line references"],
                        },
                        "red": {
                            "role": "red",
                            "overall_assessment": "SURVIVES",
                            "summary": "Red accidentally claimed POST on GET route and invented a symbol",
                            "claims": [
                                {
                                    "claim_id": "C1",
                                    "stance": "SURVIVED",
                                    "argument": "Attacker hits POST /passkey/generate-register-options via `nonExistentHelper()`",
                                    "evidence_refs": ["src/routes.ts:2-7"],
                                    "http_endpoints": ["POST /passkey/generate-register-options"],
                                    "symbols": ["freshSessionMiddleware", "nonExistentSymbol"],
                                },
                                {
                                    "claim_id": "C2",
                                    "stance": "SURVIVED",
                                    "argument": "Confirmed POST /change-password",
                                    "evidence_refs": ["src/routes.ts:9-14"],
                                    "http_endpoints": ["POST /change-password"],
                                    "symbols": ["createSession"],
                                },
                            ],
                            "hardening_recommendations": ["Use core replaceSession"],
                        },
                    }
                ),
                encoding="utf-8",
            )

            # Test both static and hybrid (--judge-cmd) modes
            judge_cmd = (
                "python3 -c 'import json,sys; d=json.load(sys.stdin); "
                "print(json.dumps({\"overall_verdict\":\"SURVIVES\",\"claims\":[{\"claim_id\":\"C1\",\"verdict\":\"SURVIVED\"}],\"hardening_recommendations\":[\"From hybrid judge\"]}))'"
            )
            out_dir = td / "out"
            rc = mod.main(
                [
                    "--advisory",
                    str(adv),
                    "--repo",
                    str(repo),
                    "--output-dir",
                    str(out_dir),
                    "--offline-mock",
                    str(mock_json),
                    "--judge-mode",
                    "hybrid",
                    "--judge-cmd",
                    judge_cmd,
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)

            report_txt = (out_dir / "VIOLET_DUEL_REPORT.md").read_text(encoding="utf-8")
            self.assertIn("## 2. Claim-by-Claim Falsification Matrix", report_txt)
            self.assertIn("| # | Advisory Claim | Triager / Skeptic Attack | Source Verification | Verdict |", report_txt)
            self.assertIn("http_verb_mismatch", report_txt)
            self.assertIn("out_of_range_line", report_txt)
            self.assertIn("ungrounded_symbol", report_txt)
            self.assertIn("From hybrid judge", report_txt)

            receipt = json.loads((out_dir / "violet_duel_receipt.json").read_text(encoding="utf-8"))
            # Hybrid judge tried to return SURVIVES, but static discrepancies force NEEDS_STRENGTHENING!
            self.assertEqual(receipt["verdict"], "NEEDS_STRENGTHENING")
            self.assertGreaterEqual(receipt["discrepancies_count"], 4)

    def test_06_deterministic_sha256_receipt_verification(self) -> None:
        mod = _load_duel_module()
        with tempfile.TemporaryDirectory(prefix="v416-rcpt-") as tmp:
            td = Path(tmp)
            repo = td / "repo"
            _make_git_repo(repo)
            adv = td / "adv.md"
            adv.write_text(
                "## Claims\n"
                "1. **C1:** `POST /change-password` at `src/routes.ts:9-14` calls `createSession`.\n",
                encoding="utf-8",
            )
            mock_json = td / "mock.json"
            mock_json.write_text(
                json.dumps(
                    {
                        "skeptic": {
                            "role": "skeptic",
                            "overall_assessment": "SURVIVES",
                            "summary": "Valid",
                            "claims": [
                                {
                                    "claim_id": "C1",
                                    "stance": "SURVIVED",
                                    "argument": "Confirmed at src/routes.ts:9-14",
                                    "evidence_refs": ["src/routes.ts:9-14"],
                                    "http_endpoints": ["POST /change-password"],
                                    "symbols": ["createSession"],
                                }
                            ],
                            "hardening_recommendations": ["Keep createSession override"],
                        },
                        "red": {
                            "role": "red",
                            "overall_assessment": "SURVIVES",
                            "summary": "Valid",
                            "claims": [
                                {
                                    "claim_id": "C1",
                                    "stance": "SURVIVED",
                                    "argument": "Confirmed at src/routes.ts:9-14",
                                    "evidence_refs": ["src/routes.ts:9-14"],
                                    "http_endpoints": ["POST /change-password"],
                                    "symbols": ["createSession"],
                                }
                            ],
                            "hardening_recommendations": ["Keep createSession override"],
                        },
                    }
                ),
                encoding="utf-8",
            )
            stub_fleet = td / "stub-wm-fleet"
            stub_fleet.write_text(
                "#!/usr/bin/env python3\n"
                "import json\n"
                "print(json.dumps({'ok': True, 'battlefield_map': '# Deterministic Map', 'map_sha256': 'fixed123'}))\n",
                encoding="utf-8",
            )
            stub_fleet.chmod(0o755)

            out1 = td / "out1"
            out2 = td / "out2"
            for out_d in (out1, out2):
                rc = mod.main(
                    [
                        "--advisory",
                        str(adv),
                        "--repo",
                        str(repo),
                        "--output-dir",
                        str(out_d),
                        "--offline-mock",
                        str(mock_json),
                        "--wm-fleet-bin",
                        str(stub_fleet),
                    ]
                )
                self.assertEqual(rc, 0)

            r1 = json.loads((out1 / "violet_duel_receipt.json").read_text(encoding="utf-8"))
            r2 = json.loads((out2 / "violet_duel_receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(r1["receipt_sha256"], r2["receipt_sha256"])
            recomputed = mod.sha256_canonical(r1["hashes"])
            self.assertEqual(r1["receipt_sha256"], recomputed)

    def test_07_local_repo_suffix_resolution(self) -> None:
        mod = _load_duel_module()
        with tempfile.TemporaryDirectory(prefix="v4161-local-suffix-") as tmp:
            td = Path(tmp)
            repo = td / "repo"
            _make_git_repo(repo)
            # Create multiple candidates to verify src + shortest preference
            app_cookies = repo / "packages" / "app" / "src" / "cookies" / "index.ts"
            app_cookies.parent.mkdir(parents=True, exist_ok=True)
            app_cookies.write_text(
                "\n".join(f"export const line_{i} = {i};" for i in range(1, 30)) + "\n",
                encoding="utf-8",
            )
            dist_cookies = repo / "packages" / "app" / "dist" / "cookies" / "index.ts"
            dist_cookies.parent.mkdir(parents=True, exist_ok=True)
            dist_cookies.write_text("// compiled dist\n", encoding="utf-8")
            deep_cookies = repo / "packages" / "app" / "src" / "client" / "cookies" / "index.ts"
            deep_cookies.parent.mkdir(parents=True, exist_ok=True)
            deep_cookies.write_text("// deeper client copy\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "add cookies"], check=True, capture_output=True)

            adv_text = "## Claims\n1. **C1:** Read `dontRememberToken` in `cookies/index.ts:10-14`.\n"
            repo_meta = {"mode": "local_dir", "local_path": str(repo), "is_git": True}
            citations = mod.parse_citations(adv_text, repo_meta)
            self.assertIn("cookies/index.ts", citations)

            slices, files_by_path = mod.extract_source_slices(
                citations, repo_meta, cache_dir=td / "cache", context_lines=2
            )
            self.assertEqual(len(slices), 1)
            sl = slices[0]
            self.assertTrue(sl["ok"])
            self.assertEqual(sl["path"], "packages/app/src/cookies/index.ts")
            self.assertEqual(sl["resolved_from"], "cookies/index.ts")
            self.assertEqual(sl["slice_start"], 8)
            self.assertEqual(sl["slice_end"], 16)
            self.assertIn("packages/app/src/cookies/index.ts", files_by_path)
            self.assertEqual(files_by_path["packages/app/src/cookies/index.ts"]["resolved_from"], "cookies/index.ts")

            metrics = mod.compute_slice_metrics(slices)
            self.assertEqual(metrics["missing_slices_count"], 0)
            self.assertEqual(metrics["resolved_shorthand_count"], 1)

    def test_08_github_tree_api_suffix_resolution_and_range_dedup(self) -> None:
        mod = _load_duel_module()
        import urllib.error

        with tempfile.TemporaryDirectory(prefix="v4161-gh-suffix-") as tmp:
            td = Path(tmp)
            sha = "8c5c68010b1b4d0d820f16b4b67917258bcec858"
            repo_meta = {
                "mode": "github_sha",
                "repo_spec": f"better-auth/better-auth@{sha}",
                "local_path": None,
                "github_repo": "better-auth/better-auth",
                "commit_sha": sha,
                "is_git": False,
                "scout": {"ok": True, "source": "github_pinned_sha", "map_sha256": "abc"},
            }
            adv_text = (
                "## Claims\n"
                "1. **C1:** See `packages/better-auth/src/cookies/index.ts:358-364` and "
                "`cookies/index.ts:365-371`.\n"
            )
            citations = mod.parse_citations(adv_text, repo_meta)
            self.assertIn("cookies/index.ts", citations)
            self.assertIn("packages/better-auth/src/cookies/index.ts", citations)

            cookies_src = "\n".join(f"export const c_{i} = {i};" for i in range(1, 385)) + "\n"
            tree_json = json.dumps(
                {
                    "sha": sha,
                    "truncated": False,
                    "tree": [
                        {"path": "packages/better-auth/src/cookies", "type": "tree"},
                        {"path": "packages/better-auth/src/cookies/index.ts", "type": "blob"},
                        {"path": "packages/better-auth/src/index.ts", "type": "blob"},
                    ],
                }
            ).encode("utf-8")

            class _FakeResp(io.BytesIO):
                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

            seen_urls: list[str] = []
            seen_auth: list[str | None] = []

            def _fake_urlopen(req, timeout=20):
                url = req.full_url if hasattr(req, "full_url") else str(req)
                seen_urls.append(url)
                seen_auth.append(req.headers.get("Authorization") if hasattr(req, "headers") else None)
                if f"raw.githubusercontent.com/better-auth/better-auth/{sha}/cookies/index.ts" in url:
                    raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
                if f"api.github.com/repos/better-auth/better-auth/git/trees/{sha}?recursive=1" in url:
                    return _FakeResp(tree_json)
                if f"raw.githubusercontent.com/better-auth/better-auth/{sha}/packages/better-auth/src/cookies/index.ts" in url:
                    return _FakeResp(cookies_src.encode("utf-8"))
                raise AssertionError(f"Unexpected URL: {url}")

            cache_dir = td / "cache"
            with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_test_token"}, clear=False):
                with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
                    slices, files_by_path = mod.extract_source_slices(
                        citations, repo_meta, cache_dir=cache_dir, context_lines=5
                    )

            # Deduplicated into one merged slice covering L353..L376!
            self.assertEqual(len(slices), 1)
            sl = slices[0]
            self.assertTrue(sl["ok"])
            self.assertEqual(sl["path"], "packages/better-auth/src/cookies/index.ts")
            self.assertEqual(sl["resolved_from"], "cookies/index.ts")
            self.assertEqual(sl["slice_start"], 353)
            self.assertEqual(sl["slice_end"], 376)
            self.assertEqual(sl["cited_ranges"], [[358, 364], [365, 371]])
            self.assertIn("0365: export const c_365 = 365;", sl["numbered_text"])
            self.assertEqual(len(files_by_path), 1)

            # Tree API was called once with Bearer header and cached on disk
            tree_calls = [i for i, u in enumerate(seen_urls) if "/git/trees/" in u]
            self.assertEqual(len(tree_calls), 1)
            self.assertEqual(seen_auth[tree_calls[0]], "Bearer ghp_test_token")
            tree_cache_files = list((cache_dir / "_trees").glob("*.json"))
            self.assertEqual(len(tree_cache_files), 1)

    def test_09_missing_slices_count_surfacing_and_warning_banner(self) -> None:
        mod = _load_duel_module()
        with tempfile.TemporaryDirectory(prefix="v4161-missing-") as tmp:
            td = Path(tmp)
            repo = td / "repo"
            _make_git_repo(repo)
            adv = td / "adv.md"
            adv.write_text(
                "## Claims\n"
                "1. **C1:** `src/routes.ts:9-14` calls `createSession` and references `missing/does-not-exist.ts:10-20`.\n",
                encoding="utf-8",
            )
            out_dir = td / "out"
            stdout_buf = io.StringIO()
            with mock.patch("sys.stdout", stdout_buf):
                rc = mod.main(
                    [
                        "--advisory",
                        str(adv),
                        "--repo",
                        str(repo),
                        "--output-dir",
                        str(out_dir),
                        "--dry-run",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)

            summary = json.loads(stdout_buf.getvalue())
            self.assertEqual(summary["missing_slices_count"], 1)
            self.assertEqual(summary["missing_paths"], ["missing/does-not-exist.ts"])
            self.assertEqual(summary["resolved_shorthand_count"], 0)

            report_txt = (out_dir / "VIOLET_DUEL_REPORT.md").read_text(encoding="utf-8")
            self.assertIn("missing_slices_count=1", report_txt)
            self.assertIn("> [!WARNING]", report_txt)
            self.assertIn("missing/does-not-exist.ts", report_txt)

            receipt = json.loads((out_dir / "violet_duel_receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["missing_slices_count"], 1)
            self.assertEqual(receipt["hashes"]["missing_slices_count"], 1)
            self.assertEqual(receipt["missing_paths"], ["missing/does-not-exist.ts"])
            self.assertEqual(receipt["receipt_sha256"], mod.sha256_canonical(receipt["hashes"]))

    def test_10_hybrid_fast_fail_on_missing_slice_skips_llm_judge(self) -> None:
        mod = _load_duel_module()
        with tempfile.TemporaryDirectory(prefix="v417-fastfail-") as tmp:
            td = Path(tmp)
            repo = td / "repo"
            _make_git_repo(repo)
            adv = td / "adv.md"
            adv.write_text(
                "## Claims\n"
                "1. **C1:** Bug in `missing/nonexistent.ts:10-20` leaks secrets.\n",
                encoding="utf-8",
            )
            sentinel = td / "llm_called.txt"
            judge_cmd = (
                f"python3 -c 'from pathlib import Path; Path({str(sentinel)!r}).write_text(\"called\"); "
                "print(\"{\\\"overall_verdict\\\":\\\"SURVIVES\\\"}\")'"
            )
            out_dir = td / "out"
            stdout_buf = io.StringIO()
            with mock.patch("sys.stdout", stdout_buf):
                rc = mod.main(
                    [
                        "--advisory",
                        str(adv),
                        "--repo",
                        str(repo),
                        "--output-dir",
                        str(out_dir),
                        "--judge-mode",
                        "hybrid",
                        "--judge-cmd",
                        judge_cmd,
                        "--dry-run",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertFalse(sentinel.exists(), "Hybrid fast-fail must skip LLM judge on missing slices")
            summary = json.loads(stdout_buf.getvalue())
            self.assertTrue(summary["fast_fail_triggered"])
            self.assertIsNone(summary["llm_score"])
            self.assertLessEqual(summary["fused_score"], 0.35)
            self.assertEqual(summary["verdict"], "NEEDS_STRENGTHENING")

            receipt = json.loads((out_dir / "violet_duel_receipt.json").read_text(encoding="utf-8"))
            self.assertTrue(receipt["fast_fail_triggered"])
            self.assertEqual(receipt["receipt_sha256"], mod.sha256_canonical(receipt["hashes"]))

    def test_11_hybrid_score_fusion_and_disagreement_in_receipt(self) -> None:
        mod = _load_duel_module()
        with tempfile.TemporaryDirectory(prefix="v417-fusion-") as tmp:
            td = Path(tmp)
            repo = td / "repo"
            _make_git_repo(repo)
            adv = td / "adv.md"
            adv.write_text(
                "## Claims\n"
                "1. **C1:** `POST /change-password` at `src/routes.ts:9-14` calls `createSession`.\n",
                encoding="utf-8",
            )
            mock_json = td / "mock.json"
            mock_json.write_text(
                json.dumps(
                    {
                        "skeptic": {
                            "role": "skeptic",
                            "overall_assessment": "SURVIVES",
                            "summary": "Valid",
                            "claims": [
                                {
                                    "claim_id": "C1",
                                    "stance": "SURVIVED",
                                    "argument": "Confirmed at src/routes.ts:9-14",
                                    "evidence_refs": ["src/routes.ts:9-14"],
                                    "http_endpoints": ["POST /change-password"],
                                    "symbols": ["createSession"],
                                }
                            ],
                            "hardening_recommendations": [],
                        },
                        "red": {
                            "role": "red",
                            "overall_assessment": "SURVIVES",
                            "summary": "Valid",
                            "claims": [
                                {
                                    "claim_id": "C1",
                                    "stance": "SURVIVED",
                                    "argument": "Confirmed at src/routes.ts:9-14",
                                    "evidence_refs": ["src/routes.ts:9-14"],
                                    "http_endpoints": ["POST /change-password"],
                                    "symbols": ["createSession"],
                                }
                            ],
                            "hardening_recommendations": [],
                        },
                        "judge": {
                            "overall_verdict": "FALSIFIED",
                            "score": 0.1,
                            "claims": [
                                {
                                    "claim_id": "C1",
                                    "verdict": "FALSIFIED",
                                    "source_verification": "Semantic check: sessionMiddleware blocks unauthenticated callers",
                                }
                            ],
                            "hardening_recommendations": ["Verify auth middleware preconditions"],
                        },
                    }
                ),
                encoding="utf-8",
            )
            out_dir = td / "out"
            rc = mod.main(
                [
                    "--advisory",
                    str(adv),
                    "--repo",
                    str(repo),
                    "--output-dir",
                    str(out_dir),
                    "--offline-mock",
                    str(mock_json),
                    "--judge-mode",
                    "hybrid",
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)
            receipt = json.loads((out_dir / "violet_duel_receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["judge_mode"], "hybrid")
            self.assertEqual(receipt["static_score"], 1.0)
            self.assertEqual(receipt["llm_score"], 0.1)
            # 0.5*1.0 + 0.5*0.1 - 0.05*2 disagreements (overall + C1) = 0.45
            self.assertEqual(receipt["fused_score"], 0.45)
            self.assertEqual(receipt["disagreements_count"], 2)
            self.assertEqual(receipt["verdict"], "FALSIFIED")
            self.assertEqual(receipt["receipt_sha256"], mod.sha256_canonical(receipt["hashes"]))

            report_txt = (out_dir / "VIOLET_DUEL_REPORT.md").read_text(encoding="utf-8")
            self.assertIn("Static vs LLM Judge Disagreements", report_txt)
            self.assertIn("fused=0.45", report_txt)

    def test_12_llm_only_judge_mode(self) -> None:
        mod = _load_duel_module()
        with tempfile.TemporaryDirectory(prefix="v417-llm-") as tmp:
            td = Path(tmp)
            repo = td / "repo"
            _make_git_repo(repo)
            adv = td / "adv.md"
            adv.write_text(
                "## Claims\n"
                "1. **C1:** `POST /change-password` at `src/routes.ts:9-14` calls `createSession`.\n",
                encoding="utf-8",
            )
            judge_cmd = (
                "python3 -c 'import json,sys; json.load(sys.stdin); "
                "print(json.dumps({\"overall_verdict\":\"SURVIVES\",\"score\":0.92,"
                "\"claims\":[{\"claim_id\":\"C1\",\"verdict\":\"SURVIVED\"}],"
                "\"hardening_recommendations\":[\"From LLM judge\"]}))'"
            )
            out_dir = td / "out"
            rc = mod.main(
                [
                    "--advisory",
                    str(adv),
                    "--repo",
                    str(repo),
                    "--output-dir",
                    str(out_dir),
                    "--dry-run",
                    "--judge-mode",
                    "llm",
                    "--judge-cmd",
                    judge_cmd,
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)
            receipt = json.loads((out_dir / "violet_duel_receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["judge_mode"], "llm")
            self.assertIsNone(receipt["static_score"])
            self.assertEqual(receipt["llm_score"], 0.92)
            self.assertEqual(receipt["fused_score"], 0.92)
            self.assertEqual(receipt["verdict"], "SURVIVES")
            self.assertEqual(receipt["receipt_sha256"], mod.sha256_canonical(receipt["hashes"]))

    def test_13_citadel_policy_audit_markdown_and_yaml(self) -> None:
        mod = _load_duel_module()
        with tempfile.TemporaryDirectory(prefix="v417-citadel-") as tmp:
            td = Path(tmp)
            repo = td / "repo"
            _make_git_repo(repo)
            (repo / "hooks").mkdir(parents=True)
            (repo / "hooks" / "guard.py").write_text("def check_policy():\n    return True\n", encoding="utf-8")

            # 1. Markdown policy with contradiction, numeric conflict, ungrounded path/symbol, and enforcement gap
            bad_md = td / "AGENTS.md"
            bad_md.write_text(
                "# Bad Citadel Policy\n\n"
                "## Rules\n"
                "- NEVER use `legacy_eval` in tool calls; enforced by `hooks/guard.py` (`check_policy()`).\n"
                "- ALWAYS use `legacy_eval` in tool calls; enforced by `hooks/guard.py`.\n"
                "- Context limit MUST have ctx <= 80k (`hooks/guard.py`).\n"
                "- Context limit MUST have ctx >= 150k (`hooks/guard.py`).\n"
                "- MUST verify via `hooks/missing_hook.py` and `src/routes.ts` (`ghostSymbol()`).\n"
                "- NEVER write secrets to disk.\n",
                encoding="utf-8",
            )
            out_bad = td / "out_bad"
            rc_bad = mod.main(
                [
                    "--citadel-policy",
                    str(bad_md),
                    "--repo",
                    str(repo),
                    "--output-dir",
                    str(out_bad),
                    "--json",
                ]
            )
            self.assertEqual(rc_bad, 0)
            bad_rcpt = json.loads((out_bad / "citadel_audit_receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(bad_rcpt["schema"], "wm-citadel-audit-receipt/1.0")
            self.assertEqual(bad_rcpt["verdict"], "FALSIFIED")
            self.assertGreaterEqual(bad_rcpt["contradictions_count"], 2)
            self.assertGreaterEqual(bad_rcpt["ungrounded_claims_count"], 2)
            self.assertGreaterEqual(bad_rcpt["enforcement_gaps_count"], 1)
            self.assertEqual(bad_rcpt["receipt_sha256"], mod.sha256_canonical(bad_rcpt["hashes"]))
            self.assertTrue((out_bad / "CITADEL_AUDIT_REPORT.md").is_file())

            # 2. Clean Citadel YAML spec using `citadel-audit` subcommand + hybrid judge
            clean_yaml = td / "citadel.yaml"
            clean_yaml.write_text(
                "rules:\n"
                "  - id: R_GUARD_1\n"
                "    name: Enforce guard check\n"
                "    effect: enforce\n"
                "    target: [src/routes.ts]\n"
                "    description: MUST run `check_policy()` in `hooks/guard.py` before deploy.\n"
                "    hook: hooks/guard.py\n"
                "  - id: R_GUARD_2\n"
                "    name: Block dangerous eval\n"
                "    effect: deny\n"
                "    target: [unsafe_eval]\n"
                "    description: NEVER allow `unsafe_eval`.\n"
                "    enforced_by: hooks/guard.py\n",
                encoding="utf-8",
            )
            out_good = td / "out_good"
            judge_cmd = (
                "python3 -c 'import json,sys; json.load(sys.stdin); "
                "print(json.dumps({\"overall_verdict\":\"PASS\",\"score\":0.98,\"hardening_recommendations\":[]}))'"
            )
            rc_good = mod.main(
                [
                    "citadel-audit",
                    "--policy",
                    str(clean_yaml),
                    "--repo",
                    str(repo),
                    "--output-dir",
                    str(out_good),
                    "--judge-mode",
                    "hybrid",
                    "--judge-cmd",
                    judge_cmd,
                    "--json",
                ]
            )
            self.assertEqual(rc_good, 0)
            good_rcpt = json.loads((out_good / "citadel_audit_receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(good_rcpt["format"], "yaml")
            self.assertEqual(good_rcpt["verdict"], "PASS")
            self.assertEqual(good_rcpt["contradictions_count"], 0)
            self.assertEqual(good_rcpt["ungrounded_claims_count"], 0)
            self.assertEqual(good_rcpt["enforcement_gaps_count"], 0)
            self.assertEqual(good_rcpt["static_score"], 1.0)
            self.assertEqual(good_rcpt["llm_score"], 0.98)
            self.assertEqual(good_rcpt["fused_score"], 0.99)
            self.assertEqual(good_rcpt["receipt_sha256"], mod.sha256_canonical(good_rcpt["hashes"]))


if __name__ == "__main__":
    unittest.main()
