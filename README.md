# straitjacket

**A context sidecar for coding agents.**

Cut wasteful token spend, reduce turns with LSP, and delay context compaction —
without lossy compression.

Straitjacket runs alongside Claude Code, Codex, Antigravity, Hermes, Oh My Pi,
OpenCode, and DeepSeek Harness. Your harness keeps running the model, handling
auth, and controlling permissions. Straitjacket stores noisy command output
locally once, hands the model a compact digest with exact retrieval handles,
resolves code structure through reused language servers, and keeps the active
transcript lean so sessions stay sharp longer.

<p>
  <a href="https://code.claude.com/"><img src="assets/agents/claude.svg" width="36" height="36" alt="Claude Code" title="Claude Code"></a>
  <a href="https://developers.openai.com/codex/"><img src="assets/agents/codex.svg" width="36" height="36" alt="Codex" title="Codex"></a>
  <a href="https://antigravity.google/"><img src="assets/agents/antigravity.png" width="36" height="36" alt="Antigravity" title="Antigravity"></a>
  <a href="https://github.com/NousResearch/hermes-agent"><img src="assets/agents/hermes.svg" width="36" height="36" alt="Hermes" title="Hermes"></a>
  <a href="https://github.com/can1357/oh-my-pi"><img src="assets/agents/omp.svg" width="36" height="36" alt="Oh My Pi" title="Oh My Pi"></a>
  <a href="https://opencode.ai/"><img src="assets/agents/opencode.svg" width="36" height="36" alt="OpenCode" title="OpenCode"></a>
  <a href="https://github.com/deepseek-ai/deepseek-harness"><img src="assets/agents/dsh.svg" width="36" height="36" alt="DeepSeek Harness" title="DeepSeek Harness"></a>
</p>

