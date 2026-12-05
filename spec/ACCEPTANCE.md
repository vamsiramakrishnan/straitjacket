# CTX v0.1 acceptance suite

A release is not conformant until every MUST below is automated.

Each MUST carries a stable, append-only id (`[A-DET-1]`; never renumber or
reuse one). [`acceptance-map.json`](acceptance-map.json) maps every id to the
tests that enforce it, or to a stated reason in `gaps` when no test does, and
`scripts/check_docs_facts.py` fails on an unmapped, stale or dangling id.

## Determinism

- [A-DET-1] MUST produce byte-identical digest output for identical artifact bytes, profile, policy, focus, and normalized invocation metadata.
- [A-DET-2] MUST remain identical across locale, timezone, absolute clone path, and process restart.
- [A-DET-3] MUST sort JSON keys and result coordinates canonically.

## Capture

- [A-CAP-1] MUST preserve stdout and stderr separately.
- [A-CAP-2] MUST retain non-zero exit code, signal, timeout, binary output, and invalid UTF-8.
- [A-CAP-3] MUST leave no partially published manifest after crash; temporary writes are atomic.

## Budgets

- [A-BUD-1] MUST cap every digest, search, get, stats, and MCP response.
- [A-BUD-2] MUST reject or continue an oversized `get` request rather than returning it whole.
- [A-BUD-3] MUST enforce per-turn cumulative retrieval budget when a conversation ID is available.

## Evidence plans

- [A-PLAN-1] MUST reject invalid plans statically with closed-vocabulary reasons (cycles via forward references, node/fan-out ceilings, guard grammar, capability class per tier) before any execution.
- [A-PLAN-2] MUST persist every executed node result as an addressable content-addressed blob and declare every skipped or failed node with a typed reason in the digest.
- [A-PLAN-3] MUST produce byte-identical investigation digests for an observe-only plan re-run against an unchanged worktree.
- [A-PLAN-4] MUST reject execute-class ops on the MCP tier and refuse `ast.rewrite.apply` when the generation changed since preview.
- [A-PLAN-5] MUST render the counterevidence section in every outcome, including its empty form.

## Repository behavior

- [A-REPO-1] MUST pass Git repo, plain folder, monorepo scope, nested repo, submodule, symlink escape, deleted file, renamed file, and changed-after-search fixtures.
- [A-REPO-2] MUST resolve the longest containing workspace in a multi-root hook payload.
- [A-REPO-3] MUST refuse ambiguous roots.
- [A-REPO-4] MUST never emit an absolute workspace/store path in a stable digest.

## Handles and retention

- [A-HND-1] MUST detect ambiguous short IDs.
- [A-HND-2] MUST scope handles to workspaces.
- [A-HND-3] MUST retain artifacts referenced by active leases/checkpoints during garbage collection.
- [A-HND-4] MUST not delete artifacts when the Antigravity plugin is uninstalled.

## Hook behavior

- [A-HOOK-1] MUST emit exactly one JSON object on stdout for every code path.
- [A-HOOK-2] MUST emit `{"decision":"allow"}` on internal failure in default guarded mode.
- [A-HOOK-3] MUST deny a known unbounded raw command with an executable `ctx run` remediation.
- [A-HOOK-4] MUST allow a command already routed through `ctx`.
- [A-HOOK-5] MUST use `force_ask` for configured outside-root and secret-path cases.
- [A-HOOK-6] MUST not depend on current working directory for locating the runtime.

## Skill and plugin

- [A-SKL-1] MUST be discoverable from `.agents/skills/ctx-harness/SKILL.md` in standalone mode.
- [A-SKL-2] MUST be discoverable from `.agents/plugins/ctx-harness/skills/ctx-harness/SKILL.md` in plugin mode.
- [A-SKL-3] MUST fail doctor checks when both are installed.
- [A-SKL-4] MUST validate `plugin.json`, `hooks.json`, and `mcp_config.json` as JSON.

## Security and redaction

- [A-SEC-1] MUST strip ANSI/control sequences from model-visible output.
- [A-SEC-2] MUST redact configured secret fixtures deterministically.
- [A-SEC-3] MUST record that redaction occurred without printing the secret.
- [A-SEC-4] MUST prevent `../` and symlink workspace escape unless explicitly authorized.

## Quality evaluation

Run at least four arms on CI debugging, incident logs, code search, and large structured API results:

1. raw inline;
2. post-hoc compression;
3. CTX digest plus retrieval;
4. source-side filtering plus CTX fallback.

Report zero-hop answer rate, evidence recall, final correctness, retrieval hops, model-visible tokens, cached/uncached input where available, and end-to-end latency.
