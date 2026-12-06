# v1.2.2 → v1.3.0 release delta: receipt, 2026-12-06

**Date:** 2026-12-06 · **Runners:** [`release_delta/`](release_delta/) (model-free) · **Record:** [`release-delta-1.3.0-2026-12-06.json`](release-delta-1.3.0-2026-12-06.json)

**No model was called and no provider billed anything.** The base arm is the
v1.2.2 tag (`627db89`); the head arm is the v1.3.0 tag (`d394c23`). Each
runner drives each tree's own code in its own process, records the arm's
`ctx.__file__`, and fails if it is not under that arm's `--src`. Tokens are
`bytes // 4` (ctx's own estimator) unless a row says otherwise. Dollars come
from the price table, not from billing.

The nine runners were run once each, one at a time, on an otherwise idle
4-core Linux VM (Python 3.13.18, git 2.43.0), from runner commit `c2fda13`.
The hook runner was then run a second time on its own, after the full run
had finished (see [Hooks](#wall-clock-time)).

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
runner's needle byte and pass/fail rows; its tiktoken needle count moved by
24–29 tokens. Its corpus totals moved by a few hundred bytes, because part of
that corpus comes from live commands, but the differences between the trees
did not change. The record holds every runner's `summary.json` and the
second hook run.

## Summary

| Area | v1.2.2 | v1.3.0 |
|---|---|---|
| Context window read for Opus 5.5, Sonnet 5.5, Haiku 5.5 (no 1M beta header, no `[1m]` id) | 200,000 | 1,000,000 |
| Pressure warnings (statusline, doctor, guard, ladder, rescue) while the real window is under 70% | 9 of 12 cells | 0 of 12 |
| Guard-hook shaping (Read rewrite, `head` deny, Bash digest) at a real 70% or more | 6 of 6 cells, guard budgets cut to a quarter | 3 of 6 (950K only), guard budgets cut to half |
| Prompt tokens for one 12 KB Bash result at 250K | 266 (digest) | 3,000 (whole result) |
| Opt-in rescue at `--rescue-pct 70`, 360-turn session on a 1M model: epochs (prompt-cache breaks) | 32 | 1 |
| … cache read + write cost of that synthetic session, Sonnet 5.5 | $7.51 | $13.69 (1.8×; 1.16× to 2.2× by session length) |
| Scorecard cost error, Opus / Sonnet / Haiku 5.5, typical (long-context) profile | 4.63× / 1.85× / 10.00× (5.33× / 2.13× / 2.47×) too high | exact |
| Planted needles meeting v1.3.0's digest contract | 18 of 27 | 27 of 27 |
| Hook, CLI, doctor and background-job wall time | | no consistent change |
| Git call sites, 300-file repo without fsmonitor | | 5 of 7 faster by 0.12–0.60 ms per call; 2 within noise |
| Rescue: opening an epoch / a steady request with 50 elided blocks | | 3–33 ms / about 1.2 ms slower |

**What got better.** v1.3.0 reads the real window of the 1M-context models,
so the warnings, guard budgets, smaller digests and opt-in rescue that v1.2.2
set off from about 14% of the real window (140K tokens, which it took for 70%
of 200K) no longer fire below 70%. Scorecard dollars are now exact against the
price table, and so is `ctx gain` at the base input rate. Planted traceback
needles now keep their final exception line (0 of 9 → 9 of 9); on the
corpus's 20 traceback items nothing changed.

**What costs more.**

- From about 14% to 70% of a 1M window, tool results up to the normal 16 KB
  cap now reach the model whole instead of as digests: 3,000 tokens instead of
  266 for a 12 KB Bash result at 250K. Larger results are still digested, but
  the digests are bigger: `ctx run` shows 310 / 363 tokens instead of 135 /
  146 for 10 KB / 100 KB outputs at 250K. v1.2.2 shrank them because it
  misread the window; no runner prices the extra tokens over a session. On
  Haiku 5.5 the extra tokens arrive when the prompt is already past 100K, so
  each is billed at the 5× long-context rate.
- With opt-in rescue at `--rescue-pct 70`, the 360-turn synthetic session's
  cache read + write cost is 1.8× on Opus and Sonnet 5.5 and 2.6× on Haiku
  5.5, because v1.3.0 keeps far more context verbatim. On Sonnet the ratio
  runs from 1.16× to 2.2× depending on where the session ends (see
  [Lossless rescue](#lossless-rescue)).
- At a real 70% or more, v1.3.0's guard hook shapes output later and less
  hard than v1.2.2's did.
- Rescue's crash-safety work makes opening an epoch of 5–50 blocks 3–33 ms
  slower on this VM's disk, and more on a slower one; the session's one
  278-block epoch was not timed. Every later rescued request re-checks every
  archived blob: about 1.2 ms more per request at 50 blocks, growing with the
  number of blobs.
- v1.3.0 turns `core.fsmonitor` off on every git call, so on a large repo
  that relies on fsmonitor, `git status`-based calls may be slower. This was
  not measured.
- Where only aggregate usage exists, a long-prompt Haiku 5.5 session is now
  priced too low instead of too high (see [Dollar figures](#dollar-figures-cost_accuracypy)).

## Results

### Window size and pressure signals (`pressure_signals.py`)

v1.2.2's proxy assumed a 200K window for nearly every model; its only route
to 1M was a Sonnet 5 session that sent the 1M beta header or used a `[1m]` id.
v1.3.0 reads the window from the model catalog, so Opus 4.6+, Sonnet 4.6+,
Haiku 5.5 and Fable/Mythos read as 1M with or without the header. No shipped
catalog row sets a separate 1M window, so in v1.3.0 the header and `[1m]` no
longer change any model's window.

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
| Warnings at a real 70% or more (statusline mark, doctor, guard flag, ladder rung, rescue; 6 cells at 700K and 950K) | 6 of 6 | 6 of 6 |
| Guard-hook shaping at a real 70% or more (Read rewrite, `head` deny, Bash digest) | 6 of 6 | 3 of 6 (950K only) |
| `ctx run` inline threshold / `ctx get` budget cut at a real 70% or more | 6 of 6 | 6 of 6, to the same values |
| Guard budgets at 950K: inline bytes / head-tail lines | 4,096 / 100 | 8,192 / 200 |

v1.2.2 fired early. v1.3.0 still raises every warning at a real 70% or more.
From exactly 70% it lowers `ctx run`'s inline threshold (24,576 → 8,192 bytes)
and `ctx get`'s result budget (2,800 → 1,200 tokens) to the values v1.2.2
used. Its guard hook waits until above 70% and cuts less hard: the guard's
tightening ramps from nothing at exactly 70% to half of the normal budgets at
95%, where v1.2.2 was already at its quarter floor. At 950K the measured Read
rewrite, `head` deny and 12 KB Bash digest are the same in both trees. One
pressure-driven change still fires below 70%: v1.3.0's digest engagement
lines start at 35% of the window (3 of 12 cells, at 400K; v1.2.2: 12 of 12).

The 200K control (`claude-sonnet-4-5` at 100K and 180K) and the beta-header
arm (250K and 700K) give the same values in both trees, apart from v1.3.0's
new `window_known` field.

### Lossless rescue (`rescue_1m.py`)

A synthetic 360-turn agent session (seed 20261205) grows to 897,401 raw prompt
tokens. Every request goes through the tree's real `RescueState.maybe_rescue`
with the `window_pct` the real proxy observer computes, and prompt-cache
breaks are counted with [`prefix_break.py`](prefix_break.py) in both arms.
The rescue state directory uses the real `ctx wrap` layout, so stubs carry a
short workspace-relative path. `--rescue-pct` has no default: rescue is off
unless set. 70 is the value most of the repository's rescue tests use; it is
not a recommended setting.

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

The last five rows go the other way. v1.3.0 keeps far more context verbatim,
so cache reads nearly triple. Cache writes, about half of v1.2.2's bill, do
not grow: the organic writes are the same in both trees and the forced ones
fall 83%. So the total is 1.8×. Haiku 5.5 rises most, for two reasons of about
equal weight. Its cache-write rate is only 12.5× its cache-read rate (25× on
Opus and Sonnet 5.5), so the writes v1.3.0 avoids save less: 2.2× at base
rates alone. Its 5× long-context rate then applies to 310 of v1.3.0's 360
requests against 251 of v1.2.2's, which takes it to 2.6×. The ratio also depends on how long the session runs. On Sonnet
5.5 it is 1.16× after 100 requests, 2.2× just before v1.3.0's one epoch
(request 284), and 1.8× at the end. A session that never reaches 70% of 1M is
never rescued by v1.3.0 and pays the full no-rescue cost.

The epoch logic is the same in both trees; what changed is the window the
proxy reads. The threshold changes the result:

| Sonnet 5.5, cache read + write | pct 25 | pct 50 | pct 70 | pct 85 |
|---|---:|---:|---:|---:|
| First epoch at request, v1.2.2 → v1.3.0 | 23 → 112 | 51 → 205 | 69 → 285 | 82 → 339 |
| Epochs, v1.2.2 → v1.3.0 | 262 → 5 | 142 → 1 | 32 → 1 | 11 → 1 |
| Dollars, v1.2.2 → v1.3.0 | $12.51 → $8.33 | $9.87 → $11.68 | $7.51 → $13.69 | $7.33 → $16.60 |

With no rescue at all, the same session's cache read + write costs $17.90 on
Sonnet 5.5 ($35.79 on Opus 5.5). v1.2.2's `--rescue-pct 70` on a 1M model
actually fired at about 14% of the real window (142,516 tokens). In v1.3.0
the lowest threshold run, 25, costs $8.33 on Sonnet 5.5, still 11% more than
v1.2.2 at 70. Thresholds below 25 were not measured; matching v1.2.2's cost
would bring back its repeated epochs and cache breaks.

### Dollar figures (`cost_accuracy.py`)

Two 60-request usage profiles (seeds 20261205 and 20261206; the second has 44
requests above 100K prompt tokens) are priced by each tree's scorecard and
usage summary. The runner compares them with a per-request hand computation
from v1.3.0's price table.

| Model | v1.2.2 scorecard, typical (long-context) | v1.3.0 |
|---|---:|---:|
| `claude-opus-5-5` | 4.63× too high (5.33×) | exact |
| `claude-sonnet-5-5` | 1.85× (2.13×) | exact |
| `claude-haiku-5-5` | 10.00× (2.47×) | exact |
| `claude-opus-4-5` | 3.00× (3.00×) | exact |
| `claude-sonnet-4-5`, `claude-haiku-4-5` | exact | exact |

`ctx gain` is run on 40 seeded telemetry events (1,873,656 estimated tokens
saved) and compared with those tokens times the table's input rate. Its
"spend avoided" figure falls by 73% for Opus 5.5, 33% for Sonnet 5.5, 90% for
Haiku 5.5 and 67% for Opus 4.5, because v1.2.2 overstated it.

A model id that matches no row of the table (the runner used
`claude-nonesuch-9` and `acme-model-1`) is still priced at the fallback rate
($3 / $15 per MTok), and v1.3.0 now names it in `unpriced_models`. The runner
checked the names on the scorecard, and that the field is present on the
usage summary and `ctx gain`. An unlisted id that contains `opus`, `sonnet`
or `haiku`, such as a future `claude-opus-6`, instead matches the old generic
family row ($15 / $75 for Opus) and is not flagged.

Where only aggregate usage exists, Haiku 5.5's long-context rate cannot be
applied, in the usage summary or in `ctx gain`. On the long-prompt profile the
usage summary goes from 2.47× too high in v1.2.2 to 4.04× too low in v1.3.0
(at most 5× on any session). v1.3.0 adds
a fixed `pricing_caveats` entry to every Haiku 5.5 aggregate, but the entry
gives neither the direction nor the size. Because v1.3.0 lets Haiku 5.5
prompts grow far past 100K, use the scorecard, which has per-request usage
and is exact, for Haiku spend.

The check uses v1.3.0's own price table, so it shows that the code applies
the table correctly, not that the table matches the provider. Every
versioned Claude row of the table was checked against the live pricing page
on 2026-12-05 (see the [CHANGELOG](../CHANGELOG.md)), not by this eval.

### Digests (`digest_quality.py`)

The needle contract is v1.3.0's own
[`digest-needle`](../tests/test_digest_needles.py) test, applied to both
trees.

| | v1.2.2 | v1.3.0 |
|---|---:|---:|
| Planted needles at 2×/10×/100× cap meeting the contract | 18 of 27 | 27 of 27 |
| Planted traceback needles with the `ValueError:` line shown | 0 of 9 | 9 of 9 |
| Needles whose decisive line is neither shown nor addressed | 9 of 27 | 0 of 27 |
| Corpus traceback items with the exception line visible (crude substring check), `ctx run` / hook | 11 / 19 of 20 | 11 / 19 of 20 |
| Digest bytes, 27 needle cells | 18,173 | 19,753 (+8.7%) |
| Digest bytes, 38 corpus outputs incl. 3 synthetic stress logs (1,012,818 raw bytes), `ctx run` | 56,773 | 57,999 (+2.2%) |
| Same corpus through the PostToolUse hook | 133,864 | 135,090 (+0.9%) |

The traceback gain shows on the planted needles. On the corpus's 20
traceback items (16 from live runs, 2 replayed, 2 synthetic service logs),
the exception line is found equally often in both trees; through `ctx run`,
single-failure pytest output still loses it in both.

With the run id masked, 35 of the 38 corpus digests are byte-identical. Two
Python tracebacks change with no change in size. The third is an adversarial
log of 300 distinct `E   ValueError:` lines, whose digest grows from 1,007 to
2,233 bytes (1,006 to 2,232 through the hook). That one input accounts for
the whole +1,226 bytes on both paths; without the stress logs, both totals
are unchanged. The needle cells that grow are the trace cells, which now keep
the exception line. Part of the corpus comes from live commands (`ps aux`,
`pip list`, real pytest runs), so its absolute byte totals depend on the
machine; the differences between trees do not.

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
from −1.7% to +3.5%. The one exception is PostToolUse on a 164 KB Bash result
(10× the cap; a 174 KB hook payload) in the no-`.pyc` regime, which read
`slower`: +34 ms on the medians, but +5.9 ms paired by round, and −2.2 ms in
the warm regime. Its 20 samples per arm fall into two clusters, about 355–395
ms and 410–455 ms. 13 of v1.3.0's samples fell in the slower cluster against
8 of v1.2.2's, so the medians landed in different clusters; v1.3.0 was slower
in 14 of 20 rounds.

A second run of the hook runner, made alone after the full run had finished,
read that row within noise (+9.0 ms on the medians, +0.02 ms paired). Instead,
a different row read `slower`: the no-`.pyc` PreToolUse Read of a 102 KB
file, +2.1 ms (+1.4%), which had read −0.1 ms in the first run. No row read
slower in both runs, so neither is counted as a regression.

**Git** (`timing_safegit.py`). In v1.3.0 every sidecar git call goes through
`ctx.safegit`. Five of seven call sites read `faster`, by 0.12 to 0.60 ms per
call (3% to 8%); the other two lean the same way, within noise. Part of the
gain has a measured cause: v1.2.2 looks `git` up on `PATH` for every spawn,
and v1.3.0 runs it by absolute path. The runner's diagnostic re-times v1.2.2's
code with git's absolute path. That alone saves 0.07–0.19 ms per spawn across
the call sites, but the saving is resolved only at `_git_toplevel` (−0.13
ms). What remains between that patched v1.2.2 and v1.3.0 is within noise at
all seven sites, though that noise bar is wider than most of the gaps, so this
run cannot say how much of the rest is real.
`safegit.run` itself costs the same as a bare absolute-path call, within
noise, in all three cases measured. These timings come from a 300-file repo
with no fsmonitor. v1.3.0 turns `core.fsmonitor` off on every git call, so on
a large repo that relies on fsmonitor, status-based calls may be slower; that
was not measured.

**Rescue state** (`timing_rescue_save.py`). This is the one area that is
measurably slower, and it is the cost of the crash-safety work. v1.2.2
already wrote blobs and `rescue.json` atomically (temporary file, then
`os.replace`), and saved `rescue.json` under an in-process lock. v1.3.0 also
fsyncs each blob and each `rescue.json`, and fsyncs the directory after each
blob's rename and once after each save. It keeps a last-good copy of
`rescue.json` and holds a cross-process writer lock. Before
it re-sends a blob's stub, it checks the archived blob (size, then SHA-256),
where v1.2.2 only checked that the file existed.

| Operation | v1.2.2 | v1.3.0 |
|---|---:|---:|
| Open an epoch that elides 5 / 50 blocks of 16 KB | 1.9 / 7.5 ms | 4.9 / 33.3 ms |
| Open a second epoch, 5 / 50 more blocks | 2.2 / 14.3 ms | 6.3 / 47.1 ms |
| Steady rescued request, 5 elided blocks | 1.1–1.3 ms | 1.2–1.4 ms (within noise) |
| Steady rescued request, 50 elided blocks | 4.6–4.9 ms | 5.7–6.1 ms (3 of 4 rows `slower`) |
| Save `rescue.json` (5 / 50 ordinals) | 0.29 / 0.48 ms | 1.18 / 1.28 ms |
| Write one new 16 KB blob | 0.47 ms | 1.24 ms |
| Construct `RescueState` (empty / 50 ordinals) | 0.05 / 0.18 ms | 0.37 / 0.30 ms |

Opening an epoch costs two fsyncs per newly archived blob (file and
directory) plus a few for the save, so the 50-block rows include about 100
fsyncs. This VM's virtual disk makes fsync cheap, about 0.25 ms each judging
by these rows. On a physical or network disk the epoch and save rows can be
many times larger. The steady rows do no fsync and transfer better, though
the blobs they re-read and hash were in the page cache. In the
360-turn session above at `--rescue-pct 70`, v1.3.0 opens 1 epoch where
v1.2.2 opened 32. That one epoch elides 278 blocks (2.4 MB) at once, more
than any epoch timed here, so its cost was not measured, and every later
request re-checks all 278 blobs.

**CLI and doctor** (`timing_doctor.py`). `ctx --version` (47 ms), `ctx doctor`
text and JSON (364–384 ms), `ctx get --lines` (147–150 ms) and `ctx q` (315
ms): all five within noise. These were measured with no `.pyc` files, so every
call compiles ctx, and an installed package is faster. `ctx doctor` was timed
on its failing path (no agent wrapped; exit 1 in both trees). v1.3.0's doctor
has one more row, `git hardening`.

**Background jobs** (`timing_jobs.py`). Launch, wait, status, end-to-end
throughput and in-process `job_status` / `finalize_job`, for 1, 20 and 100 MiB
outputs and a 20 MiB output with a 4 MiB cap: all 40 rows within noise. One
row leans clearly toward v1.3.0: in-process `job_status` with the 4 MiB cap,
2.92 → 2.41 ms, faster in 39 of 40 rounds. Only v1.3.0 has the checkpointed
tail spool, and it runs only in the 100 MiB and 4 MiB-cap cells; the other two
stay inside the head half of the default 64 MiB cap. The job summary each tree
prints (line count, bytes captured) is identical between the trees; the stored
bytes were not compared. No job process was left running after any sample.

## Limits

- The sessions and usage profiles are synthetic and seeded. They exercise the
  real code paths, but they are not recorded traffic.
- Token counts are `bytes // 4` except the tiktoken rows in the digest
  runner, which use `cl100k_base` as a proxy; it is not Claude's tokenizer.
- The rescue runner models prompt caching and usage from the request
  bodies; the cost runner prices synthetic per-request usage records. The
  rescue cost model assumes the cache never expires and never partially hits,
  and counts only cache read and write dollars (no output, no uncached
  input). Averaged over the session, a cache lapse would cost about 2.9× as
  much in v1.3.0, whose prompts are larger (0.9× to 5.8× depending on when it
  happens). Neither runner reads provider billing, and no live session was
  run.
- No model was called, so the effect of sending larger prompts and whole tool
  results on task quality and latency is not measured.
- Timing comes from one run per runner on one VM (two runs for the hook
  runner), with a fast virtual disk. `within noise` means a difference smaller
  than this machine and sample count can resolve, not proof that there is
  none, and a row near the 2× line can flip between runs.
