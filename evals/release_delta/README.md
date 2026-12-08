# Release-delta runners

Nine model-free runners that compare two ctx-harness source trees on the same
inputs, and one (`timing_rescue_trigger.py`) that compares rescue triggers
within one tree. They were written to measure v1.2.2 against v1.3.0; the receipt is
[`release-delta-1.3.0-2026-12-06.md`](../release-delta-1.3.0-2026-12-06.md).
The unreleased fixes were measured against both releases in
[`release-delta-unreleased-2026-12-06.md`](../release-delta-unreleased-2026-12-06.md).
The break-even rescue trigger was measured with `rescue_1m.py` in
[`release-delta-break-even-2026-12-07.md`](../release-delta-break-even-2026-12-07.md)
(`timing_rescue_trigger.py`'s rows are to follow).
No model is called and nothing is billed.

Each runner runs both arms itself (`timing_rescue_trigger.py` has one). Every arm runs in its own process with its
own `PYTHONPATH`, a fresh `CTX_STATE_HOME` and `HOME`, and the builtin engines
(`CTX_SEARCH_ENGINE=python CTX_MAP_ENGINE=builtin CTX_CODE_ENGINE=ast`).
Inherited `CTX_*`, `PYTHON*`, `XDG_*` and `GIT_*` variables are dropped first,
so the caller's shell cannot change what is measured. Each runner records the
arm's `ctx.__file__` and fails if it is not under that arm's `--src`. The
parent process is stdlib-only and does not import ctx.

## Run

From the repository root, check out the two release tags as worktrees,
then point a runner at them:

```bash
git fetch --tags origin
git worktree add ../sj-v1.2.2 v1.2.2
git worktree add ../sj-v1.3.0 v1.3.0
python evals/release_delta/cost_accuracy.py \
  --base-src ../sj-v1.2.2/src --head-src ../sj-v1.3.0/src --out-dir /tmp/sj-delta
```

Launch the runners with a Python 3.11 or later that has ctx's dependencies
installed in its own site-packages; a virtualenv with `pip install -e '.[dev]'`
is enough. Each arm reuses that interpreter, but drops `PYTHON*` variables
and gets a fresh `HOME`, so packages reachable only through `PYTHONPATH` or
a `pip install --user` are not visible to the arms. They are written for Linux; some use `/proc` to find and clean
up leftover processes. Remove the worktrees afterwards with
`git worktree remove`.

Each runner writes raw per-arm data under `<out-dir>/<runner>/` and a
`summary.json` with the headline rows, each arm's ctx version and module
path relative to its `--src`, the inputs and the environment, and prints the
rows as a table. A runner stops if both arguments name the same tree.

| Runner | Question | Kind |
|---|---|---|
| `rescue_1m.py` | When does lossless rescue fire on 1M-window models, how many prompt-cache breaks does it cause, and what do they cost? A second table compares the opt-in break-even trigger with the threshold trigger and with no rescue (HEAD only). | deterministic |
| `pressure_signals.py` | Which context-pressure signals fire, and what reaches the model, at 100K–950K prompts? | deterministic |
| `cost_accuracy.py` | How far are the scorecard, usage summary and `ctx gain` dollar figures from a hand computation? | deterministic |
| `digest_quality.py` | Do planted needles survive the output gate, and how large are digests over a fixed corpus? | deterministic |
| `timing_hook.py` | PreToolUse and PostToolUse latency, and the hook's import cost | wall clock |
| `timing_safegit.py` | Per-call cost of the sidecar's git call sites, and of the `ctx.safegit` wrapper itself | wall clock |
| `timing_rescue_save.py` | Cost of opening a rescue epoch, of a steady rescued request, and of the state save | wall clock |
| `timing_rescue_trigger.py` | Per-request cost of each rescue trigger (threshold, break-even, dead content only) against parsing the body alone, in ONE tree (`--head-src` only) | wall clock |
| `timing_jobs.py` | Background-job launch, capture throughput, wait and status | wall clock |
| `timing_doctor.py` | `ctx --version`, `ctx doctor`, and two cheap verbs | wall clock |

The deterministic runners use fixed seeds, so a rerun gives the same numbers.
The one exception is `digest_quality.py`, which builds part of its corpus
from live commands (`ps aux`, `pip list`, real pytest runs) at run time;
those inputs, and so the absolute byte totals, depend on the machine.

The timing runners interleave the arms with alternating order, discard
warm-up runs, and report the median and p90 for each arm. Each arm's samples
are split two ways: first half against second half, which catches drift
over the run, and even-indexed against odd-indexed samples, which catches
scatter. The noise floor is the largest difference between the medians of
those halves, over both splits and both arms. A row reads `faster` or
`slower` only when the median delta is more than twice that floor;
otherwise it reads `within noise`. `timing_rescue_trigger.py` is the
exception: it times every request of each replay (a request's first replay is
not a warm-up the others skip), rotates the order of the four triggers from
request to request, takes each request's median over the replays, and reports
the median and p95 over all requests and over the last 60 for each trigger,
and for the paired per-request differences against `threshold_70`, with no
noise floor or verdict. Run them on an idle machine and one at a time: they measure
wall-clock time, and a concurrent job moves the numbers.

## Limits

- Token counts are `bytes // 4`, ctx's own estimator, unless a row says
  otherwise.
- The rescue and cost runners model usage and prompt caching from the
  request bodies; they do not read provider billing. `rescue_1m.py` prices
  caching two ways: per message (a change rewrites only the messages from it
  on), and with the API's 20-position lookback, where each cache entry lives
  five minutes from the last request that wrote or read it.
- The cost oracle reads the HEAD tree's price table, so it shows that the
  code applies the table correctly, not that the table matches the
  provider's prices.
- `within noise` means a difference smaller than this machine can resolve,
  not proof of none.
