# Antigravity SDK A/B: Naive vs Straitjacket v1.6.0

- **Date**: 2026-12-10
- **Model**: `gemini-4-hydrogen` (cache-aware pricing via `src/ctx/pricing.py`)
- **SDK / Python**: `google-antigravity 0.1.24`, Python 3.12.16
- **Straitjacket**: `ctx-harness 1.6.0` (`HEAD 991567c`)
- **LSP**: `/opt/nvm/current/bin/pyright-langserver` (isolated per-arm `CTX_STATE_HOME`)
- **Scope**: `1` repeat per `(scenario, arm)` cell; live Gemini API model turns; built-in host tools disabled so both arms route through identical metered Python tools (`shell`, `read_code`, `grep_code`, `edit_code` + `ctx_query` in `sj`), with `sj` executing `shell` once via `ctx run --passthrough --shell` and `read_code`/`grep_code`/`edit_code` invoking `claude-code` Pre/PostToolUse hooks.

## Paired Scenario Summary

| Scenario | Naive Pass | SJ Pass | Tool Delivered Bytes (Naive -> SJ) | Bytes Delta | Billed Tokens (Naive -> SJ) | Cost USD (Naive -> SJ) | Wall Time s (Naive -> SJ) | SJ Signals (`lsp`/`delta`/`digest`/`q`) |
| --- | :---: | :---: | ---: | ---: | ---: | ---: | ---: | --- |
| `quiet_flood` | PASS | PASS | 313,418 -> 3,275 | -99.0% | 211,459 -> 24,690 | $0.10379 -> $0.02825 | 16.52 -> 9.51 | lsp=0, delta=0, dig=2/pt=0, q=1 |
| `json_audit` | PASS | PASS | 200,769 -> 2,338 | -98.8% | 62,385 -> 18,259 | $0.04468 -> $0.02254 | 11.83 -> 11.62 | lsp=0, delta=0, dig=1/pt=0, q=3 |
| `lsp_refactor` | PASS | PASS | 10,278 -> 10,709 | +4.2% | 74,458 -> 43,857 | $0.07574 -> $0.05511 | 31.89 -> 24.92 | lsp=1, delta=6, dig=0/pt=1, q=0 |
| `small_surgical` | PASS | PASS | 474 -> 507 | +7.0% | 14,747 -> 15,945 | $0.01958 -> $0.01964 | 8.27 -> 14.73 | lsp=0, delta=0, dig=0/pt=1, q=0 |
| **TOTAL (4 pairs)** | - | - | **524,939 -> 16,829** | **-96.8%** | **363,049 -> 102,751 (-71.7%)** | **$0.24379 -> $0.12553 (-48.5%)** | **68.49 -> 60.77** | wins=2, ties/overhead=2 |

## Per-Arm Detailed Breakdown

| Scenario | Arm | Tools (`sh`/`rd`/`gr`/`ed`/`q`) | Raw Tool B | Delivered B | Uncached In | Cached In | Out+Thoughts | Turns | Grader |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `quiet_flood` | `naive` | 5/3/0/1/0 | 313,383 | 313,418 | 56,332 | 154,096 | 1,031 | 1 | tests/run_checks.py exited 0 and canary routing verified |
| `quiet_flood` | `sj` | 2/1/0/1/1 | 308,110 | 3,275 | 13,948 | 9,864 | 878 | 1 | tests/run_checks.py exited 0 and canary routing verified |
| `json_audit` | `naive` | 3/0/0/0/0 | 200,748 | 200,769 | 23,988 | 37,613 | 784 | 1 | Extracted exact 2 critical CVE findings |
| `json_audit` | `sj` | 1/0/0/0/3 | 201,302 | 2,338 | 10,777 | 6,699 | 783 | 1 | Extracted exact 2 critical CVE findings |
| `lsp_refactor` | `naive` | 4/10/1/6/0 | 10,250 | 10,278 | 24,748 | 45,011 | 4,699 | 1 | All 4 callers and required discount_bps behavior verified |
| `lsp_refactor` | `sj` | 1/6/2/6/0 | 8,591 | 10,709 | 15,657 | 24,226 | 3,974 | 1 | All 4 callers and required discount_bps behavior verified |
| `small_surgical` | `naive` | 1/2/0/1/0 | 467 | 474 | 10,072 | 4,120 | 555 | 1 | tests/test_math.py exited 0 |
| `small_surgical` | `sj` | 1/2/0/1/0 | 467 | 507 | 10,377 | 5,076 | 492 | 1 | tests/test_math.py exited 0 |

## Caveats & Attribution Notes

- **n=1 per cell** unless `--repeats` > 1 is passed; stochastic model sampling variance exists on turn counts and wall times.
- **`small_surgical`** is a zero-flood control included to measure fixed Straitjacket overhead (`ctx run` passthrough footer + `lsp` warmup on tiny inputs) honestly.
- **Custom Python tool surface**: Antigravity's built-in tools (`RUN_COMMAND`, `VIEW_FILE`, etc.) were disabled and replaced by identical metered functions in both arms so `naive` vs `sj` compare the exact same tool signatures.

