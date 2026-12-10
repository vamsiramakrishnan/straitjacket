# Automatic Warm-LSP Exploration Enrichment — Local Replay Receipt

Generated: `2026-12-10T05:50:24Z`

**Scope & Non-Claims:** Model-free deterministic local replay using `tests/fake_lsp_server.py`, real `ctx.lsp_service` Unix socket broker, and real `ctx.hook._run_post_tool_use`. No live language model ran; live task turn counts and provider billing remain `null` and require separate evaluation.

## Summary Measurements

| Arm | Metric | n | p50 | p95 | Output / Disambiguation |
|---|---|---:|---:|---:|---|
| A: Cold `Read` warmup | Non-blocking `PostToolUse` | 10 | 146.272 ms | 187.693 ms | 0 B emitted (ready in 269.5 ms) |
| B: Baseline 3 separate RPCs | `definition` + `hover` + `references` | 20 | 21.531 ms | 34.981 ms | 3 socket round-trips |
| B: `explore_symbol` single RPC | Combined `def` + `hover` + `refs` | 20 | 11.410 ms | 21.907 ms | **1.89x faster** vs 3 RPCs |
| C: Warm `Grep` hook end-to-end | Confine + rank + LSP + format | 20 | 28.459 ms | 33.318 ms | 143 B (~35 tok); 2 semantic vs 6 raw grep hits |
| D: Warm clean `Read` | Cached diagnostics check only | 20 | 38.548 ms | 64.619 ms | 0 B emitted (zero bloat) |
| D: Duplicate `Grep` | Per-session dedup hit | 20 | 5.514 ms | 5.853 ms | 0 B emitted until edit |

## Sample Enriched Card

```text
[ctx lsp:python3 compute_quota]
def: src/service.py:1 — def hello(name: str) -> str
refs: 2 semantic (2 files): src/api.py:2, src/worker.py:2
```
