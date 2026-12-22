# How Straitjacket manages context

[Documentation](README.md) · [Getting started](GETTING-STARTED.md) · [Core concepts](CONCEPTS.md) · [Language servers (LSP)](LSP.md)

Straitjacket is a context sidecar that sits alongside your coding agent to cut
wasteful token spend, reduce turns with LSP, and delay context compaction —
without lossy compression.

A failing test run can print thousands of lines before the agent makes its first
edit. Run it through `ctx` (or let host hooks capture it automatically). Your
agent receives the failing test names, source locations, and a handle — while
the complete raw output stays untouched on disk. Subsequent turns carry only the
compact digest and the exact lines the agent chose to open, never the whole log.

<picture>
  <source media="(max-width: 640px) and (prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/readme/diagrams/ae-evidence-fates-mobile.svg">
  <source media="(max-width: 640px)" srcset="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/readme/diagrams/ae-evidence-fates-mobile-light.svg">
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/readme/diagrams/ae-evidence-fates.svg">
  <img src="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/readme/diagrams/ae-evidence-fates-light.svg" width="100%" alt="Three treatments of the same 20,001-line fixture: keeping all 302,628 o200k_base tokens preserves the quiet target but floods context; head-and-tail truncation emits 1,219 and loses it; straitjacket emits 531, preserves the target at line 14,238, and emits a retrieval address.">
</picture>

## Capture output once — without lossy compression

```bash
ctx run -- pytest -q
```

Straitjacket runs the command with the caller's permissions and stores raw
stdout and stderr locally. Unlike head-and-tail truncation or LLM summarization,
it does not throw lines away to shrink the prompt. Format-aware profiles extract
structure locally — test failures and tracebacks for `pytest`, recurring
templates and rare anomalies for logs, shapes and outliers for JSON, diagnostics
for linters, outlines for markdown and source files. Small outputs pass through
unchanged.

The digest budget and the storage cap serve different roles. A digest can omit
thousands of lines while every byte remains recoverable verbatim from disk. If a
stream crosses the storage cap (64 MiB per stream by default), capture keeps the
head and tail and explicitly reports the dropped middle. Retrieval returns
retained bytes under the active redaction policy.
[Storage settings](CONFIGURATION.md).

<picture>
  <source media="(max-width: 640px) and (prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/readme/diagrams/ae-digest-anatomy-mobile.svg">
  <source media="(max-width: 640px)" srcset="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/readme/diagrams/ae-digest-anatomy-mobile-light.svg">
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/readme/diagrams/ae-digest-anatomy.svg">
  <img src="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/readme/diagrams/ae-digest-anatomy-light.svg" width="100%" alt="Annotated anatomy of a receipt-derived log-template specimen: immutable run identity, successful outcome, template census, quiet needle, coverage receipt, and exact continuation command.">
</picture>

## Retrieve exact lines on demand

Use the handle printed by your run in place of the example ID. Search the stored
stream, then pull only the matching lines and immediate context:

```bash
ctx search run:8d8335db6848#stdout "MissingTenantError"
ctx get run:8d8335db6848#stdout --lines 1280:1300
```

A large read still stays bounded and returns continuation addresses, so
retrieval cannot accidentally re-flood the conversation. After an edit and rerun,
`ctx diff run:A run:B` compares outcomes without pasting both outputs. For live
source files, content-anchored addresses (`--lines 40:52@07407f1c`) verify the
cited text still exists, follow it if lines moved, and refuse if it was
rewritten. [Source anchors](ANCHORS.md).

<picture>
  <source media="(max-width: 640px) and (prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/readme/diagrams/ae-residency-mobile.svg">
  <source media="(max-width: 640px)" srcset="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/readme/diagrams/ae-residency-mobile-light.svg">
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/readme/diagrams/ae-residency.svg">
  <img src="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/readme/diagrams/ae-residency-light.svg" width="100%" alt="Illustrative seven-turn residency trace using the measured 302,628-token field-needle payload. The native path keeps the raw output resident for six turns. The contained path keeps a 531-token digest and retrieves 21 lines only when needed.">
</picture>

## Cut turns with LSP and symbol lookup

Tool floods are only half the waste; agents also burn turns discovering code
through blind grep and whole-file reads, or manually editing references across
files one turn at a time. Straitjacket connects to your installed language
servers over a reused per-workspace socket — with zero extra model calls — for
hover, references, fresh diagnostics, and sealed multi-file renames:

```bash
ctx lsp refs repo:src/example.py:Example.method
ctx lsp rename src/example.py:4:7 --new-name better_name --out rename-plan.json
ctx edit preview rename-plan.json && ctx edit apply rename-plan.json
```

