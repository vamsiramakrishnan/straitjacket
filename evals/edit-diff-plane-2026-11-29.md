# Smart LSP & Diff-Only Edit Plane — Deterministic Replay Receipt

**Date:** 2026-11-29 · **Runner:** `evals/edit_diff_plane.py` (model-free, deterministic) · **Record:** [`edit-diff-plane-2026-11-29.json`](edit-diff-plane-2026-11-29.json)

```sh
PYTHONPATH=src python -m evals.edit_diff_plane --output evals/edit-diff-plane-2026-11-29.json
```

This is a controlled, model-free local replay exercising the four mechanisms shipped for harness edits and LSP synchronization against real `ctx` modules and the deterministic `tests/fake_lsp_server.py`. Model calls are zero; `agent_turns` and `provider_cost` remain `null`.

## Measured Results

| Mechanism | Workload | Baseline | After | Reduction | Invariant Checked |
|---|---|---:|---:|---:|---|
| **M1a — Incremental `textDocument/didChange`** | 500-line Python file, 1-line edit (`textDocumentSync: 2`) | `22,895 B` (full file) | `117 B` (UTF-16 hunk) | **99.49%** | Exact SHA-256 reconstruction on LSP server |
| **M1b — Minimal-hunk LSP rename plan** | 2-file Python rename (`mod.py` + `other.py`, 4 hunks) | `22,935 B` (`5,733` est. tok) | `86 B` (`21` est. tok) | **99.63%** | Preview ready, exact apply, `exactFiles=true` preserved |
| **M2 — Line-shift-aware diagnostic delta** | 30 pre-existing warnings shifted `+5` lines + 1 new error | `2,904 B` (`726` est. tok) | `197 B` (`49` est. tok) | **93.22%** | `0` false positives from line shift; `30` suppressed |
| **M3 — Post-edit diff-since-last-read** | 200-line file (`Read` → native `Edit` → re-`Read` via Claude Code hooks) | `5,386 B` (`1,346` est. tok) | `345 B` (`86` est. tok) | **93.59%** | Schema-valid `updatedToolOutput`; exact `blob:` recovery |
| **M4 — Epoch-latched edit & stale-read compaction** | 8-turn multi-file transcript (`Read`, failed `Edit`, `Edit`, `Write`, `Bash`) | `20,747 B` (`5,186` est. tok) | `5,155 B` (`1,288` est. tok) | **75.15%** | 3 `tool_result` + 4 `tool_use` elided; byte-identical prefix stability across growth; 7 verbatim archive files |

## Scope & Limits

- Token figures use `ctx.textutil.estimate_tokens` (`bytes // 4`), not a provider-specific tokenizer.
- This replay measures deterministic tool-traffic, LSP wire payloads, diagnostic delta accuracy, and lossless epoch compaction. It does **not** measure live model reasoning, autonomous task pass rates, prompt-cache hit ratios, or provider billing; those require paired live trials through [`evals/edit_matrix.py`](EDIT-MATRIX.md) (`ctx edit advise`) or DeepSWE.
- Warm LSP broker latency (`14.6 ms` warm repeat vs `868.1 ms` cold median on Pyright) is recorded separately in [`lsp-edit-loop-2026-10-29.json`](lsp-edit-loop-2026-10-29.json). Native edit hooks run strictly with `warm_only=True, warm_background=True` so they never block a hook turn on a cold server start.
