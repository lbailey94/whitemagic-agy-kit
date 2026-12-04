#!/usr/bin/env python3
"""wm-codemode — Typed Code Mode Runner over Packaged WhiteMagic Rust Binaries.

Single-call AST-sandboxed Python pipeline runner inspired by Indent Code Mode
(`bm/l=2.38`, 30-41%+ token reduction vs multi-turn JSON MCP loops).

Exposes typed read-only clients (`graph`, `squeeze`, `fleet`, `emit`) backed by
`wm-codegraph`, `wm-squeeze --safe`, and `wm-quota-router`.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

MAX_EMIT_BYTES = 8192
MAX_SUBPROC_OUTPUT_BYTES = 65536
MAX_CLIENT_CALLS = 32
MAX_LOOP_ITERS = 512

FORBIDDEN_NAMES = frozenset(
    {
        "__import__",
        "__builtins__",
        "__loader__",
        "__spec__",
        "__name__",
        "__package__",
        "__file__",
        "__doc__",
        "open",
        "exec",
        "eval",
        "compile",
        "getattr",
        "setattr",
        "delattr",
        "hasattr",
        "globals",
        "locals",
        "vars",
        "dir",
        "type",
        "object",
        "input",
        "breakpoint",
        "memoryview",
        "os",
        "sys",
        "subprocess",
        "shutil",
        "pathlib",
        "importlib",
        "builtins",
        "socket",
        "ctypes",
        "marshal",
        "pickle",
        "print",
    }
)

FORBIDDEN_METHODS = frozenset(
    {
        "format",
        "format_map",
    }
)

ALLOWED_AST_NODES = (
    ast.Module,
    ast.Expr,
    ast.Assign,
    ast.AugAssign,
    ast.AnnAssign,
    ast.For,
    ast.If,
    ast.Break,
    ast.Continue,
    ast.Pass,
    ast.BinOp,
    ast.UnaryOp,
    ast.BoolOp,
    ast.Compare,
    ast.IfExp,
    ast.Call,
    ast.Attribute,
    ast.Subscript,
    ast.Slice,
    ast.Name,
    ast.Constant,
    ast.List,
    ast.Tuple,
    ast.Dict,
    ast.Set,
    ast.JoinedStr,
    ast.FormattedValue,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
    ast.comprehension,
    ast.keyword,
    # Operators
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.Pow,
    ast.BitAnd,
    ast.BitOr,
    ast.BitXor,
    ast.LShift,
    ast.RShift,
    ast.And,
    ast.Or,
    ast.Not,
    ast.Invert,
    ast.UAdd,
    ast.USub,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.Is,
    ast.IsNot,
    ast.In,
    ast.NotIn,
    # Contexts
    ast.Load,
    ast.Store,
)

DESTRUCTIVE_SHELL_BINS = frozenset(
    {
        "rm",
        "rmdir",
        "shred",
        "unlink",
        "dd",
        "mkfs",
        "fdisk",
        "parted",
        "chmod",
        "chown",
        "chgrp",
        "mv",
        "cp",
        "ln",
        "install",
        "truncate",
        "tee",
        "kill",
        "pkill",
        "killall",
        "shutdown",
        "reboot",
        "halt",
        "poweroff",
        "curl",
        "wget",
        "nc",
        "ncat",
        "netcat",
        "ssh",
        "scp",
        "rsync",
        "sudo",
        "su",
        "doas",
        "bash",
        "sh",
        "zsh",
        "dash",
        "fish",
        "perl",
        "ruby",
        "node",
        "php",
        "awk",
        "sed",
    }
)

SHELL_META_RE = re.compile(r"[;&|`$><\n\r]")


class CodeModeSecurityError(ValueError):
    """Raised when a Code Mode script violates the AST or command sandbox."""


def _est_tokens(text: str) -> float:
    return round(len(text.encode("utf-8")) / 4.0, 2)


def _resolve_bin(env_key: str, name: str) -> str:
    explicit = os.environ.get(env_key, "").strip()
    if explicit:
        return explicit
    found = shutil.which(name)
    if found:
        return found
    local_bin = Path.home() / ".local" / "bin" / name
    if local_bin.is_file():
        return str(local_bin)
    return name


def validate_ast(source: str) -> ast.Module:
    """Strictly validate Code Mode Python source against a read-only AST allowlist."""
    if not isinstance(source, str) or not source.strip():
        raise CodeModeSecurityError("Empty Code Mode script")
    if len(source.encode("utf-8")) > 32_768:
        raise CodeModeSecurityError("Script exceeds 32 KB limit")

    try:
        tree = ast.parse(source, mode="exec")
    except SyntaxError as exc:
        raise CodeModeSecurityError(f"SyntaxError: {exc}") from exc

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            raise CodeModeSecurityError("SecurityError: import statements are forbidden")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            raise CodeModeSecurityError(f"SecurityError: {type(node).__name__} definitions are forbidden")
        if isinstance(node, (ast.While, ast.AsyncFor, ast.With, ast.AsyncWith, ast.Try)):
            raise CodeModeSecurityError(f"SecurityError: {type(node).__name__} control flow is forbidden")
        if isinstance(node, (ast.Delete, ast.Global, ast.Nonlocal, ast.Raise, ast.Yield, ast.YieldFrom, ast.Await)):
            raise CodeModeSecurityError(f"SecurityError: {type(node).__name__} is forbidden")

        if not isinstance(node, ALLOWED_AST_NODES):
            raise CodeModeSecurityError(f"SecurityError: disallowed AST node {type(node).__name__}")

        if isinstance(node, ast.Name):
            if node.id.startswith("_") or node.id in FORBIDDEN_NAMES:
                raise CodeModeSecurityError(f"SecurityError: forbidden identifier '{node.id}'")

        if isinstance(node, ast.Attribute):
            if node.attr.startswith("_") or node.attr in FORBIDDEN_METHODS:
                raise CodeModeSecurityError(f"SecurityError: forbidden attribute '{node.attr}'")

        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                allowed_direct = {
                    "emit",
                    "len",
                    "min",
                    "max",
                    "sum",
                    "sorted",
                    "enumerate",
                    "zip",
                    "range",
                    "list",
                    "dict",
                    "set",
                    "tuple",
                    "str",
                    "int",
                    "float",
                    "bool",
                    "any",
                    "all",
                    "round",
                    "abs",
                }
                if node.func.id not in allowed_direct:
                    raise CodeModeSecurityError(f"SecurityError: forbidden function call '{node.func.id}'")
            elif isinstance(node.func, ast.Attribute):
                if node.func.attr.startswith("_") or node.func.attr in FORBIDDEN_METHODS:
                    raise CodeModeSecurityError(f"SecurityError: forbidden method '{node.func.attr}'")
            else:
                raise CodeModeSecurityError("SecurityError: indirect/dynamic calls are forbidden")

    return tree


def _bounded_range(*args: int) -> range:
    r = range(*args)
    if len(r) > MAX_LOOP_ITERS:
        raise CodeModeSecurityError(f"SecurityError: range length {len(r)} exceeds cap {MAX_LOOP_ITERS}")
    return r


def _bounded_iter(iterable: Any) -> list[Any]:
    out: list[Any] = []
    for item in iterable:
        out.append(item)
        if len(out) > MAX_LOOP_ITERS:
            raise CodeModeSecurityError(f"SecurityError: loop iteration exceeds cap {MAX_LOOP_ITERS}")
    return out


class _CallBudget:
    def __init__(self, limit: int = MAX_CLIENT_CALLS) -> None:
        self.limit = limit
        self.count = 0

    def take(self) -> None:
        self.count += 1
        if self.count > self.limit:
            raise CodeModeSecurityError(f"SecurityError: exceeded max client call budget ({self.limit})")


class GraphClient:
    """Typed client over the `wm-codegraph` Rust binary."""

    def __init__(
        self,
        default_root: str = ".",
        budget: _CallBudget | None = None,
        timeout_s: float = 15.0,
    ) -> None:
        self._default_root = str(Path(default_root).resolve())
        self._bin = _resolve_bin("WM_CODEGRAPH_BIN", "wm-codegraph")
        self._budget = budget or _CallBudget()
        self._timeout_s = timeout_s

    def _resolve_root(self, root: str | None) -> str:
        if not root or root == ".":
            return self._default_root
        p = Path(root)
        if not p.is_absolute():
            p = Path(self._default_root) / p
        return str(p.resolve())

    def _run(self, mode: str, target: str = "", root: str | None = None, depth: int | None = None) -> str:
        self._budget.take()
        resolved_root = self._resolve_root(root)
        cmd = [self._bin, mode]
        if target:
            cmd.append(str(target))
        cmd.extend(["--root", resolved_root])
        if depth is not None:
            cmd.extend(["--depth", str(max(1, min(3, int(depth))))])
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=self._timeout_s,
            check=False,
        )
        out = proc.stdout or proc.stderr or ""
        if len(out.encode("utf-8")) > MAX_SUBPROC_OUTPUT_BYTES:
            out = out.encode("utf-8")[:MAX_SUBPROC_OUTPUT_BYTES].decode("utf-8", errors="ignore")
        return out.strip()

    def overview(self, root: str = ".") -> dict[str, Any]:
        raw = self._run("overview", root=root)
        lines = raw.splitlines()
        files_count = 0
        lines_count = 0
        syms_count = 0
        if lines:
            m = re.search(r"(\d+)\s+files\s*\|\s*(\d+)\s+lines\s*\|\s*(\d+)\s+symbols", lines[0])
            if m:
                files_count, lines_count, syms_count = int(m.group(1)), int(m.group(2)), int(m.group(3))
        top_files: list[dict[str, Any]] = []
        for ln in lines:
            m_f = re.match(r"^- `([^`]+)` \((\d+)L,\s*(\d+) syms\):\s*(.*)$", ln.strip())
            if m_f:
                top_files.append(
                    {
                        "file": m_f.group(1),
                        "lines": int(m_f.group(2)),
                        "symbols": int(m_f.group(3)),
                        "preview": m_f.group(4)[:120],
                    }
                )
        return {
            "mode": "overview",
            "files": files_count,
            "lines": lines_count,
            "symbols": syms_count,
            "top_files": top_files[:10],
            "raw_bytes": len(raw.encode("utf-8")),
            "text": "\n".join(lines[:15]),
        }

    def defs(self, target: str, root: str = ".") -> dict[str, Any]:
        raw = self._run("defs", target=target, root=root)
        matches: list[dict[str, Any]] = []
        for ln in raw.splitlines():
            m = re.match(r"^- \[([^\]]+)\] `([^`]+)` @ `([^:]+):L(\d+)-L(\d+)` :: `(.*)`$", ln.strip())
            if m:
                matches.append(
                    {
                        "kind": m.group(1),
                        "symbol": m.group(2),
                        "file": m.group(3),
                        "start_line": int(m.group(4)),
                        "end_line": int(m.group(5)),
                        "sig": m.group(6)[:140],
                    }
                )
        return {
            "mode": "defs",
            "target": target,
            "count": len(matches),
            "matches": matches[:20],
            "raw_bytes": len(raw.encode("utf-8")),
            "text": "\n".join(raw.splitlines()[:20]),
        }

    def callers(self, target: str, root: str = ".", depth: int = 2) -> dict[str, Any]:
        raw = self._run("callers", target=target, root=root, depth=depth)
        items: list[dict[str, Any]] = []
        for ln in raw.splitlines():
            m = re.match(r"^\[d(\d+)\]\s+`([^`]+)`\s+\(([^:]+):L(\d+)-L(\d+)\)\s*->\s*`([^`]+)`$", ln.strip())
            if m:
                items.append(
                    {
                        "depth": int(m.group(1)),
                        "caller": m.group(2),
                        "file": m.group(3),
                        "start_line": int(m.group(4)),
                        "end_line": int(m.group(5)),
                        "callee": m.group(6),
                    }
                )
        m_cnt = re.search(r"## Callers \((\d+)\):", raw)
        total = int(m_cnt.group(1)) if m_cnt else len(items)
        return {
            "mode": "callers",
            "target": target,
            "depth": depth,
            "count": total,
            "callers": items[:20],
            "raw_bytes": len(raw.encode("utf-8")),
            "text": "\n".join(raw.splitlines()[:20]),
        }

    def callees(self, target: str, root: str = ".") -> dict[str, Any]:
        raw = self._run("callees", target=target, root=root)
        items: list[str] = []
        for ln in raw.splitlines():
            s = ln.strip()
            if s.startswith("- ") or s.startswith("-> "):
                items.append(s[2:].strip())
        return {
            "mode": "callees",
            "target": target,
            "count": len(items),
            "callees": items[:20],
            "raw_bytes": len(raw.encode("utf-8")),
            "text": "\n".join(raw.splitlines()[:20]),
        }

    def impact(self, target: str, root: str = ".") -> dict[str, Any]:
        raw = self._run("impact", target=target, root=root)
        impacted_files: list[dict[str, str]] = []
        for ln in raw.splitlines():
            m = re.match(r"^- `([^`]+)`:\s*(.*)$", ln.strip())
            if m:
                impacted_files.append({"file": m.group(1), "symbols": m.group(2)[:160]})
        m_hdr = re.search(r"(\d+) target symbols,\s*(\d+) impacted files", raw)
        return {
            "mode": "impact",
            "target": target,
            "target_symbols": int(m_hdr.group(1)) if m_hdr else 0,
            "impacted_file_count": int(m_hdr.group(2)) if m_hdr else len(impacted_files),
            "impacted_files": impacted_files[:20],
            "raw_bytes": len(raw.encode("utf-8")),
            "text": "\n".join(raw.splitlines()[:20]),
        }

    def skeleton(self, target: str, root: str = ".") -> dict[str, Any]:
        raw = self._run("skeleton", target=target, root=root)
        lines = raw.splitlines()
        symbols: list[str] = [ln.strip() for ln in lines if ln.strip().startswith("L")]
        return {
            "mode": "skeleton",
            "target": target,
            "symbol_count": len(symbols),
            "symbols": symbols[:25],
            "raw_bytes": len(raw.encode("utf-8")),
            "text": "\n".join(lines[:25]),
        }


class SqueezeClient:
    """Typed read-only command runner over `wm-squeeze --safe`."""

    def __init__(
        self,
        default_cwd: str = ".",
        budget: _CallBudget | None = None,
        timeout_s: float = 20.0,
    ) -> None:
        self._default_cwd = str(Path(default_cwd).resolve())
        self._bin = _resolve_bin("WM_SQUEEZE_BIN", "wm-squeeze")
        self._budget = budget or _CallBudget()
        self._timeout_s = timeout_s

    def _resolve_cwd(self, cwd: str | None) -> str:
        if not cwd or cwd == ".":
            return self._default_cwd
        p = Path(cwd)
        if not p.is_absolute():
            p = Path(self._default_cwd) / p
        return str(p.resolve())

    @staticmethod
    def _validate_cmd(cmd: str | list[str]) -> list[str]:
        if isinstance(cmd, str):
            if SHELL_META_RE.search(cmd):
                raise CodeModeSecurityError("SecurityError: shell metacharacters are forbidden in squeeze.check")
            try:
                argv = shlex.split(cmd)
            except ValueError as exc:
                raise CodeModeSecurityError(f"Invalid command syntax: {exc}") from exc
        elif isinstance(cmd, (list, tuple)):
            argv = [str(x) for x in cmd]
        else:
            raise CodeModeSecurityError("squeeze.check cmd must be a str or list[str]")

        if not argv:
            raise CodeModeSecurityError("Empty command in squeeze.check")

        base = Path(argv[0]).name.lower()
        if base in DESTRUCTIVE_SHELL_BINS:
            raise CodeModeSecurityError(f"SecurityError: destructive or shell binary '{base}' is denied")

        lower_args = [a.lower() for a in argv[1:]]
        if base == "git" and any(a in {"push", "commit", "reset", "checkout", "clean", "merge", "rebase", "rm", "mv"} for a in lower_args):
            raise CodeModeSecurityError(f"SecurityError: mutating git subcommand denied: {argv}")
        if base == "find" and any(a in {"-delete", "-exec", "-execdir", "-ok", "-okdir"} for a in lower_args):
            raise CodeModeSecurityError(f"SecurityError: mutating find flag denied: {argv}")
        return argv

    def check(self, cmd: str | list[str], cwd: str = ".") -> dict[str, Any]:
        self._budget.take()
        argv = self._validate_cmd(cmd)
        resolved_cwd = self._resolve_cwd(cwd)
        full_cmd = [self._bin, "--safe", "--cwd", resolved_cwd, "--max-bytes", "4096", "--", *argv]
        proc = subprocess.run(
            full_cmd,
            capture_output=True,
            text=True,
            timeout=self._timeout_s,
            check=False,
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        if proc.returncode != 0 and "refused:" in err:
            raise CodeModeSecurityError(f"wm-squeeze refused command: {err}")
        return {
            "ok": proc.returncode == 0,
            "rc": proc.returncode,
            "cmd": argv,
            "output": out[:3072],
            "stderr": err[:512],
        }


class FleetClient:
    """Typed quota/model routing client over `wm-quota-router`."""

    def __init__(self, budget: _CallBudget | None = None, timeout_s: float = 10.0) -> None:
        self._bin = _resolve_bin("WM_QUOTA_ROUTER_BIN", "wm-quota-router")
        self._budget = budget or _CallBudget()
        self._timeout_s = timeout_s

    def route(self, kind: str = "worker", ctx_tok: int = 0) -> dict[str, Any]:
        self._budget.take()
        cmd = [
            self._bin,
            "route",
            "--kind",
            str(kind),
            "--ctx-tok",
            str(max(0, int(ctx_tok))),
            "--json",
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=self._timeout_s,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            try:
                data = json.loads(proc.stdout)
                return {
                    "ok": bool(data.get("ok", True)),
                    "tier": data.get("tier"),
                    "task_kind": data.get("task_kind", kind),
                    "backend": data.get("backend"),
                    "model": data.get("model"),
                    "ctx_tok": data.get("ctx_tok", ctx_tok),
                    "must_rollover": bool(data.get("must_rollover", False)),
                    "arbitrage_shifted": bool(data.get("arbitrage_shifted", False)),
                    "reason": data.get("reason"),
                    "raw_bytes": len(proc.stdout.encode("utf-8")),
                }
            except json.JSONDecodeError:
                pass
        return {
            "ok": False,
            "task_kind": kind,
            "ctx_tok": ctx_tok,
            "error": (proc.stderr or proc.stdout or "wm-quota-router failed")[:300],
        }


class _EmitCollector:
    """Bounded structured collector (`<= 8 KB` serialized JSON)."""

    def __init__(self, max_bytes: int = MAX_EMIT_BYTES) -> None:
        self.max_bytes = max_bytes
        self.data: dict[str, Any] = {}
        self.truncated = False

    @staticmethod
    def _compact_value(val: Any) -> Any:
        if isinstance(val, str) and len(val.encode("utf-8")) > 1024:
            return val.encode("utf-8")[:1024].decode("utf-8", errors="ignore") + "...[truncated]"
        if isinstance(val, dict):
            return {str(k): _EmitCollector._compact_value(v) for k, v in list(val.items())[:24]}
        if isinstance(val, list):
            return [_EmitCollector._compact_value(x) for x in val[:24]]
        return val

    def emit(self, key: str, value: Any) -> None:
        if not isinstance(key, str) or not key.strip():
            raise CodeModeSecurityError("emit key must be a non-empty string")
        k = key.strip()[:64]
        candidate = dict(self.data)
        candidate[k] = self._compact_value(value)
        encoded = json.dumps(candidate, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if len(encoded) <= self.max_bytes:
            self.data = candidate
            return

        # Enforce strict <= self.max_bytes even when setting truncated marker
        self.truncated = True
        trunc_cand = dict(self.data)
        trunc_cand["_truncated"] = True
        base_len = len(json.dumps(trunc_cand, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        if base_len > self.max_bytes:
            return
        slim = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
        lo, hi = 0, min(len(slim), max(0, self.max_bytes - base_len))
        best: dict[str, Any] | None = None
        while lo <= hi:
            mid = (lo + hi) // 2
            probe = dict(self.data)
            probe[k] = slim[:mid] + "...[8KB_cap]"
            probe["_truncated"] = True
            if len(json.dumps(probe, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) <= self.max_bytes:
                best = probe
                lo = mid + 1
            else:
                hi = mid - 1
        if best is not None and lo > 16:
            self.data = best
        else:
            self.data = trunc_cand


class _LoopGuardVisitor(ast.NodeTransformer):
    """Instrument `ast.For` iterables with `_iter_guard(...)` to enforce bounded loops."""

    def visit_For(self, node: ast.For) -> ast.AST:
        self.generic_visit(node)
        node.iter = ast.Call(
            func=ast.Name(id="_iter_guard", ctx=ast.Load()),
            args=[node.iter],
            keywords=[],
        )
        return ast.fix_missing_locations(node)


def run_codemode(
    script: str,
    root: str = ".",
    max_emit_bytes: int = MAX_EMIT_BYTES,
) -> dict[str, Any]:
    """Validate, sandbox-execute a typed Code Mode script, and return bounded JSON."""
    t0 = time.perf_counter()
    tree = validate_ast(script)
    guarded_tree = _LoopGuardVisitor().visit(tree)
    ast.fix_missing_locations(guarded_tree)
    code_obj = compile(guarded_tree, "<wm-codemode>", "exec")

    budget = _CallBudget(MAX_CLIENT_CALLS)
    graph = GraphClient(default_root=root, budget=budget)
    squeeze = SqueezeClient(default_cwd=root, budget=budget)
    fleet = FleetClient(budget=budget)
    collector = _EmitCollector(max_bytes=max_emit_bytes)

    safe_builtins = {
        "len": len,
        "min": min,
        "max": max,
        "sum": sum,
        "sorted": sorted,
        "enumerate": enumerate,
        "zip": zip,
        "range": _bounded_range,
        "list": list,
        "dict": dict,
        "set": set,
        "tuple": tuple,
        "str": str,
        "int": int,
        "float": float,
        "bool": bool,
        "any": any,
        "all": all,
        "round": round,
        "abs": abs,
    }
    env: dict[str, Any] = {
        "__builtins__": safe_builtins,
        "_iter_guard": _bounded_iter,
        "graph": graph,
        "squeeze": squeeze,
        "fleet": fleet,
        "emit": collector.emit,
    }

    exec(code_obj, env, env)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    emitted_json = json.dumps(collector.data, separators=(",", ":"), ensure_ascii=False)
    return {
        "ok": True,
        "root": str(Path(root).resolve()),
        "emitted": collector.data,
        "truncated": collector.truncated,
        "stats": {
            "client_calls": budget.count,
            "elapsed_ms": elapsed_ms,
            "script_bytes": len(script.encode("utf-8")),
            "script_tokens": _est_tokens(script),
            "output_bytes": len(emitted_json.encode("utf-8")),
            "output_tokens": _est_tokens(emitted_json),
        },
    }


def run_benchmark(root: str = ".", target: str = "home_dir") -> dict[str, Any]:
    """Run real Token-Burn & Latency A/B Benchmark: 5-step MCP JSON loop vs 1-call wm-codemode."""
    resolved_root = str(Path(root).resolve())
    codegraph_bin = _resolve_bin("WM_CODEGRAPH_BIN", "wm-codegraph")
    router_bin = _resolve_bin("WM_QUOTA_ROUTER_BIN", "wm-quota-router")

    # 1. Baseline: 5-step multi-turn MCP JSON tool-call loop
    # Measure actual MCP schema overhead from `wm-codegraph --mcp` + quota_route schema
    t_mcp0 = time.perf_counter()
    mcp_init_and_list = "\n".join(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
        ]
    ) + "\n"
    p_list = subprocess.run(
        [codegraph_bin, "--mcp"],
        input=mcp_init_and_list,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    tools_list_resp = p_list.stdout.splitlines()[-1] if p_list.stdout.splitlines() else "{}"
    fleet_tool_schema = json.dumps(
        {
            "name": "quota_route",
            "description": "Select optimal fleet model route based on pool quota telemetry and context tokens.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["tier0", "merge", "worker", "audit", "coordinator"]},
                    "ctx_tok": {"type": "integer"},
                },
                "required": ["kind"],
            },
        },
        separators=(",", ":"),
    )

    # Execute the 4 code_graph MCP JSON-RPC calls over stdio + 1 quota_route CLI/JSON call
    mcp_calls = [
        {"mode": "overview", "root": resolved_root},
        {"mode": "defs", "target": target, "root": resolved_root},
        {"mode": "callers", "target": target, "root": resolved_root, "depth": 2},
        {"mode": "impact", "target": target, "root": resolved_root},
    ]
    mcp_requests_bytes = 0
    mcp_responses_bytes = 0
    for idx, call_args in enumerate(mcp_calls, start=10):
        req = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": idx,
                "method": "tools/call",
                "params": {"name": "code_graph", "arguments": call_args},
            },
            separators=(",", ":"),
        )
        mcp_requests_bytes += len(req.encode("utf-8"))
        p_call = subprocess.run(
            [codegraph_bin, "--mcp"],
            input=req + "\n",
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        resp_line = p_call.stdout.strip()
        mcp_responses_bytes += len(resp_line.encode("utf-8"))

    # Step 5: quota_route tool call + response
    route_req = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 14,
            "method": "tools/call",
            "params": {"name": "quota_route", "arguments": {"kind": "worker", "ctx_tok": 12000}},
        },
        separators=(",", ":"),
    )
    mcp_requests_bytes += len(route_req.encode("utf-8"))
    p_rt = subprocess.run(
        [router_bin, "route", "--kind", "worker", "--ctx-tok", "12000", "--json"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    route_resp = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 14,
            "result": {"content": [{"type": "text", "text": p_rt.stdout.strip()}], "isError": False},
        },
        separators=(",", ":"),
    )
    mcp_responses_bytes += len(route_resp.encode("utf-8"))
    mcp_wall_ms = round((time.perf_counter() - t_mcp0) * 1000.0, 2)

    mcp_schema_bytes = len(tools_list_resp.encode("utf-8")) + len(fleet_tool_schema.encode("utf-8"))
    mcp_total_bytes = mcp_schema_bytes + mcp_requests_bytes + mcp_responses_bytes
    mcp_total_tokens = round(mcp_total_bytes / 4.0, 2)

    # 2. Candidate: Single-call Typed Code Mode pipeline doing exact same 5-step pipeline
    cm_script = (
        f"ov = graph.overview()\n"
        f"df = graph.defs({target!r})\n"
        f"cl = graph.callers({target!r}, depth=2)\n"
        f"im = graph.impact({target!r})\n"
        f"rt = fleet.route('worker', 12000)\n"
        f"emit('summary', {{\n"
        f"    'files': ov['files'],\n"
        f"    'symbols': ov['symbols'],\n"
        f"    'defs': df['count'],\n"
        f"    'def_files': [m['file'] for m in df['matches'][:5]],\n"
        f"    'callers': cl['count'],\n"
        f"    'impacted_files': [f['file'] for f in im['impacted_files'][:10]],\n"
        f"    'route_model': rt.get('model'),\n"
        f"    'must_rollover': rt.get('must_rollover'),\n"
        f"}})\n"
    )
    # Single compact codemode tool schema overhead
    codemode_schema = json.dumps(
        {
            "name": "wm_codemode",
            "description": "Execute read-only typed Python over graph/squeeze/fleet/emit in one call.",
            "inputSchema": {
                "type": "object",
                "properties": {"script": {"type": "string"}},
                "required": ["script"],
            },
        },
        separators=(",", ":"),
    )
    cm_res = run_codemode(cm_script, root=resolved_root)
    cm_wall_ms = cm_res["stats"]["elapsed_ms"]
    cm_schema_bytes = len(codemode_schema.encode("utf-8"))
    cm_req_bytes = cm_res["stats"]["script_bytes"]
    cm_resp_bytes = cm_res["stats"]["output_bytes"]
    cm_total_bytes = cm_schema_bytes + cm_req_bytes + cm_resp_bytes
    cm_total_tokens = round(cm_total_bytes / 4.0, 2)

    token_reduction_pct = round(100.0 * (mcp_total_tokens - cm_total_tokens) / max(1.0, mcp_total_tokens), 2)
    speedup_x = round(mcp_wall_ms / max(0.01, cm_wall_ms), 2)

    return {
        "benchmark": "typed_codemode_vs_mcp_multiturn",
        "root": resolved_root,
        "target_symbol": target,
        "steps": ["overview", "defs", "callers", "impact", "fleet.route"],
        "mcp_multiturn": {
            "turns": 5,
            "schema_bytes": mcp_schema_bytes,
            "request_bytes": mcp_requests_bytes,
            "response_bytes": mcp_responses_bytes,
            "total_bytes": mcp_total_bytes,
            "total_tokens": mcp_total_tokens,
            "wall_ms": mcp_wall_ms,
        },
        "wm_codemode": {
            "turns": 1,
            "schema_bytes": cm_schema_bytes,
            "request_bytes": cm_req_bytes,
            "response_bytes": cm_resp_bytes,
            "total_bytes": cm_total_bytes,
            "total_tokens": cm_total_tokens,
            "wall_ms": cm_wall_ms,
            "emitted": cm_res["emitted"],
        },
        "token_reduction_pct": token_reduction_pct,
        "tokens_saved": round(mcp_total_tokens - cm_total_tokens, 2),
        "latency_speedup_x": speedup_x,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="wm-codemode", description="Typed Code Mode runner over WhiteMagic Rust binaries")
    ap.add_argument("--script", default=None, help="Inline typed Python pipeline script")
    ap.add_argument("--file", default=None, help="Path to Python pipeline script file")
    ap.add_argument("--root", default=".", help="Repository root directory")
    ap.add_argument("--json", action="store_true", help="Emit structured JSON envelope")
    ap.add_argument("--bench", action="store_true", help="Run 5-step MCP vs Code Mode A/B benchmark")
    ap.add_argument("--bench-target", default="home_dir", help="Target symbol for --bench")
    args = ap.parse_args(argv)

    if args.bench:
        rep = run_benchmark(root=args.root, target=args.bench_target)
        print(json.dumps(rep, indent=2))
        return 0

    script = args.script
    if args.file:
        script = Path(args.file).read_text(encoding="utf-8")
    if not script:
        ap.error("Provide --script, --file, or --bench")

    try:
        res = run_codemode(script=script, root=args.root)
    except CodeModeSecurityError as exc:
        err_payload = {"ok": False, "error": str(exc), "kind": "security_violation"}
        print(json.dumps(err_payload, indent=2) if args.json else f"BLOCKED: {exc}", file=sys.stderr if not args.json else sys.stdout)
        return 2
    except Exception as exc:
        err_payload = {"ok": False, "error": str(exc), "kind": "runtime_error"}
        print(json.dumps(err_payload, indent=2) if args.json else f"ERROR: {exc}", file=sys.stderr if not args.json else sys.stdout)
        return 1

    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(json.dumps(res["emitted"], indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
