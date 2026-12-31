# Evaluations

This directory is the **evidence** behind every performance and quality claim in
the docs. The project's house rule is *receipts before doctrine*: a mechanism
ships because a named referee measured it, not because the design sounds
plausible. New claims need an eval, not an adjective.

The charter is [`BENCHMARK.md`](BENCHMARK.md). Read it first — it explains why no
single leaderboard can referee a system that changes the agent's information
channel, and the standing principle that **external corpora are teachers, never
referees**.

[StillTrue](stilltrue/README.md) scores which earlier test results still hold
after an edit. It needs no ctx, and any tool can enter.

The [paired edit matrix](EDIT-MATRIX.md) covers native/anchored/structural edits
and frontier/prewalk strategies with independent acceptance checks. It includes
a model-free fixture and a live CLI-adapter contract; fixture success does not
establish a model-quality or cost improvement.

The [matched cache A/B evaluation](CACHE-AB.md) reuses the coding-suite and
field-log fixtures to separate exploration, containment, and stable-prefix
effects. Its [offline receipt](cache-ab-2026-11-23.md) records token delivery,
retrieval fidelity, and referee calibration. Provider billing remains pending
explicit approval; `cache_ab.py plan` is non-billable and `live` is gated.

The [release-delta runners](release_delta/) compare two ctx-harness source
trees on the same inputs: window and pressure signals, rescue prompt-cache
breaks, dollar figures, digests, and wall-clock time. Their
[v1.2.2 → v1.3.0 receipt](release-delta-1.3.0-2026-12-06.md) and the
[receipt for the unreleased fixes](release-delta-unreleased-2026-12-06.md),
measured against v1.2.2 and v1.3.0, are model-free; no provider billed
anything.

## How to run an eval

Every runnable script lives directly in `evals/` and has a `__main__` block, so
the invocation is uniform:

```bash
python evals/<script>.py [flags]
```

There are two kinds, and the difference matters for what you need installed.

### Model-free — reproducible, no API key

These exercise the capture/digest/retrieval layer only. No LLM, deterministic,
re-runnable in a review sandbox in seconds. Use these to verify a change didn't
regress containment or evidence preservation.

```bash
pip install -e '.[dev]'
python evals/headroom_needle_v2.py     # needle-survival head-to-head vs Headroom
python evals/headroom_proof_table.py --headroom-repo /path/to/headroom  # their published proof table, sj in the third column
python evals/memvid_fidelity.py        # does memvid's .mv2 return the bytes you stored?
python evals/field_needle.py           # seven strategies on identical hostile bytes
python evals/coverage_corpus.py        # replay real hostile outputs through stub binaries
python evals/plan_collapse.py          # rounds collapse, byte-stable digest
python evals/workflow_replay.py        # compact views, navigation and epoch reuse; no model
python evals/anchor_drift.py           # how often a repo: address goes silently stale
python evals/edit_repair.py            # how much of a failed host edit is recoverable
python evals/task_ledger_replay.py     # resume, typed recovery, budget-against-actuals
python evals/agy_code_profile.py       # replay the ctx-agy code-profile comparison from its record (receipt: evals/agy-code-profile-2026-12-18.md)
python evals/agy_code_profile.py --live  # replay both live checks of the shipped ctx-agy launcher (receipt: evals/agy-code-profile-live-2026-12-19.md)
python evals/contextbench.py --workdir /scratch/cb --limit 12  # search-lane retrieval vs human gold context
python evals/contextbench.py --workdir /scratch/cb --limit 40 --stratify --emit-gold /scratch/gold
ctx replay --gold /scratch/gold/<instance>.json <transcript.jsonl>  # score a real agent trajectory
python evals/verb_coverage.py --repo /path/to/checkout  # do map's advertised addresses resolve?
python evals/refs_precision.py --repo /path/to/checkout  # what the textual refs floor costs
python evals/edit_format_by_model.py   # anchored vs native edit success, per model, from field rows
python evals/improve_route.py --dry-run  # the hunt/verify/harvest/prove route, priced (live without --dry-run)
python evals/acciobench_run.py doctor --dataset-root /path/to/CommerceAgentBench
python evals/acciobench_run.py validate --dataset-root /path/to/CommerceAgentBench --limit 4
python -m evals.explore_lsp --output evals/explore-lsp-local.json  # warm-LSP exploration enrichment & card sizing (receipt: evals/explore-lsp-2026-12-09.md)
python evals/v17_perf_bench.py --samples 10                    # N=10 in-proc hook, daemon CLI, exact JSON, SessionStart Pyright benchmark (receipt: evals/v17-perf-2026-12-10.md)
python evals/antigravity_v16_ab.py                             # 4-scenario Antigravity SDK v1.6.0 A/B baseline (receipt: evals/antigravity-v16-ab-2026-12-10.md)
python evals/antigravity_v17_ab.py                             # 6-scenario Antigravity SDK v1.7.0 A/B benchmark (receipt: evals/antigravity-v17-ab-2026-12-10.md)
```

