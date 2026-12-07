# Break-even rescue trigger vs the threshold trigger: release-delta receipt, 2026-12-07

**Date:** 2026-12-07 · **Runners:** [`release_delta/`](release_delta/) (model-free) · **Record:** `release-delta-break-even-2026-12-07.json`, added with the timing runs

**No model was called and no provider billed anything.** This receipt
measures the opt-in `--rescue-break-even` trigger (pull request #87) against
the `--rescue-pct` threshold trigger it sits beside. It also measures the
change from positional to id-keyed freezing that ships with it. There are
two trees:

- **v1.3.2**: the tag, `8bb15f2`.
- **head**: commit `6ad5e27` of pull request #87, where these rows were
  measured; reruns at its later commits `2d270d6`, `e08eed7`, `51bfe9a`,
  `fc3438d` and `85dba0e` gave the same structural and dollar rows. That is
  v1.3.3 plus the break-even trigger, id-keyed freezing, per-conversation
  fullness and the fixes from the pull request's review rounds. Its
  `ctx.__version__` reads `1.3.3`. v1.3.3 differs from v1.3.2 in `safegit`,
  worktree isolation and the version string; `rescue.py` and `proxy.py` are
  the same in both, so the v1.3.2 arm stands for both releases.

Break-even exists only in the head tree, so its rows compare the head tree's
triggers with each other, not two releases. The v1.3.2 arm shows only that
the threshold trigger's results did not move.

The runs were made on a 4-core Linux VM (Python 3.13.18, git 2.43.0). Tokens
are `bytes // 4`, and dollars come from the head tree's price table.

```bash
git fetch --tags origin
git worktree add ../sj-v1.3.2 v1.3.2
python evals/release_delta/rescue_1m.py \
  --base-src ../sj-v1.3.2/src --head-src src --out-dir /tmp/sj-be
python evals/release_delta/timing_rescue_trigger.py \
  --head-src src --out-dir /tmp/sj-be --samples 3
find ../sj-v1.3.2 src -name __pycache__ -prune -exec rm -rf {} +
python evals/release_delta/timing_rescue_save.py \
  --base-src ../sj-v1.3.2/src --head-src src --out-dir /tmp/sj-be
```

## Summary

- **Dead content goes early, with no threshold at all.** With
  `--rescue-break-even` alone, Reads superseded by a later edit or full
  Read, superseded edit payloads and resolved failed edits are elided from
  request 10. Without break-even, nothing is elided before the threshold:
  request 69 at `--rescue-pct 70`, and never with no `--rescue-pct`. Dead
  content alone saves 14% of the session's cache dollars with no idle
  gaps, and 32% with gaps. The prompt still grows to 706K tokens, because old
  results that are still live stay.
- **Break-even at 70 vs threshold at 70** (Opus 5.5 and Sonnet 5.5; the two
  models give identical structures):
  - **Cost.** Cache read + write dollars are 38% lower under the 20-position
    lookback accounting, the one that prices how far back the API looks for a
    cache entry, and 5% lower per message.
  - **Rewrites.** It rewrites the whole conversation 12 times, against 32.
  - **Prompt size.** The peak prompt is larger: 172K tokens against 146K,
    with 53 requests above 150K against none. The mean is 2% larger, and the
    mean over the first 100 requests is 8% smaller.
  - **Haiku 5.5**, whose cache writes are cheaper relative to reads, saves
    29% (lookback) and 3% (per message).
- **Threshold 85 gets most of the dollars.** Its lookback cost is
  $8.95 against break-even 70's $8.75 (Sonnet 5.5). It does so with a
  larger prompt: mean 122K against 112K, and 99 requests above 150K against
  53. Its first epoch opens at request 82, so dead content stays until then.
- **Low thresholds cost more than no rescue under the lookback accounting:**
  `--rescue-pct 25` costs 3.1× no rescue and `--rescue-pct 50` 2.2×.
  Break-even does not save a low threshold. At 25, 197 of its 211 epochs are
  forced by the ceiling (40%), and it costs 2.8× no rescue. Per message, both
  thresholds cost less than no rescue. The two accountings disagree most here.
- **Id-keyed freezing leaves the threshold trigger's results as they were.**
  Every structural and dollar row of v1.3.2 and head matches at all four
  thresholds, for every model.
- **Timing:** to be added from the timing runners, which run alone on a quiet machine.
- **Not measured:** quality. A model that needs a stubbed Read again reads
  the file again, and this synthetic session cannot show how often that
  happens or what it costs. That is why break-even stays opt-in, and why this
  receipt proposes no default.

## Results

### The session and the two cache accountings

The session is `rescue_1m`'s: 360 turns, seed 20261205, 897,401 raw prompt
tokens at the end. It runs through each tree's real
`RescueState.maybe_rescue` and proxy, and
[`prefix_break.py`](prefix_break.py) finds the prompt-cache breaks. Every
cell is priced twice:

- **Per message:** each request reads the cache up to the first message that
  changed and writes the rest. The cache never expires. This is the
  accounting earlier receipts used, and it is optimistic about breaks deep in
  the conversation.
- **20-position lookback:** each request reads the newest cache entry still
  alive within 20 positions of its own end. A run of `tool_use` blocks counts
  as one position, and so does a run of `tool_result` blocks. An entry lives
  five minutes from the last request that wrote or read it. A change further
  back than 20 positions rewrites the whole conversation except the system
  prompt, which the accounting takes to be cached on its own, as Claude Code
  caches it (the session's bodies carry no breakpoint on it). Requests come every 20 seconds. The
  idle-gap cells add a 10-minute pause every 40 requests, which lets every
  entry expire.

Neither accounting counts output or uncached input tokens. Break-even
decides with the lookback model and the model's write/read price ratio: 25
for Opus 5.5 and Sonnet 5.5, 12.5 for Haiku 5.5. Its horizon is 50 turns.

Each request carries the same 60,000-character system prompt (about 15,000
tokens), with no breakpoint, and no tools. In the break-even and idle-gap
cells each request carries one five-minute cache breakpoint, on its last
block; the other threshold cells and the v1.3.2 arm carry none, which the
threshold trigger does not read. Nothing before the messages ever changes,
so the review rounds' tracker changes (each breakpoint's own lifetime, the
fingerprint of the prefix before the messages, other models' entries)
change none of this session's decisions: runs at `2d2bec8` and at each of
the later commits named above gave the same structural and dollar rows.

### Break-even vs threshold at `--rescue-pct 70`

| No idle gaps | Threshold 70 | Break-even 70 | No rescue |
|---|---:|---:|---:|
| First epoch at request | 69 | 10 | |
| Epochs (break-even + ceiling) | 32 | 26 (22 + 4) | 0 |
| Prompt-cache prefix breaks | 32 | 25 | 0 |
| Requests that rewrite the whole conversation (lookback) | 32 | 12 | 0 |
| Forced cache-write tokens (lookback) | 3,309,524 | 1,063,744 | 0 |
| Blocks elided by the end | 366 | 355 | 0 |
| Peak prompt | 145,813 | 172,414 | 897,401 |
| Mean prompt, all 360 / first 100 requests | 109,690 / 77,270 | 112,305 / 70,887 | |
| Requests with a prompt above 150K | 0 | 53 | |
| Cache read + write, Sonnet 5.5, lookback | $14.05 | $8.75 (−37.7%) | $17.90 |
| … per message | $7.51 | $7.12 (−5.2%) | $17.90 |
| Cache read + write, Opus 5.5, lookback / per message | $28.09 / $15.02 | $17.49 / $14.23 | $35.79 / $35.79 |
| Cache read + write, Haiku 5.5, lookback / per message | $3.82 / $2.34 | $2.70 / $2.27 | $8.23 / $8.23 |

Opus 5.5 and Sonnet 5.5 have the same write/read ratio, so break-even makes
the same decisions for both: every row but the dollars is identical. Haiku
5.5 opens 35 epochs, all priced as paying for themselves, none forced by
the ceiling. It elides 350 blocks and peaks at 166,210 tokens.

With no `--rescue-pct`, the threshold trigger never opens an epoch, and the
session costs what the No rescue column shows.

The four ceiling epochs open once the prompt reaches 85% of the 200K
working budget (`min(70 + 15, 90)`): break-even holds a larger prompt than
the threshold until then, then rescues as the threshold would.

With idle gaps (Sonnet 5.5, lookback):

| Idle gaps | Threshold 70 | Break-even 70 | No rescue |
|---|---:|---:|---:|
| Epochs (break-even + cold + ceiling) | 32 | 31 (21 + 8 + 2) | 0 |
| Requests that rewrite the whole conversation | 31 | 9 | |
| Forced cache-write tokens | 3,181,077 | 806,892 | |
| Peak / mean prompt | 145,813 / 109,690 | 175,277 / 111,767 | 897,401 |
| Cache read + write | $16.27 | $10.24 (−37.1%) | $28.29 |

A cold epoch opens on the first request after a gap: the cache has expired,
so rewriting costs nothing extra, and the cut that removes the most goes.

### Threshold 85, and thresholds below 70

| Sonnet 5.5 | First epoch | Epochs | Lookback | Per message | Mean prompt | Requests above 150K |
|---|---:|---:|---:|---:|---:|---:|
| Threshold 25 | 23 | 262 | $55.80 | $12.51 | 86,689 | 0 |
| Break-even 25 | 10 | 211 (14 + 197 ceiling) | $49.42 | $11.14 | 88,219 | 0 |
| Threshold 50 | 51 | 142 | $39.54 | $9.87 | 95,630 | 0 |
| Threshold 70 | 69 | 32 | $14.05 | $7.51 | 109,690 | 0 |
| Break-even 70 | 10 | 26 | $8.75 | $7.12 | 112,305 | 53 |
| Threshold 85 | 82 | 11 | $8.95 | $7.33 | 122,302 | 99 |
| Break-even, no threshold | 10 | 11 | $15.34 | $15.34 | 344,978 | 284 |
| No rescue | | 0 | $17.90 | $17.90 | | |

Under the per-message accounting, every threshold measured costs less than
no rescue. Under the lookback accounting, 25 and 50 cost 3.1 and 2.2 times
as much: each epoch elides blocks deep in the conversation, beyond the 20
positions the API looks back. Each of the 262 epochs at 25 rewrites nearly
the whole conversation. The real cost lies between the two accountings, and
probably nearer the lookback one, which models how the API looks for cache
entries. Until it is measured against real usage, a threshold below 70 is
not advisable.

Break-even with no threshold elides 68 blocks in 11 epochs, from request
10. Only one of them rewrites the whole conversation. With idle gaps it
opens 19 epochs (10 break-even, 9 cold) and elides 150 blocks. It costs
$19.14 against no rescue's $28.29 (−32.3%), and peaks at 561,878 tokens.

### Id-keyed freezing (v1.3.2 vs head, threshold trigger)

Every structural and dollar row of the v1.3.2 arm and the head arm matches,
at `--rescue-pct` 25, 50, 70 and 85. The rows cover:

- first epoch, epochs and blocks elided;
- bytes archived and prefix breaks, with no undeclared breaks;
- forced writes;
- peak, mean and final prompt;
- dollars under both accountings;
- the 200K control model (`claude-sonnet-4-5`) and Sonnet 5.5 with the 1M
  beta header.

This synthetic session gives every tool call a distinct id and never
rewinds. So positional and id-keyed sets select the same blocks.

### Wall-clock time

To be added: `timing_rescue_trigger.py` and `timing_rescue_save.py` run alone, after the
other runs, so their numbers are not skewed by load.

## Limits

- **One session.** It is synthetic and seeded: tool mix, sizes, 12% failed
  edits and the idle-gap schedule are assumptions, not measured use.
- **The lookback accounting is a model of the API's cache, not a
  measurement of it.** It takes the 20-position reach, five-minute entry
  lifetimes and one breakpoint per request from the documented behaviour.
  Neither accounting counts output or uncached input.
- **Break-even's horizon of 50 turns is a judgment, not a fitted value.**
  Only 50 was measured here. The decision also depends on the price table's
  write/read ratio for the model.
- **No model was called,** so the effect of earlier elision on task quality
  is not measured. A model that re-reads a file whose Read was stubbed pays
  for that read, and this session cannot show how often that happens. This is
  why `--rescue-break-even` stays opt-in.
- **`rescue_1m` times each cell with three cells in parallel.** The load
  average was 2.54 at the end. The dedicated timing runners ran alone. They
  are reported under [Wall-clock time](#wall-clock-time).
