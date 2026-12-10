# Automatic Warm-LSP Exploration Enrichment — Local Replay Receipt

Generated: `2026-12-10T09:21:11Z`

**Scope & Non-Claims:** Model-free deterministic local replay using `tests/fake_lsp_server.py`, real `ctx.lsp_service` Unix socket broker, and real `ctx.hook._run_post_tool_use`. No live language model ran; live task turn counts and provider billing remain `null` and require separate evaluation.

## Summary Measurements

| Arm | Metric | n | p50 | p95 | Output / Disambiguation |
|---|---|---:|---:|---:|---|
| A: Cold `Read` warmup | Non-blocking `PostToolUse` | 10 | 140.748 ms | 155.908 ms | 0 B emitted (ready in 230.7 ms) |
| B: Baseline 3 separate RPCs | `definition` + `hover` + `references` | 20 | 22.258 ms | 26.470 ms | 3 socket round-trips |
| B: `explore_symbol` single RPC | Combined `def` + `hover` + `refs` | 20 | 12.106 ms | 12.992 ms | **1.84x faster** vs 3 RPCs |
| C: Warm `Grep` hook end-to-end | Confine + rank + LSP + format | 20 | 29.914 ms | 41.741 ms | 143 B (~35 tok); 2 semantic vs 6 raw grep hits |
| D: Warm clean `Read` | Cached diagnostics check only | 20 | 37.519 ms | 43.793 ms | 0 B emitted (zero bloat) |
| D: Duplicate `Grep` | Per-session dedup hit | 20 | 5.363 ms | 7.537 ms | 0 B emitted until edit |

## Sample Enriched Card

```text
[ctx lsp:python3 compute_quota]
def: src/service.py:1 — def hello(name: str) -> str
refs: 2 semantic (2 files): src/api.py:2, src/worker.py:2
```
