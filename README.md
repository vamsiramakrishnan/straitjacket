# Straitjacket

**Cut context waste. Keep the evidence.**

Straitjacket is a context sidecar for coding agents. It saves large command
outputs locally and gives your agent a short digest. Pull up the exact
failure, trace the callers of a suspect function and compare test runs
after the fix. Save a checkpoint to resume later or hand the investigation
to another agent with access to the same evidence.

In the demo, your agent previews ten lines of a 5,000-line log. A search
finds stale prices on line 2,718. Line 2,717 reveals the primary was offline.

[Try it offline](docs/GETTING-STARTED.md#install) · [Connect your agent](docs/HOST-CAPABILITIES.md)

<p>
  <a href="https://code.claude.com/"><img src="assets/agents/claude.svg" width="36" height="36" alt="Claude Code" title="Claude Code"></a>
  <a href="https://developers.openai.com/codex/"><img src="assets/agents/codex.svg" width="36" height="36" alt="Codex" title="Codex"></a>
  <a href="https://antigravity.google/"><img src="assets/agents/antigravity.png" width="36" height="36" alt="Antigravity" title="Antigravity"></a>
  <a href="https://github.com/NousResearch/hermes-agent"><img src="assets/agents/hermes.svg" width="36" height="36" alt="Hermes" title="Hermes"></a>
  <a href="https://github.com/can1357/oh-my-pi"><img src="assets/agents/omp.svg" width="36" height="36" alt="Oh My Pi" title="Oh My Pi"></a>
  <a href="https://opencode.ai/"><img src="assets/agents/opencode.svg" width="36" height="36" alt="OpenCode" title="OpenCode"></a>
  <a href="https://github.com/deepseek-ai/deepseek-harness"><img src="assets/agents/dsh.svg" width="36" height="36" alt="DeepSeek Harness" title="DeepSeek Harness"></a>
</p>

Python 3.11+ · `ctx-harness` v1.11.0 · Apache-2.0 · [Documentation](https://vamsiramakrishnan.github.io/straitjacket/)

## Try it on a failing test

Install the base CLI in your Python environment. From a project that already
uses pytest, run one suite. This leaves your agent configuration alone.
Captured output is **local plaintext**, so choose a test without secrets.

```sh
python -m pip install ctx-harness
ctx run -- pytest -q
```

For a long failure, look for a test name, the exit code and a `run:` handle.
A failing command normally makes `ctx run` return 3. Copy the actual handle
into the next block. Use the line number from the search to choose the range.

```sh
run=run:ba3d1020ee8f
ctx search "$run#stdout" AssertionError
ctx get "$run#stdout" --lines 140:180
```

Use `#stderr` for the other stream. The default limit is 64 MiB per stream.
Beyond that limit, the digest marks the discarded middle. Only captured
bytes remain retrievable, subject to redaction and retention.

## When does it help?

- **Noisy output.** On a [20,001-line replay](evals/cache-ab-2026-11-23.md),
  a head-and-tail preview missed a quiet fallback at line 14,238.
  Straitjacket kept it in a 531-token canonical digest of a 302,628-token
  log. A separate lookup recovered an omitted line.
- **Coding tasks.** In [six paired Antigravity runs](evals/antigravity-v17-ab-2026-12-10.md),
  both configurations passed 6/6. The sidecar used 45.4% fewer billed tokens
  overall. One run per scenario cannot establish a higher success rate.
- **Short answers.** On [three small tasks](evals/agentbench/RESULTS.md),
  both configurations passed 3/3 and adding the sidecar cost more. Keep
  short results native when the extra lookup adds nothing.

To connect an agent, run `ctx setup` in the repository, then `ctx doctor`. Claude Code, Codex and
Antigravity can also [install a plugin](docs/GETTING-STARTED.md#or-install-a-plugin).
Use `ctx gain` to estimate output kept out of context. Check provider usage
for billed cost and run the same acceptance tests for both configurations.
[Compare measurements](#what-the-measurements-show).

## What the sidecar does

| If your agent spends time on… | Try this | What to check |
|---|---|---|
| Rereading test logs | [Capture once and search by handle](docs/HOW-IT-WORKS.md) | Can it quote the failure and the lines leading up to it? |
| Reading two test logs to find a regression | [Compare saved runs with `ctx diff`](docs/CLI.md#compare-runs-ctx-diff) | Which pytest failures appeared or disappeared? |
| Searching every file for a caller | [Query definitions, references and diagnostics](docs/LSP.md) | Does the language server cover this project? |
| Editing code that has moved | [Check a source range by its content hash](docs/ANCHORS.md) | Can the agent recover the intended lines or tell you they changed? |
| Sending unused tool descriptions every turn | [Inspect your skills and MCP tools](docs/CAPABILITY-SURFACE.md) | Which tools does this task actually need? |
| Losing earlier results during long sessions | [Save a checkpoint and retrieve older evidence](docs/LOSSLESS-RESCUE.md) | Are the results still available when you resume? |
| Passing work between agents | [Share checkpoints and handles](docs/HARNESS-COLLABORATION.md) | Can the next worker read the same evidence store? |

## Choose what enters the prompt

Tool descriptions can consume space even on turns where no tools run.
Inspect that overhead with `ctx surface inventory`. To defer unused tool
descriptions in Claude Code, try `ctx wrap claude --surface auto`.

For custom model clients, keep fixed reference text first and append the
question and selected lines. This lets a provider reuse the prefix.

```sh
ctx compress build.log --query 'Which target failed?' --cache-prefix reference.txt
```

Send `cache_wrap.prefix` followed by `cache_wrap.suffix`. Compare cache
reads, writes, uncached input and cost with `ctx stats --session`.
[Prompt layout](docs/QUERY-AWARE-SELECTION.md) · [Session measurement](docs/HOW-IT-WORKS.md).

## Check a refactor before editing

With a [language server](docs/LSP.md) installed, inspect callers and
diagnostics. Use the path, line and column of a symbol in your repository.

```sh
ctx lsp hover src/example.py:4:7
ctx lsp refs repo:src/example.py:Example.method
ctx lsp diagnostics src/example.py:1:1
```

For a cross-file rename, review the planned changes before applying them.

```sh
ctx lsp rename src/example.py:4:7 --new-name better_name --out rename-plan.json
ctx edit preview rename-plan.json
ctx edit apply rename-plan.json
```

When code moves, a range such as `--lines 40:52@07407f1c` lets the agent
check the original content. A matching range can move. If the text changed,
the lookup refuses to serve a different span. [Code search](docs/CODE-SEARCH.md) · [Investigation workflows](docs/USE-CASES.md).

## Delegate across harnesses (optional)

When you want different coding agents for exploration, implementation, and
verification, `ctx orchestrate` routes each step over Agent Client Protocol
(ACP) and hands workers compact handles and checkpoints. The task ledger
tracks attempts and resumes interrupted runs. The relay passes live handle
updates between peers.
[ACP setup for all seven harnesses](docs/ACP.md) · [Worker routing](docs/ROUTING.md) · [Task ledger](docs/TASK-LEDGER.md) · [Relay](docs/RELAY.md).

```sh
ctx setup --host opencode --acp --acp-model 'provider/model-id'
ctx orchestrate 'Review the current diff' --dry-run
```

Replace `provider/model-id` with an ID advertised by that endpoint. Use the
[checkout installation](#development) for model-free previews of general tasks
and the latest Gemini 4 routing entries. For native Antigravity sessions
(Hydrogen, Neon, Carbon, or Argon), run `agy models` and pass a listed slug such
as `gemini-4-hydrogen-high` to `--model` in `ctx collab`.
[Antigravity guide](docs/NATIVE-AGY-SESSIONS.md).

## What the measurements show

Compare a digest with its original log to measure how much text entered
context. Compare two patches against the same held-out tests to measure
quality. Only the provider’s usage record tells you what you paid.

| Workload | Observed result |
|---|---|
| [6-scenario live Antigravity SDK A/B (`large_repo_bugfix`, `code_review`, `json_audit`, `lsp_refactor`, `quiet_flood`, `small_surgical`), December 10](evals/antigravity-v17-ab-2026-12-10.md) | 6/6 passed on both arms (`gemini-4-hydrogen`, `n = 1` per scenario); Straitjacket cut tool-delivered bytes **404,079 → 91,458 B (-77.4%)**, billed tokens **711,239 → 388,661 (-45.4%)**, and API cost **$0.40679 → $0.30606 (-24.8%)**, reducing billed tokens on all six (`large_repo_bugfix` -52.0% tokens, `code_review` -23.6% tokens). |
| [v1.7.1 local latency & fidelity microbenchmark (`N = 10`), December 10](evals/v17-perf-2026-12-10.md) | Warm in-process `PostToolUse` Read **3.635 ms p50** (`7.46×` vs `v1.6.0`); resident daemon `ctx-client` **5.13×–23.75×** vs cold (`get` 11.2 ms, `search` 9.8 ms); `json_v1_800row_exact` exact zero-omitted table **44.0 ms p50** (`85,541 → 1,193 B`). |
| [20,001-line log fixture, replayed November 23](evals/cache-ab-2026-11-23.md) | The raw log took 302,628 o200k_base tokens. The canonical digest took 531; actual counts were 531–537 as opaque run handles changed. It retained the quiet event at line 14,238, preserved the captured bytes exactly, and retrieved an omitted control line. No model ran. |
| [9-file cross-file Python refactor, LSP vs. explicit edits](evals/lsp-edit-comparison-2026-10-29.md) | Controlled model-free replay (3 repeats): LSP semantic rename cut scripted tool calls from 14 to 7, saved 18.7% tool-result tokens (4,295 → 3,491) and 589 argument tokens vs. discovery/read/explicit edits, and left 3 unrelated same-name files untouched. Live agent turns and billing require separate measurement. |
| [Automatic warm-LSP exploration enrichment, local replay](evals/explore-lsp-2026-12-09.md) | Deterministic model-free local replay: single-RPC `explore_symbol` ran 1.84× faster than 3 separate RPCs (12.1 ms vs 22.3 ms p50); warm `Grep` hook ran in 29.9 ms p50 emitting a 143 B card (2 semantic callers vs 6 raw grep lines); cold `Read` warmup, clean `Read`, and duplicate `Grep` emitted 0 B. No model ran. |
| [Source ranges after edits](evals/anchor-drift-2026-08-20.md) | Across 1,920 lookups, anchored ranges relocated 1,452 times, verified in place twice, refused 466 times, and returned the wrong content zero times. |
| [Finding files on 14 DeepSWE tasks](evals/agentbench/results/pack_recall.json) | Among the top eight suggestions, `ctx pack` found 54.0% of existing files touched by the reference fix on average. Ranking by grep count found 42.9%. Grep found at least one relevant file on all 14 tasks, the pack on 12. |
| [Three live canary tasks, one run per arm](evals/agentbench/RESULTS.md) | Both arms solved 3/3. With the wrapper, median cache hit rate rose from 96.5% to 97.5% and total cost rose from $0.67 to $0.92. Small, already-bounded outputs are often cheaper natively. |
| [DeepSWE, eight Python tasks, Haiku, 60-turn cap](evals/agentbench/deepswe-2026-09-13.md) | The wrapped arm passed 177 held-out fail-to-pass test IDs on committed patches versus 54 for plain Claude. The runs cost $5.74 and $5.42 respectively. Neither arm fully resolved a task. |

## Integration and storage

Your host controls the model, credentials and approvals.
The CLI works in a terminal. Claude Code can replace oversized results after
a command runs. The Codex adapter supports replacement in contract tests,
with live confirmation pending. Antigravity CLI can rewrite supported calls
before execution. Hermes, Oh My Pi, and OpenCode can rewrite arguments and
replace text results. DeepSeek Harness can gate calls and replace text results.
The [host matrix](docs/HOST-CAPABILITIES.md) lists version-specific behavior
and distinguishes live observations from adapter tests.

Captured artifacts live in a local plaintext store. Model-visible reads follow
the configured redaction policy. Unpinned artifacts become eligible for
collection after 30 days by default and remain until `ctx gc` runs. Commands
run with the invoking user's permissions. [Configuration](docs/CONFIGURATION.md).

[Verified edits](docs/EDIT-LOOP.md) · [Tool SDK](docs/TOOL-SDK.md) ·
[CLI reference](docs/CLI.md) · [All guides](docs/README.md) · [Changelog](CHANGELOG.md)

## Development

```bash
git clone https://github.com/vamsiramakrishnan/straitjacket.git
cd straitjacket
python -m pip install -e '.[dev]'
pytest
```

New mechanisms need deterministic output, explicit degradation, and a named
evaluation gate. Follow [CONTRIBUTING.md](CONTRIBUTING.md).

To contribute, [add a digest profile for a command you use](docs/WRITING-A-PROFILE.md),
reproduce an output that loses important detail, or add a small-output case
where the wrapper costs more than it saves. Include the command, expected
detail, and reproduction steps in an [issue](https://github.com/vamsiramakrishnan/straitjacket/issues/new).
The [evaluation guide](evals/README.md) shows how to check delivery without a model.

## Related projects

- [Branchyard](https://github.com/vamsiramakrishnan/branchyard) runs agents in separate worktrees. Unless its context sidecar is disabled, the engine takes `sj_run` from `SJ_RUN`, `STRAITJACKET_RUN` or a non-default `CTX_SESSION_ID`, in order. Reading a run log still requires access to its local store.
- [AIPlex](https://github.com/vamsiramakrishnan/aiplex) applies quotas to requests routed through it. Include `sj_run` in `AIPLEX_TAG_KEYS_ALLOWED` to compare routed usage (`aiplex usage summary --by tag:sj_run`) with estimated context savings (`ctx gain`). Local `aiplex dev` already allows it by default.
- [Anvil](https://github.com/vamsiramakrishnan/anvil) classifies operations for generated Python clients. [Read an AIPlex budget inside ctx](docs/CAPABILITY-SURFACE.md#read-an-aiplex-budget-inside-ctx) to check all three CLIs together.
