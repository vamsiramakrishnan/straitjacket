# Antigravity SDK A/B: Naive vs Straitjacket v1.7.0

- **Date**: 2026-12-10
- **Model**: `gemini-4-hydrogen` (cache-aware pricing via `src/ctx/pricing.py`)
- **SDK / Python**: `google-antigravity 0.1.24`, Python 3.12.16
- **Straitjacket**: `ctx-harness 1.6.0` (`HEAD 991567c`)
- **LSP / Client**: `/opt/nvm/current/bin/pyright-langserver` + `/home/antigravity/vamsiramakrishnan/straitjacket/native/ctx-client/target/release/ctx-client` (isolated per-arm `CTX_STATE_HOME` + `ctx daemon serve`)
- **Scope**: `1` repeat per `(scenario, arm)` cell across 6 tasks; identical built-in host tools disabled so both arms route through identical metered Python tools. `sj` adds SessionStart LSP warmup, `ctx daemon serve` + Rust `ctx-client` on `shell`/`ctx_query`, non-import caller snippets, and exact json/v1 aggregates.

## Naive vs SJ (v1.7.0)

| Scenario | Naive Pass | SJ Pass | Tool Delivered Bytes (Naive -> SJ) | Bytes Delta | Billed Tokens (Naive -> SJ) | Cost USD (Naive -> SJ) | Wall Time s (Naive -> SJ) | SJ Local ms | SJ Signals (`lsp`/`delta`/`dig`/`q`) |
| --- | :---: | :---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `large_repo_bugfix` | PASS | PASS | 154,984 -> 31,186 | -79.9% | 230,312 -> 110,599 | $0.09943 -> $0.07619 | 32.33 -> 29.08 | 2698.2 | lsp=2, delta=0, dig=2/pt=2, q=2 |
| `code_review` | PASS | PASS | 79,423 -> 41,005 | -48.4% | 223,800 -> 171,058 | $0.12441 -> $0.10445 | 31.83 -> 38.68 | 1619.5 | lsp=0, delta=0, dig=3/pt=7, q=8 |
| `json_audit` | PASS | PASS | 643 -> 2,178 | +238.7% | 15,242 -> 13,045 | $0.02394 -> $0.01787 | 10.69 -> 6.62 | 839.8 | lsp=0, delta=0, dig=1/pt=0, q=2 |
| `lsp_refactor` | PASS | PASS | 10,237 -> 13,199 | +28.9% | 62,625 -> 57,480 | $0.06470 -> $0.06364 | 21.90 -> 25.29 | 2950.3 | lsp=2, delta=6, dig=0/pt=1, q=0 |
| `quiet_flood` | PASS | PASS | 158,318 -> 3,383 | -97.9% | 164,569 -> 24,389 | $0.07495 -> $0.02677 | 16.47 -> 17.77 | 1888.7 | lsp=0, delta=0, dig=2/pt=0, q=1 |
| `small_surgical` | PASS | PASS | 474 -> 507 | +7.0% | 14,691 -> 12,090 | $0.01936 -> $0.01715 | 13.20 -> 6.44 | 854.3 | lsp=0, delta=0, dig=0/pt=1, q=0 |
| **TOTAL (6 pairs)** | - | - | **404,079 -> 91,458** | **-77.4%** | **711,239 -> 388,661 (-45.4%)** | **$0.40679 -> $0.30606 (-24.8%)** | **126.42 -> 123.89 (-2.0%)** | - | - |

## SJ v1.6.0 vs SJ v1.7.0 (Shared 4 Baseline Scenarios)

| Scenario | Delivered B (1.6 -> 1.7) | Billed Tokens (1.6 -> 1.7) | Cost USD (1.6 -> 1.7) | Wall s (1.6 -> 1.7) | Local Tool ms (1.6 -> 1.7) | `q` (1.6 -> 1.7) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `quiet_flood` | 3,275 -> 3,383 | 24,690 -> 24,389 | $0.02825 -> $0.02677 | 9.51 -> 17.77 | 2173.8 -> 1888.7 | 1 -> 1 |
| `json_audit` | 2,338 -> 2,178 | 18,259 -> 13,045 | $0.02254 -> $0.01787 | 11.62 -> 6.62 | 1555.3 -> 839.8 | 3 -> 2 |
| `lsp_refactor` | 10,709 -> 13,199 | 43,857 -> 57,480 | $0.05511 -> $0.06364 | 24.92 -> 25.29 | 3899.9 -> 2950.3 | 0 -> 0 |
| `small_surgical` | 507 -> 507 | 15,945 -> 12,090 | $0.01964 -> $0.01715 | 14.73 -> 6.44 | 821.2 -> 854.3 | 0 -> 0 |
| **TOTAL (4 shared)** | **16,829 -> 19,267** | **102,751 -> 107,004 (+4.1%)** | **$0.12553 -> $0.12543 (-0.1%)** | **60.77 -> 56.13 (-7.6%)** | **8450.2 -> 6533.1 (-22.7%)** | - |

## Per-Arm Detailed Breakdown

| Scenario | Arm | Tools (`sh`/`rd`/`gr`/`ed`/`q`) | Raw Tool B | Delivered B | Local ms | Daemon Reqs | Turns | Grader |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| `large_repo_bugfix` | `naive` | 4/6/3/1/0 | 154,956 | 154,984 | 1696.6 | 0 | 1 | 580/580 suite + direct edge invariants passed |
| `large_repo_bugfix` | `sj` | 4/8/3/1/2 | 300,063 | 31,186 | 2698.2 | 8 | 1 | 580/580 suite + direct edge invariants passed |
| `code_review` | `naive` | 10/6/2/0/0 | 79,353 | 79,423 | 2899.4 | 0 | 1 | All 3 buried defects found with 0 false positives |
| `code_review` | `sj` | 10/4/1/0/8 | 107,660 | 41,005 | 1619.5 | 20 | 1 | All 3 buried defects found with 0 false positives |
| `json_audit` | `naive` | 3/0/0/0/0 | 622 | 643 | 1078.9 | 0 | 1 | Extracted exact 2 critical CVE findings |
| `json_audit` | `sj` | 1/0/0/0/2 | 201,031 | 2,178 | 839.8 | 5 | 1 | Extracted exact 2 critical CVE findings |
| `lsp_refactor` | `naive` | 2/8/1/6/0 | 10,223 | 10,237 | 420.9 | 0 | 1 | All 4 callers and required discount_bps behavior verified |
| `lsp_refactor` | `sj` | 1/8/2/6/0 | 10,337 | 13,199 | 2950.3 | 3 | 1 | All 4 callers and required discount_bps behavior verified |
| `quiet_flood` | `naive` | 4/2/0/1/0 | 158,290 | 158,318 | 1698.2 | 0 | 1 | tests/run_checks.py exited 0 and canary routing verified |
| `quiet_flood` | `sj` | 2/1/0/1/1 | 308,218 | 3,383 | 1888.7 | 5 | 1 | tests/run_checks.py exited 0 and canary routing verified |
| `small_surgical` | `naive` | 1/2/0/1/0 | 467 | 474 | 353.8 | 0 | 1 | tests/test_math.py exited 0 |
| `small_surgical` | `sj` | 1/2/0/1/0 | 467 | 507 | 854.3 | 3 | 1 | tests/test_math.py exited 0 |

## Caveats & Attribution Notes

- Live LLM sampling (`n=1` per cell unless `--repeats > 1`) has natural turn-count and wall-time variance; deterministic local latency and exact-row digest fidelity are separately measured at `N=10` in `evals/v17-perf-2026-12-10.md`.