Others in this class: `evalset_collapse.py`, `corpus_scoped_scan.py`,
`scip_precision.py`, `plan_value_selection.py`, `replay_detectors.py`,
`replay_sim.py`, plus the reporting tools `bench_report.py`, `matrix_report.py`,
`ctx_anatomy.py`, `ctx_capture.py`, `ctx_account.py` (which reads a recorded
`wire.jsonl` rather than calling a model). `swe_learn.py` is model-free but
fetches SWE instances and reproduces failures in a venv, so it needs network and
build toolchains.
`contextbench.py` is model-free in the same sense: no LLM anywhere in the
loop, but it fetches the ContextBench corpus and shallow-clones each repo at
`base_commit`, so it needs network and about 50 MB of scratch per instance. It
is the **search-lane** counterpart to `swe_learn.py`'s output-lane scoring —
see [`contextbench-2026-09-10.md`](contextbench-2026-09-10.md) for the first
receipt and the defect queue it produced. That receipt also records why a
one-pass policy cannot answer whether ctx is effective, and
[`contextbench-ab-design.md`](contextbench-ab-design.md) is the design that
can, with its predictions registered before any paid arm runs.

Two model-free gates run as tests, not scripts: `prefix-break`
([`prefix_break.py`](prefix_break.py), `tests/test_prefix_break.py`: each `/messages` body extends the last, epoch
boundaries listed) and `digest-needle` (`tests/test_digest_needles.py`: planted needles stay visible or
addressed in 2x/10x/100x-cap tool output; floor 1.0).

`verb_coverage.py` needs no corpus and no labels. `ctx map` prints
`repo:<path> --symbol <name>` as the address to use next; this takes the
symbols it advertises and asks `ctx def` to resolve each one. Because the map
produced both the symbol and the address, a refusal means the two halves of ctx
disagree with each other and the defect is ctx's by construction — the
attribution `contextbench.py` cannot make. Cheap enough to be a gate rather
than a study. It reports its environment in the first line of output, because
`universal-ctags` and the `code` extra change the answer completely and a run
that does not say which were present is a measurement of a laptop. Receipt:
[`verb-coverage-2026-09-10.md`](verb-coverage-2026-09-10.md), which took it from
18/80 to 80/80 across six languages.

`refs_precision.py` is the same idea one level down, and needs a SCIP index
(`ctx index`) because the index *is* its ground truth: it scores ctx's textual
refs engine against the answer the language's own compiler front end gives for
the same tree. On `tokio-rs/bytes` the floor reported 3,637 sites where the
compiler says 806. Receipt:
[`refs-precision-2026-09-10.md`](refs-precision-2026-09-10.md).

`alphaevolve/` is the bounded optimization portfolio for 27 named production
levers across 16 experiment families. Local search, holdout, adversarial, and
shadow evaluation is deterministic; only explicitly confirmed controller mode
uses Google's billed AlphaEvolve service. Generated programs stay quarantined
until a maintainer translates a passing policy into reviewed source. The first
such integration fixes the named-test wrapper-tax regression; see the
[`AlphaEvolve guide`](alphaevolve/README.md) and its
[`dated receipt`](alphaevolve/2026-08-18-speculative-native.md). The command-span
family adds a deterministic 57,313-case generated matrix; see its
[`receipt`](alphaevolve/2026-08-19-command-spans.md).

Route-replay snapshots carry the receipt's structured `actual_usage` field when
available. Provider-reported cost is retained; otherwise measured token
categories are priced through the repository price table. Older or unsupported
host runs remain explicitly `unavailable` rather than being treated as zero.

### Live — needs an agent and an API key

These spawn a real agent subprocess per (scenario, arm, repeat) and drive a full
task. They need the host CLI on `PATH` and the matching API key.

```bash
export ANTHROPIC_API_KEY=...           # for the Claude-driven runners
python evals/spec3_runner.py --repeats N --gates ...
python evals/bench_run.py ...
python evals/matrix_runner.py ...
python evals/ab_eval_live.py ...
```

`antigravity_sdk_eval.py` instead drives Google's Antigravity Agent SDK and
needs `GEMINI_API_KEY`. Because temperature and seed aren't controllable through
these hosts, live determinism comes from paired tasks × repeats × median with
frozen-constant checksums — see [`BENCHMARK.md`](BENCHMARK.md).
`agy_ab_matrix.py` collapses a set of its run directories into one priced
model × scenario matrix.

`coding_suite.py` is the dated five-task naive-vs-straitjacket runner behind
[`coding-suite-2026-07-20.md`](coding-suite-2026-07-20.md). Its committed
record has two repeats per arm and aggregate results rather than raw
transcripts, so use it as regime evidence and rerun it before making a current
performance claim.

