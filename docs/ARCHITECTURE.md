<sub><a href="README.md">« straitjacket / docs</a></sub>

# Architecture & code map

Use this page to locate the code responsible for capture, evidence retrieval,
host integration, and execution policy. Follow an operation from its CLI handler
to storage and the model-visible response before changing a shared component.

The module map describes implementation ownership. The acceptance tests define
the properties a change must preserve.

## The six planes

Every module belongs to one of six planes. A change belongs in one plane,
inherits that plane's invariants, and ships with a test.

| Plane | Owns | You'd change it to… |
|---|---|---|
| **Safety** | hard, non-adaptive limits: path, process, storage, secret | tighten confinement or redaction |
| **Execution** | commands, jobs, capture, host integration | add a capture surface or host adapter |
| **Derivation** | symbols, references, facts, queries | add an indexer or fact producer |
| **Evidence** | extraction, coverage, contracts | add a command-family profile |
| **Delivery** | plans, budgets, rendering, retrieval | add a deterministic renderer or plan op |
| **Behaviour** | interventions, outcomes, reflex, policy | add a measured reflex or scorecard metric |

## Which file do I touch for…

| I want to… | Start in |
|---|---|
| add a digest profile (pytest-like) for a new tool | `src/ctx/digest/<family>prof.py` + `src/ctx/contracts/<family>.toml` — see [Writing a profile](WRITING-A-PROFILE.md) |
| change how a command is classified/steered | `src/ctx/hook.py` (the PreToolUse guard — stdlib-only hot path) |
| add or change a CLI verb | `src/ctx/cli.py` (its parser block + one row in `_COMMANDS`) + a handler in `src/ctx/commands/` + its one-liner in `src/ctx/cliux.py` |
| add a `ctx q` stage | `src/ctx/query.py` |
| add an evidence-plan operator | `src/ctx/plan_ops.py` (+ `plan_ir.py`, `plan_exec.py`) |
| change how a digest is selected/sized | `src/ctx/resolver.py` (the Delivery Policy Resolver) |
| change explicit semantic worker analysis | `src/ctx/semantic/` — evidence freezing, response contract, worker transport, durable map coordinator |
| change shared execution and recovery | `src/ctx/task_runtime.py`, `taskledger.py` — root reservations, operation journal, cancellation and checkpoints |
| change investigation decisions | `src/ctx/controllers/investigation.py` — policy over registered evidence operations and existing edit verification |
| change snapcompact (`ctx get --snapcompact`, text → image) | `src/ctx/snapcompact.py` · wiring in `src/ctx/_retrieval/get.py` |
| change retrieval (`get`/`search`/spans) | `src/ctx/retrieval.py` + `src/ctx/_retrieval/` |
| change how a `repo:` line address stays valid across edits | `src/ctx/anchors.py` |
| measure whether the host's own edits are landing | `src/ctx/edit_outcomes.py` |
| change what happens when a node does not finish | `src/ctx/steward.py` (classifier + menu) · `src/ctx/recovery_policy.py` (the choice) |
| change how a node is bounded in time (wall clock, inactivity beacon) | `src/ctx/orchestrator.py` (`_run_bounded`, `NodeStalled`) · `[orchestrate] node_timeout` / `idle_timeout` in `src/ctx/config.py` |
| change prewalk (frontier → cheap handoff after one edit) | `src/ctx/orchestrator.py` (`run_one`'s prewalk branch, `PREWALK_SENTINEL`) · `src/ctx/steward.py` (`de_escalation_target`) |
| change what harnesses record about a collaboration, or resume one | `src/ctx/taskledger.py` · `src/ctx/orchestrator.py:run_route` |
| change the artifact store | `src/ctx/store.py` |
| change path confinement or secret redaction | `src/ctx/workspace.py` / `src/ctx/textutil.py` |
| add a code-navigation verb (callers/refs/def) | `src/ctx/codeverbs.py` / `src/ctx/callgraph.py` |
| change host setup / plugin rendering | `src/ctx/installer.py`, `src/ctx/wrap.py` |
| change the MCP tool surface | `src/ctx/mcp.py` |
| change the session scorecard | `src/ctx/scorecard.py` |

## Safety — hard, non-adaptive limits

No behavioural signal may weaken anything here.

| Module | Responsibility |
|---|---|
| `workspace.py` | Workspace resolution, identity, path confinement; absolute paths never leave here in model-visible form (SPEC §5). |
| `hook.py` | The PreToolUse context guard — runs on the hot path of every intercepted tool call; **stdlib-only** for latency and reliability (SPEC §10.2, §11). |
| `governance.py`, `coverage.py` | The governance table (which route each native tool call takes, per host) that `hook.py` reads and the registrations are pinned to, and `ctx coverage`, which prints it next to the coverage ledger. |
| `promptgate.py`, `task_context.py` | The `UserPromptSubmit` hook entry and the prompt gate for oversized pastes (`[intake]`): stores a paste through intake and adds context or blocks the prompt. Hot path: imports `json`, `os` and `sys` only. |
| `agyperm.py` | Keeps the user's Antigravity permission rules in force across a rewrite, by judging the original command and never approving more than it would. |
| `textutil.py` | Deterministic text: token estimation, ANSI/control stripping, **secret redaction**, bounded emission (SPEC §8, §16). |
| `surface.py`, `surface_profiles.py`, `surface_gateway.py`, `surface_reconcile.py` | The input side: `ctx surface` capability-context audit, minimal-surface compilation, the progressive-disclosure MCP gateway, and shadow reconciliation. |
| `surface_launch.py` | The launch-time surface plan `ctx wrap claude --surface` applies through ephemeral channels, and its `ctx.surface.wrap/v1` receipt. |
| `safegit.py` | Hardened git runner: disables hooks/fsmonitor/pager/textconv/ext-diff/signature-verifiers/promisor-transports, scrubs repo-steering `GIT_*` env vars, and refuses repository-local executable config keys (`filter.*`, `merge.*.driver`, `core.sshCommand`, including `config.worktree`) before matching verbs unless `CTX_GIT_TRUST_LOCAL_CONFIG=1` is set. |
| `prune.py` | `ctx prune` / `ctx setup --prune`: the audit's recommended disclosure levels applied as a decision at setup time (kernel and L0/L1 stay, L2+ deferred), compiled into each host's minimal config through `surface_profiles`, with a receipt of tokens per turn before and after. Never deletes. |
| `gate_policy.py` | Shared stdlib-only payload-aware gating across `hook`, `toolresult`, `execute`, and `surface_gateway` (widening caps up to 24–32 KiB for failing outputs/projections/starvation while never widening explicit caps or lowering direct reads). |

## Execution — running and capturing work

| Module | Responsibility |
|---|---|
| `execution.py` | Birth-time capture runner; output spools to disk and is content-addressed before the model sees it (SPEC §6.2, §7). |
| `sdk.py`, `toolresult.py`, `tooltelemetry.py` | Provider-independent async tool session, typed command results, serialized-size-aware delivery and operational observations. Shares execution, retrieval, resolver and capsule mechanisms. |
| `store.py`, `_atomic.py` | The content-addressed artifact store, quota enforcement (SPEC §12), and the shared stdlib-only leaf atomic-write helper (temp file, file fsync, `os.replace`, directory fsync). |
| `intake.py` | `ctx intake`: store pasted text, a file, stdin or the clipboard once and return a bounded digest and a handle (`ctx.intake/v1`); binary goes to the store as a leased blob. |
| `media.py` | `ctx view`: probe, overview, crop, frames, contact sheet, scene changes and subtitles for images and video, with Pillow and ffmpeg optional and ffmpeg pinned to an allow-list. |
| `jobs.py` | Long-runner backgrounding: `ctx run --bg`, `ctx job(s)`, and the cache-aware `ctx job --wait` (wake rules, `waitstate.json`). See [Waiting](WAITING.md). |
| `cachettl.py` | The one definition of prompt-cache lifetimes and the 240 s wait slice derived from them (stdlib only; `rescue.py`, `config.py`, `jobs.py` and the hook read it). |
| `decider.py`, `commands/decide.py` | The opt-in hosted decider (`[decider]`): redaction, framing, the memo and the ledger around `digest/decision_client.py`, and `ctx decide`. Imported only when the decider is `shadow` or `on`, or `ctx decide` runs. |
| `seq.py` | `ctx seq` — declared command trees (round economy without losing gates). |
| `pyeval.py` | `ctx py` — programmable capture; a Python script runs under the birth gate, only its digest returns. |
| `codeeval.py` | The child side of `ToolSession.eval`: the stdlib-only bootstrap that binds `ws` (`files`/`read`/`search` over the file set the parent computed with ctx's ignore and credential rules) and the credential-scrubbed child environment. See [Tool SDK](TOOL-SDK.md#run-a-python-script). |
| `semantic/` | Explicit depth-one model maps over immutable evidence; durable reservations and partial inference reports. Separate from deterministic derivation and observation MCP. See [Semantic analysis](SEMANTIC.md). |
| `task_runtime.py`, `evidence_access.py`, `evidence_ops.py` | Shared durable task execution and scoped, registered evidence operations. Plans, semantic maps and SDK consumers share one root context. See [Task execution](TASK-EXECUTION.md). |
| `wrap.py` | `ctx wrap <host>` — run an agent under the harness, ephemerally. |
| `installer.py` | Plugin rendering, installation, and health checks; `ctx doctor`, `ctx antigravity install` (SPEC §4, §18). |
| `proxy.py` | The Tier-0 observer proxy: byte-exact relay for API traffic that measures wire ground truth (refuses non-loopback `Host` or any `Origin` with `403`). |
| `rescue.py` | Lossless mid-session rescue: epoch-latched transcript elision (Tier-1). |
| `mcp.py` | The bounded MCP retrieval server — one tool schema with an `op` discriminator. |
| `cli.py`, `__main__.py` | CLI entry, the front door, argument parsing, and the `_COMMANDS` dispatch table (the `hook` subcommand is dispatched before argparse, for latency). |
| `commands/` | One module per verb family holding the command bodies. The table maps a command to a module *name*, so an invocation imports only the family it needs — and every dependency stays inside the function that uses it, for the same reason. |
| `config.py` | Repository policy: committed `ctx.toml` plus hard defaults (SPEC §13). See [Configuration](CONFIGURATION.md). |
| `statusline.py` | Host-neutral status-line rendering. |
| `daemon.py` | Resident `AF_UNIX` hook/command daemon with pre-warmed fast and heavy worker lanes paired with zero-dependency Rust launcher `native/ctx-client`. |

## Derivation — producing repository facts

| Module | Responsibility |
|---|---|
| `facts.py` | The typed fact store and Angle-lite joins, in per-workspace SQLite. |
| `skeleton.py` | The tree-sitter skeleton tier: imports, types, signatures with line ranges. |
| `callgraph.py` | The deterministic call graph behind `ctx callers/callees/impact`. |
| `codeverbs.py` | Symbol-addressed verbs `ctx def/refs/diag` (jedi backend, AST fallback). |
| `query.py` | `ctx q` — the composition algebra: a total pipeline, ≤ 8 stages, no loops. |
| `filesets.py` | The file-set algebra (`corpus` source, `repo.files` op); fd engine with a Python fallback. |
| `repomap.py` | The ranked repository map (damped-PageRank over the reference graph). |
| `astgrep.py`, `semgrep_engine.py` | Structural- and semantic-search engine tiers behind logical plan ops. |
| `scip_ingest.py`, `_vendor/scip_pb2.py` | Opportunistic SCIP cross-reference ingestion; degrades to none if absent. |
| `lsp.py`, `lsp_service.py`, `explore_lsp.py` | Reused per-workspace LSP broker with Linux inotify `ChangeJournal`, single-roundtrip `explore_symbol`, and automatic warm-LSP exploration enrichment on native `Read`/`Grep`/`rg`. |

## Evidence — extracting typed findings

This is the plane most contributions touch. The flow is
**extractor → `EvidenceGraph` + coverage → Evidence Contract → (resolver) → renderer**.

| Module | Responsibility |
|---|---|
| `evidence.py` | The typed evidence layer: `EvidenceGraph` / `EvidenceItem` / `CoverageReceipt` — the seam between extraction and everything downstream (EDC §5). |
| `contracts.py` | Evidence Contracts: per-outcome REQUIRED / PREFERRED / RETRIEVABLE fact classes, validated over typed facts at the selection seam (EDC §5.3). |
| `contracts/*.toml` | The committed contracts: `pytest.toml`, `lint.toml`, `investigate.toml`, `generic.toml`. |
| `digest/base.py` | Shared profile machinery: the `Profile` base class, `DigestContext`, `StreamView`. |
| `digest/__init__.py` | The **profile registry** (`_PROFILES`) and `detect_profile` / `render_run_digest`. |
| `digest/pytestprof.py` | The pytest profile (pass path `pytest/v1`; census failures `pytest/v2`) — the reference EDC instance. |
| `digest/lintprof.py`, `logprof.py`, `jsonprof.py`, `tableprof.py`, `searchprof.py`, `moreprofs.py` | Profiles for diagnostics, logs, JSON/JSONL, tables, search results, and go/cargo/jest/git-diff families. |
| `digest/callsite.py` | Confined AST call-site search lifting (with warm callgraph neighbor lookup) and pytest failure-locus hydration. |
| `digest/text.py` | The generic text profile — the universal deterministic fallback (`text/v1`). |
| `digest/chunkmap.py`, `digest/intakeprof.py` | The chunk map (`chunkmap/v1`): an intake-only table of contents for large text, and the paging that lists every chunk. |
| `digest/traceprof.py`, `delimprof.py`, `udiffprof.py`, `shapeutil.py` | Intake-only views for a pasted stack trace (`trace/v1`), delimited table (`delimited/v1`) and plain unified diff (`udiff/v1`), and the shared quoting and fitting they use. |
| `rundiff.py` | `ctx diff run:A run:B` — structural run-to-run regression digest. |

## Delivery — selecting and rendering views

| Module | Responsibility |
|---|---|
| `resolver.py` | **The Delivery Policy Resolver** — the single choke point where every ladder composes into a `DeliveryPlan` (EDC §5.4). |
| `digest/evidence_render.py` | The plan-obeying **pure** renderer for census-grade profiles: `(graph, contract, plan) → bytes`. |
| `snapcompact.py` | Deterministic text → monospace bitmap PNG rendering (the "snapcompact" technique) plus a cited, best-effort token-cost estimate; opt-in via `ctx get --snapcompact`. Requires the `image` extra (Pillow); degrades with a clear error, never a bare traceback. |
| `plan_ir.py`, `plan_ops.py`, `plan_exec.py` | The compiled evidence-plan IR (a total, bounded DAG), its logical operators, and the executor + `investigate/v1` digest. |
| `ask.py` | `ctx ask` — intents as typed plan presets (the seven intents). |
| `edit_outcomes.py` | What happened to the host's own Edit/Write: a closed-vocabulary classifier over the tool result and a privacy-safe rate ledger. Every row names the edit **format** (search/replace, whole-file, patch, anchored `ctx edit apply`) and the **model** (`CTX_MODEL`, set by `ctx orchestrate` on every launch; else the transcript tail; else `unknown`), so `summarize_rows` can split success by (model, format). `evals/edit_format_by_model.py` replays that split. Observation only. |
| `edit_transactions.py`, `commands/edit.py` | `ctx edit plan\|preview\|apply`: a sealed, anchor-verified edit transaction (compare-and-swap on content, not fuzzy patching) — CLI-only by the same invariant that keeps `ctx run` the one path to filesystem mutation. |
| `anchors.py` | Content anchors and line tags: the verify → relocate → refuse ladder that keeps a `repo:` line address meaningful after an edit. Pure and total ([ANCHORS.md](ANCHORS.md)). |
| `retrieval.py`, `_retrieval/` | Bounded `ctx search` / `get` / `stats` / spans: deterministic, budget-capped, provenance-bearing (SPEC §6.3–6.5). |
| `refs.py` | The reference/handle grammar (`run:…#stdout`, spans) (SPEC §6.1). |
| `substitute.py` | The retired collapse substitutions: the types and entry point remain, `collapse` returns nothing, and `symbol_hint` offers `ctx q refs` beside an identifier search. |
| `prefixassets.py` | The prefix-stability contract: every byte injected into the prompt prefix is locked behind a manifest. |
| `pricing.py`, `data/model-prices.json` | Host-neutral model pricing. |
| `debt.py` | `ctx debt` — declared omission for engineering scope. |

## Behaviour — measuring agent response

| Module | Responsibility |
|---|---|
| `reflex.py` | The reflex arc: deterministic behavioural detectors, an append-only outcome ledger, and the densify-on-starvation latch. |
| `policy.py` | Learned policy epochs: run telemetry compiled into committed policy. |
| `engagement.py` | Graduated engagement: scaling the harness footprint to measured task scale. |
| `evidence_outcomes.py`, `plan_value.py` | Deterministic evidence→follow-up association and per-operator follow-up statistics. |
| `scorecard.py` | The session scorecard: cache / cost / effort economics from `wire.jsonl`. |
| `replay.py` | The session-history replay learning loop (`ctx replay --regret/--outcomes`). |
| `checkpoint.py` | Epoch checkpoints: freeze task state — goal, decisions, evidence handles (SPEC §14). |
| `taskledger.py` | The task ledger: six closed-vocabulary row types, append/load/fold, the inbox. The bus harnesses collaborate over ([TASK-LEDGER.md](TASK-LEDGER.md)). |
| `steward.py` | Typed failure classification and the action menu for the recovery policy; every decision is a ledger row before it is acted on. |
| `recovery_policy.py` | The promoted AlphaEvolve `choose_recovery` seam: retry / escalate / re-plan / honest stop, by failure kind and remaining budget. |
| `orchestrator.py`'s prewalk branch, `steward.py`'s `de_escalation_target` | Prewalk: a frontier model plans and makes one edit, then hands the same node off to the cheapest cheaper model installed ([PREWALK.md](PREWALK.md)). |

## The native hook

`native/` holds `native/ctx-client` (a zero-dependency Rust launcher that talks
to the resident `ctx daemon serve` Unix socket with transparent CLI fallback when the
daemon cannot be reached; a `ctx run` the daemon took, which it acknowledges before it
starts it, is never run a second time: if its answer is lost, the client says so and exits
1, while one the daemon closed unacknowledged runs locally, once; a known gap: when every
daemon worker stays busy for the run's whole reply timeout, at least 120 s, the client gives
up on the acknowledgement with the same message and exit 1, and the daemon, which refuses a
run it can no longer acknowledge, does not run it either) and
`native/ctx-hook-native` (an optional Rust implementation of the PostToolUse
shim, ~3 ms vs ~29 ms for Python, parity-tested against `hook.py`). Both are
accelerators, not requirements — the Python hook ships the same decision on
every code path.

---

For the invariants every change is reviewed against, and how to run the tests,
see [`CONTRIBUTING.md`](../CONTRIBUTING.md). For the normative contracts, see
[`spec/`](../spec/).
