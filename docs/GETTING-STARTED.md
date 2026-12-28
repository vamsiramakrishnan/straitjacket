# Getting started

**The run succeeded. Why did it serve stale prices?**

Use Straitjacket, a context sidecar for coding agents, to preview ten lines
of a 5,000-line log, then search the saved output for the cause.
This five-minute demo runs offline after installation. It makes no model
calls and leaves your agent settings alone.

## Requirements

Use Python 3.11 or newer, a POSIX shell and a local Git repository with
default settings. The base install is enough for this exercise.

## Know the data boundary

Captured stdout and stderr may contain source code, logs, credentials, or other
sensitive data. Raw artifacts are stored as local plaintext today.
Model-visible output is deterministically redacted by default, but redaction
can be disabled explicitly; it does not encrypt the stored artifact.

Host-hook reads of secret-bearing paths require an explicit permission step and
are excluded from automatic capture by default. A directly authorized
`ctx run` can still capture them.

The store lives outside the repository by default under `$CTX_STATE_HOME`,
then `$XDG_STATE_HOME/ctx`, then `~/.local/state/ctx`. The default retention
GC eligibility horizon is 30 days. There is no background collector: artifacts
remain until `ctx gc` runs. `ctx gc --retention-days N` can override the
horizon; pins and active checkpoint leases survive collection.

Do not capture secret-bearing commands when plaintext local retention is
unacceptable.

## Install

Install the base package in a Python environment. Its executable is `ctx`.

```sh
python -m pip install ctx-harness
ctx --version
```

If you use `uv`, `uv tool install ctx-harness` also works. Leave optional
analysis tools until you need them.

## Run the first capture

In a local repository, paste this block. It generates a synthetic price
service log and records the handle automatically. Keep using the same shell.

```sh
run=$(ctx run --json -- python -c '
events = {2717: "primary offline", 2718: "fallback served stale prices"}
for n in range(1, 5001):
    print(events.get(n, f"request {n} ok"))' | python -c '
import json, sys
receipt = json.load(sys.stdin)
print(receipt["digest"], file=sys.stderr)
print(receipt["ref"])')
```

The command exits successfully. The digest shows the command that generated
the fixture and a preview of its output. With the default text profile, the
preview shows ten lines and marks the omitted middle. A successful exit and
ten healthy requests leave one question open. **Did the service fall back?**

## Retrieve and search

```sh
ctx search "$run#stdout" fallback
ctx get "$run#stdout" --lines 2717:2719
```

The search locates the fallback at line 2,718. Reading its neighbors shows
what happened immediately before it.

```text
L2717: primary offline
L2718: fallback served stale prices
L2719: request 2719 ok
```

These lines came from the original run. You can now investigate primary
availability and stale cache behavior before changing any pricing code.
Use `#stderr` to inspect the other stream. Large reads return smaller views
with continuation handles.

For real work, run `ctx run -- pytest -q` in a project with pytest. Copy its
`run:` handle and search for a failing test name. By default a command
failure returns status 3 from `ctx run`. The receipt records the child’s
actual exit status.

### Follow the failure into your code

In a real project, use the failing function’s name to [find its callers](CODE-SEARCH.md)
with `ctx callers NAME`. After your edit, capture a second test run.
Pass both handles to `ctx diff` to see which pytest failures appeared
or disappeared. Use uncapped runs for this comparison.

Stopping here? [Save a checkpoint](HARNESS-COLLABORATION.md) so a fresh
session can pick up the investigation with the same evidence.

### Measure the effect on your work

`ctx gain` estimates how much output stayed out of context. To measure
quality, give the same host and model the same task on clean copies of
the same commit with and without Straitjacket. Grade each patch with the
same held-out tests. Track missed failures, time, retrieval calls and
provider-billed tokens separately. Repeat the comparison. A smaller digest
alone cannot establish a better fix.

### Add optional tools

Use `python -m pip install 'ctx-harness[full]'` for additional code, graph,
image and indexing dependencies. Language servers install separately.
`ctx tools install --auto` installs companion tools for detected languages.

