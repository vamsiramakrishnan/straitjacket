# v1.2.2 → v1.3.0 release delta: receipt, 2026-12-06

**Date:** 2026-12-06 · **Runners:** [`release_delta/`](release_delta/) (model-free) · **Record:** [`release-delta-1.3.0-2026-12-06.json`](release-delta-1.3.0-2026-12-06.json)

**No model was called and no provider billed anything.** The base arm is the
v1.2.2 tag (`627db89`); the head arm is the v1.3.0 tag (`d394c23`). Each
runner drives each tree's own code in its own process, records the arm's
`ctx.__file__`, and fails if it is not under that arm's `--src`. Tokens are
`bytes // 4` (ctx's own estimator) unless a row says otherwise. Dollars come
from the price table, not from billing.

The nine runners were run once each, one at a time, on an otherwise idle
4-core Linux VM (Python 3.13.18, git 2.43.0), from runner commit `c2fda13`:

```bash
git fetch --tags origin
git worktree add ../sj-v1.2.2 v1.2.2
git worktree add ../sj-v1.3.0 v1.3.0
for r in cost_accuracy pressure_signals rescue_1m digest_quality timing_hook \
         timing_safegit timing_rescue_save timing_doctor timing_jobs; do
  python evals/release_delta/$r.py \
    --base-src ../sj-v1.2.2/src --head-src ../sj-v1.3.0/src --out-dir /tmp/sj-delta
done
```

The rescue, pressure-signal and cost runners gave the same rows, row for
row, as a verification run made earlier the same night. So did the digest
runner's needle rows. Its corpus totals moved by a few hundred bytes, because
part of that corpus comes from live commands, but the differences between the
trees did not change. The record holds every runner's `summary.json`.

## Summary

| Area | v1.2.2 | v1.3.0 |
|---|---|---|
| Context window read for Opus 5.5, Sonnet 5.5, Haiku 5.5 | 200,000 | 1,000,000 |
| Context-pressure signals firing while the real window is under 70% | 9 of 12 cells | 0 of 12 |
| Rescue epochs (prompt-cache breaks) in a 360-turn session, `--rescue-pct 70` | 32 | 1 |
| Scorecard cost error, Opus / Sonnet / Haiku 5.5 | 4.63× / 1.85× / 10.00× too high | exact |
| Planted needles meeting the digest contract | 18 of 27 | 27 of 27 |
| Hook, CLI, doctor and background-job wall time | | no change this machine can resolve |
| Git call sites | | 0.1 to 0.6 ms faster per call |
| Rescue epoch open / steady rescued request | | 3 to 33 ms / up to 1.3 ms slower |

One trade-off runs the other way. At `--rescue-pct 70` on a 1M model, v1.3.0
keeps far more context verbatim, so the same session costs more in cache
reads, about 1.8× on Opus and Sonnet 5.5. Details are under
[Lossless rescue](#lossless-rescue).

## Results

### Window size and pressure signals (`pressure_signals.py`)

v1.2.2's proxy assumed a 200K window for nearly every model. v1.3.0 reads the
window from the model catalog, so Opus 4.6+, Sonnet 4.6+, Haiku 5.5 and
Fable/Mythos read as 1M. A Sonnet 5 session that sent the 1M beta header, or
used a `[1m]` model id, reads 1M in both versions.

The runner drives each tree's proxy observer, statusline, doctor, guard and
hook for `claude-opus-5-5`, `claude-sonnet-5-5` and `claude-haiku-5-5` at
prompts of 100K, 180K, 250K, 400K, 700K and 950K tokens. "Under 70%" is the
12 cells at 100K–400K.

| Signal | v1.2.2 | v1.3.0 |
|---|---:|---:|
| `window_pct` written at 100K / 250K / 950K | 50 / 125 / 475 | 10 / 25 / 95 |
| Statusline warning mark while under 70% (fallback path) | 9 of 12 | 0 of 12 |
| `ctx doctor` reports "pressure active" while under 70% | 9 of 12 | 0 of 12 |
| Guard budgets tightened while under 70% | 9 of 12 | 0 of 12 |
| "consider ctx checkpoint" advice while under 80% | 12 of 15 | 0 of 15 |
| 12,000-byte Bash result at 250K, model-visible tokens | 266 (digest) | 3,000 (whole result) |
| 640-line, 12 KB Read at 180K | rewritten to 240 lines | whole file |
| `head -n 300 big.txt` at 250K | denied | allowed |
| `ctx get` result budget at 250K | 1,200 tokens | 2,800 tokens |
| Opt-in rescue (`--rescue-pct 70`) firing while under 70% | 9 of 12 | 0 of 12 |
| Signals at a real 70% or more (6 cells at 700K and 950K) | all fire | all fire |

v1.2.2 fired early; it never missed a signal, and v1.3.0 misses none either.
The 200K control (`claude-sonnet-4-5`) and the beta-header arm give the same
fields in both trees.

### Lossless rescue (`rescue_1m.py`)

A synthetic 360-turn agent session (seed 20261205) grows to 897,401 raw prompt
tokens. Every request goes through the tree's real `RescueState.maybe_rescue`
with the `window_pct` the real proxy observer computes, and prompt-cache
breaks are counted with [`prefix_break.py`](prefix_break.py) in both arms.
The rescue state directory uses the real `ctx wrap` layout, so stubs carry a
short workspace-relative path. `--rescue-pct` has no default: rescue is off
unless set. 70 is the value the tests use.

| `--rescue-pct 70`, 1M models | v1.2.2 | v1.3.0 |
|---|---:|---:|
| First epoch opens at request | 69 (142,516-token prompt) | 285 (700,641) |
| Epochs, and prompt-cache prefix breaks | 32 | 1 |
| Tool blocks elided by the end | 366 | 278 |
| Cache-write tokens forced by breaks | 586,878 | 98,952 (−83.1%) |
| … cost, Opus / Sonnet / Haiku 5.5 | $2.93 / $1.47 / $0.29 | $0.49 / $0.25 / $0.06 |
| Peak prompt sent | 145,813 | 699,559 |
| Mean prompt sent | 109,690 | 313,786 |
| Cache-read tokens, whole session | 38.0M | 112.0M |
| Cache read + write, whole session, Opus 5.5 | $15.02 | $27.37 (+82%) |
| … Sonnet 5.5 / Haiku 5.5 | $7.51 / $2.34 | $13.69 (+82%) / $6.06 (+159%) |

Neither version declares a break it does not make or makes one it does not
declare (0 undeclared breaks in both). The 200K control (`claude-sonnet-4-5`)
and Sonnet 5.5 with the 1M beta header are identical in both trees.

The last two rows go the other way. v1.3.0 keeps far more verbatim context
for most of the session, so cache reads nearly triple. The net cost depends on
the threshold:

| Sonnet 5.5, cache read + write | pct 25 | pct 50 | pct 70 | pct 85 |
|---|---:|---:|---:|---:|
| Epochs, v1.2.2 → v1.3.0 | 262 → 5 | 142 → 1 | 32 → 1 | 11 → 1 |
| Dollars, v1.2.2 → v1.3.0 | $12.51 → $8.33 | $9.87 → $11.68 | $7.51 → $13.69 | $7.33 → $16.60 |

With no rescue at all, the same session costs $17.90 on Sonnet 5.5 ($35.79 on
Opus 5.5). Rescue is now a late safety valve near the real window instead of
an early, repeated compactor. An operator who wants v1.2.2's lower
steady-state cost on a 1M model can set a lower `--rescue-pct`.

### Dollar figures (`cost_accuracy.py`)

Two 60-request usage profiles (seeds 20261205 and 20261206; the second has 44
requests above 100K prompt tokens) are priced by each tree's scorecard, usage
summary and `ctx gain`. The runner compares them with a per-request hand
computation from v1.3.0's price table.

| Model | v1.2.2 scorecard, typical (long-context) | v1.3.0 |
|---|---:|---:|
| `claude-opus-5-5` | 4.63× too high (5.33×) | exact |
| `claude-sonnet-5-5` | 1.85× (2.13×) | exact |
| `claude-haiku-5-5` | 10.00× (2.47×) | exact |
| `claude-opus-4-5` | 3.00× (3.00×) | exact |
| `claude-sonnet-4-5`, `claude-haiku-4-5` | exact | exact |

`ctx gain`'s "spend avoided" figure falls by 73% for Opus 5.5, 33% for Sonnet
5.5, 90% for Haiku 5.5 and 67% for Opus 4.5, because v1.2.2 overstated it. An
unknown model id is now listed in `unpriced_models` instead of being priced
silently at a fallback rate. Where only aggregate usage exists, a long-prompt
Haiku 5.5 session is priced at the base card (4.04× too low in the usage
summary); v1.3.0 names this in `pricing_caveats`. The scorecard, which has
per-request usage, is exact. The check uses v1.3.0's own price table, so it
shows that the code applies the table correctly, not that the table matches
the provider. The table was checked against the live pricing page on
2026-12-05 (see the [CHANGELOG](../CHANGELOG.md)), not by this eval.

### Digests (`digest_quality.py`)

| | v1.2.2 | v1.3.0 |
|---|---:|---:|
| Planted needles at 2×/10×/100× cap meeting the [`digest-needle`](../tests/test_digest_needles.py) contract | 18 of 27 | 27 of 27 |
| Traceback needles with the `ValueError:` line shown | 0 of 9 | 9 of 9 |
| Needles whose decisive line is neither shown nor addressed | 9 of 27 | 0 of 27 |
| Digest bytes, 27 needle cells | 18,173 | 19,753 (+8.7%) |
| Digest bytes, 38 realistic outputs (1,012,818 raw bytes), `ctx run` | 56,773 | 57,999 (+2.2%) |
| Same corpus through the PostToolUse hook | 133,864 | 135,090 (+0.9%) |

35 of the 38 corpus digests are byte-identical. Two Python tracebacks change
with no change in size. The third is an adversarial log of 300 distinct
`E   ValueError:` lines, whose digest grows from 975 to 2,113 bytes. The
needle cells that grow are the trace cells, which now keep the exception
line. Part of the corpus comes from live commands (`ps aux`, `pip list`, real
pytest runs), so its absolute byte totals depend on the machine; the
differences between trees do not.

### Wall-clock time

Each timing runner interleaves the arms, alternating which goes first,
discards warm-up runs, and reports medians. Each arm's samples are split two
ways, first half against second half and even against odd. The noise floor is
the largest difference between the medians of those halves, over both splits
and both arms. A row reads `faster` or `slower` only when the median
difference is more than twice the floor.

**Hooks** (`timing_hook.py`). Eight PreToolUse and PostToolUse cases plus
`import ctx.hook`, each measured in two regimes: with no `.pyc` files (every
call compiles ctx, about 100–120 ms per small hook call) and with warm `.pyc`
files (about 32–37 ms). 17 of 18 rows read within noise, with median deltas
from −1.7% to +3.5%. The one exception is PostToolUse on a
174 KB Bash result in the no-`.pyc` regime, which read `slower`: +34 ms on the
medians, but +5.9 ms paired by round, and −2.2 ms in the warm regime. Its 20
samples per arm fall into two clusters, around 360 ms and 420 ms, and the two
arms' medians landed in different clusters. A second run of the hook runner,
made alone straight afterwards, read that row within noise (+9.0 ms on the
medians, +0.02 ms paired). Instead, a different row read `slower`: the
no-`.pyc` PreToolUse Read of a 102 KB file, +2.1 ms (+1.4%), which had
read −0.1 ms in the first run. No row read slower in both runs, so neither
is counted as a regression. The record keeps both runs.

**Git** (`timing_safegit.py`). In v1.3.0 every sidecar git call goes through
`ctx.safegit`. Five of seven call sites read `faster`, by 0.12 to 0.60 ms per
call (3% to 8%); the other two lean the same way, within noise. The
diagnostic rows show why: when v1.2.2's code is given the absolute path to
git instead of looking `git` up on `PATH`, all seven sites are within noise of
v1.3.0. The gain comes from calling git by absolute path, so its size depends
on how long `PATH` is. In the same process, `safegit.run` costs the same as a
bare absolute-path call, within noise, on all three cases measured.

**Rescue state** (`timing_rescue_save.py`). This is the one area that is
measurably slower, and it is the cost of the crash-safety work: v1.3.0 fsyncs
and atomically renames each blob and each `rescue.json`, keeps a last-good
copy, holds a writer lock, and checks every archived blob (size, then
SHA-256) before it re-sends that blob's stub. v1.2.2 did none of these; it
only checked that the blob file existed.

| Operation | v1.2.2 | v1.3.0 |
|---|---:|---:|
| Open an epoch that elides 5 / 50 blocks of 16 KB | 1.9 / 7.5 ms | 4.9 / 33.3 ms |
| Open a second epoch, 5 / 50 more blocks | 2.2 / 14.3 ms | 6.3 / 47.1 ms |
| Steady rescued request, 5 elided blocks | 1.1–1.3 ms | 1.2–1.4 ms (within noise) |
| Steady rescued request, 50 elided blocks | 4.6–4.9 ms | 5.7–6.1 ms (3 of 4 rows `slower`) |
| Save `rescue.json` (5 / 50 ordinals) | 0.29 / 0.48 ms | 1.18 / 1.28 ms |
| Write one new 16 KB blob | 0.47 ms | 1.24 ms |
| Construct `RescueState` (empty / 50 ordinals) | 0.05 / 0.18 ms | 0.37 / 0.30 ms |

These are per-call costs inside the proxy, against model calls that take
seconds. In the 360-turn session above at `--rescue-pct 70`, v1.3.0 opens 1
epoch where v1.2.2 opened 32. fsync cost depends on the disk; this VM's is
fast.

**CLI and doctor** (`timing_doctor.py`). `ctx --version` (47 ms), `ctx doctor`
text and JSON (364–384 ms), `ctx get --lines` (147–150 ms) and `ctx q` (315
ms): all five within noise. v1.3.0's doctor has one more row, `git hardening`.

**Background jobs** (`timing_jobs.py`). Launch, wait, status, end-to-end
throughput and in-process `job_status` / `finalize_job`, for 1 MB, 20 MB and
100 MB outputs and a 20 MB output with a 4 MiB cap: all 40 rows within noise.
Only v1.3.0 writes the checkpointed tail spool, and the captured output is
identical between the trees. No job process was left running after any
sample.

## Limits

- The sessions and usage profiles are synthetic and seeded. They exercise the
  real code paths, but they are not recorded traffic.
- Token counts are `bytes // 4` except the tiktoken rows in the digest
  runner, which use `cl100k_base` as a proxy; it is not Claude's tokenizer.
- The rescue and cost runners model prompt caching and usage from the
  request bodies. They do not read provider billing, and no live session was
  run.
- Timing comes from one run on one VM. `within noise` means a difference
  smaller than this machine and sample count can resolve, not proof that
  there is none, and a row near the 2× line can flip between runs.
