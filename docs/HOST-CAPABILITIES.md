# Host capabilities — what each agent can actually enforce

Straitjacket is the context sidecar; the hosts below are the coding harnesses.
Each integration connects lossless output capture, bounded retrieval, LSP/symbol
navigation, and optional edit verification to your existing agent. The optional
`antigravity-sdk` entry is a separate ctx-owned agent runtime, not a requirement
for using the sidecar with Google's Antigravity CLI.

**Status:** current implementation and published host contracts. Claude Code
(2.1.322) and Antigravity (`agy` 1.5.5) have live receipts for the facts marked
"observed". The Codex gates are contract-tested from the vendor's documentation
(Codex CLI 0.167.1); one run on 0.180.0 is noted under
[Codex containment](#codex-containment-and-batch-recovery). **Antigravity contract source:**
[`spec/adr/005-antigravity-hook-contract.md`](../spec/adr/005-antigravity-hook-contract.md),
with the 2026-11-11 update at the end of that page.

> **New here?** `ctx` is straitjacket's command — the project is straitjacket,
> the binary is `ctx`. If `ctx run`, `ctx wrap` or "digest" are unfamiliar, read
> [How it works](HOW-IT-WORKS.md) first: ten minutes, one command walked through
> the whole system.

Keep using your preferred coding agent. Straitjacket's integrations range from
explicit MCP tools to automatic command interception, depending on the adapter
implemented and the host's API. CLI capture and the verified edit workflow are
available to any agent with terminal access.

## The two gates

Containment happens at two points:

- **The birth gate** (`PreToolUse`) fires *before* a command runs. On a
  rewrite-capable host, the command is routed through `ctx run` and captured in
  full. Where a host cannot rewrite a particular tool, the call is denied and the
  refusal names the bounded command; nothing is captured until the agent reissues
  it.
- **The output gate** (`PostToolUse`) fires *after* a tool returns. It is the
  safety net: if something slipped past the birth gate, an oversized result is
  replaced by a bounded digest before the model sees it.

A host needs a specific API for each. The birth gate needs a way to *rewrite a
tool's arguments*; the output gate needs a way to *replace a tool's result*. Two
more points matter for pastes and sessions: a **prompt** hook
(`UserPromptSubmit`) and a **session start** hook. The section
[What ctx can do at each point](#what-ctx-can-do-at-each-point) lists all four
per host.

## What each host enforces

| host | birth gate | output gate | how |
|---|---|---|---|
| <img src="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/agents/claude.svg" width="24" height="24" alt=""> **claude** (Claude Code) | Able to rewrite; by default ctx does not rewrite a command as you typed it (`steering = "auto"`), and re-aims only a few `ctx job` and `ctx run` calls at a bounded wait ([waiting](WAITING.md#what-the-hook-steers)) | ✅ replaces the result, in the tool's own result shape | `updatedInput` / `updatedToolOutput` |
| <img src="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/agents/codex.svg" width="24" height="24" alt=""> **codex** (Codex CLI) | Rewrites withheld: commands run as written under Codex's own approval | 🧪 implemented + contract-tested | live CLI receipt pending |
| <img src="../assets/agents/antigravity.png" width="24" height="24" alt=""> **antigravity** (`agy` CLI) | ✅ rewrites by default (it cannot replace output) `run_command` and `read_file` in place when the payload carries `hookEventName` (added in `agy` 1.5.4; observed on 1.5.5 only); other tools **deny** and name the command | ❌ **none** | `overwrite`; see below |
| **antigravity-sdk** (ctx's own agent) | ✅ bounded inside the tool | ✅ bounded inside the tool | see below |
| <img src="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/agents/hermes.svg" width="24" height="24" alt=""> **hermes** (Nous Hermes Agent) | Contract-tested argument rewrite | Contract-tested text replacement | `pre_tool_call` / `transform_tool_result` |
| <img src="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/agents/omp.svg" width="24" height="24" alt=""> **omp** (Oh My Pi) | Contract-tested argument rewrite | Contract-tested text replacement | `tool_call` / `tool_result` |
| <img src="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/agents/opencode.svg" width="24" height="24" alt=""> **opencode** | Contract-tested argument rewrite | Contract-tested text replacement | `tool.execute.before` / `tool.execute.after` |
| <img src="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/agents/dsh.svg" width="24" height="24" alt=""> **dsh** (DeepSeek Harness) | Deny and name the bounded retry | Contract-tested text replacement | `tools/pre-execute` / `tools/post-execute` |

The four new integrations have configuration, executable plugin, and subprocess
tests, not live model-session receipts. All seven agents can use the optional
[ACP worker transport](ACP.md) after endpoint/model setup. Every ACP session
receives `ctx` retrieval and `ctx_edit` patch/rewrite tools. Native interception
requires the adapter to load the host's plugin; receiving ACP tool updates alone
does not provide interception. See [setup and removal](AGENT-INTEGRATIONS.md).

The new plugins bound **text** results, preserving non-text blocks and metadata.
OMP's direct eval/browser bridges do not emit these tool hooks, and its error
path can rethrow the original error after the callback. DSH cannot rewrite
sealed input arguments; its post-hook also preserves a downstream plugin's
canonical-value rewrite rather than substituting stale presentation text.
These paths still have explicit `ctx run` and verified edit tools available.

On Claude Code and Codex, by default (`[guard] steering = "auto"`), ctx does not rewrite
or approve a shell command. (The one exception, on Claude Code only: a few calls of
ctx's own, such as `sleep 30; ctx job <id>` or `ctx run -- pytest`, are re-aimed at a
bounded wait, with no decision; see [Waiting](WAITING.md#what-the-hook-steers).) You type `pytest -q`, the command reaches the host exactly
as written, the host decides about it exactly as it would without ctx, and ctx bounds
the output after the command runs: a large result is replaced by a digest with a
retrieval handle. On Claude Code the full output is read from the host's saved copy;
when that is not available the digest says its copy is partial and names
`ctx run -- <command>`. The cost is that the command itself is not captured at birth.
`steering = "rewrite"` opts in to capture at birth on Claude Code, with the caveats in
[Configuration](CONFIGURATION.md#steering-what-happens-to-a-shell-command). Antigravity
still rewrites by default, because it cannot replace output. Where a rewrite happens, the
original command is passed verbatim to the shell as `ctx run --passthrough --shell --
'<original>'`. The Codex implementation is contract-tested only; call it live only after
a version-pinned Codex run records both gates.

## What ctx can do at each point

A hook is a program the host runs at a fixed point and that answers in a fixed
shape. The table below states, for the three CLI hosts, what ctx can do at four
points. **Observed** means a live run of that version recorded it; **documented**
means it is taken from the vendor's documentation and has not been run here.

| Point | Claude Code 2.1.322 (observed unless marked) | Codex CLI 0.167.1 (documented, not observed) | Antigravity `agy` 1.5.5 (observed) |
|---|---|---|---|
| **Prompt** (user submits) | `UserPromptSubmit` can **add context** or **block** the prompt. It cannot replace or shorten it. Added context over 10,000 characters is delivered as a file path plus a preview of about 2 KB. A block makes no model call. | `UserPromptSubmit` can **block** the prompt or **add context**. Added context is capped near 2,500 tokens. | No prompt hook is registered. An oversized prompt reaches the model unmodified. |
| **Tool input** (before the call) | `PreToolUse` can **rewrite the input** (`updatedInput`). Context it adds reaches the model. | `PreToolUse` can **allow with a rewritten input**. `ask` is unsupported and becomes a deny. ctx withholds rewrites on Codex. | `PreToolUse` can **rewrite arguments**: `{"decision": "allow", "overwrite": {…}}` is merged into the call's arguments before it runs. An empty object is a **deny**. |
| **Tool output** (after the call) | `PostToolUse` can **replace a built-in tool's output**, but only with an object in that tool's own result shape. A plain string is silently ignored. | `PostToolUse` can **replace the output** by blocking with a reason. | `PostToolUse` accepts **only an empty object** and is **not given the tool's output**. Output cannot be replaced or captured. |
| **Session start** | A `SessionStart` hook returns context once. After `/clear`, the old session's `SessionEnd` (`reason: "clear"`) finishes first, then `SessionStart` (`source: "clear"`) runs with a new session id and does not name the old one; its context reached the model (observed, interactive, against a stand-in API). | A `SessionStart` hook exists and ctx registers it (documented). | A `SessionStart` stage exists. A message injected there stays in the conversation: a canary injected at `SessionStart` was obeyed on a later model call. ctx applies `SessionStart` when the payload carries `hookEventName` (added in 1.5.4 per its changelog); observed on 1.5.5 only. |

Other facts from the same runs:

- **Claude Code, settings.** `skillOverrides` passed through `--settings` is
  honoured and merged key by key with the settings the user already has.
- **Claude Code, `Read`.** The `Read` tool refuses files with binary extensions
  before any hook runs, and a rejection of that kind fires no failure hook, so no ctx
  hook sees a read of a video or audio file. The `ctx view` hint for a video therefore
  rides the model's next `ffmpeg` or `ffprobe` shell command on that file. Reads of an
  image extension do reach `PreToolUse`, where ctx adds a note (see
  [Pastes and media](PASTES-AND-MEDIA.md#the-agent-opens-an-image-or-video-with-the-hosts-own-tool)).
- **Claude Code, permissions.** Observed on Claude Code 2.1.322: a hook's `allow`
  together with a rewritten input overrides the user's `deny` and `ask` rules, and a plain
  `allow` skips the default prompt for a call no rule covers (an MCP tool). A hook that
  returns no decision leaves the host to evaluate its rules, against the rewritten
  command only. What ctx does about it: it never approves a rewritten command, and it
  sends an `allow` only for its own commands, so that the follow-up commands a digest
  prints run without a prompt: always for those that read only ctx's store by a `run:`
  handle (`get`, `search`, `stats`, `diff`, `intake --chunks`, `view run:…`); only when
  no `Read` deny or ask rule and no outside-directory block is visible in any settings
  source, and nothing leaves the workspace, for `view <file>`, `get`/`search`/`stats` on
  paths, `q`, `map`, `def`, `refs` and the `blob:`, `snapshot:`, `search:` and
  `checkpoint:` handles; never for `run`, a `q` whose `fails` stage is not `fails run:<id>`
  (with no captured test run, `ctx q 'fails last'` runs the test suite, repository code),
  other `intake` forms or anything that writes. A `Read` rule in a source ctx cannot read (managed policy) does not
  bind those verbs; deny `Bash(ctx:*)` and `mcp__ctx__*` there if that matters. Upgrading
  consequence: commands an earlier ctx approved silently now go through Claude Code's own
  prompts, as they do without ctx. If you want those prompts gone, add your own allow
  rules for the original commands. Details:
  [Configuration](CONFIGURATION.md#steering-what-happens-to-a-shell-command).
- **Antigravity, permissions.** The host checks its permission rules against the
  *rewritten* command. `ctx.agyperm` accounts for that; see below.
- **Codex.** Hooks that are not managed require the user to trust the project
  before they run. Hosted tools (web search) do not use the local hook path, and
  `write_stdin` polls do not rerun `PreToolUse`.

What each point lets ctx do:

| Goal | Claude Code | Codex | Antigravity |
|---|---|---|---|
| Keep an oversized paste out of the model's context | Only by `block`: the prompt is stopped and the user resends it with a handle. `advise` cannot remove the paste. | Same, from documentation. | No prompt hook. |
| Store a paste and give the model a handle | Yes: `advise` mode (the paste still reaches the model this turn). | Same, from documentation. | No. |
| Bound a flooding command before it runs | Only with `steering = "rewrite"`; by default the command runs as written and the output is bounded afterwards. | No: rewrites are withheld; the output is bounded afterwards (documented, not run live). | Yes for `run_command` and `read_file`, by rewrite; other tools are denied with the command named. |
| Replace an oversized result | Yes, for a built-in tool only in its own result shape; if the digest does not fit the shape within budget, nothing is replaced. | Yes, by block with a reason (not run live). | No. |
| Tell the model what an image read will deliver, and how to get a region | Yes, a note on `Read` of a large image; the video hint comes with a later shell command. | Yes for `view_image` (contract only; nothing run). | No. |
| Enrich code exploration with warm LSP | Non-blocking background warmup at `SessionStart` / cold code `Read`/`Grep`; `<= 760` B card with non-import caller snippets in `PostToolUse` `additionalContext` (0 B on clean reads/repeats) ([LSP](LSP.md#automatic-exploration-enrichment)). | Same as Claude Code (`PostToolUse` context; contract-tested, not run live). | Staged on `PostToolUse` into private `explore-lsp.json`; delivered once via `PreInvocation` `ephemeralMessage`. |
| Add a once-per-session advisory | Yes, at `SessionStart`. | Yes, at `SessionStart` (documented). | Yes, at `SessionStart` on 1.5.5. |

## Configuration validation

Codex/OpenCode setup uses the same parsed edit plan for preview, application,
repair and owned removal. This changes configuration handling, not the host's
enforcement capabilities or live-validation status above. See
[Getting started](GETTING-STARTED.md) for commands and conflict handling.

Doctor validates Codex's bounded stdio command/arguments, `features.hooks`,
all lifecycle registrations (including `SessionStart`) and its instruction
block. OpenCode checks the selected JSON/JSONC MCP entry and native plugin
separately. A surviving ownership record lets doctor report missing components
when an integration was partially deleted. These are configuration checks;
they do not establish that a running host has loaded its plugin or hooks.

## Codex containment and batch recovery

**Observed on Codex CLI 0.180.0 (2026-12-28, stand-in model API).** All four hooks run, from
`ctx setup` and from the plugin, and an oversized `cat` reached the model as a 1,026-character
digest. Codex shortens a command's output to the model's limit *before* the hook sees it, so ctx
stores what Codex kept, not the whole output: 39 KB of a 349 KB file in that run. Use
`ctx run -- <command>` when the full output must stay searchable.

Codex's output adapter uses `decision: "block"` to replace oversized output.
Some tool runners expose this as an exception or "Script failed", even though
the tool returned data. Successful capture now starts with
`[ctx output-contained] capture=stored`, followed by a retrieval handle.
`tool_error=reported_error` preserves an explicit tool error flag;
`tool_error=not_reported` means no error flag was supplied, not proof that a
website or command succeeded. Inspect the captured result to determine that.
Capture failures remain labelled `gate-failed` and do not claim stored output.

Retrieve the existing result before retrying the tool. In a batch, check which
calls completed before resuming; never replay mutations merely because the
wrapper reported an exception. JavaScript callers can use `Promise.allSettled`
for independent calls so one containment exception does not discard other
results. Dependent calls must wait for the retrieved result. The hook cannot
change the host runner's exception semantics.

## Which tool calls the Claude Code hooks see

Which tool takes which route is one declared table, `src/ctx/governance.py`, and
[`ctx coverage`](CLI.md#see-what-ctx-governs-ctx-coverage) prints it. The Claude
Code registrations are derived from it and pinned to it by tests:

- `PreToolUse` matches exactly the tools with an input-side route: `Bash`, `Read`,
  `Grep`, `Glob`, `Edit`, `Write`, `MultiEdit` and `NotebookEdit`.
- `PostToolUse` matches every tool *except* the exempt ones (session control and
  bookkeeping tools, and `ToolSearch`, whose result the host parses to load
  deferred tools), using a negative lookahead. A built-in added in a later release
  therefore falls to the output gate instead of to nothing. The sub-agent tool is
  governed under both of its names, `Agent` and `Task`, and the edit tools are
  included; an older registration listed `Task` only and omitted the edit tools.
- `PostToolUseFailure` records failed edits and the size of failure output. It can
  add context but cannot replace a result, so failure output is observed, never
  digested.
- MCP tools are recognised before any native name, by the `mcp__` prefix or the
  host's `mcp_server` field, and are governed by the output gate. An earlier
  classification by name treated a tool such as `mcp__github__list_issues` as a
  native search and denied it on hosts whose `PreToolUse` sees MCP names.
- A shell command counts as a ctx command, and is exempt from both gates, only when
  the whole command is one ctx invocation of the ctx this hook runs as. Any
  unquoted sequencing, pipe, background, redirection, subshell, substitution or
  line break makes it an ordinary command, bounded like any other. An executable
  that is merely named `ctx`, and an MCP server whose name only begins with the
  same letters, are not exempt. Previously `ctx stats && cat big.log` skipped both
  gates.
- `ctx setup` updates a hook matcher it owns that is still on a previously shipped
  default, and leaves a customised or shared one alone with a one-line note.
  Ownership means the whole command is exactly the invocation the installer writes.

Elsewhere in the table, the Codex and Antigravity registrations are pinned the same
way. A tool name the table has never seen is not ungoverned: it falls to the output
gate where the host can replace output, and is observed elsewhere.

## Antigravity (`agy` 1.5.5)

Antigravity's [published hook page](https://antigravity.google/docs/hooks), read on
2026-07-25 and recorded in [ADR 005](../spec/adr/005-antigravity-hook-contract.md),
listed no field for modified arguments, and ctx was built to deny and name the
bounded command instead. That is no longer what happens. Observed on `agy` 1.5.5
(headless, 2026-11-11, receipt
[`evals/agy-rewrite-live-2026-11-11.md`](../evals/agy-rewrite-live-2026-11-11.md)):

- The hook payload nests the call as `toolCall: {name, args, id}`, next to
  `hookEventName`. Earlier ctx versions read only flat `tool_name`/`tool_input`
  fields, so on this host every call was allowed. Payloads are now normalized at
  every stage. An `agy` older than 1.5.4 sends no `hookEventName`; ctx treats it as
  the older contract and keeps deny-and-steer.
- `PreToolUse` answers `{"decision": "allow", "overwrite": {…}}`. The host merges
  `overwrite` into `toolCall.args` before the tool runs and tells the model "A
  pre-tool hook changed the arguments of this tool call before it ran." An empty
  object `{}` from `PreToolUse` is read as a **deny**, so ctx names a decision on
  every path.
- `PostToolUse` accepts only `{}` and its payload carries **no tool result**. The
  stage records the call and captures nothing (ledger decision `no_result`).
- `SessionStart` exists, and `PreInvocation` fires before every model call.
- The host evaluates its permission rules against the **rewritten** command.

**What ctx rewrites.** Only `run_command` and `read_file`, the two tools whose
`overwrite` was observed. A flooding `run_command` is rewritten to run once through
`ctx run`. In the receipt run, a command that printed 343,557 bytes reached the
model as a 988-byte result (the digest and the host's notice), with no extra turn,
and the model then fetched one line through the handle (348 bytes). A `read_file`
is bounded by overwriting its line range: the requested start is kept and the
requested end is never passed on. Every other read or search tool (`view_file`,
`grep_search`, `find_by_name`, `list_dir`, `glob_search`, `codebase_search`) is
denied with the contained command named, because its `overwrite` could not be
observed. The edit tools are observed and never changed. `grep_search`, `find_by_name` and `list_dir` left the default toolset in `agy`
1.2.7, so the model searches through `run_command`, which the command route
governs.

```json
{"decision": "allow",
 "overwrite": {"CommandLine": "ctx run --passthrough -- python3 diagnose.py"}}
```

**Permissions are kept, not widened.** Because the host checks its rules on the
rewritten line, a rule that approves `ctx` would approve every rewrite, and a deny
rule on the original program would be bypassed. Both were confirmed live before the
fix. `ctx.agyperm` reads the user's rules and judges the *original* command. It
answers `deny` when a deny rule could match anywhere in the line, `force_ask` when
an ask rule could match or anything is beyond what it models, and `allow` only when
it can prove the host would have run the original, or when no rule could approve the
rewritten line so the host asks about `ctx run …` itself. A rewrite is therefore
never more permitted than the original command. The price is questions: a headless
`agy` refuses a `force_ask`.

Known limits of that check:

- Enterprise-managed rules are not visible to ctx. They can only add deny or ask
  rules, which the host still applies to the rewritten command.
- A deny word anywhere in a line is a deny, which is stricter than the host.
- Rules passed inline at launch, an `unsandboxed(...)` rule, an unreadable or
  oversized rules file (over 256 KiB), or a command over 4,096 characters give
  `force_ask`.
- A per-project rules file cannot be tied to the active project, so its allow
  rules prove nothing.
- Whether the host applies the `overwrite` before showing an interactive `force_ask`
  prompt was not observed.

**Tool output.** Nothing can replace or capture a tool result on this host. Output
is bounded only by rewriting the command before it runs. So the classifier names
the common read-only text tools (`nl`, `fold`, `fmt`, `column`, `paste`, `comm`,
`seq`, `sort`, `cut`, `uniq`, `base64`, `rev`, `expand`, `unexpand`) and the git
listings (`ls-files`, `ls-tree -r`, `rev-list`, `grep`, `for-each-ref`, `ls-remote`,
`show-ref`) and rewrites them like `cat` when they run on their own, as it does `ls`
with a glob operand. Before, the text tools were unknown and asked (a headless run
ended with no answer) and the listings ran natively: in a replay of 182 labelled
commands, floods run natively went from 5 to 0. Forms bounded
by their arguments stay native (`rev-list --count`, `rev-list -n 5`, `grep -q` without `-e`/`-f`,
`for-each-ref --count=5`, `show-ref --verify`, a non-recursive `ls-tree`; a count of 0
is no bound). A text tool is judged as an unknown command when it writes a file or
runs a program, takes its operands from a file, is not the bare tool (`./sort`, an
environment prefix), names a glob or `~user` operand, or reads outside the
workspace or a device (links resolved); `seq` without options is sized by
its arguments (native up to the head/tail cap, captured up to a million lines). As
parts of a pipeline these programs keep their earlier verdicts, except that a plain
`base64` is now vouched like the other text tools (asks: 13 to 2). A plain
`grep PATTERN FILE` over one existing file is captured whole on this host, as a grep
over two files is. Elsewhere the hook caps it at 25 matching lines with a note that
says so, but agy 1.5.5 applies an overwrite under an `allow` and shows the model only
its fixed notice and the output, not the reason (the [live record](../evals/agy-rewrite-live-2026-11-11.md)),
so a capped line would show the model 25 matching lines with nothing saying more
existed. Where the cap is made (Claude Code under steering = "rewrite", dsh, and an
agy older than 1.5.4, where the capped line goes out as a deny), `-m 25` goes in after the
word `grep`, everything else runs as typed (`LC_ALL=C` or `timeout 5` in front, the
quoting), and the reason says grep stops after 25 matching lines and names
the `grep -c` line that counts them all and the `ctx run` line that returns them (on
Claude Code under steering = "rewrite" the same text reaches the model as context).
With `-v` it says "lines that do not match": those are what `-m` and `-c` count. On
opencode, hermes and omp the plugins apply a rewrite's arguments and show the model
nothing with them, so there is no cap there either: such a grep is captured whole. Plain means exactly two words that do not start with `-`: the pattern, or the value of
`-e` or `-f`, and the file. So a value given as its own word (`-B 2`) is captured whole,
and so are trailing context (`-A`, `-C`, `-NUM`: with `-m`, grep prints matching lines
after the 25th as context, `-` where `:` belongs; `-B N` keeps the cap while 25 matches,
their N lines of context each and the 24 `--` separator lines between the groups stay
within the head/tail line cap: N at most 14 with the default cap of 400 lines, 15 with
`--no-group-separator`, fewer when the hook tightens it as the context fills), the
options after which `-m` bounds nothing grep prints (`-o` prints every match of a line on
a line of its own, `-z` ends a record at a NUL so a text file is one record, `-a` or
`--binary-files=text` prints a binary file's bytes, and a `-B` over 14), a file whose
lines are too long for the cap to bound their bytes (below), an `env`, `sudo` or
`doas` with an option, or `bwrap`, in front (they can make grep read another file than
the one the hook checks: `env -C DIR`, `sudo -D DIR`, `sudo -i`), an operand `-` or `-` as the value of `-f` or `--exclude-from` (standard
input, never a file named `-`), `--help`
or `-V` (grep then prints its help or version and reads no file), and an unquoted glob,
`~` or `#`, which the shell would expand or drop. The value of env's `-C DIR`,
`-u NAME` and `-a ARG` (attached, as its own word, or as `--chdir`, `--unset`,
`--argv0` and their abbreviations) goes with the option, so the program is the word
after it: the whole line, env included, is captured, and under steering = "deny" the
`ctx run --` line the refusal names keeps env and its options, as it keeps `sudo` and
`doas` with theirs (an assignment in front,
`FOO=1 env -C sub ...`, goes behind an `env` there: `ctx run --` runs no shell, and the
line as typed would run a program named `FOO=1`). A `time` in front with no option
but `-p` stays in front of `ctx run` there (`time -p env -C sub cat big.log` is refused
with `time -p ctx run -- env -C sub cat big.log`): bash's `time` is a keyword, not a
program `ctx run` can start, and `ctx run -- time -p ...` fails with "command not found:
time" where GNU time is not installed. The shell's `!` stays in front the same way
(`! ctx run -- cat big.log`), and an assignment after `time` goes behind an `env`
(`time -p FOO=1 env -C sub cat big.log` is refused with `time -p ctx run -- env FOO=1
env -C sub cat big.log`). With `env -S STRING`
(`--split-string`) env takes the program from the string, so the line is judged as the
program `env`, an unknown command (asked about under the default `unknown_command`),
with a `ctx run --` line that runs it as typed; before, `env -S'cat big.log'` was
allowed as a bare `env`. A
`grep` over one file whose options already print at most one line (`-c`, `-l`, `-L`,
`-q`, their long forms and abbreviations, also inside a cluster such as `-nc`) runs as
typed in every steering mode, unless the shell would expand or drop a word (an unquoted
glob, `~` or `#`): beside a file named `*.log`, `grep -c worker *.log` prints a count
for every file the glob names, so it is captured whole. After a `cd` the hook follows
(see below) it runs as typed where its file is a regular file there: `test -d sub && cd
sub && grep -c foo f.js` runs as typed. A FIFO or device by that name gets the Read
tool's device decision, and a relative file where the hook has lost the directory its
outside decision (both asked about; refused on Codex); a directory by that name, or no
file at all, is captured whole. It also reads no second file:
with a pattern file (`-f FILE`, `--file`) or an `--exclude-from` list (any spelling,
`--exclude-f=FILE` included) it is captured whole too, and that file gets the Read
tool's decision like the one grep searches (a secret, an outside path, a FIFO or device
is asked about; before, an `--exclude-from` FIFO was allowed as typed and never
ended). A grep over one file that already carries its own `-m N` with N at most 25, no
trailing context and none of the options after which `-m` bounds nothing (`-o`, `-z`,
`-a`, a `-B` over 14) runs as typed under steering = "auto" and "rewrite", on every host,
when what it can print also fits the inline byte budget (below). Where the cap goes out
as a refusal (agy before 1.5.4, dsh) that is the line the refusal names, so re-running it
is not refused a second time in favour of `ctx run`; a line the cap would not bound gets
no cap, and its refusal names the `ctx run` line instead (before, `grep -z worker
big.log` was refused with "Re-run it as: grep -m 25 -z ...", which printed the whole
file once it ran). `-m` bounds the lines grep prints, not their bytes: `grep -m 1 foo
bundle.min.js` prints the whole of a 2 MB bundle whose one line holds `foo`. So the cap
and a grep's own `-m` are trusted only when the most grep can print fits
`max_inline_bytes` (16,384 by default, less as the context fills): the lines it can
print (N, or 25 for the cap, each with its `-B` context) at the file's longest line,
plus what grep puts in front of each line (`-H` the file's name, counted in bytes, `-n`,
`-b`, `-T`) and the separator lines (`--`, or the `--group-separator` text, counted in
bytes: `€` is three). A file small enough to fit whole, with those,
passes by its size; otherwise the hook reads it, up to 4 MiB, to check that no line is
longer than its share (655 bytes for 25 plain lines). A larger file, a longer line, or `--color`
other than `never` (escape sequences around every match) is not proven: the line is
captured whole on every host, and the refusal on agy before 1.5.4 and dsh names the
`ctx run` line. So `grep foo big.log` over a 50 MB log is captured whole, where Claude
Code under steering = "rewrite" used to cap it. The cap and a grep's own `-m` are
trusted only for a grep that is the whole command line (one simple command, also behind
the `sudo`, `doas` and `time` options read through above), and its file is measured
where the command starts. A grep that would need them anywhere else (a part of a
compound line, after a `cd`, in a `bash -c` script: `cd packages/web && grep -m 3 foo
index.js`) is captured whole, or asked about where another part of the line is one ctx
cannot vouch for (a `sh -c` script, `mkdir`), because a capture would run that part
under the `ctx run` approval; Claude Code and Codex get no decision there, and their
output gate bounds what it prints. The same holds for any part whose output has no
proven bound: `mkdir -p out; cat big.log` is asked about on Antigravity and dsh, where
it ran as typed. Options are read as grep reads them: `-ec` is the pattern `c`, and
`-C3` is context. An option after the file is captured whole either way: under
`POSIXLY_CORRECT` grep reads it as a second file (`grep worker big.log -c` then prints
every match), and the hook cannot see whether that is set (an outer `sh -c` prefix, an
earlier `export`, the host's environment). The cap used to reach the one-line forms
too, and `grep -c worker big.log` on a 20,000-line file printed 25.

Where each part of a line runs is followed only through a flat list of simple commands
joined by `;`, `&&`, `||`, `|` or a newline. There a `cd` to one literal directory that
exists moves it (also behind `NAME=VALUE`, `command` or `--`), and a `cd` that follows
`&&` may not have run, so the directory is lost where that `&&` list ends. Every other
change of directory loses it from there, until a `cd` to an absolute directory: `cd -`,
`cd` alone, `cd ~`, `builtin cd` (dash has no `builtin`), a `cd` with an option, a second
operand, a name made at run time or a redirection that may fail (to a file, or onto a
descriptor above 2: `cd sub >&5`), `chdir` (dash's and zsh's other name for `cd`) as
the word a part runs, `pushd`, `popd`, a `cd` behind `!`, `time`, `||`, in a pipeline
or behind an assignment to `CDPATH`, `OLDPWD`, `HOME` or `PWD` (an empty `CDPATH=`
aside), a name a `CDPATH` set in the hook's own environment may redirect, a `..` through
a symbolic link, and any other part that names `cd`, `pushd`, `popd`, `CDPATH`,
`OLDPWD`, `HOME`, `PWD` or `BASH_ENV` (`chdir` as an argument, `grep -c chdir f.js`,
moves nothing). A line that names one of them, or `chdir`, and holds anything else (a
backtick, `$(`, a parenthesis, a brace other than a plain `${NAME}`, `<<`, a lone `&` or
`&>`, a comment, `$'…'`, a compound word such as `if`, `fi`, `while`, `for`, `case` or
`done`, `[[`, `exec`, `set -r`, or whitespace the shell does not split on, such as a
carriage return or a vertical tab), or that runs `eval`, `source`, `.`, `alias`, `trap`,
`enable`, `mapfile` or `readarray` (its `-C` callback) or a word made at run time, also
behind a redirection (`>/dev/null eval "$X"`), loses it for the whole line. A `bash -c`
or `sh -c` script starts where its shell is, and lost where that is lost, in a
restricted shell (`bash -r`), or behind a wrapper option or such an assignment (`env -C
sub sh -c '…'`, `BASH_ENV=s.sh bash -c '…'`). Where the directory is lost, a
relative file and one named through `$PWD` or `~+` are asked about (refused on Codex)
with the reason that ctx cannot tell whether the path resolves outside the workspace,
even one that would be inside: `if false; then cd sub; fi; grep -c foo f.js` and
`pushd sub; popd; grep -c foo f.js` are asked about. So is a file named through
`$OLDPWD`, `~-` or any expansion of `PWD` other than a plain `$PWD` or `${PWD}`
(`${PWD%/*}`, `${PWD:-..}`) anywhere, through `$PWD` or `~+` on a line that may set
`PWD` itself, and through `$PWD` in a `bash -c` script once the script or a wrapper in
front of it has moved (inside double quotes the outer shell expands it). A line may set
`PWD` when it names `PWD` other than to expand it, is not a flat list (any `${…}` other
than a plain `${NAME}`, `$((…))`, `[[…]]`, a subshell, a group or a loop: `for f in a;
do head -n 3 "$PWD/$f"; done` is asked about), holds arithmetic (`$[…]`, an array
subscript, `let`), or has a part that holds `unset`, `export`, `declare`, `typeset`,
`readonly`, `local`, `read`, `printf`, `mapfile`, `readarray`, `getopts` or `wait` as
any word (also after a redirection, `command --`, `builtin` or `time -p`) and an option
or a word that is not literal (`declare -n r` makes a later `r=..` write another name).
A path, the directory a wrapper names (`env -C`, `env --chdir`, `sudo -D`, `ctx run
--cwd`) and the directory a `cd` reaches are judged where the kernel opens them: through
symbolic links first, so `..` after a link climbs from the link's target (`env -C
link/.. cat f.js` and `head -n 3 link/../f.js` read beside the target, and are asked
about when that is outside). A path ctx cannot place that way is asked about as outside
(as a secret when its name is one), and a directory it cannot place loses where the
program runs: one that holds a NUL or a lone surrogate (Node passes U+FFFD in its
place), and one that reaches `/proc`, as written or through a link (`/proc/self/cwd`,
`/dev/fd`, a workspace link to them), whose links name the directories of the program
that opens them, not the hook's: `env -C .. head -n 3 /proc/self/cwd/outside.txt` is
asked about, and so is `head -n 3 /proc/self/cwd/a.txt`; before, `cd .. && head -n 3
/proc/self/cwd/outside.txt` ran as typed on Antigravity and dsh. A wrapper directory ctx
cannot name (`env -C "$X"`, `env -C ~-`, `sudo -D "$X"`) loses
the directory the program runs in, as a lost `cd` does: `env -C "$X" head -n 3 a.txt`
is asked about (refused on Codex); before, its operands were judged where the program
started, and `env -C "$X" cat f.js` with `X` outside was captured on Antigravity.
Whitespace the shell does not split on at either end of the line is read both ways (a
host may trim it first). A shell's script is read only where ctx finds it among the
shell's options and can split it. Behind other options (`bash -o pipefail -c`,
`bash --norc -c`) the line is asked about as written on Antigravity and dsh, with the
reason that the script is behind shell options ctx does not read, and left to Claude
Code and Codex (not yet inside `( )` or `{ }`, still captured on Antigravity, or
behind `ctx run --`, still run as typed); a script ctx cannot split (`bash -ec 'case …'`) is asked about as one
that cannot be split. Earlier versions captured a script ctx could not split behind
options (`bash -ec 'case …'`) on Antigravity; one behind options that ctx could split
was asked about there already.

A result from a tool that
is not rewritten (an MCP tool, `search_web`, a sub-agent) reaches the transcript
whole; a connector that returns a large payload is the gap. If a `PostToolUse` payload
does carry a result, ctx stores it so it keeps an address; it still cannot change
what the model sees. On 1.5.5 none is carried. The mitigation is
unchanged: retrieve through the bounded `ctx` MCP tool (`ctx search`, `get`,
`stats`), which is capped by construction, rather than through connectors that
return unbounded payloads.

**Session start and advisories.** The once-per-session capability advisory now rides
`SessionStart`, as `{"injectSteps": [{"systemMessage": {"systemMessage": …}}]}`, which
persists in the conversation. `PreInvocation` carries only what the relay has
pending, as an ephemeral message, because it fires before every model call. An
`agy` that sends no `hookEventName` keeps the older behaviour, with the advisory on
`PreInvocation`.

**Plugin loading.** On 1.5.5 the shipped plugin was not loaded at all: `agy plugin
validate` rejected `hooks.json` because one event nested its handlers, and the
loader skips a rejected file whole. That is fixed, `SessionStart` is registered, and
`agy -p /hooks --output-format json` lists the four ctx hooks (`SessionStart`,
`PreInvocation`, `PreToolUse`, `PostToolUse`) as loaded. `agy plugin validate` still
reports that `agents/ctx-explorer.md` is skipped, because its `tools:` frontmatter is
a string and names Claude Code tools.

**Replayed payloads.** `tests/test_agy_replay.py` replays sanitized copies of real
captured payloads (`tests/fixtures/antigravity/agy-1.5.5/`) for every event through
the real hook entry point, and fails when the keys the hook reads drift from them.

What this host still cannot do, stated once: it has no prompt hook, no output
replacement, and no capture of a result it did not rewrite.

## `antigravity-sdk` — the headless alternative

`ctx orchestrate` declares `agy`, the official CLI, as a host that is not run
unattended (`unattended=False` in `src/ctx/hosts.py`), so automatic assignment,
escalation, and coordination exclude `antigravity`; an explicit host pin can still
select it. This page used to give the reason as interactive OAuth browser login
with `GEMINI_API_KEY` ignored. That does not match `agy` 1.5.5, where a headless
`agy -p … --output-format json` authenticated with `GEMINI_API_KEY` and ran to
completion (observed; the [receipt](../evals/agy-rewrite-live-2026-11-11.md) used
it). The routing declaration has not been re-evaluated against that. Use
`antigravity-sdk` when the same Gemini route must run headlessly under ctx's own
orchestration — see [Routing](ROUTING.md#pinning-a-host-or-model).

`antigravity-sdk` is ctx's own agent built on the `google-antigravity` SDK. It is
a **separate host**, not a replacement: your `agy` install is untouched, and both
appear in `ctx wrap detect` with their own capabilities.

```bash
ctx wrap antigravity-sdk   # ctx builds and owns the venv (~40s)
```

It is headless (`GEMINI_API_KEY`) and it has **both gates**, because ctx owns the
tool implementations: the flooding builtins (`RUN_COMMAND`, `VIEW_FILE`,
`SEARCH_DIR`, `LIST_DIR`, `FIND_FILE`) are disabled and replaced with ctx-backed
equivalents that return bounded output by construction (the default
`command-output` profile replaces `RUN_COMMAND` and keeps the native
`VIEW_FILE`). Nothing needs to be substituted afterwards because nothing was
ever unbounded. Of the SDK's other builtins it keeps only `CREATE_FILE`,
`EDIT_FILE` and `FINISH`; web search, URL reads, subagents, workflows, schedules
and image generation are off
([what it replaces](../contrib/ctx-agy/README.md#what-it-replaces)).

Unattended also means nobody confirms a command: unless it is launched with
`--approve-commands`, the worker's SDK policy refuses `run_command`,
`ctx_repair` and `ctx_code` and tells the model why
([safety policy](../contrib/ctx-agy/README.md#commands-and-the-safety-policy)).
`ctx orchestrate` launches its nodes without that flag.

Trade-off worth stating: it is *our* agent, not Google's. When Antigravity ships
a feature, this shim does not have it. Use `agy` for interactive work; use
`antigravity-sdk` when something needs to run unattended.

## Host prefix bytes are the host's — and they are audited

Every byte the harness injects into a prompt is locked behind the prefix
manifest (`ctx.prefixassets`, ~3.5 KB resident). That manifest cannot see the
bytes the **host** adds because of the harness: a wrapper flag that flips a host
setting can add tens of KB to every request without touching one manifest
asset. That happened. Claude Code treats any non-Anthropic `ANTHROPIC_BASE_URL`
as a gateway that may not forward its `tool_reference` beta and turns deferred
tool loading off; `ctx wrap claude --proxy` set exactly such a URL, so the
prompt carried 41 inline tool schemas instead of 16, about 15k cached tokens on
every one of ~120 calls per session, and `ctx gain` reported the harness as
876 tokens. The DeepSWE receipt (`evals/agentbench/deepswe-2026-09-13.md`)
measured it as 82% of a 27% cost regression.

Three mechanisms now cover that class, from cheapest to most decisive:

| mechanism | cost | what it catches |
|---|---|---|
| **Wire prefix audit.** The observer proxy records, per request, the system-prompt bytes, tool count, tool-catalogue bytes and whether a deferral marker (`ToolSearch`, or `defer_loading`) is present; `window.json` keeps the first, the scorecard prints a `prefix:` line and flags `⚠ prefix tax` when a long catalogue has no deferral marker. | free, every proxied session | a host that inlines its catalogue, from the first scorecard of the first session |
| **Prefix parity probe.** `ctx wrap claude --probe-prefix` runs one naive single-turn session and one wrapped one (isolated `CLAUDE_CONFIG_DIR` each), reads the first request's prompt snapshot from both transcripts, and fails (exit 3) when the wrapped prefix exceeds the naive one by more than the manifest declares plus 4 KB slack, or when deferral was lost. `evals/agentbench/harness.py --prefix-parity` runs it before any paid arm and stores the verdict in the payload. | two calls to the cheapest model, about one cent | any wrapper-induced host prefix growth, whether or not it has a name yet |
| **Emission parity invariant.** `tests/test_run_passthrough.py` pins that a rewritten command whose output fits the inline budget emits at most the native bytes plus one handle line, with the command's own exit status. | free, in CI | receipt-shaped tool results (measured at 2-8x on sub-KB outputs) |

The rule these encode: the harness's cost to a session is measured **on the
wire, against a naive control**, never inferred from the bytes the harness
knows it wrote.

## Checking your own install

```bash
ctx wrap detect     # which hosts are installed, and their models/prices
ctx doctor          # is the harness actually wired up here
ctx coverage        # which tool calls each host's hooks govern, and what they observed
```

`ctx setup` runs these configuration checks and tells you if one fails. A green
configuration check is not a substitute for the still-pending live Codex hook
receipt.

## Where the truth lives

If you are extending this rather than operating it: the capabilities are
declared on `HostSpec` (`input_substitution` / `output_substitution`) in
`src/ctx/hosts.py`, and the hot path branches on `DIALECT_CAPS` in
`src/ctx/hook.py`. Which tool takes which route is the table in
`src/ctx/governance.py`, which also names the tools a host may rewrite
(`REWRITABLE`: on Antigravity, `run_command` and `read_file`). They are duplicated
deliberately — the hook path has a latency contract that forbids importing the
registry — and `tests/test_dialect_conformance.py` fails if they ever disagree.
That test exists because this project shipped a version where they *did* disagree:
the Antigravity dialect was implemented against an assumed contract that the
published one contradicts. [ADR 005](../spec/adr/005-antigravity-hook-contract.md)
records what happened and how to re-check it, including the 2026-11-11 update.