The [installer](https://github.com/vamsiramakrishnan/straitjacket/blob/main/scripts/install.sh)
also configures supported hosts globally. Preview its actions before
choosing that wider scope.

```sh
curl -fsSL https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/scripts/install.sh | sh -s -- --dry-run
```

For development, follow the [contributor guide](https://github.com/vamsiramakrishnan/straitjacket/blob/main/CONTRIBUTING.md).

## Know the host boundary

Connect the sidecar only when you want automatic capture. Your coding host
still controls which commands run and which model receives the result.
Inspect the [integration options](#configure-the-repository) for your host.

| Host | Before execution | Can it replace a large result? |
|---|---|---|
| Claude Code | Output bounded after the command runs; command not rewritten by default, except a few `ctx job` and `ctx run` calls re-aimed at a bounded wait ([waiting](WAITING.md#what-the-hook-steers)); `steering = "rewrite"` captures at birth | Yes |
| Codex | Commands run as written under Codex's own approval; rewrites withheld | Implemented and contract-tested; live CLI receipt pending |
| Antigravity | Rewrite by default (it cannot replace output): `run_command` and `read_file` in place when the payload carries `hookEventName` (added in `agy` 1.5.4; observed on 1.5.5 only); deny and name the bounded command for other tools | No |
| Hermes, OMP, OpenCode | Native plugin argument rewrite | Text-output replacement; contract-tested |
| DSH | Deny with a bounded replacement command | Native text-output replacement; contract-tested |

On Antigravity (observed on `agy` 1.5.5) a PreToolUse hook can rewrite a call's
arguments, and ctx does so for `run_command` and `read_file`; every other read or
search tool is denied with the bounded command named. Its PostToolUse hook accepts
only an empty reply and is not given the tool's output, so it cannot replace
output. straitjacket can prevent a known command flood before execution, but a
verbose connector result can still enter the transcript unchanged.

See [Host capabilities](HOST-CAPABILITIES.md) for the full matrix.

## Configure the repository

`ctx setup` configures the sidecar's hooks and MCP integration with the selected
coding harness. To opt into [ACP orchestration](ACP.md), add `--acp` and an
explicit `--acp-model` for one host. Existing CLI worker transports remain
available for hosts without ACP configuration.

```bash
cd your-repository
ctx setup
ctx doctor
```

`ctx setup`:

1. creates or updates `ctx.toml` and `.ctxignore`;
2. detects supported agent CLIs;
3. applies host configuration using host-specific preservation rules;
4. runs the same checks as `ctx doctor`;
5. records a content-free fingerprint of the managed setup surfaces for fast
   reruns.

It preserves unrelated user-owned settings. Codex TOML and OpenCode JSON/JSONC
are edited through parsed source spans: comments, other integrations and
unrelated formatting stay in place. Changes to a pre-existing configuration
are previewed before the first write; rerun with `--apply` to accept safe
additions. Explicit conflicts still refuse, including `hooks = false` or a
different `ctx-harness` server. A matching readiness receipt can skip repeated
writes; use `ctx setup --repair` to force all checks and repair owned entries. Use `ctx setup --all` to
prepare all registered vendor integrations; `antigravity-sdk` remains an
explicit opt-in. Hermes needs its installed CLI to activate profile settings;
DSH needs the generated `--patch` at launch. See
[the additional agent integrations](AGENT-INTEGRATIONS.md).

### Or install a plugin

Claude Code, Codex and Antigravity can install ctx's hooks, skill and search tool as a plugin
from this repository, once per user instead of once per project. The plugin runs the `ctx` on
your machine, so install that first (`uv tool install ctx-harness`).

```bash
# Claude Code
claude plugin marketplace add vamsiramakrishnan/straitjacket
claude plugin install ctx-harness@straitjacket

# Codex: then open /hooks and trust the ctx hooks, or Codex skips them
codex plugin marketplace add vamsiramakrishnan/straitjacket
codex plugin add ctx-harness@straitjacket

# Antigravity
agy plugin install https://github.com/vamsiramakrishnan/straitjacket/tree/main/plugins/installable/antigravity
```

| | Plugin | `ctx setup` |
|---|---|---|
| Applies to | every project you open | this project |
| Changes files in the project | none until ctx first stores something | yes, listed below |
| Status line, `CLAUDE.md` / `AGENTS.md` block | no | yes |
| Offer to start fresh in a long Claude Code session | yes, terminal only | no |

You can have both. Where a project's own settings already run a ctx hook, the plugin's copy
steps aside, so nothing is handled twice. That needs a ctx newer than 1.11.0; 1.11.0 runs both.
On Codex, trust the project's hooks as well: the plugin's step aside for them either way.
If ctx is missing, the plugin changes nothing and says so when a session starts. The hooks need
`sh`, so on Windows use Git Bash or WSL.

**Start fresh.** Every request re-sends the whole conversation, mostly files and output that are
no longer needed. When a new Claude Code session would be cheaper within five requests, the plugin
shows **Start fresh** and **Not now** above the prompt. A fresh session opens with your requests
and the agent's closing replies ([`[session] carry`](CONFIGURATION.md)). It judges the price only,
not whether you still need what was read, so it never acts by itself. `/fresh` does the same at
any time. Tested on Claude Code 2.1.358; it needs a ctx newer than 1.11.0.

### What setup writes

Setup reports host-configuration writes. The persistent host configuration is:

| Scope | Files or entries |
|---|---|
| Workspace | `ctx.toml`, `.ctxignore` |
| Antigravity | `.agents/plugins/ctx-harness/`; a ctx `statusLine` in `~/.gemini/antigravity-cli/settings.json` only when no status line already exists |
| Claude Code | ctx hook entries and, when absent, a ctx `statusLine` in `.claude/settings.json`; `.claude/agents/ctx-explorer.md` only when absent; a managed block in `CLAUDE.md` |
| Codex | ctx entries in `.codex/config.toml` and `.codex/hooks.json`, a managed block in `AGENTS.md` |
| Hermes | Active profile's MCP entry and enabled `straitjacket` plugin; `.ctx/hosts/hermes.json` records the recipe |
| OMP | `mcpServers.ctx-harness` in `.omp/mcp.json` |
| OpenCode | `mcp.ctx-harness` in the existing `opencode.json` or `opencode.jsonc`, plus `.opencode/plugins/straitjacket.js`; two project configs refuse |
| DSH | `.ctx/hosts/dsh.cordis.patch.yml`, loaded with `--patch` |

Setup also writes a content-free readiness receipt to
`.ctx-session-reads/setup.json`; this is not host configuration.

Preview the exact changes to your existing configuration without writing:

```bash
ctx setup --host codex --host opencode --preview
ctx setup --host codex --host opencode --apply
ctx doctor
```

`--preview` requires explicit Codex/OpenCode hosts. It creates no files or
readiness receipt. The default `ctx setup` also stops for review before editing
a pre-existing configuration. Fresh installs retain the existing setup flow.
`ctx wrap codex --print-config` still renders a generic configuration; use
`--preview` for a diff against your actual files.

A conflict prints a unified diff naming the exact key and proposed value.
`--apply` does not override conflicting user settings. Reconcile those entries
using the diff, then rerun preview. Duplicate keys, invalid syntax, symlinks
and ambiguous config files refuse with a diagnostic. A parse error must be
fixed before a trustworthy structural diff can be generated.

Setup never writes through a symlink: for any host, a target that is a link, or that
sits behind a linked directory leaving the workspace, is not written, and the message
names the file (for example "did not update CLAUDE.md: …: it is a symlink; ctx never
writes through a link").

Setup records individual contributions in `.ctx/host-config.json`; the
readiness receipt remains content-free. Repair updates a previously owned
value only when its value and source still match the installed contribution,
and restores missing contributions. Comments added inside an owned value are
user edits; repair/removal refuses to overwrite them and shows the exact diff. A banner comment alone never authorizes replacing a
whole file. Existing matching entries are not claimed by setup.

To remove contributions introduced by this flow:

```bash
ctx setup --host codex --host opencode --remove
ctx setup --host codex --host opencode --remove --apply
```

Removal defaults to a preview. An untouched configuration is restored exactly;
if unrelated settings changed afterward, removal deletes only owned entries
and retains those settings and comments. Modified owned values refuse removal.
Pre-existing unowned entries, workspace policy, and captured artifacts remain.
For older installs without ownership records, use the
[manual removal steps](TROUBLESHOOTING.md#how-do-i-turn-the-harness-off-or-uninstall-it).

## Choose the command by work shape

| Work | Command |
|---|---|
| One command | `ctx run -- <command>` |
| Pipeline or shell syntax | `ctx run --shell '<pipeline>'` |
| Known sequence | `ctx seq` |
| Computed branching or aggregation | `ctx py <script>` |
| Typed bounded composition | `ctx q '<pipeline>'` |
| Long-running work | `ctx run --bg-after <seconds> -- <command>` |

Use the least expressive option. Batch operations whose sequence is already known. Return to the model when evidence can change the plan.

## Long-running commands

```bash
ctx run --bg-after 30 -- pytest tests/integration -q
```

If the process is still running after 30 seconds, `ctx` returns a `job:` handle and continues capturing in the background.

```bash
ctx job <id>
ctx job <id> --wait
ctx job <id> --kill
```

`--wait` returns when the job ends, when its new output needs you (a prompt, a
server-ready line), or after 240 seconds with a short status and exit 124; run it
again to keep waiting. The 240 seconds keep each wait under the prompt cache's
lifetime ([Waiting](WAITING.md)). A completed job becomes an ordinary `run:` artifact.

## Repository questions

Build a bounded repository map:

```bash
ctx map --budget 500 --focus payments
```

Ask a typed question:

```bash
ctx ask "Where is TokenBucket defined and used?" --intent locate
```

Run a compiled investigation:

```bash
ctx plan run investigation.json
```

Use `ctx q` for bounded pipelines over typed facts:

```bash
ctx q 'refs TokenBucket | group file | top 5'
ctx q 'fails last | in-changed'   # after the tests ran through `ctx run`
```

`fails last`, `records run:<id>…` and `ctx ask --intent diagnose` read output
captured by `ctx run`; for a file that already exists (a log), use grep, Read
windows, or `ctx search repo:<file> PATTERN`.

`ctx q` has bounded stage counts and no recursion or unbounded loops. This keeps execution cost predictable.

## Cut turns with LSP

When a language server is installed on `PATH` (such as Pyright,
`typescript-language-server`, `gopls`, or `rust-analyzer`), `ctx` reuses one
per-workspace server over a local Unix socket to answer semantic queries and
plan safe cross-file edits without burning grep-read-edit turns:

```bash
ctx lsp hover src/example.py:4:7
ctx lsp refs repo:src/example.py:Example.method
ctx lsp diagnostics src/example.py:1:1
ctx lsp rename src/example.py:4:7 --new-name better_name --out rename-plan.json
ctx edit preview rename-plan.json && ctx edit apply rename-plan.json
```

`ctx refs` automatically tries LSP after SCIP and before Jedi/textual fallback.
See [Language servers (LSP)](LSP.md) for the 14+ supported languages and
freshness checks.

## Delay context compaction

Keep your active context window lean across long sessions:

- Capture noisy runs through `ctx run` or host hooks so raw output stays on disk
  instead of repeating across later turns.
- Run `ctx prune` (or `ctx wrap claude --surface auto`) to defer unused MCP
  servers and skill descriptions that otherwise pad every turn
  ([Capability surface](CAPABILITY-SURFACE.md)).
- Use `ctx checkpoint` at task boundaries and opt-in `--rescue-pct` on the
  Claude proxy to offload aging oversized tool results in frozen lossless epochs
  before host compaction hits ([Lossless rescue](LOSSLESS-RESCUE.md)).

## Ephemeral host session

Run Claude Code under the harness without changing persistent configuration:

```bash
ctx wrap claude -- -p "fix the failing tests"
```

Add `--proxy` to measure wire traffic through the local observer:

```bash
ctx wrap claude --proxy -- -p "fix the failing tests"
```

The observer records usage and window metadata. It does not record request bodies or authentication headers.

## Inspect the result

```bash
ctx stats --session
ctx gain
```

The scorecard reports captured versus model-visible bytes, profile use, retrievals, reruns, cache classes, and intervention outcomes. Treat it as a diagnostic receipt.

## Trust boundary

straitjacket provides:

- output containment;
- deterministic rendering;
- bounded retrieval;
- workspace-relative confinement for ctx-managed repository reads and searches;
- traversal and symlink-escape rejection on those ctx-managed paths;
- timeouts and process-group handling;
- secret-aware controls.

It is not a complete process sandbox. Child processes launched through
`ctx run` keep the invoking user's filesystem and execution authority.

## Next

- [Language servers (LSP)](LSP.md)
- [Lossless rescue](LOSSLESS-RESCUE.md)
- [CLI guide](CLI.md)
- [Configuration](CONFIGURATION.md)
- [Core concepts](CONCEPTS.md)
- [Architecture](ARCHITECTURE.md)
- [Troubleshooting](TROUBLESHOOTING.md)
- [Evaluation receipts](../evals/)