Two live runners drive from-scratch web builds graded by headless Chromium
(needs `playwright` and the Chromium under `/opt/pw-browsers`) — see
[`vibecode/README.md`](vibecode/README.md):

```bash
python evals/vibecode/harness.py --task todo          # single-shot build
python evals/vibecode/iterative_harness.py --arm solo --arm orchestrated
```

`iterative_harness.py` is the **iterative** one: it builds an app, then reshapes
it twice mid-build with design-review amendments that reverse part of what was
already built, and grades each phase against the earlier behaviours that must
survive. Its arms are the routing comparison — one frontier model doing
everything, against the orchestrator splitting plan from build across models and
vendors.

`acciobench_run.py` drives the 107-task
[CommerceAgentBench](https://github.com/Accio-org/CommerceAgentBench) suite
(`cli`, `browser`, `file`, and `api` workflows) as a paired `--arm raw,sj` A/B
harness over either `GEMINI_API_KEY` (`--provider gemini`) or Vertex AI ADC
(`--provider vertex`), with isolated port-mapped mock services, a worker-scoped
headless Chromium pool, and model-free `doctor` / `validate` referee checks —
see [`acciobench/README.md`](acciobench/README.md).

## The four instruments

The charter answers four questions with four instruments, because one corpus
can't referee all of them:

| Question | Instrument |
|---|---|
| Does it help a real agent on a real task? | live A/B, same agent both arms |
| Does containment survive hostile outputs? | the coverage corpus (real output families) |
| Does it ever drop the decisive line? | needle-drop + evidence-conformance |
| Are the invariants held? | the Tier-0 `sj_canary` conformance tests |

The load-bearing gate is **evidence preservation ≈ 1.0**: high containment is
only a win at matched-or-better task success, with every omission declared and
resolvable.

## The receipts

The dated `*.md` and `*.json` files are frozen receipts — each names its
fixture/corpus, the baseline and treatment, the constants chosen before the run,
and the results including failures and reversals, not only wins. When you cite a
number in the docs, link its receipt here.

- [`v17-perf-2026-12-10.md`](v17-perf-2026-12-10.md) ([`JSON`](v17-perf-2026-12-10.json)) — `N = 10` local latency & fidelity microbenchmark (`3.635 ms` p50 `PostToolUse` Read, `5.13×–23.75×` daemon CLI speedups, exact 800-row JSON digest, `SessionStart` Pyright warmup & caller-impact delta).
- [`antigravity-v17-ab-2026-12-10.md`](antigravity-v17-ab-2026-12-10.md) ([`JSON`](antigravity-v17-ab-2026-12-10.json)) — 6-scenario live Antigravity SDK (`gemini-4-hydrogen`) A/B evaluation (`large_repo_bugfix`, `code_review`, `json_audit`, `lsp_refactor`, `quiet_flood`, `small_surgical`).
- [`antigravity-v16-ab-2026-12-10.md`](antigravity-v16-ab-2026-12-10.md) ([`JSON`](antigravity-v16-ab-2026-12-10.json)) — 4-scenario live Antigravity SDK `v1.6.0` A/B baseline.
- [`agy-code-profile-2026-12-18.md`](agy-code-profile-2026-12-18.md) ([`JSON`](agy-code-profile-2026-12-18.json)) — pre-registered live comparison (`gemini-4-hydrogen`, 12 runs, `n = 2` per cell) of grep against a code tool on the Antigravity SDK worker; its criteria were not met, so the ctx-agy `code` profile is opt-in. Model-free replay: `python evals/agy_code_profile.py`.
- [`agy-code-profile-live-2026-12-19.md`](agy-code-profile-live-2026-12-19.md) ([`JSON`](agy-code-profile-live-2026-12-19.json)) — live check of the shipped ctx-agy launcher (`gemini-4-hydrogen`, 4 runs, one per case, no comparison): the default policy refuses commands with a reason the model quotes, `--approve-commands` runs them, the `code` profile answered T1 exactly once, and the launcher refuses `code` without approval. Its second check ([`JSON`](agy-code-profile-live-2026-12-19-second.json), 7 runs at the pull request's head) repeats those, answers T1 exactly again after the `--timeout` fix, and shows `--timeout 40` stopping a code-profile turn at 41 s. Model-free replay of both: `python evals/agy_code_profile.py --live`.

## Adding an eval for a new claim

1. Pick the instrument that answers your claim's question (above).
2. Freeze the fixture/corpus and the constants *before* the run.
3. Prefer a model-free referee when the claim is about the digest/retrieval
   layer — it stays reproducible.
4. Commit the runner and a dated receipt in the same change as the mechanism.

See [`../CONTRIBUTING.md`](../CONTRIBUTING.md) for how this ties into the merge
gate, and [`BENCHMARK.md`](BENCHMARK.md) for the tier mapping.
