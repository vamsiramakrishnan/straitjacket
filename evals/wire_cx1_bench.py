"""Reproducible benchmark for the CX1/1 lossless compact wire format.

Compares UTF-8 byte size and estimated token counts of ``CX1/1`` against both:
- pretty JSON (``indent=2, sort_keys=True``)
- compact JSON (``separators=(",", ":"), sort_keys=True``)

across realistic structured ``ctx`` payloads, asserting exact lossless
round-trip fidelity (value AND strict Python type equality for ``bool``,
``int``, ``float``, ``str``, ``None``, ``list``, ``dict``) on every payload.

Usage:
    python3 -m evals.wire_cx1_bench
    python3 -m evals.wire_cx1_bench --json
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

try:
    from ctx.wire import WIRE_VERSION, decode_cx1, encode_cx1, format_structured
except ModuleNotFoundError:
    _SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
    if _SRC_DIR not in sys.path:
        sys.path.insert(0, _SRC_DIR)
    from ctx.wire import WIRE_VERSION, decode_cx1, encode_cx1, format_structured


def strict_equal(left: Any, right: Any) -> bool:
    """Deep equality requiring exact runtime types (e.g. ``True != 1``, ``1 != 1.0``)."""
    if type(left) is not type(right):
        return False
    if isinstance(left, float):
        if left != right:
            return False
        # Preserve negative-zero sign as well.
        return math.copysign(1.0, left) == math.copysign(1.0, right)
    if isinstance(left, list):
        return len(left) == len(right) and all(
            strict_equal(a, b) for a, b in zip(left, right)
        )
    if isinstance(left, dict):
        if left.keys() != right.keys():
            return False
        return all(strict_equal(left[k], right[k]) for k in left)
    return left == right


def _get_token_estimator():
    """Return ``(fn, label)`` using tiktoken when available, else char/4 heuristic."""
    try:
        import tiktoken  # type: ignore[import-not-found]

        enc = tiktoken.get_encoding("cl100k_base")
        return (lambda text: len(enc.encode(text)), "tiktoken:cl100k_base")
    except (ImportError, KeyError, RuntimeError, ValueError):
        return (
            lambda text: (math.ceil(len(text) / 4) if text else 0),
            "char/4-heuristic (len(text)/4 rounded up; tiktoken not installed)",
        )


def estimate_tokens(text: str) -> tuple[int, str]:
    """Return ``(estimated_tokens, estimator_description)`` for ``text``."""
    fn, label = _get_token_estimator()
    return fn(text), label


@dataclass(frozen=True)
class PayloadSpec:
    name: str
    tabular: bool
    payload: Any


@dataclass(frozen=True)
class PayloadMetric:
    name: str
    tabular: bool
    pretty_bytes: int
    compact_bytes: int
    cx1_bytes: int
    pretty_tokens: int
    compact_tokens: int
    cx1_tokens: int
    byte_savings_vs_pretty_pct: float
    byte_savings_vs_compact_pct: float
    token_savings_vs_pretty_pct: float
    token_savings_vs_compact_pct: float
    roundtrip_ok: bool


@dataclass(frozen=True)
class AggregateSummary:
    sample_count: int
    total_pretty_bytes: int
    total_compact_bytes: int
    total_cx1_bytes: int
    total_pretty_tokens: int
    total_compact_tokens: int
    total_cx1_tokens: int
    total_byte_savings_vs_pretty_pct: float
    total_byte_savings_vs_compact_pct: float
    mean_byte_savings_vs_pretty_pct: float
    min_byte_savings_vs_pretty_pct: float
    max_byte_savings_vs_pretty_pct: float
    mean_byte_savings_vs_compact_pct: float
    min_byte_savings_vs_compact_pct: float
    max_byte_savings_vs_compact_pct: float
    mean_token_savings_vs_pretty_pct: float
    mean_token_savings_vs_compact_pct: float


@dataclass(frozen=True)
class BenchmarkReport:
    wire_version: str
    token_estimator: str
    metrics: list[PayloadMetric]
    overall: AggregateSummary
    tabular_only: AggregateSummary


def _pct_savings(baseline: int, candidate: int) -> float:
    if baseline <= 0:
        return 0.0
    return round(((baseline - candidate) / baseline) * 100.0, 2)


def _summarize(metrics: list[PayloadMetric]) -> AggregateSummary:
    total_pretty_b = sum(m.pretty_bytes for m in metrics)
    total_compact_b = sum(m.compact_bytes for m in metrics)
    total_cx1_b = sum(m.cx1_bytes for m in metrics)
    total_pretty_t = sum(m.pretty_tokens for m in metrics)
    total_compact_t = sum(m.compact_tokens for m in metrics)
    total_cx1_t = sum(m.cx1_tokens for m in metrics)

    pretty_pcts = [m.byte_savings_vs_pretty_pct for m in metrics]
    compact_pcts = [m.byte_savings_vs_compact_pct for m in metrics]
    tok_pretty_pcts = [m.token_savings_vs_pretty_pct for m in metrics]
    tok_compact_pcts = [m.token_savings_vs_compact_pct for m in metrics]

    return AggregateSummary(
        sample_count=len(metrics),
        total_pretty_bytes=total_pretty_b,
        total_compact_bytes=total_compact_b,
        total_cx1_bytes=total_cx1_b,
        total_pretty_tokens=total_pretty_t,
        total_compact_tokens=total_compact_t,
        total_cx1_tokens=total_cx1_t,
        total_byte_savings_vs_pretty_pct=_pct_savings(total_pretty_b, total_cx1_b),
        total_byte_savings_vs_compact_pct=_pct_savings(total_compact_b, total_cx1_b),
        mean_byte_savings_vs_pretty_pct=round(statistics.mean(pretty_pcts), 2),
        min_byte_savings_vs_pretty_pct=round(min(pretty_pcts), 2),
        max_byte_savings_vs_pretty_pct=round(max(pretty_pcts), 2),
        mean_byte_savings_vs_compact_pct=round(statistics.mean(compact_pcts), 2),
        min_byte_savings_vs_compact_pct=round(min(compact_pcts), 2),
        max_byte_savings_vs_compact_pct=round(max(compact_pcts), 2),
        mean_token_savings_vs_pretty_pct=round(statistics.mean(tok_pretty_pcts), 2),
        mean_token_savings_vs_compact_pct=round(statistics.mean(tok_compact_pcts), 2),
    )


def build_payloads() -> list[PayloadSpec]:
    """Return realistic representative structured ``ctx`` payloads."""
    gain_report = {
        "schema": "ctx.gain/v1",
        "workspace_id": "ws_d3e5ae4f40e31654",
        "model": None,
        "rate_per_mtok_in": 3.0,
        "events": 142,
        "raw_bytes": 94128400,
        "emitted_bytes": 218640,
        "compression_ratio": 430.52,
        "est_tokens_saved": 23477440,
        "est_spend_avoided_usd": 70.4323,
        "by_verb": {
            "get": {
                "compression_ratio": 80.13,
                "emitted_bytes": 10291,
                "events": 14,
                "raw_bytes": 824585,
            },
            "pack": {
                "compression_ratio": 42.6,
                "emitted_bytes": 18420,
                "events": 9,
                "raw_bytes": 784692,
            },
            "plan": {
                "compression_ratio": 9.04,
                "emitted_bytes": 5400,
                "events": 12,
                "raw_bytes": 48816,
            },
            "run": {
                "compression_ratio": 18.4,
                "emitted_bytes": 34712,
                "events": 40,
                "raw_bytes": 638700,
            },
            "search": {
                "compression_ratio": 612.95,
                "emitted_bytes": 149817,
                "events": 67,
                "raw_bytes": 91831607,
            },
        },
    }

    doctor_checks = {
        "schema": "ctx.doctor/v1",
        "ok": True,
        "workspace_id": "ws_d3e5ae4f40e31654",
        "worktree": "/home/antigravity/vamsiramakrishnan/straitjacket",
        "checks": [
            {"name": "ctx on PATH", "ok": True, "detail": "/home/antigravity/.local/bin/ctx"},
            {"name": "workspace resolved", "ok": True, "detail": "id=ws_d3e5ae4f40e31654 root=<workspace>"},
            {"name": "session ledgers", "ok": True, "detail": "private (CTX_PRIVATE_LEDGERS_ALL=1 — worktree stays git-clean)"},
            {"name": "companion tools", "ok": True, "detail": "ast-grep=ok; semgrep=missing (ctx tools install --semgrep)"},
            {"name": "window telemetry", "ok": True, "detail": "inactive (set CTX_WINDOW_FILE or run under ctx wrap --proxy)"},
            {"name": "policy loaded", "ok": True, "detail": "guard=guarded digest_tokens=480"},
            {"name": "evidence-map picker", "ok": True, "detail": "mode=local (from default)"},
            {"name": "store writable", "ok": True, "detail": "user-state backend"},
            {"name": "code intelligence", "ok": True, "detail": "16/16 languages parseable; no universal-ctags fallback"},
            {"name": "trigram index", "ok": True, "detail": "fresh · 149 files · 92,410 lines indexed"},
            {"name": "python lsp", "ok": True, "detail": "pyright-langserver warm on unix socket"},
            {"name": "typescript lsp", "ok": True, "detail": "typescript-language-server available"},
            {"name": "go lsp", "ok": True, "detail": "gopls available on PATH"},
            {"name": "rust lsp", "ok": True, "detail": "rust-analyzer available on PATH"},
            {"name": "ripgrep accelerator", "ok": True, "detail": "rg 14.1.0 active for corpus search"},
            {"name": "hooks installed", "ok": True, "detail": "global ~/.gemini/config/hooks.json synced"},
            {"name": "mcp config", "ok": True, "detail": "stdio server registered in antigravity-cli"},
            {"name": "redaction rules", "ok": True, "detail": "strict default secret patterns active"},
            {"name": "budget guardrails", "ok": True, "detail": "result_tokens=1024 hard_cap_bytes=4096"},
            {"name": "wire codec", "ok": True, "detail": "CX1/1 lossless stdlib codec ready"},
        ],
    }

    edit_preview_receipt = {
        "schema": "ctx.mcp-rewrite-preview/v1",
        "workspace": "/home/antigravity/vamsiramakrishnan/straitjacket",
        "outcome": "preview",
        "planRef": "blob:9a81f2c0d411",
        "patch_blob": "blob:31f8c4e0b772",
        "receiptRef": "blob:e4c92a701f33",
        "generation": 14,
        "preview_omitted": 0,
        "verified": True,
        "files": [
            {"path": "src/ctx/cli.py", "hunks": 3, "added": 28, "removed": 7, "anchor": "d925694fc7f2", "status": "clean", "verified": True},
            {"path": "src/ctx/wire.py", "hunks": 1, "added": 342, "removed": 0, "anchor": "000000000000", "status": "create", "verified": True},
            {"path": "src/ctx/mcp.py", "hunks": 2, "added": 19, "removed": 4, "anchor": "a18c44e92103", "status": "clean", "verified": True},
            {"path": "src/ctx/pack.py", "hunks": 1, "added": 11, "removed": 3, "anchor": "d214df92da8f", "status": "clean", "verified": True},
            {"path": "src/ctx/toolresult.py", "hunks": 2, "added": 15, "removed": 6, "anchor": "57100b6501e9", "status": "clean", "verified": True},
            {"path": "src/ctx/scorecard.py", "hunks": 1, "added": 9, "removed": 2, "anchor": "19ed2305c51b", "status": "clean", "verified": True},
            {"path": "tests/test_wire_cx1.py", "hunks": 1, "added": 280, "removed": 0, "anchor": "000000000000", "status": "create", "verified": True},
            {"path": "evals/wire_cx1_bench.py", "hunks": 1, "added": 240, "removed": 0, "anchor": "000000000000", "status": "create", "verified": True},
        ],
        "diagnostic_delta": [
            {"file": "src/ctx/cli.py", "before": 0, "after": 0, "new_errors": 0, "fixed": 0},
            {"file": "src/ctx/wire.py", "before": 0, "after": 0, "new_errors": 0, "fixed": 0},
            {"file": "src/ctx/mcp.py", "before": 1, "after": 0, "new_errors": 0, "fixed": 1},
            {"file": "src/ctx/pack.py", "before": 0, "after": 0, "new_errors": 0, "fixed": 0},
        ],
    }

    api_contracts_table = {
        "schema": "ctx.contracts/v1",
        "version": "1.1.0",
        "strict": True,
        "contracts": [
            {"family": "pytest", "schema": "ctx.command-result/v1", "outcome": "fail", "loss_severity": "hard", "requires_census": True, "max_tokens": 480, "deterministic": True, "wire_mode": "cx1"},
            {"family": "pytest", "schema": "ctx.command-result/v1", "outcome": "pass", "loss_severity": "soft", "requires_census": False, "max_tokens": 180, "deterministic": True, "wire_mode": "cx1"},
            {"family": "vitest", "schema": "ctx.command-result/v1", "outcome": "fail", "loss_severity": "hard", "requires_census": True, "max_tokens": 480, "deterministic": True, "wire_mode": "cx1"},
            {"family": "cargo_test", "schema": "ctx.command-result/v1", "outcome": "fail", "loss_severity": "hard", "requires_census": True, "max_tokens": 520, "deterministic": True, "wire_mode": "cx1"},
            {"family": "go_test", "schema": "ctx.command-result/v1", "outcome": "fail", "loss_severity": "hard", "requires_census": True, "max_tokens": 480, "deterministic": True, "wire_mode": "cx1"},
            {"family": "ruff", "schema": "ctx.diagnostics/v1", "outcome": "fail", "loss_severity": "hard", "requires_census": True, "max_tokens": 360, "deterministic": True, "wire_mode": "cx1"},
            {"family": "mypy", "schema": "ctx.diagnostics/v1", "outcome": "fail", "loss_severity": "hard", "requires_census": True, "max_tokens": 420, "deterministic": True, "wire_mode": "cx1"},
            {"family": "pyright", "schema": "ctx.diagnostics/v1", "outcome": "fail", "loss_severity": "hard", "requires_census": True, "max_tokens": 420, "deterministic": True, "wire_mode": "cx1"},
            {"family": "git_diff", "schema": "ctx.diff/v1", "outcome": "ok", "loss_severity": "soft", "requires_census": True, "max_tokens": 640, "deterministic": True, "wire_mode": "default"},
            {"family": "json_api", "schema": "ctx.json/v1", "outcome": "ok", "loss_severity": "soft", "requires_census": True, "max_tokens": 400, "deterministic": True, "wire_mode": "cx1"},
            {"family": "lsp_refs", "schema": "ctx.refs/v1", "outcome": "ok", "loss_severity": "hard", "requires_census": True, "max_tokens": 512, "deterministic": True, "wire_mode": "cx1"},
            {"family": "edit_verify", "schema": "ctx.edit-verification/v1", "outcome": "ok", "loss_severity": "hard", "requires_census": False, "max_tokens": 320, "deterministic": True, "wire_mode": "cx1"},
        ],
    }

    pack_payload = {
        "schema": "ctx.pack/v1",
        "task": "implement compact CX1 wire format codec and benchmark",
        "corpus_files": 149,
        "considered": 28,
        "budget_tokens": 1200,
        "index": "trigram+symbols fresh",
        "relationships": "cli -> wire -> toolresult",
        "terms": [
            {"text": "wire", "weight": 2.0, "df": 11, "idf": 2.605},
            {"text": "format", "weight": 1.5, "df": 24, "idf": 1.825},
            {"text": "compact", "weight": 1.5, "df": 14, "idf": 2.364},
            {"text": "encode", "weight": 1.5, "df": 19, "idf": 2.058},
            {"text": "decode", "weight": 1.5, "df": 16, "idf": 2.230},
            {"text": "structured", "weight": 1.0, "df": 9, "idf": 2.806},
            {"text": "benchmark", "weight": 1.0, "df": 7, "idf": 3.058},
            {"text": "lossless", "weight": 1.0, "df": 5, "idf": 3.394},
        ],
        "files": [
            {"path": "src/ctx/wire.py", "score": 18.42, "lines": 340, "tokens": 2480, "lang": "python", "symbols": 19, "reason": "direct match"},
            {"path": "src/ctx/cli.py", "score": 14.15, "lines": 1840, "tokens": 14200, "lang": "python", "symbols": 64, "reason": "entrypoint"},
            {"path": "src/ctx/toolresult.py", "score": 12.88, "lines": 710, "tokens": 5320, "lang": "python", "symbols": 27, "reason": "json framing"},
            {"path": "src/ctx/mcp.py", "score": 11.04, "lines": 620, "tokens": 4890, "lang": "python", "symbols": 22, "reason": "structured output"},
            {"path": "src/ctx/pack.py", "score": 9.76, "lines": 524, "tokens": 4110, "lang": "python", "symbols": 18, "reason": "payload schema"},
            {"path": "src/ctx/scorecard.py", "score": 8.91, "lines": 780, "tokens": 6040, "lang": "python", "symbols": 25, "reason": "wire telemetry"},
            {"path": "src/ctx/contracts.py", "score": 8.12, "lines": 325, "tokens": 2790, "lang": "python", "symbols": 13, "reason": "contract schema"},
            {"path": "src/ctx/mcp_edits.py", "score": 7.45, "lines": 215, "tokens": 1820, "lang": "python", "symbols": 9, "reason": "edit receipt"},
            {"path": "evals/wire_cx1_bench.py", "score": 7.10, "lines": 240, "tokens": 1950, "lang": "python", "symbols": 10, "reason": "bench harness"},
            {"path": "tests/test_wire_cx1.py", "score": 6.84, "lines": 280, "tokens": 2210, "lang": "python", "symbols": 24, "reason": "regression suite"},
        ],
        "history": [
            ["a41c9e2", "2026-11-28", "feat(wire): prepare structured format hook points"],
            ["8d02f1b", "2026-11-26", "perf(search): tighten trigram candidate pruning"],
            ["5c7b110", "2026-11-24", "fix(edit): preserve anchor digest on partial rewrite"],
            ["2f91e04", "2026-11-21", "docs(evals): add reproducible headroom proof table"],
        ],
    }

    diagnostic_list = {
        "schema": "ctx.diagnostics/v1",
        "workspace_id": "ws_d3e5ae4f40e31654",
        "engine": "pyright",
        "revision": 48,
        "error_count": 4,
        "warning_count": 8,
        "diagnostics": [
            {"file": "src/ctx/cli.py", "line": 412, "col": 18, "severity": "error", "code": "reportArgumentType", "source": "pyright", "message": "Argument of type int cannot be assigned to parameter mode of type str"},
            {"file": "src/ctx/cli.py", "line": 519, "col": 9, "severity": "warning", "code": "reportUnusedVariable", "source": "pyright", "message": "Variable fallback_mode is not accessed"},
            {"file": "src/ctx/mcp.py", "line": 204, "col": 27, "severity": "error", "code": "reportOptionalMemberAccess", "source": "pyright", "message": "strip is not a known attribute of None"},
            {"file": "src/ctx/pack.py", "line": 161, "col": 13, "severity": "warning", "code": "reportUnknownMemberType", "source": "pyright", "message": "Type of payload is partially unknown"},
            {"file": "src/ctx/toolresult.py", "line": 570, "col": 21, "severity": "warning", "code": "reportUnnecessaryComparison", "source": "pyright", "message": "Condition will always evaluate to True"},
            {"file": "src/ctx/scorecard.py", "line": 438, "col": 15, "severity": "error", "code": "reportReturnType", "source": "pyright", "message": "Expression of type None cannot be assigned to return type dict"},
            {"file": "src/ctx/edit_delta.py", "line": 1462, "col": 5, "severity": "warning", "code": "reportUnusedImport", "source": "pyright", "message": "Import dataclass is not accessed"},
            {"file": "src/ctx/contracts.py", "line": 94, "col": 31, "severity": "warning", "code": "reportIndexIssue", "source": "pyright", "message": "Object of type Mapping supports indexing only with str keys"},
            {"file": "src/ctx/lsp.py", "line": 318, "col": 12, "severity": "error", "code": "reportGeneralTypeIssues", "source": "pyright", "message": "Cannot access attribute uri for class dict"},
            {"file": "src/ctx/lsp_service.py", "line": 114, "col": 7, "severity": "warning", "code": "reportUnusedFunction", "source": "pyright", "message": "Function _legacy_socket_path is not accessed"},
            {"file": "src/ctx/proxy.py", "line": 271, "col": 19, "severity": "warning", "code": "reportPrivateUsage", "source": "pyright", "message": "_append_wire is private and used outside defining class"},
            {"file": "src/ctx/wire.py", "line": 88, "col": 1, "severity": "warning", "code": "reportMissingTypeStubs", "source": "pyright", "message": "Stub file not found for optional dependency"},
        ],
    }

    route_telemetry_summary = {
        "schema": "ctx.route-summary/v1",
        "workspace_id": "ws_d3e5ae4f40e31654",
        "window": "24h",
        "total_calls": 486,
        "routes": [
            {"verb": "run", "calls": 134, "hit_rate": 0.96, "avg_ms": 42.3, "p95_ms": 188.5, "raw_bytes": 1824100, "emitted_bytes": 84120, "fallbacks": 2},
            {"verb": "search", "calls": 118, "hit_rate": 0.99, "avg_ms": 19.8, "p95_ms": 64.1, "raw_bytes": 44120900, "emitted_bytes": 142310, "fallbacks": 0},
            {"verb": "get", "calls": 96, "hit_rate": 1.0, "avg_ms": 8.4, "p95_ms": 21.7, "raw_bytes": 2140980, "emitted_bytes": 62890, "fallbacks": 0},
            {"verb": "stats", "calls": 52, "hit_rate": 0.98, "avg_ms": 14.2, "p95_ms": 48.0, "raw_bytes": 982100, "emitted_bytes": 31240, "fallbacks": 1},
            {"verb": "lsp", "calls": 44, "hit_rate": 0.93, "avg_ms": 27.6, "p95_ms": 112.4, "raw_bytes": 412800, "emitted_bytes": 24910, "fallbacks": 3},
            {"verb": "pack", "calls": 22, "hit_rate": 1.0, "avg_ms": 51.9, "p95_ms": 140.2, "raw_bytes": 620400, "emitted_bytes": 29110, "fallbacks": 0},
            {"verb": "ask", "calls": 12, "hit_rate": 0.92, "avg_ms": 63.4, "p95_ms": 175.0, "raw_bytes": 384200, "emitted_bytes": 18640, "fallbacks": 1},
            {"verb": "edit", "calls": 8, "hit_rate": 1.0, "avg_ms": 33.1, "p95_ms": 79.8, "raw_bytes": 124600, "emitted_bytes": 9820, "fallbacks": 0},
        ],
    }

    return [
        PayloadSpec(name="gain_report", tabular=False, payload=gain_report),
        PayloadSpec(name="doctor_checks", tabular=True, payload=doctor_checks),
        PayloadSpec(name="edit_preview_receipt", tabular=True, payload=edit_preview_receipt),
        PayloadSpec(name="api_contracts_table", tabular=True, payload=api_contracts_table),
        PayloadSpec(name="pack_payload", tabular=True, payload=pack_payload),
        PayloadSpec(name="diagnostic_list", tabular=True, payload=diagnostic_list),
        PayloadSpec(name="route_telemetry_summary", tabular=True, payload=route_telemetry_summary),
    ]


def run_benchmark(payloads: list[PayloadSpec] | None = None) -> BenchmarkReport:
    """Measure CX1/1 against pretty and compact JSON and verify lossless round-trips."""
    specs = build_payloads() if payloads is None else payloads
    if not specs:
        raise ValueError("benchmark requires at least one payload")

    tok_fn, tok_label = _get_token_estimator()
    metrics: list[PayloadMetric] = []

    for spec in specs:
        pretty_text = format_structured(
            spec.payload, mode="default", indent=2, sort_keys=True, ensure_ascii=False
        )
        compact_text = format_structured(
            spec.payload,
            mode="default",
            indent=None,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        cx1_text = encode_cx1(spec.payload, sort_keys=True)
        decoded = decode_cx1(cx1_text)

        roundtrip_ok = strict_equal(decoded, spec.payload)
        if not roundtrip_ok:
            raise AssertionError(
                f"CX1 lossless round-trip failed for payload {spec.name!r}"
            )

        pretty_bytes = len(pretty_text.encode("utf-8"))
        compact_bytes = len(compact_text.encode("utf-8"))
        cx1_bytes = len(cx1_text.encode("utf-8"))

        pretty_tokens = tok_fn(pretty_text)
        compact_tokens = tok_fn(compact_text)
        cx1_tokens = tok_fn(cx1_text)

        metrics.append(
            PayloadMetric(
                name=spec.name,
                tabular=spec.tabular,
                pretty_bytes=pretty_bytes,
                compact_bytes=compact_bytes,
                cx1_bytes=cx1_bytes,
                pretty_tokens=pretty_tokens,
                compact_tokens=compact_tokens,
                cx1_tokens=cx1_tokens,
                byte_savings_vs_pretty_pct=_pct_savings(pretty_bytes, cx1_bytes),
                byte_savings_vs_compact_pct=_pct_savings(compact_bytes, cx1_bytes),
                token_savings_vs_pretty_pct=_pct_savings(pretty_tokens, cx1_tokens),
                token_savings_vs_compact_pct=_pct_savings(compact_tokens, cx1_tokens),
                roundtrip_ok=roundtrip_ok,
            )
        )

    tabular_metrics = [m for m in metrics if m.tabular]
    overall = _summarize(metrics)
    tabular_only = _summarize(tabular_metrics) if tabular_metrics else overall

    return BenchmarkReport(
        wire_version=WIRE_VERSION,
        token_estimator=tok_label,
        metrics=metrics,
        overall=overall,
        tabular_only=tabular_only,
    )


def format_report(report: BenchmarkReport) -> str:
    """Format a human-readable benchmark table with aggregates and limitations."""
    lines: list[str] = [
        f"CX1 Wire Format Benchmark ({report.wire_version})",
        (
            f"Samples: {report.overall.sample_count} ({report.tabular_only.sample_count} tabular, "
            f"{report.overall.sample_count - report.tabular_only.sample_count} nested-mapping)"
        ),
        f"Token estimator: {report.token_estimator}",
        (
            "Lossless round-trip (value + strict bool/int/float/str types): "
            f"{sum(1 for m in report.metrics if m.roundtrip_ok)}/{report.overall.sample_count} PASS"
        ),
        "",
        (
            f"{'Payload':<25} {'Tab':>3} {'Pretty B':>9} {'Compact B':>10} {'CX1 B':>8} "
            f"{'vsPretty':>9} {'vsCompact':>10} {'Tok(P/C/X)':>17}"
        ),
        "-" * 99,
    ]
    for m in report.metrics:
        tab_flag = "yes" if m.tabular else "no"
        tok_str = f"{m.pretty_tokens}/{m.compact_tokens}/{m.cx1_tokens}"
        lines.append(
            f"{m.name:<25} {tab_flag:>3} {m.pretty_bytes:>9} {m.compact_bytes:>10} {m.cx1_bytes:>8} "
            f"{m.byte_savings_vs_pretty_pct:>8.2f}% {m.byte_savings_vs_compact_pct:>9.2f}% {tok_str:>17}"
        )

    o = report.overall
    t = report.tabular_only
    lines.extend(
        [
            "-" * 99,
            (
                f"{'ALL TOTAL':<25} {'':>3} {o.total_pretty_bytes:>9} {o.total_compact_bytes:>10} {o.total_cx1_bytes:>8} "
                f"{o.total_byte_savings_vs_pretty_pct:>8.2f}% {o.total_byte_savings_vs_compact_pct:>9.2f}% "
                f"{f'{o.total_pretty_tokens}/{o.total_compact_tokens}/{o.total_cx1_tokens}':>17}"
            ),
            (
                f"{'TABULAR TOTAL':<25} {'yes':>3} {t.total_pretty_bytes:>9} {t.total_compact_bytes:>10} {t.total_cx1_bytes:>8} "
                f"{t.total_byte_savings_vs_pretty_pct:>8.2f}% {t.total_byte_savings_vs_compact_pct:>9.2f}% "
                f"{f'{t.total_pretty_tokens}/{t.total_compact_tokens}/{t.total_cx1_tokens}':>17}"
            ),
            "",
            f"Aggregate savings (all payloads, n={o.sample_count}):",
            (
                f"  Bytes vs pretty JSON  : mean={o.mean_byte_savings_vs_pretty_pct:.2f}% "
                f"min={o.min_byte_savings_vs_pretty_pct:.2f}% max={o.max_byte_savings_vs_pretty_pct:.2f}% "
                f"(weighted={o.total_byte_savings_vs_pretty_pct:.2f}%)"
            ),
            (
                f"  Bytes vs compact JSON : mean={o.mean_byte_savings_vs_compact_pct:.2f}% "
                f"min={o.min_byte_savings_vs_compact_pct:.2f}% max={o.max_byte_savings_vs_compact_pct:.2f}% "
                f"(weighted={o.total_byte_savings_vs_compact_pct:.2f}%)"
            ),
            (
                f"  Tokens vs pretty/cmp  : mean={o.mean_token_savings_vs_pretty_pct:.2f}% / "
                f"{o.mean_token_savings_vs_compact_pct:.2f}%"
            ),
            "",
            f"Aggregate savings (tabular payloads, n={t.sample_count}):",
            (
                f"  Bytes vs pretty JSON  : mean={t.mean_byte_savings_vs_pretty_pct:.2f}% "
                f"min={t.min_byte_savings_vs_pretty_pct:.2f}% max={t.max_byte_savings_vs_pretty_pct:.2f}% "
                f"(weighted={t.total_byte_savings_vs_pretty_pct:.2f}%)"
            ),
            (
                f"  Bytes vs compact JSON : mean={t.mean_byte_savings_vs_compact_pct:.2f}% "
                f"min={t.min_byte_savings_vs_compact_pct:.2f}% max={t.max_byte_savings_vs_compact_pct:.2f}% "
                f"(weighted={t.total_byte_savings_vs_compact_pct:.2f}%)"
            ),
            "",
            "Limitations:",
            "  - Pretty JSON (indent=2) includes formatting whitespace; compact JSON (separators=(',',':'))",
            "    isolates structural syntax savings (@tbl key factoring + unquoted safe scalars).",
            "  - Non-tabular nested dicts without repeated list-of-dict records (e.g. gain_report) stay",
            "    smaller than pretty JSON but can be slightly larger than compact JSON because per-line",
            "    indentation and the CX1/1 header are not offset by @tbl key factoring.",
            "  - Unstructured prose blobs, multi-line diffs, and raw logs do not shrink meaningfully",
            "    under CX1 because string payloads are preserved losslessly verbatim.",
            "  - When tiktoken is absent, token counts use the len(text)/4 character heuristic;",
            "    real BPE tokenizers can vary slightly on punctuation and pipe delimiters.",
        ]
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark CX1/1 wire format vs JSON.")
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the benchmark report as JSON instead of a formatted table.",
    )
    args = parser.parse_args(argv)
    report = run_benchmark()
    if args.json:
        print(json.dumps(asdict(report), indent=2, sort_keys=True))
    else:
        print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
