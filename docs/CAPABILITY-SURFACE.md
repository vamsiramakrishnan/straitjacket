# Choose which skills and tools a harness sees

A skill gives a coding agent instructions. An MCP server gives it callable
tools. A delegated task gives a worker a goal. Each enters the session through
a different interface.

| What you need | How to do it |
|---|---|
| See which skills contribute to the prompt | Run `ctx surface inventory --json`. For a recognized skill listing, `tokens` estimates the name and description. `deferred_tokens` estimates the body loaded on use. |
| Find a missing tool named by a skill | Run `ctx surface graph`. A reference such as `mcp__github__create_pull_request` points to the required server. A missing provider appears under broken dependencies. |
| Reduce the skill descriptions Claude Code carries between turns | Launch with `ctx wrap claude --surface auto -- …`. Skills with no observed use can keep just their names in the listing. |
| Hide every skill and MCP server behind one search | Run `ctx skill sdk-build`, then launch with `ctx wrap <claude\|codex\|antigravity> --surface hierarchical -- …`. [One skills search](#put-everything-behind-one-skills-search-hierarchical). |
| Give another harness work that requires a skill | Make the skill available to that harness and name it in the node's goal. The receiving harness decides whether to invoke it. [Route and delegate a task](HARNESS-COLLABORATION.md). |

## Route a task that needs a skill

In a `ctx.route/v1` graph, `role`, `needs`, and `min_tier` describe the
worker the task requires. A `host` or `model` pin requests a particular
worker. The route has no skill selector. ACP starts a worker in the specified
workspace and supplies a prompt and session-scoped MCP tools. Skills follow the
receiving harness's own installation and discovery rules.

For example, suppose a review worker needs your project's release checklist.
Install that skill on the worker's host and name the checklist in its goal.
If every worker must follow the same revision, commit the checklist to the
workspace and put its `repo:` path and expected checks in the goal. The worker
can read that file directly through bounded retrieval. [Worker selection](ROUTING.md)
and [ACP sessions](ACP.md) describe the handoff.

Straitjacket's own Antigravity skill uses the same distinction. It points the
agent to the [command routing policy](../plugins/antigravity/skills/ctx-harness/references/routing-policy.md)
when deciding whether an operation needs bounded output, and to the
[collaboration instructions](../plugins/antigravity/skills/ctx-harness/references/harness-collaboration.md)
when splitting work across workers. The host loads each reference when needed.

## Inspect the workspace

```bash
ctx surface inventory --json
ctx surface audit
ctx surface graph
ctx surface trim
```

The inventory covers project MCP registrations, repository instructions, agent
definitions, and skill files under `.claude/skills/`, `.agents/**/skills/`,
and `.cursor/rules/`. It also reads user-level skills from `~/.claude/skills`
(or `$CLAUDE_CONFIG_DIR/skills`), `~/.codex/skills` (or `$CODEX_HOME/skills`),
`~/.agents/skills` and `~/.gemini/skills`, user agents, Claude Code local and
user MCP registrations, Codex user MCP configuration, and the Antigravity user
MCP configuration `~/.gemini/antigravity-cli/mcp_config.json`. Built-in host
prompts, host plugin skills and native tool schemas are outside its view.

Use an ID from the inventory with `ctx surface explain <id>` to inspect its
source, estimated size and authority. Recognized `SKILL.md` listings and their
reference files are priced separately. A reference file contributes zero
up-front tokens and carries a deferred estimate. For MCP tools, run
`ctx surface inventory --probe-mcp` to start configured stdio servers and
measure their advertised schema sizes. Counts use an estimate of about four
bytes per token. The host's disclosure mode determines how much of a schema
appears up front.

The audit flags overlapping names, unused high-authority tools and references
to unavailable servers. It infers authority from tool names and descriptions.
Skills and instructions carry no execution authority of their own.
`ctx surface trim` previews what could be deferred. `ctx prune` can compile
a selection into host-specific MCP configuration. [CLI reference](CLI.md).

## Narrow the Claude Code skill listing

From the project where you use Claude Code, launch a session with a task:

```bash
ctx wrap claude --surface auto -- -p "Locate the parser entry point."
```

This starts Claude Code using its configured account. The launch plan reads
this project's transcripts. After at least five complete sessions by default,
a skill with zero observed invocations is eligible for a `name-only`
override. Its description leaves the listing and its name stays available.
Used skills, new skills added since the latest transcript, the `ctx-harness`
skill and existing user overrides keep their settings.

Read `.ctx-surface/wrap-receipt.json` to see each skill's decision and reason,
the transcript coverage, and estimated listing sizes before and after the
change. The wrapper passes overrides through temporary settings for that
session. Set `[surface] wrap_min_sessions` to change the evidence floor or
pass `--surface off` to skip planning for one launch. This skill-listing
policy applies to Claude Code. [Launch flags and caller overrides](CLI.md#shrink-the-launch-surface---surface).

## Limit MCP tools at launch

```bash
ctx surface compile --profile read-only --host claude
ctx surface compile --profile local-dev --host codex
ctx surface compile --profile review --host antigravity
```

These commands preview the servers and tools a profile selects. Add
`--apply` to write launch configuration under `.ctx-surface/`. The report
names excluded servers and any problems with dependencies, authority or
schema budget. Built-in profiles are `read-only`, `local-dev`, `review` and
`full`. Define additional ones in `[surface.profiles.<name>]` in `ctx.toml`.
[Profile configuration](CONFIGURATION.md).

For a Claude Code session, `ctx wrap claude --surface read-only -- …` applies
the chosen profile at launch. A CLI profile can limit individual tools on a
stdio server through a gateway allow-list built from cached tool schemas.
When the wrapper cannot enforce that restriction, it omits the server and
records the reason. Explicit caller settings take precedence. The default
`auto` mode uses Claude Code's own MCP tool deferral.

The startup hook can also warn when estimated up-front context exceeds
`[surface] max_static_tokens` (8,000 by default). Claude Code and Codex receive
the advisory at session start. On Antigravity it uses `SessionStart` where
supported and `PreInvocation` on older hook contracts.
[Host capabilities](HOST-CAPABILITIES.md).

## Reveal MCP tools on demand

`ctx surface install-gateway --host claude` previews the gateway configuration.
Add `--apply` to write it. Point the host at the generated configuration and
launch with the gateway as its MCP server. The model can search the gateway's
index with `surface_index`, reveal a family, server or tool with
`surface_reveal`, and remove it from the listing with `surface_hide`.
The core bounded retrieval family stays visible.

| Host | When the client sees a gateway change |
|---|---|
| Claude Code | The normal tool list refreshes on `list_changed`. Reconnect to refresh the deferred ToolSearch index. |
| Codex | Restart the session to load a new tool list. |
| Antigravity | Use MCP Refresh to load a new tool list. |

`ctx surface reconcile --intent "open a PR"` records recommended changes.
Pass `--enforce` to apply the recommendations to gateway state.
`ctx surface referee` scores previous hide recommendations against later use.

A test against two live reference MCP servers illustrates the distinction.
Both supplied read tools, so the read-only profile kept both servers. Dropping
whole servers and other excluded listings reduced the estimated surface by
99 tokens. Filtering out 17 individual tools reduced it by 1,654 tokens on
the same inventory. Those figures describe the listed schemas in that run.
[Measurement and method](../evals/surface-real-2026-07-20.md).

## Put everything behind one skills search (`hierarchical`)

The `hierarchical` surface puts each kind of capability behind the next one:

| Layer | What the model sees | How it gets there |
|---|---|---|
| Skills search | One entry point: the `ctx` MCP tool's `skill_search` and `skill_load` ops, or `ctx skill search` / `ctx skill load` on the command line. The `ctx-harness` skill is the only skill left listed. | Always resident |
| Skills | A skill's body, loaded by id | `skill_load <id>` |
| SDKs | `from ctx_sdk import <server>` inside `ctx py` | The import line and tool signatures returned by `skill_load` for an MCP card |
| MCP servers | Never listed to the model | Called by the generated SDK module |

Build the SDKs for your configured stdio MCP servers, then search:

```bash
ctx skill sdk-build                 # one ctx_sdk module + one skill card per stdio server
ctx skill search "open a pull request"
ctx skill load generated:catalog:mcp-github
ctx py 'from ctx_sdk import github; print(github.search_code(q="TODO"))'
```

`sdk-build` starts each stdio server, reads its `tools/list`, and writes the
following under the catalog (`$CTX_CATALOG_HOME`, else
`$XDG_DATA_HOME/ctx/catalog`, else `~/.local/share/ctx/catalog`):

- a module per server under `sdk/ctx_sdk/`;
- a `ctx.sdk.server/v1` record under `sdk/servers/`;
- a skill card under `sdk/skills/`.

Remote (`http`, `sse`, `ws`) servers are skipped and reported. A tool whose
server does not mark it `readOnlyHint` counts as a mutation. Calling it raises
`ConfirmationRequired` unless you pass `confirm=True`, and the check runs
before any server process starts. The catalog stores the server's argv digest
and environment variable names. It never stores environment values: each call
reads them again from the live MCP configuration. If the argv has changed
since the build, the call is refused until you run `sdk-build` again.

When an `anvil` binary is on `PATH` (or named by `$ANVIL_BIN`),
`sdk-build --anvil auto` runs `anvil adopt` on each server. It adds Anvil's
intent examples to the search terms and its confirmation requirements to the
tool records. Anvil can only make a tool stricter. Use `--anvil never` to
skip it. With `--anvil require`, the native and Anvil captures must agree on
names, titles, descriptions, input and output schemas, and annotations. Each
tool needs a confirmation verdict in Anvil's `air.json`. If Anvil is missing
or the checks fail, `require` keeps the previous SDK for that server. In
`auto` mode a mismatch yields a native SDK with any stricter confirmation
requirements retained.

The native probe rejects duplicate tool names, invalid or repeated cursors,
more than 50 pages, and AIPlex's `io.aiplex/truncated` marker. A failed probe
leaves the previous SDK in place. The SDK record retains each advertised
`outputSchema`. `ctx skill load` shows up to eight output fields as hints.
The generated client does not validate results against that schema.

### Read an AIPlex budget inside ctx

For an approved stdio MCP server named `aiplex` running `aiplex mcp serve`,
build its SDK and read the current principal's budgets.

```bash
ctx skill sdk-build --server aiplex --anvil require
ctx py 'from ctx_sdk import aiplex; print(aiplex.my_budgets())'
```

This checks the AIPlex inspection API. Model traffic still needs its own
AIPlex route. Run [scripts/check_aiplex.py](../scripts/check_aiplex.py) with
Python and `aiplex`, `anvil` and `ctx` on PATH (or set `AIPLEX_BIN`,
`ANVIL_BIN` and `CTX_BIN`). It uses a temporary home and a local mock origin,
spends one request, then verifies a denial leaves the balance unchanged.
On Unix, set `ANVIL_BUNDLE` to the compiled Anvil payments fixture to
add a second server. The check rebuilds only that server, imports both
modules from `ctx_sdk`, and calls the original budget client again.
It only discovers the local payment tools. No payment is sent.

### Apply it before each session

```bash
ctx wrap claude --surface hierarchical -- …
ctx wrap codex --surface hierarchical -- …
ctx wrap antigravity --surface hierarchical -- …
```

To make it the default for `ctx wrap`, set `[surface] wrap = "hierarchical"`
in `ctx.toml`. Each wrapper changes the host configuration before the host
starts and puts it back when the host exits:

| Host | Before launch | Still visible (listed under `residual` in the receipt) |
|---|---|---|
| Claude Code | Temporary `--settings` sets `skillOverrides` to `"off"` for every plain skill except `ctx-harness`; your own overrides win. A temporary `--mcp-config` with only the `ctx` server, plus `--strict-mcp-config`. | Plugin skills (`skillOverrides` does not apply to them) |
| Codex | A private (0700) `CODEX_HOME` for the session: `config.toml` with only the `ctx` MCP server and `[[skills.config]] enabled = false` for each skill found; `auth.json` is a symlink, never a copy. Deleted on exit. | Bundled system skills and servers in the project's `.codex/config.toml` |
| Antigravity CLI | Under an exclusive lock, backs up `~/.gemini/antigravity-cli/mcp_config.json` and moves skills other than the kernel skill out of `~/.gemini/skills`. Both are restored byte for byte on exit. A launch that crashed is repaired on the next launch. | Workspace `.agents/skills`, read in place |
| Hermes, oh-my-pi, OpenCode, dsh | Refused with an error | — |

On a machine with no wrapped launch, such as an Antigravity Cloud VM, move the
user skills into the catalog once. They stay reachable through
`ctx skill search`:

```bash
ctx setup --global --hierarchical   # moves non-kernel ~/.gemini/skills and ~/.agents/skills
ctx surface restore                 # puts them back
```

Every move is recorded in `quarantine/ledger.jsonl` in the catalog, with a tree
hash taken before the move and checked on restore. `ctx surface restore` never
overwrites a path that is occupied again; it reports it. Read
`.ctx-surface/wrap-receipt.json` for the skills and servers hidden in each
launch and for anything left visible.

Not done:
- MCP servers are not kept running between `ctx py` runs; each run starts the servers it uses.
- Remote MCP servers are not wrapped.
- Host plugin skills cannot be hidden.
- These mechanisms were checked with fake host binaries only. They have not yet been run against live Claude Code, Codex or Antigravity sessions.

## Backend MCP environment inheritance (`env_mode`)

Configured stdio MCP servers accept an optional `env_mode` setting (`"inherit"` or `"allowlist"`):

- **`"inherit"` (current default):** passes the full ambient host environment merged with the server's `env` block. At spawn time (`ctx.surface.spawn_params`), `ctx` emits one deterministic stderr warning per spawn naming any non-empty secret-like ambient variables (`*_KEY`, `*_TOKEN`, `*_SECRET`, `*_PASSWORD`, etc., never values) that are exposed.
- **`"allowlist"`:** expands `${VAR}` references declared in the server's `env` map, then filters the ambient base down to minimal OS/locale/XDG/TLS base variables and standard proxy variables (`HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY`, `ALL_PROXY`, upper and lower case) plus declared `env` entries. Unrecognized `env_mode` values fail closed at spawn time with `ValueError`.

Gateway snapshots (`.ctx-surface/backends.json`) carry `env_mode`, live `"allowlist"` settings cannot be weakened by a snapshot, and `ctx surface inventory`, `ctx surface explain`, and gateway `surface_index` display each server's `env_mode`. A future release plans to flip the default from `"inherit"` to `"allowlist"` after this warn-first rollout; configure `"env_mode": "allowlist"` explicitly for servers that do not require ambient host credentials.

## Timed-out MCP calls (`outcome unknown`)

When `MCPBackend` transmits a `tools/call` request over stdio (`sent_no_response`: deadline expires, stdout hits EOF, or read fails before a matching response arrives), `ctx` sends a best-effort `notifications/cancelled` notification, closes the backend connection so subsequent calls spawn a fresh process rather than consuming stale replies, and checks the tool's `readOnlyHint` (querying `tools/list` if not yet cached):

- Tools marked `readOnlyHint: true` return a plain `isError: true` response (`no response`).
- Non-read-only or unannotated tools return `isError: true` with `"outcome unknown: the call may still be running; check its effects before retrying"` and `_meta.outcomeUnknown = true` rather than treating the timeout as a clean failure.

Failures before the request is flushed (`not_sent`) close the connection and return a plain `request not sent` error.

## Routing authority

`Gateway.call` resolves the target server and tool strictly from the validated `mcp__<server>__<tool>` name against approved live/snapshot backend specs. The `arguments` object is forwarded exclusively as the backend tool's JSON-RPC `params.arguments` payload; keys such as `server`, `tool`, `_remote`, `command`, or `argv` inside `arguments` cannot redirect routing or alter spawned `argv`.
