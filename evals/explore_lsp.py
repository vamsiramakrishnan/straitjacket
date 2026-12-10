"""Deterministic model-free replay for automatic warm-LSP exploration enrichment.

Measures local wall latency, single-roundtrip vs 3-RPC overhead, card byte size,
semantic precision vs noisy grep hits, and zero-byte steady state using real
``ctx.hook`` / ``ctx.explore_lsp`` / ``ctx.lsp_service`` components with
``tests/fake_lsp_server.py``. Zero model calls are made; live agent turns and
provider billing remain null.

    PYTHONPATH=src python3 -m evals.explore_lsp \
      --output evals/explore-lsp-2026-12-09.json \
      --markdown evals/explore-lsp-2026-12-09.md
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ctx import explore_lsp, hook, lsp
from ctx.textutil import estimate_tokens

FAKE = Path(__file__).resolve().parent.parent / "tests" / "fake_lsp_server.py"


def _pct(samples: list[float], q: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    idx = (len(ordered) - 1) * q
    lo = int(idx)
    hi = min(len(ordered) - 1, lo + 1)
    frac = idx - lo
    return round(ordered[lo] * (1.0 - frac) + ordered[hi] * frac, 3)


def _stats(samples_ms: list[float]) -> dict[str, Any]:
    return {
        "n": len(samples_ms),
        "min_ms": round(min(samples_ms), 3),
        "p50_ms": round(statistics.median(samples_ms), 3),
        "p95_ms": _pct(samples_ms, 0.95),
        "max_ms": round(max(samples_ms), 3),
    }


def _wait_warm(ws: Path, rel: str, timeout_s: float = 4.0) -> float:
    t0 = time.perf_counter()
    deadline = t0 + timeout_s
    while time.perf_counter() < deadline:
        res = lsp.semantic_request(ws, rel, "cached_diagnostics", timeout=0.5, warm_only=True)
        if res is not None:
            return round((time.perf_counter() - t0) * 1000.0, 3)
        time.sleep(0.02)
    raise RuntimeError(f"warm broker did not listen within {timeout_s}s")


def _setup_fixture(ws: Path) -> None:
    (ws / "src").mkdir(parents=True, exist_ok=True)
    (ws / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    (ws / "src" / "service.py").write_text(
        "def compute_quota(user_id: str) -> int:\n    return len(user_id) * 100\n",
        encoding="utf-8",
    )
    (ws / "src" / "api.py").write_text(
        "from service import compute_quota\nVALUE = compute_quota('alice')\n",
        encoding="utf-8",
    )
    (ws / "src" / "worker.py").write_text(
        "from service import compute_quota\nRUN = compute_quota('job')\n",
        encoding="utf-8",
    )
    (ws / "src" / "legacy.py").write_text(
        "class LegacyComputeQuota:\n"
        "    def legacy_compute_quota(self):\n"
        "        # compute_quota deprecated\n"
        "        label = 'compute_quota in legacy string'\n"
        "        return 0\n",
        encoding="utf-8",
    )


def run_eval() -> dict[str, Any]:
    src_dir = Path(lsp.__file__).parent
    tracked = ("lsp.py", "lsp_service.py", "explore_lsp.py", "hook.py", "config.py")
    hashes = {name: hashlib.sha256((src_dir / name).read_bytes()).hexdigest() for name in tracked}

    env_keys = (
        "CTX_STATE_HOME",
        "CTX_PRIVATE_LEDGERS_ALL",
        "CTX_LSP",
        "CTX_LSP_REUSE",
        "CTX_LSP_SERVERS",
        "CTX_LSP_SETTLE_S",
        "CTX_LSP_IDLE_S",
        "CTX_EXPLORATION_LSP",
        "CTX_EXPLORE_LSP_BUDGET_MS",
        "CTX_TEST_LSP_REFS_JSON",
    )
    env_backup = {k: os.environ.get(k) for k in env_keys}

    with tempfile.TemporaryDirectory(prefix="ctx-explore-lsp-eval-") as td:
        tmp = Path(td)
        os.environ["CTX_STATE_HOME"] = str(tmp / "state")
        os.environ.pop("CTX_PRIVATE_LEDGERS_ALL", None)
        os.environ.pop("CTX_LSP", None)
        os.environ.pop("CTX_LSP_REUSE", None)
        os.environ.pop("CTX_EXPLORATION_LSP", None)
        os.environ.pop("CTX_EXPLORE_LSP_BUDGET_MS", None)
        os.environ["CTX_LSP_SERVERS"] = json.dumps({"python": [[sys.executable, str(FAKE)]]})
        os.environ["CTX_LSP_SETTLE_S"] = "0"
        os.environ["CTX_LSP_IDLE_S"] = "2"
        os.environ["CTX_TEST_LSP_REFS_JSON"] = json.dumps([
            {"rel": "src/api.py", "line": 1, "col": 8},
            {"rel": "src/worker.py", "line": 1, "col": 6},
        ])

        try:
            # Arm A: Non-blocking cold Read warmup across 10 fresh workspaces.
            cold_samples_ms: list[float] = []
            cold_emitted_bytes: list[int] = []
            warm_ready_ms = 0.0
            for i in range(10):
                cws = tmp / f"cold_{i}"
                _setup_fixture(cws)
                mod_file = cws / "src" / "service.py"
                text = mod_file.read_text(encoding="utf-8")
                payload = json.dumps({
                    "tool_name": "Read",
                    "cwd": str(cws),
                    "session_id": f"eval-cold-{i}",
                    "tool_input": {"file_path": str(mod_file)},
                    "tool_response": {
                        "type": "text",
                        "file": {
                            "filePath": str(mod_file),
                            "content": text,
                            "numLines": len(text.splitlines()),
                            "startLine": 1,
                            "totalLines": len(text.splitlines()),
                        },
                    },
                })
                t0 = time.perf_counter()
                out_raw = hook._run_post_tool_use("claude-code", payload)
                dt = (time.perf_counter() - t0) * 1000.0
                out_doc = json.loads(out_raw)
                assert out_doc == {}, out_doc
                cold_samples_ms.append(dt)
                cold_emitted_bytes.append(0)
                if i == 0:
                    warm_ready_ms = _wait_warm(cws, "src/service.py")

            # Shared warm workspace for Arms B, C, D.
            ws = tmp / "warm_ws"
            _setup_fixture(ws)
            assert lsp.explore_symbol(ws, "src/service.py", 1, 5, timeout=3.0, warm_only=False) is not None

            # Warmup iterations before timing Arm B.
            for _ in range(3):
                lsp.explore_symbol(ws, "src/service.py", 1, 5, timeout=2.0, warm_only=True)
                lsp.semantic_request(ws, "src/service.py", "definition", line=1, col=5, timeout=2.0, warm_only=True)

            # Arm B: Single-roundtrip explore_symbol vs 3 separate RPCs (n=20 interleaved).
            one_rpc_ms: list[float] = []
            three_rpc_ms: list[float] = []
            for _ in range(20):
                t0 = time.perf_counter()
                d_res = lsp.semantic_request(ws, "src/service.py", "definition", line=1, col=5, timeout=2.0, warm_only=True)
                h_res = lsp.semantic_request(ws, "src/service.py", "hover", line=1, col=5, timeout=2.0, warm_only=True)
                r_res = lsp.semantic_request(ws, "src/service.py", "references", line=1, col=5, timeout=2.0, warm_only=True)
                three_rpc_ms.append((time.perf_counter() - t0) * 1000.0)
                assert d_res and h_res and r_res

                t1 = time.perf_counter()
                e_res = lsp.explore_symbol(ws, "src/service.py", 1, 5, timeout=2.0, warm_only=True)
                one_rpc_ms.append((time.perf_counter() - t1) * 1000.0)
                assert e_res and e_res["answer"]["total_refs"] == 2

            # Arm C: Warm Grep hook end-to-end & semantic disambiguation (n=20).
            noisy_grep_content = (
                "src/legacy.py:2:    def legacy_compute_quota(self):\n"
                "src/legacy.py:3:        # compute_quota deprecated\n"
                "src/legacy.py:4:        label = 'compute_quota in legacy string'\n"
                "src/service.py:1:def compute_quota(user_id: str) -> int:\n"
                "src/api.py:2:VALUE = compute_quota('alice')\n"
                "src/worker.py:2:RUN = compute_quota('job')\n"
            )
            grep_hook_ms: list[float] = []
            card_bytes = 0
            sample_card = ""
            for i in range(20):
                payload = json.dumps({
                    "tool_name": "Grep",
                    "cwd": str(ws),
                    "session_id": f"eval-grep-{i}",
                    "tool_input": {"pattern": "compute_quota", "path": str(ws / "src")},
                    "tool_response": {
                        "mode": "content",
                        "filenames": ["src/service.py", "src/api.py", "src/worker.py", "src/legacy.py"],
                        "content": noisy_grep_content,
                    },
                })
                t0 = time.perf_counter()
                raw_out = hook._run_post_tool_use("claude-code", payload)
                grep_hook_ms.append((time.perf_counter() - t0) * 1000.0)
                doc = json.loads(raw_out)
                note = doc["hookSpecificOutput"]["additionalContext"]
                assert len(note.encode("utf-8")) <= explore_lsp.MAX_CARD_BYTES
                assert "refs: 2 semantic (2 files)" in note
                card_bytes = len(note.encode("utf-8"))
                sample_card = note

            # Arm D: Zero-bloat steady state — clean Read & duplicate Grep dedup (n=20 each).
            clean_path = ws / "src" / "api.py"
            clean_text = clean_path.read_text(encoding="utf-8")
            read_payload = json.dumps({
                "tool_name": "Read",
                "cwd": str(ws),
                "session_id": "eval-clean-read",
                "tool_input": {"file_path": str(clean_path)},
                "tool_response": {
                    "type": "text",
                    "file": {
                        "filePath": str(clean_path),
                        "content": clean_text,
                        "numLines": len(clean_text.splitlines()),
                        "startLine": 1,
                        "totalLines": len(clean_text.splitlines()),
                    },
                },
            })
            clean_read_ms: list[float] = []
            for _ in range(20):
                t0 = time.perf_counter()
                out = hook._run_post_tool_use("claude-code", read_payload)
                clean_read_ms.append((time.perf_counter() - t0) * 1000.0)
                assert json.loads(out) == {}, out

            dup_payload = json.dumps({
                "tool_name": "Grep",
                "cwd": str(ws),
                "session_id": "eval-grep-0",
                "tool_input": {"pattern": "compute_quota", "path": str(ws / "src")},
                "tool_response": {"mode": "files_with_matches", "filenames": ["src/service.py"]},
            })
            dup_grep_ms: list[float] = []
            for _ in range(20):
                t0 = time.perf_counter()
                out = hook._run_post_tool_use("claude-code", dup_payload)
                dup_grep_ms.append((time.perf_counter() - t0) * 1000.0)
                assert json.loads(out) == {}

        finally:
            for k, v in env_backup.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    three_stats = _stats(three_rpc_ms)
    one_stats = _stats(one_rpc_ms)
    speedup = round(three_stats["p50_ms"] / one_stats["p50_ms"], 2) if one_stats["p50_ms"] > 0 else None

    return {
        "schema": "ctx.explore-lsp-eval/v1",
        "generated_at_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scope": (
            "deterministic local replay with tests/fake_lsp_server.py over real ctx.lsp_service "
            "and hook._run_post_tool_use; no live LLM calls, turn counts, or billing claims"
        ),
        "agent_turns": None,
        "provider_cost": None,
        "source_sha256": hashes,
        "measurements": {
            "arm_a_cold_read_warmup": {
                **_stats(cold_samples_ms),
                "emitted_bytes_max": max(cold_emitted_bytes),
                "sample0_background_ready_ms": warm_ready_ms,
            },
            "arm_b_explore_symbol_vs_3rpcs": {
                "baseline_3_rpcs": three_stats,
                "explore_symbol_1_rpc": one_stats,
                "p50_speedup_x": speedup,
            },
            "arm_c_warm_grep_hook": {
                **_stats(grep_hook_ms),
                "card_bytes": card_bytes,
                "card_tokens_est": estimate_tokens(card_bytes),
                "raw_grep_lines": 6,
                "semantic_callers": 2,
                "noise_lines_excluded": 4,
                "sample_card": sample_card,
            },
            "arm_d_zero_bloat_steady_state": {
                "warm_clean_read": {**_stats(clean_read_ms), "emitted_bytes": 0},
                "duplicate_grep_dedup": {**_stats(dup_grep_ms), "emitted_bytes": 0},
            },
        },
        "passed": True,
    }


def render_markdown(report: dict[str, Any]) -> str:
    m = report["measurements"]
    a = m["arm_a_cold_read_warmup"]
    b = m["arm_b_explore_symbol_vs_3rpcs"]
    c = m["arm_c_warm_grep_hook"]
    d_read = m["arm_d_zero_bloat_steady_state"]["warm_clean_read"]
    d_dup = m["arm_d_zero_bloat_steady_state"]["duplicate_grep_dedup"]
    return "\n".join([
        "# Automatic Warm-LSP Exploration Enrichment — Local Replay Receipt",
        "",
        f"Generated: `{report['generated_at_utc']}`",
        "",
        (
            "**Scope & Non-Claims:** Model-free deterministic local replay using "
            "`tests/fake_lsp_server.py`, real `ctx.lsp_service` Unix socket broker, and "
            "real `ctx.hook._run_post_tool_use`. No live language model ran; live task "
            "turn counts and provider billing remain `null` and require separate evaluation."
        ),
        "",
        "## Summary Measurements",
        "",
        "| Arm | Metric | n | p50 | p95 | Output / Disambiguation |",
        "|---|---|---:|---:|---:|---|",
        (
            f"| A: Cold `Read` warmup | Non-blocking `PostToolUse` | {a['n']} | "
            f"{a['p50_ms']:.3f} ms | {a['p95_ms']:.3f} ms | "
            f"{a['emitted_bytes_max']} B emitted (ready in {a['sample0_background_ready_ms']:.1f} ms) |"
        ),
        (
            f"| B: Baseline 3 separate RPCs | `definition` + `hover` + `references` | "
            f"{b['baseline_3_rpcs']['n']} | {b['baseline_3_rpcs']['p50_ms']:.3f} ms | "
            f"{b['baseline_3_rpcs']['p95_ms']:.3f} ms | 3 socket round-trips |"
        ),
        (
            f"| B: `explore_symbol` single RPC | Combined `def` + `hover` + `refs` | "
            f"{b['explore_symbol_1_rpc']['n']} | {b['explore_symbol_1_rpc']['p50_ms']:.3f} ms | "
            f"{b['explore_symbol_1_rpc']['p95_ms']:.3f} ms | **{b['p50_speedup_x']}x faster** vs 3 RPCs |"
        ),
        (
            f"| C: Warm `Grep` hook end-to-end | Confine + rank + LSP + format | {c['n']} | "
            f"{c['p50_ms']:.3f} ms | {c['p95_ms']:.3f} ms | "
            f"{c['card_bytes']} B (~{c['card_tokens_est']} tok); {c['semantic_callers']} semantic vs {c['raw_grep_lines']} raw grep hits |"
        ),
        (
            f"| D: Warm clean `Read` | Cached diagnostics check only | {d_read['n']} | "
            f"{d_read['p50_ms']:.3f} ms | {d_read['p95_ms']:.3f} ms | "
            f"{d_read['emitted_bytes']} B emitted (zero bloat) |"
        ),
        (
            f"| D: Duplicate `Grep` | Per-session dedup hit | {d_dup['n']} | "
            f"{d_dup['p50_ms']:.3f} ms | {d_dup['p95_ms']:.3f} ms | "
            f"{d_dup['emitted_bytes']} B emitted until edit |"
        ),
        "",
        "## Sample Enriched Card",
        "",
        "```text",
        c["sample_card"],
        "```",
        "",
    ])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Optional JSON receipt output path")
    parser.add_argument("--markdown", type=Path, help="Optional Markdown receipt output path")
    args = parser.parse_args()
    report = run_eval()
    rendered = json.dumps(report, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    if args.markdown:
        args.markdown.parent.mkdir(parents=True, exist_ok=True)
        args.markdown.write_text(render_markdown(report), encoding="utf-8")
    print(rendered)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