`ctx refs` automatically tries SCIP, then LSP, then Jedi/textual fallback and
reports which engine answered. For a Python symbol it also adds, after the
engine's own sites, marked `via ast` and counted in the header, the member
accesses of that name the semantic engine did not return: `gateway.charge(...)`
on an untyped parameter, and also a same-named member of another class that the
engine typed and left out, since the receiver is not checked
([CLI.md](CLI.md#python-receivers-no-engine-can-type)). With host hooks enabled (`[guard] exploration_lsp
= true`), native `Read`, `Grep`, and shell `rg`/`grep` calls also pre-warm the
workspace LSP at `SessionStart` or cold exploration and attach compact (`<= 760`-byte) warm symbol
cards (`def`, hover type, and semantic caller sites) while emitting 0 bytes on
clean reads and repeats. Pair LSP with `ctx pack`, `ctx def`, `ctx callers`,
and `ctx seq` to resolve structure and run known command batches in fewer
round trips. [Language servers (LSP)](LSP.md) ·
[Automatic exploration enrichment](LSP.md#automatic-exploration-enrichment) ·
[Code search](CODE-SEARCH.md).

## Delay context compaction and preserve prompt prefixes

Keeping the active transcript lean delays host compaction events — and keeps
prompt caches hot:

- **Prevent residency bloat:** shortening a **new** tool result before it enters
  the transcript leaves earlier messages byte-identical so prompt caches can
  reuse the prefix, while keeping hundreds of thousands of raw tokens out of the
  window.
- **Trim unused per-turn schemas:** run `ctx prune` or
  `ctx wrap claude --surface auto` to keep unused MCP tool schemas and skill
  descriptions from consuming context budget on every turn.
  [Capability surface](CAPABILITY-SURFACE.md).
- **Offload aging results without losing them:** mark clean boundaries with
  `ctx checkpoint`, or opt into epoch-latched rescue (`--rescue-pct` on the
  Claude proxy). When the working budget (the context window, at most
  `CTX_WORKING_BUDGET_TOKENS`, default 200K tokens) fills past the threshold,
  older oversized tool results are saved to disk and replaced in one frozen
  epoch — freeing runway before lossy host compaction triggers, while keeping
  every handle retrievable even after compaction runs. Note that the first
  request after a rescue rewrite can incur a one-time cache miss.
  [Lossless rescue](LOSSLESS-RESCUE.md).

Replaying the same capture with the same profile, policy, and focus produces
identical digest bytes in the default local mode.

| Who builds the request? | How to preserve the prefix |
|---|---|
| Your existing coding harness | Use `ctx run` (or host hooks) for large results and append only bounded reads. Your harness keeps owning the system message, tool definitions, and conversation history. |
| Your own application | Put stable reference text first with `ctx compress --cache-prefix`. Append the selected excerpts and current question after it. Keep instructions and tool definitions stable too. [Runnable example](QUERY-AWARE-SELECTION.md#build-a-reusable-prompt-prefix) |
| Claude Code with the observer proxy | `ctx wrap claude --proxy` records request shape and usage while forwarding request bodies unchanged by default. Use `ctx stats --session` to inspect prefix stability, cache reads, cache writes, and invalidations. [Host prefix audit](HOST-CAPABILITIES.md) |

Prefix stability makes cache reuse possible; the provider decides whether a
request hits its cache.

## Measure the whole task

Compare native and wrapped runs on the same fixture, resolved model, host
version, budget, and acceptance tests. Record task success, uncached input,
cache reads, cache writes, output, retrieval calls, wall time, and total cost.
Include retries. A smaller tool result describes what reached the prompt; the
bill also depends on what the agent does next.

In the checked-in three-task canary, both arms solved all three tasks in one
run per task. Median cache hit rate rose from 96.5% to 97.5% with the wrapper,
yet total cost rose from $0.6676 to $0.9206. A larger prompt can achieve a
higher hit rate and still cost more. [Benchmark results](../evals/agentbench/RESULTS.md).

## Connect the harness

For selective capture, any terminal-capable host can call `ctx run` and
`ctx lsp`. For automatic capture, `ctx setup` installs the hooks and MCP
integration your host supports. Claude Code and Codex can replace oversized
results after execution. On Antigravity CLI, a pre-tool hook rewrites supported
commands before execution, while the post-tool hook cannot replace a connector
result. Your host always decides whether to permit the underlying operation.
[Supported hooks and live validation](HOST-CAPABILITIES.md).
