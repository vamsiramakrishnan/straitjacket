# What straitjacket took from FreeHand and fx

<sub><a href="README.md">« straitjacket / docs</a></sub>

This design review records what two other coding-agent harnesses taught us,
what changed in straitjacket because of it, and what was left for later. Read
the status of each item before treating it as supported behaviour. For what
ships, prefer [`spec/`](../spec/), the [changelog](../CHANGELOG.md) and the
tests named below.

- [Microsoft FreeHand](https://github.com/microsoft/FreeHand) is a minimal
  harness: the model gets bash and its own transcript as a file it may edit,
  and the harness mostly stays out of the way.
- [Vercel fx](https://github.com/vercel-labs/fx) is the opposite bet: every
  compaction is lossless, decision logic is pure and model-checked, and every
  model-facing surface has a named budget.

Straitjacket sits closer to fx. Both repositories were read as data, and only
ideas were borrowed, never code.

## The finding that matters most for a sidecar

FreeHand's README reports one result that argues for a sidecar. With frontier
models its minimal harness beats the first-party harnesses on score and cost.
With lower-tier models, on the one benchmark where it reports them
(Terminal-Bench 4), the order reverses by 5 to 7 points. For example, Claude
Sonnet 5.5 scores 41.6% in Claude Code and 34.9% in FreeHand. Its own advice is
that weaker models should keep their first-party harness.

So a sidecar cannot assume the model will manage its own context. Mid-tier and
cheap models do better when something else does the bookkeeping. That is
straitjacket's job, and it is also why per-tier engagement profiles are on the
list of next changes below. This is one benchmark's evidence, not ours; we have
not rerun it.

## What the review found in straitjacket itself

The clearest finding was stale model data, not a missing mechanism.

- `proxy._context_limit` assumed a 200K window for every model. Only Sonnet 5
  got 1M, and only when its id carried `[1m]` or the request sent the 1M beta
  header. Current Opus, Sonnet and Haiku models have 1M windows.
- `model-prices.json` had only bare tier rows, so every Opus was priced at
  $15/$75 per million tokens and every Haiku at $1/$5. Opus 5.5 is $4/$20, and
  Haiku 5.5 is $0.10/$0.50 with a second rate card above 100K-token prompts.
  Budget and savings figures were off by about 4× for Opus 5.5 and by up to
  10× for Haiku 5.5.
- The Claude host lineup in `hosts.py` was a generation old.

## Shipped in this change

| Lesson | From | Mechanism here | Gate |
|---|---|---|---|
| Model prices as a versioned, sourced table, including a long-context rate card | FreeHand | Specific Claude rows ahead of the bare fallbacks in `src/ctx/data/model-prices.json`, each citing the live pricing page and checked against it on 2026-12-05, as the table's note records; one id normalisation applied to both sides; Haiku 5.5's second rate card applied per request where per-request usage exists; `pricing.price_match` reports a fallback, and the scorecard lists `unpriced_models` | `tests/test_pricing.py`, `tests/test_pricing_unpriced.py` |
| Context-window knowledge as a layered lookup | FreeHand | Sourced per-model windows in `src/ctx/data/model-catalog.json`, resolved by `catalog.context_window_for`; `window.json` gains `window_known` | `tests/test_catalog_window.py`, `tests/test_proxy.py` |
| Archive before replacing, and refuse a "compaction" that is not smaller | FreeHand | Rescue persists the elided bytes first, repairs a damaged blob and counts store failures instead of hiding them, and leaves a block verbatim when its stub would not be smaller (a resolved failed edit is the exception: it is elided for what it says, not for its size). Blocks are replaced in place, never added or removed, so a tool call and its result stay paired | `tests/test_rescue*.py` |
| Crash-safe state with one live writer | fx | `rescue.json` is written atomically and keeps a last-good generation; a second proxy on the same state directory becomes observe-only; a failed archive write is named and counted instead of being swallowed | `tests/test_rescue_crash.py` (kill-point sweep) |
| Saved evidence is owner-only | FreeHand's security notes | `elided/` is kept 0700 and blobs are written 0600; elision does not redact content | `tests/test_rescue*.py` |
| A fixed "may have partly run" answer for interrupted work | fx | A background job whose supervisor died is `lost`, not a fake timeout. Unless a kill was requested, its digest starts with a pinned notice; its capped output is rebuilt from the checkpointed tail ring (or named as incomplete), and its status reads `lost` rather than `signal None` | `tests/test_jobs.py` |
| Quiet-time notices instead of blind polling | fx | `job_status` says `quiet Ns: no new output` after 60 seconds of silence; capped output warns against a blind rerun | `tests/test_jobs.py` |
| Hardened git for every sidecar git call | fx | `ctx.safegit`: a repository's own config cannot run a pager, hook (from `core.hooksPath` or, on git 2.54+, defined in config), fsmonitor, external diff or textconv program (blame included, and a submodule's own through `diff.submodule=diff`), signature verifier (`log.showSignature` or a `%G` format), or a partial clone's fetch transport (no transport at all, remote helpers included), and inherited repo-steering `GIT_*` variables are dropped. System and global config stay trusted, so `safe.directory` works. A static gate forbids bare git subprocesses | `tests/test_safegit.py` |
| Rules name the artifact that enforces them | fx | The Tier-0 `sj_canary` set, now including the jobs, secret-retrieval and store-fallback tests, is its own fast CI job. Every MUST in `spec/ACCEPTANCE.md` has an id mapped to a test or an honest gap, and the docs check fails on a MUST bullet in any other shape | `tests/test_canary_set.py`, `tests/test_acceptance_map.py` |
| Count prompt-cache prefix breaks | fx | `evals/prefix_break.py` checks that each rescued request extends the previous one between declared epochs, message for message as canonical JSON with `cache_control` removed; envelope re-serialisation is reported separately | `tests/test_prefix_break.py` |
| Plant needles in oversized output | fx | Quiet, signal and traceback needles at the head, middle and tail of 2×, 10× and 100× cap output must be shown or reachable by an exact handle | `tests/test_digest_needles.py` |

The needle gate found a real defect on its first run: in every planted case, a
digested Python traceback dropped its final `ValueError: ...` line. The
strong-error ranking had no `<Name>Error:` alternative, so that line ranked as
no signal and survived only if it landed in the head or tail window. That
ranking is fixed in the same change, and the test now runs as an ordinary test.

## Next changes, in order

These were judged worth doing and left out of this change for the reason given.

1. **Ranked search over saved evidence** (fx's BM25 over records). Evidence
   search today is literal (`evidence_ops.search`). Exposing ranked search as a
   new op of the ctx MCP tool changes the tool description, which is part of
   the cached prefix, so it needs a `PREFIX_VERSION` bump of its own, as v13
   and v14 did.
2. **Typed overflow handling** (fx feeds a provider overflow back into
   compaction). A rejected, too-large request should tighten the rescue budget
   instead of failing.
3. **A model-visible meter line** (FreeHand's one line per turn: context used,
   tokens, cost). The prices and windows it would report are now correct; it
   must stay opt-in and sit after the cached prefix so the prefix does not
   change.
4. **Per-tier engagement profiles.** The lean-model list in `engagement.py` is
   still one flat list. It should grow into a per-tier profile, based on the
   result above.
5. **A flight recorder and `ctx trace`** (fx's bounded ring with gap
   accounting) for sidecar decisions now scattered over several logs.
6. **Read-only adapters for other harnesses' recorded session logs**
   (FreeHand), so usage can be measured without re-running a session. Today
   ctx reads recorded logs from two hosts only: Claude Code transcripts
   (`ctx replay`) and a Codex rollout's final token total
   (`ctx statusline codex --rollout`).
7. **A general A/B harness for any change** (fx): alternating arm order, a
   paired pass-rate delta, and never a CI gate. Today's harnesses are
   experiment-specific: `evals/cache_ab.py` and `evals/edit_matrix.py`
   alternate arm order, and `evals/acciobench` reports a paired solve-rate
   delta in fixed order.
8. **Repository discipline as data** (fx): a boundary checker, a CLI-shape
   registry that may only grow, and latency budgets. The budgets wait until
   they can be made stable on shared CI runners.

## Not adopted

- **A transcript file the model edits itself** (FreeHand). The host owns the
  transcript, so a sidecar cannot hand it to the model to rewrite. Straitjacket
  shapes it deterministically instead: digests replace large output where it
  enters the transcript, and the proxy's rescue epochs latch once a threshold
  is crossed.
- **A cheap model reviewing permissions** (fx's tiered auto mode).
  Straitjacket's command guard stays deterministic. A model call on that path
  would let the same command get different answers on different runs.

## How the work was done

Six readers mapped the two repositories and straitjacket. Synthesis agents
proposed 29 candidates, and judges scored them after a check that each premise
held in straitjacket's code. Two candidates failed that check. Each chosen
batch was implemented in its own worktree, run against the full suite, reviewed
adversarially and fixed.

The merged result was then reviewed again from five angles, and every finding
was checked by independent skeptics, who reproduced the serious ones before
anything was changed. That second pass confirmed twelve problems the per-batch
reviews could not see. Among them: the new git wrapper ignored a system-level
`safe.directory`, so git calls failed in containers that rely on it; `git
blame` could still run a repository's textconv program; and a search `rev:`
value starting with `-` reached `git log` as an option. The last one predates
this work. All twelve are fixed, each with a regression test.

Checking the model data against the live pricing and models pages showed that
our own brief had been wrong about four context windows. Opus 4.6, Sonnet 4.6,
Sonnet 5 and Sonnet 5.5 are 1M without an opt-in, not 200K. It also showed that
Opus 4.5 had no price row. Both are corrected, and every model price row and
every Claude window row now names the page it came from.
