# Unreleased fixes vs v1.2.2 and v1.3.0: release-delta receipt, 2026-12-06

**Date:** 2026-12-06 · **Runners:** [`release_delta/`](release_delta/) (model-free) · **Record:** [`release-delta-unreleased-2026-12-06.json`](release-delta-unreleased-2026-12-06.json)

**No model was called and no provider billed anything.** This receipt
measures the fixes listed under `[Unreleased]` in the
[CHANGELOG](../CHANGELOG.md), which answer the regressions the
[v1.2.2 → v1.3.0 receipt](release-delta-1.3.0-2026-12-06.md) measured. There
are three trees:

- **v1.2.2**: the tag, `627db89`.
- **v1.3.0**: the tag, `d394c23`.
- **fixed**: commit `f6c6d17` (pull request #85), which is v1.3.1 plus the
  unreleased fixes. Its `ctx.__version__` still reads `1.3.1`. For the git
  timing runner alone, the fixed tree is `56a0e58`, the PR's head:
  `f6c6d17` plus test fixes (`b61ceec`) and a change to `safegit.argv`
  (`f113061`, `56a0e58`), which skips the fsmonitor answer for subcommands
  that never use it.

Each runner was run twice with `f6c6d17` as head, once against each base.
The git timing runner was also run four times with `56a0e58` as head, twice
against each base; those are the runs reported under [Git](#wall-clock-time).
Everything else is as in the v1.3.0 receipt: each runner drives each
tree's own code in its own process and checks the arm's `ctx.__file__`, tokens
are `bytes // 4` unless a row says otherwise, and dollars come from the price
table.

The four deterministic runners were also run with v1.3.1 (`6cbcab1`) as base.
Every row's base value matched v1.3.0's, apart from a tiktoken count, which
moves by up to about 15 tokens from run to run, and rows built partly from
live commands (`ps aux`, `cargo test`, see [Digests](#digests-digest_qualitypy)).
v1.3.1 changed only `orchestrator.py` and `relay.py`, which no runner drives.
The timing runners were not run against v1.3.1.

The runs were made one at a time on an otherwise idle 4-core Linux VM
(Python 3.13.18, git 2.43.0), with the runners as of `99c06dc` (unchanged
through `56a0e58`). Every tree's `__pycache__` was removed before each timing
runner.

```bash
git fetch --tags origin
git worktree add ../sj-v1.2.2 v1.2.2
git worktree add ../sj-v1.3.0 v1.3.0
git worktree add ../sj-v1.3.1 v1.3.1
git worktree add ../sj-fixed f6c6d17
git worktree add ../sj-fixed-git 56a0e58
for base in v1.2.2 v1.3.0 v1.3.1; do
  for r in cost_accuracy pressure_signals rescue_1m digest_quality; do
    python evals/release_delta/$r.py \
      --base-src ../sj-$base/src --head-src ../sj-fixed/src --out-dir /tmp/sj-delta/$base
  done
done
for r in timing_rescue_save timing_safegit timing_hook timing_doctor timing_jobs; do
  for base in v1.2.2 v1.3.0; do
    find ../sj-v1.2.2 ../sj-v1.3.0 ../sj-fixed -name __pycache__ -prune -exec rm -rf {} +
    python evals/release_delta/$r.py \
      --base-src ../sj-$base/src --head-src ../sj-fixed/src --out-dir /tmp/sj-delta/$base
  done
done
for run in 1 2; do
  for base in v1.2.2 v1.3.0; do
    find ../sj-v1.2.2 ../sj-v1.3.0 ../sj-fixed-git -name __pycache__ -prune -exec rm -rf {} +
    python evals/release_delta/timing_safegit.py \
      --base-src ../sj-$base/src --head-src ../sj-fixed-git/src --out-dir /tmp/sj-git-$run/$base
  done
done
```

In its second round, the git timing runner ran against v1.3.0 first.

## Summary

| Area | v1.2.2 | v1.3.0 | fixed |
|---|---|---|---|
| Context window read for Opus, Sonnet and Haiku 5.5 (no 1M beta header, no `[1m]` id) | 200,000 | 1,000,000 | 1,000,000 |
| Statusline warning mark (fallback path: no host `used_percentage`) while the real window is under 70% | 9 of 12 cells | 0 of 12 | 0 of 12 |
| Output trimming (guard budgets, `ctx run` and `ctx get` caps, ladder, opt-in rescue at 70) starts at | 140K prompt tokens (70% of a 200K window it misread) | 700K (70% of 1M) | 140K (70% of a 200K working budget) |
| Digest engagement starts at (half that line) | 70K | 350K | 70K |
| Prompt tokens for one 12 KB Bash result at 250K | 266 (digest) | 3,000 (whole result) | 266 (digest) |
| Opt-in rescue at `--rescue-pct 70`, 360-turn session: epochs (prompt-cache breaks) | 32 | 1 | 32 |
| … cache read + write cost, Sonnet 5.5 (Opus / Haiku 5.5) | $7.51 ($15.02 / $2.34) | $13.69 ($27.37 / $6.06) | $7.51 ($15.02 / $2.34) |
| Scorecard cost error, Opus / Sonnet / Haiku 5.5, typical profile | 4.63× / 1.85× / 10.00× too high | exact | exact |
| Haiku 5.5 usage summary from aggregate usage, long-prompt profile | 2.47× too high | 4.04× too low | 1.07× too high |
| Planted needles meeting the digest contract | 18 of 27 | 27 of 27 | 27 of 27 |
| Rescue: open an epoch that elides 50 blocks (compare within a run) | 8.0 ms | 66.5 ms (33.3 ms in the v1.3.0 receipt's run) | 21.8 ms in the run against v1.2.2 (2.7× slower), 25.5 ms in the run against v1.3.0 (2.6× faster) |
| Rescue: steady request with 50 elided blocks | | | about 2 ms slower than v1.2.2, same as v1.3.0 (0.5 ms slower than v1.2.2 once the archive has settled) |
| Hardened git call (`safegit.run`) over a bare absolute-path call, `rev-parse` / `status` | | within noise of a bare call (v1.3.0 receipt) | 0.11–0.22 ms / 0.07–0.26 ms |
| Sidecar git call sites (7), two runs against each base | | 5 of 7 faster than v1.2.2, 2 within noise (v1.3.0 receipt) | within noise or faster than v1.2.2; against v1.3.0, within noise apart from `status` once (+0.41 ms), and 13 of 14 lean slower |
| Hook, CLI, doctor and background-job wall time | | | within noise of both, apart from one capped 20 MiB job against v1.2.2 (+6%) |

**What the fixes buy against v1.3.0.** For the three 5.5 models,
trimming is back where v1.2.2 had it: at 250K a 12 KB Bash result costs 266
prompt tokens instead of 3,000, and the opt-in rescue session at 70 costs
what it did in v1.2.2 ($7.51 on Sonnet 5.5 instead of $13.69). v1.3.0's
correct window stays, so the statusline and the checkpoint advice still do
not warn early, and so do its exact scorecard pricing and its digest
fixes. Aggregate Haiku 5.5 pricing goes from 4× too low to 7% too high on
the long-prompt profile. Opening a rescue epoch of 50 blocks is 2.4× to
2.6× faster than in v1.3.0.

**What still costs more than v1.2.2.**

- Rescue's crash safety, kept from v1.3.0: opening an epoch of 50 blocks
  takes 21.8 ms instead of 8.0, each save 1.2–2.1 ms more, and a steady
  request with 50 elided blocks about 2 ms more until the archive has
  settled, 0.5 ms more after. Only with `--rescue-pct` set.
- The digest of an adversarial log of 300 distinct errors is 1,226 bytes
  bigger, because it keeps more exception lines, as in v1.3.0.
- A 20 MiB job capped at 4 MiB read 6% slower end to end in the run against
  v1.2.2. Against v1.3.0, whose job code is the same, it was within noise.

**What costs more than v1.3.0.**

- Hardened git, by about 0.1–0.25 ms a call. Over two runs, 13 of the 14
  call-site comparisons lean slower than v1.3.0, mostly by 0.07–0.55 ms,
  and one crossed the noise bar once (`status`, +0.41 ms). Ad hoc A/B
  scripts outside the runners put about 0.08–0.10 ms of it on the 28
  `hook.<event>.enabled=false` keys, which turn off hooks defined in config
  that v1.3.0 let run on git 2.54 and later. For `status` and the other
  subcommands that compare the worktree with the index, they put about 0.06
  ms more on working out the fsmonitor setting. Against v1.2.2 every call
  site is within noise or faster.
- Below a `--rescue-pct` of about 50, rescue costs more than in v1.3.0, as
  it did in v1.2.2: at 25, $12.51 on Sonnet 5.5 against $8.33 (1.50×),
  because rescue opens an epoch on about three of every four requests once
  the prompt passes 50K tokens. From 50 up it costs less than v1.3.0, and
  85 is the cheapest threshold measured ($7.33).
- With `--rescue-pct` set, loading a rescue state of 50 ordinals takes 0.07
  ms more.

**Where the fixed tree differs from both.**

- Sonnet 5.5 sending the 1M beta header read as a 1M window in v1.2.2 and
  v1.3.0, so both trimmed it from 700K. The fixed tree trims it from 140K,
  like every 1M model; its rescue session at 70 costs $7.51 instead of
  $13.69.
- `CTX_WORKING_BUDGET_TOKENS=window` brings back v1.3.0's trimming. No
  runner measured that setting.
- v1.3.0 turned `core.fsmonitor` off on every git call. The fixed tree keeps
  git's own daemon where the config turns it on as a boolean, for the
  subcommands that compare the worktree with the index. That was not timed
  on a repository that uses the daemon.

## Results

### Window size and pressure signals (`pressure_signals.py`)

The fixed tree keeps v1.3.0's window: the proxy writes the real 1M window, so
`window_pct`, the statusline and the "consider ctx checkpoint" advice follow
it. Trimming follows a separate number, `budget_pct`: prompt tokens over a
working budget of `min(window, 200000)`, which `CTX_WORKING_BUDGET_TOKENS`
moves. On the three 5.5 models every trimming row is the same as v1.2.2's,
cell for cell.

| Signal | v1.2.2 | v1.3.0 | fixed |
|---|---:|---:|---:|
| `window_pct` written at 100K / 250K / 950K | 50 / 125 / 475 | 10 / 25 / 95 | 10 / 25 / 95 |
| Statusline warning mark while under 70% of the window (fallback path) | 9 of 12 | 0 of 12 | 0 of 12 |
| "consider ctx checkpoint" advice while under 80% of the window | 12 of 15 | 0 of 15 | 0 of 15 |
| `ctx doctor` reports "pressure active" while under 70% of the window | 9 of 12 | 0 of 12 | 9 of 12 (working budget) |
| Guard budgets tightened while under 70% of the window | 9 of 12 | 0 of 12 | 9 of 12 |
| Guard budgets at 250K: inline / tool output / session read bytes / head-tail lines | 4,096 / 4,096 / 65,536 / 100 | 16,384 / 16,384 / 262,144 / 400 | 4,096 / 4,096 / 65,536 / 100 |
| Guard budgets at 950K, same four | 4,096 / 4,096 / 65,536 / 100 | 8,192 / 8,192 / 131,072 / 200 | 4,096 / 4,096 / 65,536 / 100 |
| 12,000-byte Bash result at 250K, model-visible tokens | 266 (digest) | 3,000 (whole result) | 266 (digest) |
| 640-line, 12 KB Read at 180K | rewritten to 240 lines | whole file | rewritten to 240 lines |
| `head -n 300 big.txt` at 250K | denied | allowed | denied |
| `ctx run` digest of a 10 KB / 100 KB output at 250K, tokens | 133 / 143 | 307 / 361 | 133 / 143 |
| `ctx run` inline threshold at 250K, bytes | 8,192 | 24,576 | 8,192 |
| `ctx get` result budget at 250K, tokens | 1,200 | 2,800 | 1,200 |
| Pressure ladder rung at 250K | floor 1/4 | calm | floor 1/4 |
| Digest engagement lines while under 35% of the window | 9 of 9 | 0 of 9 | 9 of 9 |
| Opt-in rescue (`--rescue-pct 70`) firing while under 70% of the window | 9 of 12 | 0 of 12 | 9 of 12 |
| Warnings at a real 70% or more (6 cells at 700K and 950K) | 6 of 6 | 6 of 6 | 6 of 6 |

The model-visible text added in those cells is the same as v1.2.2's: a
60-token Read note and a 14-token `head` deny reason in each of the 9
tightened cells, plus up to 30 tokens of digest `next:` lines per digest in
the cells below 35% of the window (104 tokens at most in one cell).

`ctx doctor` now prints both numbers, for example `window=25% · working
budget=125% (pressure active, threshold=70%)` at 250K.

The 200K control (`claude-sonnet-4-5` at 100K and 180K) gives the same values
in all three trees, apart from v1.3.0's `window_known` field. The beta-header
arm does not: Sonnet 5.5 sending the 1M beta header read as a 1M window in
v1.2.2 too, so neither v1.2.2 nor v1.3.0 trimmed it at 250K. The fixed tree
trims it there, as it does every 1M model: 266 tokens for the 12 KB Bash
result instead of 3,000, `head -n 300` denied, rescue fires. At 700K all
three trees apply pressure, and the fixed tree's guard is at its quarter
floor where the other two had not started tightening.

### Lossless rescue (`rescue_1m.py`)

The same 360-turn synthetic session as in the v1.3.0 receipt (seed
20261205, 897,401 raw prompt tokens at the end), through each tree's real
`RescueState.maybe_rescue` and proxy, with prompt-cache breaks counted by
[`prefix_break.py`](prefix_break.py). The fixed tree hands rescue the
working-budget percentage. `--rescue-pct` still has no default.

| `--rescue-pct 70`, 1M models | v1.2.2 | v1.3.0 | fixed |
|---|---:|---:|---:|
| First epoch opens at request | 69 (142,516-token prompt) | 285 (700,641) | 69 (142,516) |
| Epochs, and prompt-cache prefix breaks | 32 | 1 | 32 |
| Tool blocks elided by the end | 366 | 278 | 366 |
| Cache-write tokens forced by breaks | 586,878 | 98,952 | 586,878 |
| Peak / mean prompt sent | 145,813 / 109,690 | 699,559 / 313,786 | 145,813 / 109,690 |
| Cache-read tokens, whole session | 38.0M | 112.0M | 38.0M |
| Cache read + write, whole session, Opus 5.5 | $15.02 | $27.37 | $15.02 |
| … Sonnet 5.5 / Haiku 5.5 | $7.51 / $2.34 | $13.69 / $6.06 | $7.51 / $2.34 |

Every rescue result for the three 5.5 models (without the beta header) is
identical between v1.2.2 and the fixed tree. Only the window the proxy
writes differs (200,000 in v1.2.2, 1,000,000 in the fixed tree), along with
the `window_known` field v1.2.2 lacks. No tree declares a break it does not make or makes one it does not
declare. The 200K control (`claude-sonnet-4-5`) is identical in all three.
With no rescue at all the session costs $35.79 / $17.90 / $8.23 (Opus /
Sonnet / Haiku 5.5).

The threshold still changes the result, and below about 50 the fixed tree
costs more than v1.3.0:

| Sonnet 5.5, cache read + write | pct 25 | pct 50 | pct 70 | pct 85 |
|---|---:|---:|---:|---:|
| First epoch at request, v1.2.2 / v1.3.0 / fixed | 23 / 112 / 23 | 51 / 205 / 51 | 69 / 285 / 69 | 82 / 339 / 82 |
| Epochs, v1.2.2 / v1.3.0 / fixed | 262 / 5 / 262 | 142 / 1 / 142 | 32 / 1 / 32 | 11 / 1 / 11 |
| Dollars, v1.2.2 / v1.3.0 / fixed | $12.51 / $8.33 / $12.51 | $9.87 / $11.68 / $9.87 | $7.51 / $13.69 / $7.51 | $7.33 / $16.60 / $7.33 |

At `--rescue-pct 25` the fixed tree, like v1.2.2, opens its first epoch at
request 23, once the prompt passes 50K tokens (25% of 200K), and 262 in all
over the 338 requests to the end, about three in four. Each epoch rewrites
the cache: $12.51 against v1.3.0's $8.33 (1.50×). Of the four
thresholds measured, 85 is the cheapest in the fixed tree and in v1.2.2.
A user who wants v1.3.0's behaviour can set `CTX_WORKING_BUDGET_TOKENS=window`;
no runner measured that setting, which `tests/test_working_budget.py` covers.

For Sonnet 5.5 with the 1M beta header, v1.2.2 and v1.3.0 open one epoch at
request 285 ($13.69); the fixed tree opens 32 from request 69 ($7.51), as
for every other 1M model.

### Dollar figures (`cost_accuracy.py`)

The same two 60-request profiles as in the v1.3.0 receipt, priced by each
tree and compared with a per-request hand computation from the fixed tree's
price table (the same rows as v1.3.0's).

| Model | v1.2.2 scorecard, typical (long-context) | v1.3.0 | fixed |
|---|---:|---:|---:|
| `claude-opus-5-5` | 4.63× too high (5.33×) | exact | exact |
| `claude-sonnet-5-5` | 1.85× (2.13×) | exact | exact |
| `claude-haiku-5-5` | 10.00× (2.47×) | exact | exact |
| `claude-opus-4-5` | 3.00× (3.00×) | exact | exact |
| `claude-sonnet-4-5`, `claude-haiku-4-5` | exact | exact | exact |

The usage summary, which has only aggregate usage, is where the fixed tree
differs from v1.3.0. With a request count (Claude Code's `num_turns`) it now
estimates the share of Haiku 5.5's long-context rate:

| Haiku 5.5 usage summary, vs the per-request sum | v1.2.2 | v1.3.0 | fixed |
|---|---:|---:|---:|
| Long-prompt profile (44 of 60 requests over 100K) | $1.3383 (2.47× too high) | $0.1338 (4.04× too low) | $0.5763 (1.07× too high) |
| Typical profile | $0.6001 (10.00× too high) | $0.0600 (exact) | $0.0600 (exact) |

The fixed tree's `pricing_caveats` entry says the figure is estimated and
can be up to 5× off either way. `ctx gain`, which has no request count,
still prices Haiku 5.5 at base rates; its caveat now says it may be up to 5×
low. Its "spend avoided" figures are the same as v1.3.0's.

Unknown ids (`claude-nonesuch-9`, `acme-model-1`) are named in
`unpriced_models` in v1.3.0 and the fixed tree. The fixed tree also names an
id that matches only a generic family row, such as `claude-opus-6`; this
runner does not exercise that case, which `tests/test_pricing_unpriced.py`
covers.

### Digests (`digest_quality.py`)

The fixed tree's digests are byte-identical to v1.3.0's on every row the
runner measures: 27 of 27 planted needles meet the contract (v1.2.2: 18), and
all 9 traceback needles show their `ValueError:` line (v1.2.2: 0).

Two runs, each against one base:

| | v1.2.2 → fixed | v1.3.0 → fixed |
|---|---:|---:|
| Planted needles meeting the contract | 18 → 27 of 27 | 27 → 27 of 27 |
| Traceback needles with the `ValueError:` line shown | 0 → 9 of 9 | 9 → 9 of 9 |
| Needle digest bytes, 27 cells | 18,173 → 19,753 | 19,753 → 19,753 |
| Corpus digest bytes through `ctx run`, 38 outputs | 59,670 → 60,896 | 60,751 → 60,751 |
| … without the 3 synthetic stress logs | 55,738 → 55,738 | 55,593 → 55,593 |
| Same corpus through the PostToolUse hook | 135,347 → 136,573 | 136,421 → 136,421 |
| Corpus digests that differ between the trees (run id masked) | 4 digests of 3 inputs | none |

The whole +1,226 bytes over v1.2.2 is the adversarial 300-distinct-error
stress log, whose digest keeps more exception lines, as in v1.3.0. Corpus
totals differ by up to a few hundred bytes from run to run (145 and 152
bytes between these two runs of the fixed tree, through `ctx run` and the
hook). They differ by 1.3–2.9 KB from the v1.3.0 receipt, whose raw corpus
was 58 KB smaller (1,012,818 against 1,071,014 bytes). Both gaps come from
the live commands in the corpus; the differences between trees do not
move.

### Wall-clock time

The timing runners are the v1.3.0 receipt's: arms interleaved, the arm
that goes first alternating, warm-ups discarded, medians reported. A row
reads `faster` or `slower` only when the median difference is more than
twice its noise floor (the largest gap between half-sample medians, over
two splits and both arms). The rescue, hook, doctor and job runners ran
once against each base, and the git runner twice, so a fixed-tree number
can differ between runs: compare within a run. v1.3.0's own times moved too:
opening an epoch of 50 blocks took 66.5 ms here and 33.3 ms in the v1.3.0
receipt's run.

**Rescue state** (`timing_rescue_save.py`). The fixed tree writes an
epoch's blobs as one batch, with one directory fsync before any stub is
sent instead of one per blob, and re-checks a blob it has already hashed by
file identity once the blob's timestamps have settled (50 ms on this
filesystem). The fsyncs of each blob and of `rescue.json`, the last-good
copy and the writer lock stay, as in v1.3.0.

| Operation, ms | v1.2.2 → fixed | v1.3.0 → fixed |
|---|---:|---:|
| Open an epoch that elides 5 / 50 blocks of 16 KB | 2.3 → 6.4 / 8.0 → 21.8 | 8.9 → 6.5 / 66.5 → 25.5 |
| Open a second epoch, 5 / 50 more blocks | 2.2 → 6.6 / 14.7 → 31.4 | 11.3 → 8.6 / 72.8 → 30.8 |
| Steady rescued request just after the epoch, 5 / 50 elided blocks | 1.1 → 1.4 / 4.8 → 6.8 | 1.6 → 1.7 (within noise) / 6.4 → 6.8 (within noise) |
| The same once the archive has settled, 5 / 50 blocks | 1.4 → 1.6 (within noise) / 5.2 → 5.8 | 1.5 → 1.5 (within noise) / 6.5 → 6.0 (within noise) |
| Save `rescue.json` (5 / 50 ordinals) | 0.31 → 1.95 / 0.55 → 2.69 | 1.98 → 2.03 (within noise) / 2.10 → 2.18 (within noise) |
| Write one new 16 KB blob | 0.63 → 2.48 | 1.84 → 2.03 (within noise) |
| Construct `RescueState`, empty / 50 ordinals | 0.06 → 0.27 / 0.20 → 0.39 (within noise) | 0.41 → 0.40 (within noise) / 0.27 → 0.33 (slower) |

Each figure marked `(within noise)` stayed inside the noise bar. Every other
figure crossed it: slower against v1.2.2, and faster against v1.3.0 unless
marked `(slower)`.

Against v1.3.0, opening an epoch is 1.3× to 2.6× faster and every other
row is within noise except constructing a state with 50 ordinals (+0.07
ms). Against v1.2.2 it is still the main measurably slower area (the only
other is one capped 20 MiB job, see Background jobs): an epoch
of 50 blocks takes 21.8 ms instead of 8.0, a steady request with 50
elided blocks about 2 ms more until the archive has settled and 0.5 ms
more after, and each save 1.2–2.1 ms more. That is the cost of the
crash-safety work v1.3.0 added and the fixed tree keeps. This VM's fsync
is cheap; on a slower disk the epoch and save rows grow. Rescue is opt-in:
none of this runs unless `--rescue-pct` is set.

**Git** (`timing_safegit.py`), at `56a0e58`. The seven sidecar call sites
run each tree's own code on a 300-file, 200-commit repository with no
fsmonitor. The isolation rows time the fixed tree's `safegit.run` against a
bare absolute-path git call in the same process. Each cell gives the two
runs' median deltas in ms (head minus base). A cell is marked when a row
crossed the noise bar; every unmarked cell is within noise.

| Call site, ms | v1.2.2 → fixed | v1.3.0 → fixed |
|---|---:|---:|
| `workspace._git_toplevel` (`rev-parse --show-toplevel`) | −0.15 / −0.05 | +0.18 / +0.17 |
| `Workspace.git_dirty` (`status --porcelain`) | −0.52 (faster) / −0.05 | +0.41 (slower) / +0.26 |
| `Workspace.list_files` (`ls-files -z`, with Python post-processing) | −0.05 / +0.32 | +0.35 / −0.23 |
| `searchq.history type:commit` (`log --grep --name-only`) | −0.43 (faster) / −0.23 | +0.07 / +0.31 |
| `searchq.history type:diff` (`log -G`) | −0.37 / +0.13 | +1.39 / +0.32 |
| `searchq.last_change` (`log -1 -- file`) | −0.38 / −0.22 | +0.27 / +0.07 |
| `searchq.last_change` with a line (`blame` and `show`, 2 spawns) | −0.62 / −0.59 | +0.55 / +0.32 |
| `safegit.run` over a bare call, `rev-parse HEAD` | +0.15 / +0.14 | +0.22 (slower) / +0.11 |
| … `status --porcelain` | +0.07 / +0.25 | +0.25 / +0.26 |
| … `log --grep` | +0.06 / +0.17 | +0.13 / +0.29 |

Against v1.2.2 every call site is within noise or faster. Against v1.3.0,
13 of 14 call-site cells lean slower, and only `status` crossed the bar,
once. The `log -G` cell at +1.39 ms sat well inside its noise bar of 2.85
ms (noise floor 1.42 ms). The
v1.3.0 receipt found `safegit.run` within noise of a bare call; in the fixed
tree it costs 0.11–0.22 ms more for `rev-parse` and 0.07–0.26 ms more for
`status`.

At `f6c6d17`, before the change to `safegit.argv`, `_git_toplevel` read
`slower` than v1.3.0 by 0.30 ms, and `safegit.run` cost 0.29–0.30 ms more
than a bare `rev-parse`. Those runs are in the record. The change hands
`rev-parse`, `log`, `show`, `blame`, `cat-file` and the like the prelude's
empty fsmonitor value without working out the setting. Off is always
safe.

Two ad hoc A/B scripts on this VM split the rest. They are not among the
runners. In 400 interleaved rounds of `status --porcelain`, the fixed tree's
`safegit.run` took 0.24 ms more than a bare call with only `PATH` in its
environment. Leaving out the 28 `hook.<event>.enabled=false` keys saved
about 0.075 ms of that, and skipping the fsmonitor answer (its memo check)
about 0.06 ms. Doing both saved about 0.15 ms. The same A/B on `rev-parse`
at `f6c6d17`, before the gate, put the fsmonitor answer at about 0.085 ms. In 500 rounds of
`rev-parse HEAD` with the safegit argv, the keys cost about 0.10 ms a
spawn: about 0.04 ms is the larger environment and the rest is git reading
them. Building that environment in Python costs about 14 µs in a tight
loop; the git timing runner, which times `safegit.env()` between git calls,
records 56–62 µs at `56a0e58`. The keys turn
off hooks defined in config, which `core.hooksPath` does not reach and
which v1.3.0 let run on git 2.54 and later. On git 2.54
and later, a subcommand that can fire a hook also pays for one more git
process to list them (see Limits).

**Hooks** (`timing_hook.py`). Eight PreToolUse and PostToolUse cases plus
`import ctx.hook`, each with no `.pyc` files (every call compiles ctx,
about 95–125 ms for a small hook call) and with warm `.pyc` files (about
36–46 ms): all 18 rows within noise in both runs, with median deltas from
−4.3% to +5.1% against v1.2.2 and from −2.5% to +6.2% against v1.3.0.

**CLI and doctor** (`timing_doctor.py`). `ctx --version`, `ctx doctor`
text and JSON, `ctx get --lines` and `ctx q`: all 5 rows within noise in
both runs (median deltas −2.2% to +3.5%). As before, they were timed with
no `.pyc` files, and `ctx doctor` on its failing path (no agent wrapped;
exit 1 in every tree). `ctx get` against v1.3.0 came closest to the line:
+5.2 ms against a bar of 5.7 ms.

**Background jobs** (`timing_jobs.py`). Against v1.3.0, whose job code is
the same file, all 40 rows are within noise. The runner then exits 2: it
checks that only the head has the checkpointed tail spool, and both trees
have it (`--allow-no-spool-delta` turns the check off). That was its only
problem; the samples and the stdout comparison are complete. Against
v1.2.2, 38 of 40 rows are within noise. Two read `slower`, both for the 20
MiB output with a 4 MiB cap, where the spool runs: end to end 0.698 →
0.742 s (+6.2%, head slower in 33 of 40 rounds) and the throughput derived
from it (−5.9%). The v1.3.0 receipt had that row within noise for v1.3.0,
whose job code this is, so it may be the spool's cost or this run's
noise. In-process `job_status` with the 4 MiB cap leans the other way
again, 3.08 → 2.68 ms. The job summaries match between the trees, and no
job process was left running.

## Limits

- The sessions and usage profiles are synthetic and seeded, as in the
  v1.3.0 receipt, and its other limits hold: tokens are `bytes // 4` except
  the tiktoken rows; the rescue cost model assumes a cache that never
  expires or partly hits and counts only cache read and write dollars; no
  model was called, so the effect of the restored trimming on task quality
  is not measured.
- The fixed tree is `f6c6d17` in every runner except the git timing runner,
  which is reported at `56a0e58`. The commits between them change tests,
  notes and the subcommand gate for fsmonitor in `safegit.argv`, which
  changes no other runner's verdict: only `ctx doctor`'s two git calls
  (`--version` and `rev-parse --git-dir`) skip the fsmonitor answer at
  `56a0e58`, under a millisecond against `ctx doctor` noise floors of 8–19
  ms. The git timing runs at `f6c6d17` are in the record too.
- Local git is 2.43.0. On git 2.54 and later, every hardened call of a
  subcommand that can fire a hook (`worktree`, `reset`, `clean`, `add`,
  `diff`, `apply`) first runs one more git process to list the hooks defined
  in config. That cost was not timed. The sidecar's read-only calls
  (`rev-parse`, `status`, `log`, `show`, `blame`, `ls-files`) do not pay
  it.
- Timing comes from one run per runner against each base (two for the git
  timing runner at `56a0e58`, plus one at `f6c6d17`), on one VM with a fast
  virtual disk. `within noise` means a difference smaller than this
  machine and sample count can resolve, not proof that there is none, and a
  row near the 2× line can flip between runs.
