# Straitjacket documentation

**Cut context waste. Keep the evidence.**

Straitjacket is a context sidecar for coding agents. Search captured
output, [trace a function’s callers](CODE-SEARCH.md) and [compare test runs](CLI.md#compare-runs-ctx-diff).
[Save a checkpoint](HARNESS-COLLABORATION.md) so another agent with access
to the same evidence can continue the investigation.

Install `ctx-harness` and run `ctx`. [Find out why a service returned stale prices](GETTING-STARTED.md#install)
in a 5,000-line log, then [connect your host](GETTING-STARTED.md#configure-the-repository).

Captured output stays on disk in plaintext. [Review the storage limits](GETTING-STARTED.md#know-the-data-boundary)
before using real logs. Use the [measured results](../README.md#what-the-measurements-show)
to distinguish a smaller prompt from a better patch.

| What you want to do | Guide |
|---|---|
| Install `ctx`, capture a noisy run, and connect your agent | [Getting started](GETTING-STARTED.md), [How it works](HOW-IT-WORKS.md) |
| Reduce turns with reused language servers (hover, refs, diagnostics, rename) | [Language servers (LSP)](LSP.md), [Code search](CODE-SEARCH.md), [Investigation workflows](USE-CASES.md) |
| Delay context compaction and trim unused skills/MCP schemas | [Lossless rescue](LOSSLESS-RESCUE.md), [Capability surface](CAPABILITY-SURFACE.md) |
| Keep prompt prefixes stable and measure session token usage | [Query-aware selection](QUERY-AWARE-SELECTION.md), [How it works](HOW-IT-WORKS.md) |
| Understand why lossless sidecar capture beats truncation and summarization | [Why straitjacket](WHY-STRAITJACKET.md), [Comparisons](COMPARISONS.md) |
| Delegate steps across coding harnesses over ACP | [Harness collaboration](HARNESS-COLLABORATION.md), [ACP setup](ACP.md), [Worker routing](ROUTING.md) |
| Select a Gemini 4 model in Antigravity | [Native sessions and model IDs](NATIVE-AGY-SESSIONS.md) |

[Project README](../README.md) · [CLI](CLI.md) · [Configuration](CONFIGURATION.md) · [Troubleshooting](TROUBLESHOOTING.md)

## Find the right page

| Need | Read |
|---|---|
| Assess the next harness improvements | [Harness Playbook application](HARNESS-PLAYBOOK.md) |
| See what we took from FreeHand and fx, and what is next | [Lessons from FreeHand and fx](LEARNING-FROM-FREEHAND-AND-FX.md) |
| Understand why Straitjacket avoids lossy compression | [Why straitjacket](WHY-STRAITJACKET.md) |
| Configure budgets, storage, or redaction | [Configuration](CONFIGURATION.md) |
| Compare host enforcement | [Host capabilities](HOST-CAPABILITIES.md) |
| Handle a large paste, a large file, an image or a video | [Pastes and media](PASTES-AND-MEDIA.md) |
| Connect Hermes, OMP, OpenCode, or DSH | [Agent integrations](AGENT-INTEGRATIONS.md) |
| Embed bounded tools in your own harness | [Tool SDK](TOOL-SDK.md) |
| Understand handles, spans, and profiles | [Core concepts](CONCEPTS.md) |
| Search with filters, cite history, get a context pack, run ctx as the host | [Code search](CODE-SEARCH.md) |
| Apply, verify, and expand an observed edit | [Edit loop](EDIT-LOOP.md) |
| Understand content-stable repository addresses | [Anchors](ANCHORS.md) |
| Route work across hosts and models | [Routing](ROUTING.md) |
| Run or resume multi-agent work | [Task ledger](TASK-LEDGER.md) |
| Wait on a long build or server without polling, and ask a decision model | [Waiting](WAITING.md) |
| Tell another harness something between turns | [Relay](RELAY.md) |
| Compare worker transports and handoffs | [Harness collaboration](HARNESS-COLLABORATION.md) |
| Analyze frozen evidence with explicit model calls | [Semantic analysis](SEMANTIC.md) |
| Investigate a bug and verify a repair under one durable budget | [Task execution](TASK-EXECUTION.md) |
| Hand a frontier model's edit off to a cheaper one | [Prewalk](PREWALK.md) |
| Track native agy conversations and completion events | [Native agy sessions](NATIVE-AGY-SESSIONS.md) |
| Reuse language servers and plan safe semantic edits | [Language servers](LSP.md) |
| Select local evidence and wrap a stable prompt prefix | [Query-aware selection](QUERY-AWARE-SELECTION.md) |
| See module ownership and data flow | [Architecture](ARCHITECTURE.md) |
| Add a typed digest | [Writing a profile](WRITING-A-PROFILE.md) |
| Inspect measurements and counterexamples | [Evaluation receipts](../evals/) |
| Check released behavior | [Changelog](../CHANGELOG.md) |

## Product truth and design notes

The repository contains different kinds of evidence:

| Source | Use it for |
|---|---|
| [`src/`](../src/) and [`tests/`](../tests/) | Current executable behavior |
| [`CHANGELOG.md`](../CHANGELOG.md) | Behavior released by version |
| [`spec/`](../spec/) | Draft target contracts and the original Antigravity design |
| [`evals/`](../evals/) | Methods, fixtures, raw records, wins, and losses |
| [`docs/`](.) | Explanation, operating guidance, and design work |

Not every design note is a compatibility promise. A page may describe shipped,
shadow, designed, or rejected work. When a page carries one of those labels,
read it as follows:

- **Shipped** — implemented and covered by acceptance tests.
- **Shadow** — records a decision but does not enforce it.
- **Designed** — specified with an evaluation gate, but not implemented.
- **Rejected** — investigated and deliberately not adopted.

An unlabelled design note is explanatory material, not proof that every
mechanism on the page ships. Use the CLI guide, host-capability matrix,
changelog, and tests when compatibility matters.

## Design library

The design notes answer narrower questions. They are useful after the operating
path is clear.

### Evidence and retrieval

- [Code search](CODE-SEARCH.md) — the text index and its staleness contract,
  the query language, history as evidence, SCIP per-file currency, `ctx pack`
  and `ctx agent`.
- [Priced context](PRICED-CONTEXT.md) — when another retrieval is worth its
  prompt cost.
- [Lossless rescue](LOSSLESS-RESCUE.md) — freeing an overloaded transcript
  without orphaning evidence.
- [Digest closure](DIGEST-CLOSURE.md) — operations that work without
  rehydrating raw bytes.
- [Evidence plans](EVIDENCE-PLANS.md) — bounded multi-step investigations.

### Execution and policy

- [Ladders](LADDERS.md) — conditional mechanisms and the signals that control
  them.
- [Reflex](REFLEX.md) — steering from observed session behavior.
- [Routing](ROUTING.md) — allocating work across hosts and models.
- [Task ledger](TASK-LEDGER.md) — persisted multi-agent work, resume, recovery,
  and budget state.
- [Relay](RELAY.md) — the cross-harness signal queue: subscriptions, delivery
  at hook boundaries, tool-call-boundary interrupts, and the bounds on each.
- [Waiting](WAITING.md) — the cache-aware `ctx job --wait`, its wake rules, the
  opt-in decider, and what the hook steers toward it.
- [Harness collaboration](HARNESS-COLLABORATION.md) — worker transports, addressed handoffs, and session lifetime.
- [Prewalk](PREWALK.md) — hand a frontier model's validated first edit off to
  a cheaper model, opt-in.
- [Replacement surface](REPLACEMENT-SURFACE.md) — transparent command
  substitution and its adoption limits.
- [Capability surface](CAPABILITY-SURFACE.md) — containing input schemas and MCP
  surface area.

### Internals

- [Theory](THEORY.md) — formal objective and invariants.
- [EDC](EDC.md) — facts, evidence contracts, and delivery plans.
- [Algebra](ALGEBRA.md) — deriving and joining repository and runtime facts.
- [Substrate](SUBSTRATE.md) — physical engines behind logical operators.
- [Ask](ASK.md) — typed intents that compile into bounded plans.

AlphaEvolve experiments remain in
[optimization](ALPHAEVOLVE-OPTIMIZATION.md) and
[deployment](ALPHAEVOLVE-DEPLOYMENT.md). The oh-my-pi integration is documented
in [OH-MY-PI-INTEGRATION.md](OH-MY-PI-INTEGRATION.md). These are specialist
design notes, not the product introduction.

## Design rules

New mechanisms should preserve the same small set of rules:

1. Capture potential floods before execution when the host allows it.
2. Keep an address for every omitted region in a captured digest.
3. Declare coverage and degradation.
4. Render deterministically within an enforced budget.
5. Keep hard safety limits non-adaptive.
6. Measure task outcomes, not only byte reduction.
7. Publish counterexamples when the native path wins.

Start with [Architecture](ARCHITECTURE.md) before changing the system. It maps
mechanisms to their owner modules and acceptance gates.