Python 3.11+ · `ctx-harness` v1.7.0 · Apache-2.0 · [Documentation](https://vamsiramakrishnan.github.io/straitjacket/)

**Why without lossy compression matters:** on a [20,001-line log replay](evals/cache-ab-2026-11-23.md),
head-and-tail truncation cuts the output to 1,219 tokens and silently drops a
quiet fallback event at line 14,238. Straitjacket reduces 302,628 tokens to a
531-token canonical digest, keeps line 14,238 intact, stores all captured bytes
verbatim on disk, and retrieves any omitted line on demand. This local fixture
measures tool-output delivery. [End-to-end task success and cost need separate measurements](#what-the-measurements-show).

## Try it on a failing test

In a repository with a pytest suite, run:

```sh
curl -fsSL https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/scripts/install.sh | sh
# or manually:
uv tool install 'ctx-harness[full]'   # or: python -m pip install 'ctx-harness[full]'
ctx setup --global && ctx tools install --auto
ctx run -- pytest -q
```

For a long failure, `ctx` stores the full output on disk and returns the failing
test names, a short digest, and a handle. For a failing test command, the digest
records the child exit code and `ctx run` returns 3. Search the stored stream
and pull only the traceback lines you need:

```sh
ctx search run:ba3d1020ee8f#stdout 'AssertionError'
ctx get run:ba3d1020ee8f#stdout --lines 140:180
```

Replace the sample handle with the one from your run. The default capture limit
is 64 MiB per stream; if output crosses it, the digest explicitly identifies the
discarded middle. To connect your coding harness, run `ctx setup` and then
`ctx doctor`. [Installation and host setup](docs/GETTING-STARTED.md).

## What the sidecar does

| Goal | How Straitjacket helps | Start here |
|---|---|---|
| **Cut wasteful token spend** | Capture huge logs and test runs once on disk, keep prompt prefixes stable, and trim unused skill/MCP schemas from every turn | [How it works](docs/HOW-IT-WORKS.md) · [Capability surface](docs/CAPABILITY-SURFACE.md) |
| **Reduce turns with LSP** | Pre-warm language servers on `Read`/`Grep`, attach compact warm symbol cards automatically, and query hover, references, fresh diagnostics, and sealed cross-file renames | [Language servers (LSP)](docs/LSP.md) · [Code search](docs/CODE-SEARCH.md) |
| **Delay context compaction** | Keep raw floods out of the transcript, defer dead per-turn schemas, and optionally offload aging tool results into frozen lossless epochs | [Lossless rescue](docs/LOSSLESS-RESCUE.md) · [Prompt prefixes](docs/QUERY-AWARE-SELECTION.md) |
| **Keep every byte recoverable** | Never truncate silently or summarize away details; every omitted region keeps an exact handle (and anchored `repo:` spans follow edits) | [Why straitjacket](docs/WHY-STRAITJACKET.md) · [Anchored addresses](docs/ANCHORS.md) |
| **Delegate across harnesses** | Route steps across Claude Code, Codex, Antigravity, OpenCode, Hermes, OMP, and DSH over ACP using handles instead of full transcripts | [ACP setup](docs/ACP.md) · [Worker routing](docs/ROUTING.md) |
| **Select a Gemini 4 model** | Discover and select Hydrogen, Neon, Carbon, or Argon in native Antigravity sessions | [Antigravity sessions](docs/NATIVE-AGY-SESSIONS.md) |

## Cut wasteful token spend — without lossy compression

A bulky test log or build output that lands early in a session is not billed once: it
stays in the conversation and gets re-read on every turn that follows. Lossy
compression (head-and-tail truncation, loud-line `ERROR` filters, or LLM
summarization) trims the byte count by permanently throwing away lines — often
silently dropping the quiet detail you need next.

Straitjacket separates **what stays on disk** from **what enters the prompt**:

- **Zero silent loss:** `ctx run` and host hooks persist raw stdout/stderr
  locally and emit a deterministic, format-aware digest (`pytest`, logs, JSON,
  linters, diffs, markdown, structured outlines) with exact handles for omitted
  regions. Pull any omitted line verbatim with `ctx search` and `ctx get`.
- **Trim dead per-turn schema weight:** unused MCP servers and skill
  descriptions pad every single request. Run `ctx surface inventory` or
  `ctx prune` to audit per-turn token overhead, or launch Claude Code with
  `ctx wrap claude --surface auto` to shorten descriptions for skills your
  project's history never used. [Skill and tool pruning](docs/CAPABILITY-SURFACE.md).
- **Keep prompt prefixes cache-friendly:** deterministic local digests keep
  earlier transcript bytes stable across turns. For custom model clients,
  `--cache-prefix` places fixed reference material ahead of changing questions
  and selected excerpts:

```sh
ctx compress build.log --query 'Which target failed?' --cache-prefix reference.txt
```

Send `cache_wrap.prefix` first and `cache_wrap.suffix` second; identical
reference material yields byte-identical prefixes across questions. Measure real
usage with `ctx stats --session` and compare runs on task completion, cache
reads/writes, uncached input, output, and total cost. [Prompt layout](docs/QUERY-AWARE-SELECTION.md) · [Session measurement](docs/HOW-IT-WORKS.md).

## Reduce turns intelligently with LSP

Agents waste turns when they navigate code by trial-and-error: recursive grep,
reading whole files to find one definition, guessing call sites, and applying
manual multi-file edits that leave stale imports or broken references behind.

Straitjacket connects directly to your installed language servers — no extra
model or GPU calls — and reuses one server per workspace over a private local
Unix socket:

```sh
ctx lsp hover src/example.py:4:7
ctx lsp refs repo:src/example.py:Example.method
ctx lsp diagnostics src/example.py:1:1
```

For multi-file refactors, plan a semantic rename or code action through LSP and
apply it as a hash-sealed `ctx edit` transaction instead of burning turns
hunting down every call site by hand:

```sh
ctx lsp rename src/example.py:4:7 --new-name better_name --out rename-plan.json
ctx edit preview rename-plan.json
ctx edit apply rename-plan.json
```

- **Automatic exploration enrichment:** with host hooks active (`[guard]
  exploration_lsp = true`), `SessionStart` and cold code `Read`/`Grep`/shell
  `rg` calls pre-warm the workspace LSP in the background and attach a compact
  (`<= 760`-byte) `[ctx lsp:...]` card in `additionalContext` (definition,
  hover type signature, and non-import semantic caller snippets) once a warm
  server is listening, while emitting 0 bytes on clean reads and duplicate
  queries.
- **Broad language registry:** built-in server definitions for Python,
  TypeScript/JavaScript, Go, Rust, C/C++, C#, Java, Kotlin, Lua, PHP, Ruby,
  Scala, shell, and Swift (with CI/local replay verified on Pyright,
  `typescript-language-server`, `gopls`, and `rust-analyzer`, and custom servers
  supported via `CTX_LSP_SERVERS`).
- **Fresh post-edit diagnostics:** after a `ctx edit` write, available LSP
  diagnostics run alongside built-in syntax checks and disclose freshness
  explicitly rather than treating stale or missing reports as clean.
- **Layered symbol navigation:** `ctx refs` automatically tries SCIP, then LSP,
  then Jedi/textual fallback and labels which engine answered. Pair LSP with
  fast local lookups when you want a starting point or a bounded slice:

```sh
ctx pack "Where does parse_ref validate a run handle?" --files 3
ctx search repo: sym:parse_ref
ctx def repo:src/ctx/refs.py:parse_ref
ctx refs parse_ref --path src/ctx
```

When files shift mid-session, content-anchored addresses
(`--lines 40:52@07407f1c`) relocate moved code automatically and refuse if the
underlying lines changed — avoiding wasted turns debugging stale line numbers.
[Language servers (LSP)](docs/LSP.md) · [Code search](docs/CODE-SEARCH.md) · [Investigation workflows](docs/USE-CASES.md).

## Delay context compaction events

Host compaction happens when noisy tool outputs, whole-file reads, and bloated
tool schemas fill the context window — forcing the host to summarize older turns
and often busting prompt caches. Straitjacket pushes compaction much further out
through active, lossless context management:

1. **Keep floods out from turn one:** large command results stay in the local
   store behind a compact digest, and follow-up `ctx get` reads remain bounded.
   You carry a few hundred tokens across later turns instead of hundreds of
   thousands.
2. **Cut fixed per-turn overhead:** `ctx prune` and
   `ctx wrap claude --surface auto` keep unused skills and MCP schemas out of
   every turn's context budget without deleting anything.
3. **Offload aging tool results without losing them:** mark task boundaries with
   `ctx checkpoint` or enable opt-in epoch-latched rescue (`--rescue-pct` on the
   Claude proxy). When the working budget (the context window, at most
   `CTX_WORKING_BUDGET_TOKENS`, default 200K tokens) fills past the threshold,
   older oversized tool results are persisted to disk and replaced in one
   frozen, cache-friendly epoch — freeing runway before host compaction
   triggers, while keeping every original byte recoverable by handle even after
   compaction runs.

[Lossless mid-session rescue](docs/LOSSLESS-RESCUE.md) · [How context stays lean](docs/HOW-IT-WORKS.md).

## Delegate across harnesses (optional)

When you want different coding agents for exploration, implementation, and
verification, `ctx orchestrate` routes each step over Agent Client Protocol
(ACP) and hands workers compact handles and checkpoints instead of forwarding
entire conversation transcripts. The task ledger tracks attempts and resumes
interrupted runs; the relay passes live handle updates between peers.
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

Straitjacket publishes both delivery measurements and end-to-end agent runs —
including small-output cases where adding a wrapper cost more than running
natively.

| Workload | Observed result |
|---|---|
| [6-scenario live Antigravity SDK A/B (`large_repo_bugfix`, `code_review`, `json_audit`, `lsp_refactor`, `quiet_flood`, `small_surgical`), December 10](evals/antigravity-v17-ab-2026-12-10.md) | 6/6 passed on both arms (`gemini-4-hydrogen`, `n = 1` per scenario); Straitjacket cut tool-delivered bytes **404,079 → 91,458 B (-77.4%)**, billed tokens **711,239 → 388,661 (-45.4%)**, and API cost **$0.40679 → $0.30606 (-24.8%)**, winning 6/6 scenarios (`large_repo_bugfix` -52.0% tokens, `code_review` -23.6% tokens). |
| [v1.7.0 local latency & fidelity microbenchmark (`N = 10`), December 10](evals/v17-perf-2026-12-10.md) | Warm in-process `PostToolUse` Read **3.635 ms p50** (`7.46×` vs `v1.6.0`); resident daemon `ctx-client` **5.13×–23.75×** vs cold (`get` 11.2 ms, `search` 9.8 ms); `json_v1_800row_exact` exact zero-omitted table **44.0 ms p50** (`85,541 → 1,193 B`). |
| [20,001-line log fixture, replayed November 23](evals/cache-ab-2026-11-23.md) | The raw log took 302,628 o200k_base tokens. The canonical digest took 531; actual counts were 531–537 as opaque run handles changed. It retained the quiet event at line 14,238, preserved the captured bytes exactly, and retrieved an omitted control line. No model ran. |
| [9-file cross-file Python refactor, LSP vs. explicit edits](evals/lsp-edit-comparison-2026-10-29.md) | Controlled model-free replay (3 repeats): LSP semantic rename cut scripted tool calls from 14 to 7, saved 18.7% tool-result tokens (4,295 → 3,491) and 589 argument tokens vs. discovery/read/explicit edits, and left 3 unrelated same-name files untouched. Live agent turns and billing require separate measurement. |
| [Automatic warm-LSP exploration enrichment, local replay](evals/explore-lsp-2026-12-09.md) | Deterministic model-free local replay: single-RPC `explore_symbol` ran 1.84× faster than 3 separate RPCs (12.1 ms vs 22.3 ms p50); warm `Grep` hook ran in 29.9 ms p50 emitting a 143 B card (2 semantic callers vs 6 raw grep lines); cold `Read` warmup, clean `Read`, and duplicate `Grep` emitted 0 B. No model ran. |
| [Source ranges after edits](evals/anchor-drift-2026-08-20.md) | Across 1,920 lookups, anchored ranges relocated 1,452 times, verified in place twice, refused 466 times, and returned the wrong content zero times. |
| [Finding files on 14 DeepSWE tasks](evals/agentbench/results/pack_recall.json) | Among the top eight suggestions, `ctx pack` found 54.0% of existing files touched by the reference fix on average. Ranking by grep count found 42.9%. Grep found at least one relevant file on all 14 tasks, the pack on 12. |
| [Three live canary tasks, one run per arm](evals/agentbench/RESULTS.md) | Both arms solved 3/3. With the wrapper, median cache hit rate rose from 96.5% to 97.5% and total cost rose from $0.67 to $0.92. Small, already-bounded outputs are often cheaper natively. |
| [DeepSWE, eight Python tasks, Haiku, 60-turn cap](evals/agentbench/deepswe-2026-09-13.md) | The wrapped arm passed 177 held-out fail-to-pass test IDs on committed patches versus 54 for plain Claude. The runs cost $5.74 and $5.42 respectively. Neither arm fully resolved a task. |

## Integration and storage

The CLI works in any terminal. Claude Code and Codex can replace oversized
results after a command runs. Antigravity CLI can rewrite supported calls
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

Useful first contributions: [add a digest profile for a command you use](docs/WRITING-A-PROFILE.md),
reproduce an output that loses important detail, or add a small-output case
where the wrapper costs more than it saves. Include the command, expected
detail, and reproduction steps in an [issue](https://github.com/vamsiramakrishnan/straitjacket/issues/new).
The [evaluation guide](evals/README.md) shows how to check delivery without a model.

## Related projects

- [branchyard](https://github.com/vamsiramakrishnan/branchyard). Run coding agents on isolated branches, route turns through AIPlex, and review their changes (exports `sj_run` correlation tags when `ctx` is active).
- [aiplex](https://github.com/vamsiramakrishnan/aiplex). Multi-tenant team access points, budgets, WIF/STS credentials, shared skills and agents, and prompt-cache/workflow telemetry (`aiplex usage summary --by tag:sj_run`).
- [anvil](https://github.com/vamsiramakrishnan/anvil). Capability-scoped connector gateway, encrypted credential vault, and lean tool/skill packages for Branchyard and AIPlex.
