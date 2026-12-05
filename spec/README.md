# Specifications

This directory contains a draft target contract for the core runtime and the
original Antigravity integration design. It is not a complete statement of
v0.35.1 behavior: some clauses describe intended work, including encrypted raw
storage and an execute-without-capture escape path that do not ship today.
Use the changelog, CLI docs, host-capability matrix, code, and tests for current
behavior. RFC-2119 language here expresses the target inside the draft's stated
scope; a code difference is not automatically a released-product bug.

New contributor? Read this before proposing a change: it tells you what any
change must satisfy to merge.

## What's here

| File | What it is |
|---|---|
| [`SPEC.md`](SPEC.md) | Draft target invariants, wire contracts, and Antigravity packaging. |
| [`ACCEPTANCE.md`](ACCEPTANCE.md) | The acceptance suite: the list of MUSTs a release has to satisfy. `tests/` is its executable form — a green suite is the merge gate. Each MUST has a stable id. |
| [`acceptance-map.json`](acceptance-map.json) | Maps each `ACCEPTANCE.md` MUST id (`A-DET-1`) to the test nodes that enforce it, or to a stated reason in `gaps`. Checked by `scripts/check_docs_facts.py` and `tests/test_acceptance_map.py`; add the entry in the same change as the MUST. |
| [`REFERENCES.md`](REFERENCES.md) | External references the integration was designed against (host docs), with a "re-verify before release" note. |
| [`adr/`](adr/) | Architecture Decision Records — the load-bearing choices and why they were made. |
| [`schemas/`](schemas/) | JSON Schemas for the wire contracts, validated in CI. |

## The decisions (ADRs)

| ADR | Decision |
|---|---|
| [001](adr/001-transcript-is-an-index.md) | Treat the transcript as an index over evidence, not a warehouse of it. |
| [002](adr/002-store-outside-repository.md) | Store payloads outside the repository. |
| [003](adr/003-pretool-routing.md) | Route before execution; do not repair after execution. |
| [004](adr/004-plugin-contains-skill.md) | The plugin contains the skill (they must not both be installed). |
| [005](adr/005-antigravity-hook-contract.md) | Match Antigravity's published hook contract; as published 2026-07-25 it could deny and redirect but not substitute input or output; on `agy` 1.5.5 `PreToolUse` can rewrite arguments for `run_command` and `read_file` (see the 2026-11-11 update). |

## The wire schemas

| Schema | Contract |
|---|---|
| [`invocation-v1`](schemas/invocation-v1.schema.json) | The capture/invocation manifest written for every run. |
| [`mcp-request-v1`](schemas/mcp-request-v1.schema.json) | The bounded MCP request surface (the single `ctx` tool). |

## How the spec relates to everything else

The project separates four kinds of truth (see [`docs/README.md`](../docs/README.md)):

- **`spec/`** (here) — draft target contracts and design constraints.
- **`docs/`** — how it works and *why* each mechanism exists (design intent).
- **`evals/`** — the *measurements* that justified shipping each mechanism.
- **`CHANGELOG.md`** — what actually shipped, and when.

For how a change gets reviewed and merged, see
[`CONTRIBUTING.md`](../CONTRIBUTING.md).
