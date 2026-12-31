<sub><a href="README.md">« straitjacket / docs</a></sub>

# Configuration reference

Everything straitjacket reads from `ctx.toml`, in one place. New here? You
don't need any of this to start — `ctx setup` writes sensible defaults and
most workspaces never touch them. Reach for this page when you want to tune a
budget, tighten the guard, or add a monorepo scope.

## Where configuration lives

This page covers Straitjacket policy. Agent-side MCP and hook settings are
separate: see [Getting started](GETTING-STARTED.md) and
[Agent integrations](AGENT-INTEGRATIONS.md). Hermes' MCP entry belongs to its
active profile; OMP and OpenCode use project files, and DSH uses a launch overlay.

straitjacket reads **exactly one file: `ctx.toml` at the workspace root.** There
is no upward search and no user-global or machine-global config — configuration
is per-workspace and committed with the repo. `ctx init` (or `ctx setup`)
writes a starter `ctx.toml` and a `.ctxignore`. The one exception is anything
that sends text off the machine: [`[picker]`](#picker-who-chooses-which-messages-are-expanded)
and [`[decider]`](#decider-a-hosted-yesno-choice-and-score-judge) can only be
turned on from a file in your account's home directory, and a workspace can
only turn them down.

The workspace root is resolved in this order: an explicit `--workspace` flag →
the path your host passes in → the nearest ancestor directory containing a
`ctx.toml` → `git rev-parse --show-toplevel` → the nearest ancestor with an
`.agents/` directory → the current directory.

**Missing or malformed config never breaks anything.** If `ctx.toml` is absent,
or contains a TOML syntax error, straitjacket silently falls back to the
built-in defaults documented below rather than erroring. Unknown keys inside a
known section are ignored. (One consequence worth knowing: a typo in `ctx.toml`
does not raise — it quietly reverts the affected setting to its default. If a
change seems to have no effect, check the file parses.)

The one exception is the prompt gate. [`[intake] mode`](#intake-the-prompt-gate-for-oversized-pastes)
controls whether prompt text is stored, so it fails toward `off`: a `ctx.toml`
that cannot be read with confidence, or a mode that is not exactly one of the
three values, stores nothing.

## A minimal `ctx.toml`

```toml
version = 1

[budgets]
digest_tokens = 480
result_tokens = 1200
turn_retrieval_tokens = 2800
max_inline_bytes = 16384
digest_head_lines = 5
digest_tail_lines = 5

[guard]
mode = "guarded"               # advisory | guarded | strict (strict behaves as guarded)
unknown_command = "force_ask"
internal_error = "allow"       # fail-open: a broken guard must not brick the workspace
```

Everything below is optional; the defaults shown are what you get without the
key.

## `[budgets]` — how much the model is allowed to see

Token and byte ceilings on every model-visible surface. Anything above a
ceiling is captured and shown as a bounded digest instead.

| Key | Default | Meaning |
|---|---|---|
| `digest_tokens` | `480` | Token budget for a digest. A digest that carries an evidence map gets `digest_tokens` plus exactly the map's own bytes (at most `evidence_map_bytes` plus its accounting and closing lines, so at most about 480 + 450 tokens at the defaults), on success and failure alike; `failure_budget_factor` applies only to digests without a map. |
| `result_tokens` | `1200` | Token budget for a single retrieval (`ctx get`). |
| `turn_retrieval_tokens` | `2800` | Cumulative retrieval budget per turn. |
| `max_inline_bytes` | `16384` | Native-read size (input side) above which a read is bounded rather than pasted whole. Also the most a single-file grep that the hook caps at 25 matching lines, or lets run under its own `-m`, may print: where those lines could be longer, the grep is captured whole instead ([HOST-CAPABILITIES](HOST-CAPABILITIES.md)). |
| `max_inline_lines` | `240` | Line cap injected when an oversized read is rewritten to a bounded window. |
| `max_matches` | `80` | Maximum match count returned by a search. |
| `session_read_budget_bytes` | `262144` (256 KiB) | Cumulative native-read budget per session before graduated pressure kicks in. |
| `max_tool_output_bytes` | `16384` | Emission gate (output side): a tool result larger than this is digested before it reaches the model. Measured on the result's text (a Read's lines, a Grep/Glob listing), not its JSON wrapper. Default thresholds widen up to 24–32 KiB for explicit projections, failing non-flood outputs, starvation-latched commands, and high turn carriage (while explicitly tightened caps are never widened, and `Read`/`Grep`/`Glob`/`cat`/`sed`/`git diff`/`git show` are never lowered below the base cap). A Read window the guard bounded is cut to whole lines that fit instead of digested. |
| `verdict_coverage_gate` | `false` | Opt-in: when `true`, passing verdict commands (tests, builds, lints) between 6 KiB and `max_tool_output_bytes` are digested when a structured profile attests complete line coverage (`parsed: X/X lines`) with zero omitted failures. |
| `window_pressure_pct` | `70` | Fullness (%) of the working budget at which budgets start tightening. The working budget is the context window, capped at 200,000 tokens by default (`CTX_WORKING_BUDGET_TOKENS`, below), so a 1M-window model is trimmed from the same token counts as a 200K one. |
| `failure_budget_factor` | `2.0` | Failing runs get this multiple of the standard digest budget — a failure carries the evidence you need. |
| `digest_head_lines` | `5` | Head lines shown for a generic text flood. |
| `digest_tail_lines` | `5` | Tail lines shown for a generic text flood. |
| `digest_layout` | `"compact"` | How a run digest is worded when delivered. `"full"` gives the longer, stored wording. `CTX_DIGEST_LAYOUT` overrides it for one process. |
| `evidence_map_bytes` | `1500` | Byte cap, measured after redaction, for a digest's evidence map: its list of distinct messages plus its excerpts. Clamped to 400..8000. The map's accounting line and closing line ride outside the cap. When a digest is cut to fit its budget the profile summary above the map gives way, never the map; a map that cannot fit whole is left out, never cut. |

`max_inline_bytes` (input, native reads) and `max_tool_output_bytes` (output,
tool results) are deliberately separate knobs — tune the flood you actually
have.

### The evidence map

When command output is too large to show whole, the digests that summarise
text-like output (`text/v1`, `build/v1`, `lint/v1`, `jsonl/v1`,
`logtemplate/v1`; from `ctx run`, the hook's output gate and the Claude Code
failure hook alike) carry an evidence map. (A host that passes a failed
command's output only cut short and keeps no copy -- Claude Code passes the
first ~10,000 characters and nothing else -- gives ctx nothing to map: there
the failure hook adds one line, once per session, saying how many characters
the host passed and that `ctx run --passthrough --shell -- '<command>'`,
if it is safe to run again, keeps all of it with a map.) Every *error-like line* (error
words, failure counts, exit codes, `file:line` coordinates; ANSI colour removed
first) is grouped into a distinct message:

- timestamps, durations with a unit, long hex ids and memory addresses, uuids
  and pids/thread ids are masked always: they vary by nature;
- every other token with a digit, a quote, `/`, `@` or `=` is a slot (a
  quoted string, `msg="quota exceeded"`, is one token). A slot that takes at
  most 8 values, some repeated, splits the message (`exit code 1` ×41 and
  `exit code 137` ×1 are two messages, and the second ranks as rare). Other
  slots stay collapsed into one message marked `varies`, which shows the
  values: with at most 8 of them, every value with its count and first line
  (`varies: 0041 ×1 L10 · 0042 ×1 L55 · 0043 ×1 L90`); with more, the count,
  the range when every value is a number (`numeric: min 7 · max 149999`),
  and either the least frequent values (count ascending, then value, with
  their first lines) or, when every value has the same count, that fact
  (`50,001 distinct values, each ×1`). Two commands follow: `values: ctx get
  run:<id>#stdout --span <token>` lists the distinct values with count and
  first line, least frequent first, 100 per call (the top one is also under
  `next:`); `all its lines: …` pages through every line of the message, each
  page reading on from where the previous one ended.

The map then states, exactly:

```
evidence map (exact): 686 error-like lines · 6 distinct messages · 3 shown with context · 3 listed · 0 not listed
```

The map adds only what the profile body above it does not already show. A
message whose lines the body prints verbatim with their real line numbers
(`logtemplate/v1`'s `exceptional:` section does this for rare lines) gets no
excerpt and no row; the accounting counts it as `N shown above (L…)`, and the
delivered text is checked to really contain those lines. When the body shows
every error-like line the digest has no map at all.

Space is spent on the list first: one row per message (`×count  first L…
last L…  sample`), rarest first, as many as the cap holds. The top three
messages are then shown as excerpts (verbatim except control characters, two
lines either side, real line numbers, so `run:<id> L4514` cites it) only as far
as that never pushes a message off the list. A line too long for the digest
is windowed around its signal word and every cut is marked `… +N chars`.
Ranking: `--focus` matches first, then higher signal tier, then rarer, then the
later last occurrence, then the earlier first occurrence. Past the cap, one
line gives the exact command that lists every message (`ctx get
run:<id>#stdout --span <token>`). When nothing is left unlisted the digest
says `every error-like line is one of these N messages` (adding that a
message marked varies stands for several values, shown on its line or listed
by its command, when any is), and only then. A budget too small for the whole
map leaves it out with one line, `evidence map omitted: budget`. When the stream was larger
than the parse cap the accounting names the lines it covers, the sentence is
never printed, and a command maps the rest. The numbers always add up: shown +
listed + not listed = distinct messages.

## `[picker]` — who chooses which messages are expanded

| Key | Default | Meaning |
|---|---|---|
| `mode` | `"local"` | `local`: the deterministic rule above; nothing is sent anywhere and no network module is loaded (the choice is still recorded locally). `shadow`: the decision endpoint is asked too, both choices are recorded, the digest is the local one byte for byte. `model`: the endpoint's yes/no relevance scores choose the expanded excerpts. Anything else means `local`. |
| `endpoint` | `https://generativelanguage.googleapis.com/v1beta/decisions` | The decisions endpoint (a compatible self-hosted server can be named; plain `http://` is accepted only for a loopback address). |
| `model` | `"gemini-decision-2"` | Model name sent in the request body. The default was `"gemini-decision-1"` before 1.9.0; a home file that names `model` keeps its own. Google advises recalibrating thresholds per question type when moving from v1 to v2, and the default `threshold` has not been recalibrated against the live v2 model. |
| `api_key_env` | `"GEMINI_API_KEY"` | NAME of the environment variable holding the key: one of `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `CTX_PICKER_API_KEY`. The value is read at call time, sent only in the `x-goog-api-key` header, and never logged, stored or shown. |
| `timeout_ms` | `3000` | Hard deadline for the whole call. |
| `threshold` | `0.5` | Minimum P(yes) for a candidate to be expanded by the model; free slots follow the local order. |
| `max_candidates` | `40` | Most candidate messages sent per request (local order). |
| `max_candidate_bytes` | `600` | Most bytes of one candidate excerpt. |
| `proxy` | `""` | Home file only. `""`: no proxy; `"env"`: the environment's proxy variables; a URL: that proxy. |
| `ca_file` | `""` | Home file only. A CA bundle to trust instead of the built-in store (owned by you, not group/world-writable). |

**Where it can be turned on.** Only one place can turn the picker on or set
its endpoint, model and key variable: the file `.config/ctx/config.toml` in
the account's home directory as the OS account database reports it
(`pwd.getpwuid(os.getuid()).pw_dir`; on Windows, which has no `pwd`, the user
profile folder from `SHGetFolderPathW`), never a directory found through
`$HOME` or `$XDG_CONFIG_HOME`. The file is ignored (one record in
`guard-failures.jsonl`) unless it is owned by the current user and not
writable by group or others. `api_key_env` must be one of `GEMINI_API_KEY`,
`GOOGLE_API_KEY`, `CTX_PICKER_API_KEY`; any other name keeps the picker local,
so even a wrong file can never name an arbitrary secret. Environment
variables and a workspace `ctx.toml` can be set by a repository (a host's
project settings can set the hook's environment), so both may only turn the
picker off (`CTX_PICKER_MODE` set to `local`, `off`, `0`, `false`, `no`,
`none` or `disabled`, any case; `shadow` there lowers a `model` file setting
to shadow; or `mode = "local"` in the workspace `[picker]`) or
lower `max_candidates`, `max_candidate_bytes` and `timeout_ms`
(`CTX_PICKER_MAX_CANDIDATES`, `CTX_PICKER_MAX_CANDIDATE_BYTES`,
`CTX_PICKER_TIMEOUT_MS`); anything else there is ignored and recorded once.
`ctx doctor` shows the effective mode, the file it came from, and why any
setting was ignored (the endpoint shown with any `user:password@` masked and
no query string). The file is read through one open descriptor whose owner and
mode are checked before it is read. Redirects are never followed (the key
would travel with them).

**Where it connects.** Only the home file decides that, too. By default the
picker's connection ignores the environment's proxy variables (`HTTPS_PROXY`
and friends) and its CA variables (`SSL_CERT_FILE`, `SSL_CERT_DIR`): no proxy,
and the interpreter's built-in trust store (the compiled-in OpenSSL default
paths; the system store on Windows). The home file may opt in with
`proxy = "env"` (use the environment's proxy settings), `proxy = "<url>"`, and
`ca_file = "<path>"` (owned by the current user and not writable by group or
others, like the config file). **A machine behind a mandatory proxy needs
`proxy = "env"` (or the proxy's URL) in the home file**, and a TLS-inspecting
proxy also needs its CA as `ca_file`; otherwise the picker fails open to the
local choice. `ctx doctor` shows both.

**What is sent** (only in `shadow` or `model` mode, only from a live delivery
-- `ctx run` and the hook's output gate, never `ctx replay` or other
re-digests): an intent line (the user's last prompt when ctx has it, first 300
characters, else the command line and `--focus`), the command, and each
candidate's sample excerpt (its first occurrence with two lines either side),
built from the same sanitised lines the digest shows (colour removed,
private-key body lines replaced, secrets including `scheme://user:password@`
replaced) and capped in number and bytes. **What is not sent**: the output itself, anything else from the
workspace, file contents, the key in any body. **The default sends nothing.**

In `model` mode the expanded excerpts are labelled `picked by the question
(p=…)` or `picked by the local rule`; the list of all other messages is
unchanged, so the model's choice cannot hide anything. On a timeout, an HTTP
or transport error, a missing key or a malformed answer the digest is exactly
the local one and the failure is recorded once in
`.ctx-session-reads/guard-failures.jsonl` (a category such as `timeout` or
`http 403`, never the key or the payload). Each digest the picker ran for
(local mode included, as the baseline; nothing is sent for it) appends one
record to `.ctx-session-reads/picker.jsonl` (handle, mode,
candidates, local order, model order, scores, what was expanded, latency,
tokens, error -- line references only, no text). `ctx replay --picker`
reports per mode how many digests were followed by a `ctx get`/`ctx search`
of the same handle (each fetch counted once, for the latest digest of that
handle before it) (retrieval telemetry records the run handle it read) and,
where the model answered, how often its top pick differed from the local one.

A model-picked digest's run id also records the scores that chose it
(`digest.picker` in the manifest): digest identity stays a pure function of
the rendered bytes, and a local and a model rendering never share an id.

## `[decider]`: a hosted yes/no, choice and score judge

The decider asks a hosted decision model (Google's Decisions API) one request
of yes/no, choice or score questions about a text. A cache-aware
`ctx job <id> --wait` uses it to judge new output, and `ctx decide` uses it to
answer a question about a log or file. [Waiting](WAITING.md#the-decider) says
what it asks, what it sends and what it costs. **It is off by default, and off
sends nothing.**

| Key | Default | Meaning |
|---|---|---|
| `mode` | `"off"` | `off`: nothing is sent and no network module is loaded. `shadow`: a job wait asks and records the answer in `.ctx-session-reads/decider.jsonl` but never acts on it, and `ctx decide` refuses. `on`: answers are used. Anything else means `off`, so a typo never turns sending on. |
| `sessions` | `"off"` | `shadow`: log, at each prompt, whether a new session would have done ([below](#shadow-log-would-a-new-session-have-done)). It sends prompt text, so it needs its own switch besides `mode`. Anything but `shadow` means `off`. |
| `endpoint` | `https://generativelanguage.googleapis.com/v1beta/decisions` | As the picker's: plain `http://` only for a loopback address, and no redirects. |
| `model` | `"gemini-decision-2"` | Model name sent in the request body. |
| `api_key_env` | `"GEMINI_API_KEY"` | NAME of the variable holding the key: one of `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `CTX_PICKER_API_KEY`. Any other name keeps the decider off. The value is read at call time, sent only in the `x-goog-api-key` header, and never logged, stored or shown. |
| `timeout_ms` | `2000` | Hard deadline for one request, clamped to 100–10000. A job wait also cuts it to the time left before its bound. |
| `min_interval_s` | `15` | A job wait asks at most once per interval, and only about new output. Clamped to 5–600. |
| `max_input_bytes` | `6000` | The most bytes of the text asked about that are sent. The tail is kept, because a log's conclusion is at its end. Clamped to 256–20000. The fixed framing and the question texts are sent besides. |
| `threshold` | `0.8` | A job wait wakes when P(yes) is at least this. Clamped to 0.5–0.99. Not calibrated against the live model. |
| `proxy` | `""` | Home file only, as the picker's. |
| `ca_file` | `""` | Home file only, as the picker's. |

**Where it can be turned on.** Exactly as the
[picker](#picker-who-chooses-which-messages-are-expanded): only `[decider]` in
`.config/ctx/config.toml` under the account's home directory, as the OS account
database reports it, and only if that file belongs to you and is not writable
by group or others. It can turn the decider on and set `sessions`, `endpoint`, `model`,
`api_key_env`, `threshold`, `proxy` and `ca_file`. A workspace `[decider]` and
the environment may only:

- turn it off: `mode` set to `off`, `local`, `0`, `false`, `no`, `none` or
  `disabled`, in any case (TOML `false` and `0`, unquoted, count too), or
  `CTX_DECIDER_MODE` set to one of those;
- turn `sessions` off the same way (`CTX_DECIDER_SESSIONS`);
- lower `on` to `shadow`;
- lower `timeout_ms` and `max_input_bytes` (`CTX_DECIDER_TIMEOUT_MS`,
  `CTX_DECIDER_MAX_INPUT_BYTES`);
- raise `min_interval_s` (`CTX_DECIDER_MIN_INTERVAL_S`).

Anything else there, including `CTX_DECIDER_ENDPOINT`, `CTX_DECIDER_MODEL`,
`CTX_DECIDER_API_KEY_ENV`, `CTX_DECIDER_THRESHOLD` and a value that is not a
number, is ignored and recorded once in `.ctx-session-reads/guard-failures.jsonl`
(stage `decider`). `ctx doctor` prints a `decider` row with the effective
mode, the file it came from, the model, endpoint, key variable and limits when
it is not off, and why any setting was ignored.

What is sent is always redacted with every one of ctx's secret patterns,
whatever the workspace's [`[redaction]`](#redaction-secret-redaction) says: a
workspace may narrow what the agent is shown, not what leaves the machine.

```toml
# ~/.config/ctx/config.toml (the account's home; owned by you, mode 600)
[decider]
mode = "on"
api_key_env = "GEMINI_API_KEY"
```

### Shadow log: would a new session have done?

A long session costs more on every request. Whether to start a new one depends
on whether the next request still needs it. With this switch on, ctx measures how
well a decision model can tell, on your own work. It gives no advice: neither you
nor the agent sees anything.

At each Claude Code prompt a background process asks two yes/no questions: will the
change touch a file this session worked on, and does the request depend on something
said or found earlier? The prompt does not wait for it. It asks only when the session
holds at least 20,000 tokens more than it started with, and it skips prompts longer than
8,000 characters.

- **Sent to the endpoint**, redacted: what you typed (pasted blocks are cut out), your
  last three requests with the agent's closing words on each, and the names of up to 20
  files the session touched. File contents and command output are not sent, though the
  agent's closing words may quote them.
- **Kept**, in ctx's private state directory: the two probabilities, token counts, and
  the path of the transcript. No prompt text and no file names.

Later, `ctx decide --session-report` reads the transcripts and compares each answer
with what the agent did next:

```bash
ctx decide --session-report
```

It counts a session as needed when the agent changed one of its files (or, changing
nothing, read one). That misses requests that needed only something said earlier, so
do not choose a threshold from the "wrong" count alone. On public repositories the
file question ranked such pairs with an AUC of 0.83
([write-up](https://github.com/vamsiramakrishnan/straitjacket/blob/main/evals/session-switch-2026-12-27.md)).
Claude Code only (it needs the transcript), and not on Windows.

## `[jobs]`: how long one wait blocks

| Key | Default | Meaning |
|---|---|---|
| `wait_slice_s` | `240` | The most seconds one `ctx job <id> --wait` blocks before it returns a short "still running" status (exit 124) when no `--timeout` is given. The default is a minute under the shortest prompt-cache lifetime (5 minutes), so the agent's next request still reads its cached prefix ([why 240 s](WAITING.md#why-240-seconds)). `0` or less means no slice: a wait is then bounded only by its `--timeout`, and still wakes early; add `--done-only` for the unbounded wait of 1.8. Any other value, a fraction under 1 included, is clamped to 30–3540, and a value that is not a finite number is ignored. |

`CTX_JOB_WAIT_SLICE_S` overrides the workspace value. Both may set it: it only
changes how long a local wait blocks, and nothing leaves the machine. The guard
hook reads the same value. It keeps a `ctx job --wait` within it, backgrounds a
long-runner it captures after it, and raises Claude Code's Bash timeout above
it. `wait_slice_s = 0` turns that steering off too
([What the hook steers](WAITING.md#what-the-hook-steers)).

## `[guard]` — how commands are steered

The guard is the PreToolUse classifier that decides what happens to each command
before it runs.

| Key | Default | Meaning |
|---|---|---|
| `mode` | `"guarded"` | `advisory` \| `guarded` \| `strict`. **`advisory` switches the guard off**: PreToolUse allows every call and the PostToolUse output gate replaces nothing. **`strict` is accepted but has no code path of its own: it behaves exactly as `guarded`.** Any other value also behaves as `guarded`. |
| `unknown_command` | `"force_ask"` | `allow` \| `deny` \| `ask` \| `force_ask`. Disposition for a shell command the classifier does not recognize. On **Claude Code and Codex it does nothing under the default `steering`**: the command reaches the host as written and the host decides. `deny` takes effect only together with `steering = "rewrite"` (Claude Code: the command is rewritten to run under `ctx run`, with no decision) or `steering = "deny"` (refused). On **Antigravity** `force_ask` and `ask` ask, `allow` allows, and `deny` rewrites the command under `ctx run` (refused with `steering = "deny"`). |
| `internal_error` | `"allow"` | What to do if the guard itself errors. The default is availability-safe (fail-open); set `"deny"` to fail-closed. |
| `steering` | `"auto"` | `auto` \| `rewrite` \| `deny`. See below. |
| `collapse` | `true` | Governs only the steering of native search tools (`Grep`, `Glob`): with it on they are denied with the `ctx` command named. Set `collapse = false` to let them run. It no longer controls any command substitution: those were retired. |
| `speculative_native` | `true` | Applies only where ctx rewrites a command at birth. Lets one explicitly named pytest node run without the `ctx run` wrapper while the session is passive and that signature has not flooded; the PostToolUse gate still captures any result over `max_tool_output_bytes`. Under the default `steering` on Claude Code and Codex no shell command is rewritten, so there is nothing for it to skip. |
| `post_edit_diagnostics` | `true` | Runs builtin + warm-only LSP diagnostic deltas and 1-hop caller impact checks on native edits (`CTX_POST_EDIT_DIAGNOSTICS=0` overrides). |
| `read_diff_dedup` | `true` | Tracks session file reads and projects lossless unified diffs on overlapping re-reads (`CTX_READ_DIFF_DEDUP=0` overrides). |
| `exploration_lsp` | `true` | Pre-warms warm LSP at `SessionStart` and on native `Read`/`Grep`, and injects compact (`<= 760` B) warm-LSP cards with non-import caller snippets in `additionalContext` on high-signal symbol searches or in-range cached diagnostics (`CTX_EXPLORATION_LSP=0` overrides; `CTX_EXPLORE_LSP_BUDGET_MS` defaults to `300`, clamped `30`–`800` ms; clean reads emit 0 B). |

### `steering`: what happens to a shell command

| Value | Claude Code | Codex | Antigravity |
|---|---|---|---|
| `auto` (default) | The command is **not rewritten and not approved**. It reaches the host exactly as written, with no decision, and the host's rules and prompts apply as they would without ctx. The output gate bounds the result after the command runs. The one exception is the wait steering: a few calls of ctx's own (`sleep N; ctx job <id>`, a second plain `ctx job <id>` in a row, a `ctx run -- <long-runner>` with no window, a `--wait` longer than the slice) are re-aimed at a bounded wait, still with no decision ([What the hook steers](WAITING.md#what-the-hook-steers)); `[jobs] wait_slice_s = 0` turns that off. | Same: commands run as written under Codex's own approval and a large output is replaced after the fact. Not run live on Codex. | The command is rewritten in place to `ctx run --passthrough --shell -- '<original>'`, because the host cannot replace output. The user's permission rules are checked against the original (see [Host capabilities](HOST-CAPABILITIES.md#antigravity-agy-155)). |
| `rewrite` | Capture at birth: the command is rewritten as above with **no decision**. The host's prompts and rules then concern the `ctx run` wrapper, and a rule from a source ctx cannot read (managed policy) does not see the original. ctx refuses only where a visible rule would deny or ask about the original. | Rewrites are withheld on Codex; behaves as `auto`. | As `auto`. |
| `deny` | A flooding command is refused with the `ctx run` form named; nothing runs until you re-issue it. | Same. | Same. |

A rewritten command is the original passed verbatim to the shell: `ctx run
--passthrough --shell -- '<original>'`, in the caller's directory, in the shell family
the host uses (bash or zsh, verified by running it; `/bin/sh` only when neither exists,
and the output says so). A compound command is split on every joiner, including a
newline; anything that cannot be split is left alone, and the least permitted part
decides. The earlier substitutions that could return a different answer than the
original are retired: search to symbol lookup, `cat`, `wc`, `head`, `sed`, `find`,
`ls -R`/`tree`, and the pytest re-run.

On Claude Code under `auto`, a large output is digested in full: the hook is handed
the last 30,000 characters and the path of the host's saved copy, and reads the full
output from there (only this session's own results directory, never through a link,
only when the size matches). When that copy is unavailable the digest says its copy is
partial and names `ctx run -- <command>`; see
[Pastes and media](PASTES-AND-MEDIA.md#a-large-command-output-on-claude-code).

**What ctx still asks or denies.** On every host: secret-bearing paths, outside-workspace
access and container escape surfaces (asked, never rewritten; Codex has no `ask`, so there they are denied); in-place edits such as
`sed -i`; the repository's `deny_commands`; never-ending commands such as `tail -f`
(denied, with `ctx run -- …` named); and native `Grep`/`Glob` (denied with the `ctx`
command named, unless `collapse = false`). **What it no longer asks or denies for volume
on Claude Code and Codex:** an unknown output bound, compound commands it cannot split,
`xargs`, `gh` mutations and the python heredoc note.

**ctx's own approvals.** ctx never approves a rewritten command, and everything
including `ctx run` goes through the host's own prompts. It approves only its own commands, in two classes, so that the
follow-up commands a digest prints run without a prompt. **Approved always**, because
they read only ctx's store by a `run:` handle: `get` (with `#stdout` or `#stderr` and its
range flags `--lines`, `--bytes`, `--records`, `--json-pointer`, `--span`), `search`,
`stats`, `diff`, `intake --chunks`, and `view run:…`. **Approved only when** no `Read`
deny or ask rule and no outside-directory block is visible in any settings source and
nothing leaves the workspace: `view <file>`, `get`, `search` and `stats` on paths and
`repo:` references, `q`, `map`, `def`, `refs`, and the `blob:`, `snapshot:`, `search:`
and `checkpoint:` handles. **Never approved:** `run`; a `q` whose `fails` stage is not
`fails run:<id>` (`ctx q 'fails last'`: with no captured test run it runs the workspace's
test suite, which is repository code, so it gets the prompt `pytest` would; the MCP `q`
op never runs the suite and stays approved); the other forms of `intake` (a
path, stdin, the clipboard, `--copy`), `--snapcompact`, `stats --session`, and anything
that writes; these go through the host's own prompts. A token that looks like a handle
but is not one (for example `run:../../etc/passwd`) is never approved. A `Read` rule in a source ctx cannot read (managed policy, `--settings`)
does not bind ctx's own verbs; if that matters, deny `Bash(ctx:*)` and `mcp__ctx__*`
there. `ctx doctor` prints a "claude code approval" row and `ctx coverage` an
`approval:` line stating this for the workspace.

**To make the harness stricter,** use `steering`, `unknown_command` and
`internal_error`, not `mode`. `mode` has one effect today: `advisory` turns the guard
off, and every other value is `guarded`. `steering = "deny"` makes a flooding command
refuse until you re-issue it as `ctx run`; with it, `unknown_command = "deny"` refuses
commands the classifier does not recognise. `internal_error = "deny"` makes a broken
guard fail closed. `ctx coverage` prints a note when a workspace sets `mode =
"strict"`, so the setting cannot be mistaken for one that does something. The
`steering = "rewrite"` caveat above is the reason it is not the default: it changes
which command your host's rules see.

**Where ctx's records live.** Ledgers that record command text, and the guard's policy
and permission caches, are in the ctx state directory (mode `0700`), not in the
workspace. A default session leaves a few small files under `.ctx-session-reads/`
(typically `.gitignore`, `coverage.jsonl`, `engagement.json`, `<session>.count` and
`edit-outcomes.jsonl`; `ctx coverage` lists every file a feature can add). They appear
in listings, content searches and file counts as `.git` does. A copy an older ctx left
in a workspace is moved on first use.

## `[workspace]` — capture boundaries

| Key | Default | Meaning |
|---|---|---|
| `allow_outside_root` | `false` | Permit access outside the workspace root. |
| `follow_symlinks` | `false` | Follow symlinks during capture. |
| `nested_repos` | `"separate"` | How nested git repositories are treated. |
| `respect_gitignore` | `true` | Honor `.gitignore` during capture. |

## `[engagement]` — graduated engagement

Controls how quickly the harness ramps from staying out of the way to actively
steering, so small sessions aren't taxed.

| Key | Default | Meaning |
|---|---|---|
| `mode` | `"auto"` | `auto` \| `active` \| `passive`. |
| `activate_after_calls` | `8` | Interception count at which a session graduates passive → active. |
| `lean_models` | built-in list | Models treated as "lean" (steered more conservatively). |

## `[store]` — the artifact store

| Key | Default | Meaning |
|---|---|---|
| `backend` | `"user-state"` | `user-state` \| `local`. |
| `retention_days` | `30` | How long artifacts are kept before garbage collection is eligible. |
| `max_capture_bytes` | `67108864` | Hard cap, per stream, on the output a captured command stores (64 MiB for stdout and 64 MiB for stderr, so at most 128 MiB per command). Past it the stream keeps its first and last half of the cap, the middle is dropped and counted, and the digest says `captured X of Y bytes`. The command runs on until it exits or times out, unless its output (both streams together) passes 16 times the cap, which stops it. Values under 4096 are raised to 4096. See [CLI: output that never stops](CLI.md#output-that-never-stops). |

The store lives outside the repo by default, under `~/.local/state/ctx` (or
`$CTX_STATE_HOME` / `$XDG_STATE_HOME` if set). `local` selects
`.ctx-session-reads/store` and is now an effective backend, not an advisory
hint. If user-state is read-only under a managed sandbox, ctx proves that with
an actual write, falls back to the local backend, and records a path-free sticky
route so later commands can still resolve the run handles already emitted.
`ctx doctor` reports the effective backend. It fails only when neither location
is writable; see [Troubleshooting](TROUBLESHOOTING.md).

## `[plan]` — bounds on compiled investigations

Ceilings a `ctx plan` / `ctx plan run` program may only *tighten*, never
exceed.

| Key | Default | Meaning |
|---|---|---|
| `max_nodes` | `24` | Maximum plan nodes. |
| `max_fanout` | `64` | Maximum plan fan-out. |
| `wall_seconds` | `120.0` | Wall-clock bound for a plan run. |
| `replans` | `1` | Allowed replans. |

## `[orchestrate]` — edit and prewalk policies

These optional keys control the [edit loop](EDIT-LOOP.md) and
[prewalk](PREWALK.md). See [routing](ROUTING.md) for the broader orchestration
configuration.

| Key | Default | Meaning |
|---|---|---|
| `prewalk` | `false` | Offer a frontier mutation worker a verified handoff when a cheaper installed model and another attempt are available. |
| `edit_policy_file` | `""` | Workspace-relative paired live JSONL evidence for edit-format advice. Insufficient evidence keeps native formatting. |
| `prewalk_policy_file` | `""` | Workspace-relative paired live JSONL evidence required before offering prewalk. Insufficient evidence keeps the assigned model. |

```toml
[orchestrate]
prewalk = true
edit_policy_file = "evals/edit-results.jsonl"
prewalk_policy_file = "evals/prewalk-results.jsonl"
```

Set `edit_shape` on each applicable route node to the evaluated task shape.
The exact model ID (or guide/executor pair) and shape must match the evidence.
An absent or unreadable configured file cannot select a new strategy. An empty
`prewalk_policy_file` leaves `prewalk = true` as an explicit experimental
opt-in, still subject to receipt verification and existing budget/attempt
limits. Policy files grant no additional mutation permissions. See
[paired evaluations](../evals/EDIT-MATRIX.md) for the evidence schema and gates.

## `[session]`: what crosses `/clear`

On Claude Code, `/clear` starts a new session with an empty context. ctx opens it with what
was said in the old one: each of your requests and the agent's closing reply, at most 9,000
characters (about 2,300 tokens). Files read and command output stay behind. They are most of
a long session, and the model pays for them again on every request.

| Key | Default | Meaning |
|---|---|---|
| `carry` | `"on"` | `on` \| `off`. Any other value is `off`. `CTX_SESSION_CARRY=off` turns it off for one launch. |

- Claude Code shows a line saying how much was kept. **To start empty, type `/clear` again.**
- When the text does not fit, replies are shortened first, then long requests. In sessions of
  hundreds of requests the oldest are left out, and the text says how many.
- Secrets are redacted as in captured output. No other model is asked: the text goes only to
  your agent's model, which had it before.
- A fact seen only in command output, and never mentioned in a reply, is not carried. Ask the
  agent to write it down before you clear.
- Run `ctx install claude` once more to add the `SessionEnd` hook this needs.
- Two sessions in one workspace that clear in the same second can get each other's text.

See the [measurements](../evals/session-switch-2026-12-27.md#what-ctx-carries).

## `[tests]`: fewer tests between edits

```toml
[tests]
quick = true
```

Off by default. When it is on, a plain pytest command for the whole suite goes like this:

1. The first run is the whole suite, and [pytest-testmon](https://testmon.org) records which code each test reaches. This run takes up to three times as long. It is made again after a week.
2. After an edit, the tests that reach the edited code run first. **If one fails, the run ends there** and the last line says how many tests were not run.
3. If they all pass, the rest of the suite follows in the same run. **A green result is always the whole suite's**, so a test that testmon did not pick costs time, not a missed failure.

pytest-testmon has to be installed in the project's own Python (`pip install pytest-testmon`). Without it the run is normal and says so. Nothing is written to your repository.

| Key | Default | Meaning |
| --- | --- | --- |
| `quick` | `false` | Turns it on. |
| `quick_min_seconds` | `30` | A suite faster than this on its first run is left alone for a week, because choosing tests costs more than it saves. |

Where it reaches a test command:

| Tool | How |
| --- | --- |
| Claude Code | Any command, as typed. The session-start hook sets it up, so start a new session after turning it on. |
| Antigravity | Any command the hook sends through `ctx run`. |
| Codex | Only a command that Codex itself runs through `ctx run`. Its hooks leave commands as typed. |

A command that names test files or uses `-k`, `-m`, `--lf`, `--cov`, `-n` or testmon's own options runs exactly as written, and so does one that gets such an option from `PYTEST_ADDOPTS`. The same goes for `addopts` in the project's pytest configuration, except `-m` and `--ignore`: there they define the project's suite. If testmon crashes, or a recording run is cut short, ctx says so and runs are normal for a week.

On eight bug fixes per tool in a project with a 50-second suite, it took 37% off the time on Claude Code and 21% on Codex, not counting the recording run, which took 2 and 6 fixes to earn back. On Antigravity it saved no clear time, but every fix ended on a whole run instead of 3 of 8. It does nothing for small features, where these tools run only a few tests anyway ([the study](../evals/harness_tests/RESULTS.md)).

## `[surface]` — the input side (MCP tool schemas)

Governs the discretionary-context budget, the pre-flight gate, and the plan
`ctx wrap claude` applies at launch. The gate runs on `SessionStart` for Claude
Code and Codex. On Antigravity it also runs on `SessionStart` when the payload carries
`hookEventName`, which `agy` added in 1.5.4 (per its changelog); observed live on 1.5.5 only; the advisory is injected once and stays in
the conversation. A payload without `hookEventName` comes from an `agy` older than
1.5.4, which may have no `SessionStart`; there the gate runs on `PreInvocation` and
injects the advisory as an *ephemeral* message, because that hook fires before every
model call and a persistent message would re-accumulate context on each.

| Key | Default | Meaning |
|---|---|---|
| `max_static_tokens` | `8000` | Discretionary-surface token budget per turn. |
| `gate` | `"warn"` | `off` \| `warn` — pre-flight gate mode. |
| `default_profile` | `""` | Profile suggested when over budget. |
| `gateway` | `false` | Use the MCP gateway delivery (progressive disclosure). |
| `probe` | `true` | Measure real MCP tool schemas (cached) during the gate. |
| `wrap` | `"auto"` | The surface plan `ctx wrap claude` applies at launch: `auto` or `off`. `ctx wrap claude --surface auto\|off\|<profile>` overrides it for one launch. A profile name here is ignored with a note on stderr and `auto` is used: a profile can only be chosen on the command line. See [`ctx wrap --surface`](CLI.md#shrink-the-launch-surface---surface). |
| `wrap_min_sessions` | `5` | Complete Claude Code sessions of transcript evidence required before `auto` narrows any skill to name-only. A value below 1 or an unreadable value uses `5`. |

`auto` reads usage evidence from this project's own Claude Code transcripts and
never starts an MCP server to measure anything; it also needs no `probe`. A
launch with fewer than `wrap_min_sessions` sessions changes no skill, and the
receipt (`.ctx-surface/wrap-receipt.json`) says how many sessions it saw.

A profile for `--surface <name>` is one of the built-ins (`read-only`,
`local-dev`, `review`, `full`) or a table in `ctx.toml`:

```toml
[surface.profiles.docs-only]
families = ["repository", "docs", "harness"]
authority_ceiling = "read"        # read | local-write | remote-write | destructive
include = []                      # capability ids to keep, e.g. "mcp.github.search_code"
exclude = []                      # capability ids to drop
max_schema_tokens = 4000
```

A table here takes precedence over a built-in of the same name. A per-tool
restriction (an `include` or `exclude` naming one tool of a server, or an
`authority_ceiling` below `destructive`) is enforced through the gateway, or the
server is left out of the session; it is never half-applied.

## `[media]`: what a native read of an image or video does

When the model opens an image, video or audio file with the host's own file tool
(`Read` on Claude Code, `view_image` on Codex), the read guard can say what the host
will deliver and name the `ctx view` command that gets the detail back. See
[Pastes and media](PASTES-AND-MEDIA.md#the-agent-opens-an-image-or-video-with-the-hosts-own-tool).

| Key | Default | Meaning |
|---|---|---|
| `image_read` | `"advise"` | `advise` \| `redirect` \| `off`. `advise` lets the read proceed unchanged and adds one note with the source size, the size the host shows, a token estimate and the `ctx view … --grid … --cell …` command for a region at original resolution. `redirect` replaces the read with a gridded overview instead; it falls back to the note without Pillow, on error, or past `redirect_budget_ms`. `off` leaves image reads alone. |
| `video_read` | `"steer"` | `steer` \| `off`. `steer` answers a read of a video or audio file with the exact `ctx view` command, and gives the same hint once per file per session when a shell command runs `ffmpeg`, `ffprobe` or `ffplay` on a video. `off` leaves both alone. |
| `file_mentions` | `false` | Under `ctx wrap claude` only, route `@file` prompt mentions through the `Read` tool, so the guard and the image note see them, by setting `CLAUDE_CODE_DISABLE_FILE_MENTIONS=1` in the child process. Never applies outside the wrapper, never overrides a value the user set, and is skipped when `[guard] mode = "advisory"` or when `CTX_WRAP_NO_FILE_MENTIONS=1`. |
| `redirect_budget_ms` | `6000` | Time the `redirect` overview may take. Clamped to 500-8000 because the hook's own timeout is 10 s. |

An unrecognised `image_read` or `video_read` value, or a `redirect_budget_ms` that is
not an integer, uses the default for that key; it never selects a different
behaviour. Without Pillow, `image_read = "redirect"` and the `ctx view` crop command
are unavailable and the note says so. Media handling runs only for a read the guard was
going to allow: secret, outside-workspace, ignored or symlinked files keep the
ordinary path.

## `[intake]`: the prompt gate for oversized pastes

A prompt hook on Claude Code and Codex (`UserPromptSubmit`) can add context to a
prompt or block it. It cannot remove or shorten the text already sent. This section
sets what ctx does with a prompt that carries a very large paste. The behaviour,
and what each host does, is in [Pastes and media](PASTES-AND-MEDIA.md).

| Key | Default | Meaning |
|---|---|---|
| `mode` | `"advise"` | `advise` \| `block` \| `off`. |
| `threshold_bytes` | `0` | A pasted region, or a prompt with no separable paste, larger than this many UTF-8 bytes is stored. `0` means `[budgets] max_inline_bytes` (16384). Values below `4096` are raised to `4096`. |

```toml
[intake]
mode = "block"
threshold_bytes = 32768
```

- `advise` stores the paste through [`ctx intake`](CLI.md#store-a-paste-file-or-clipboard-ctx-intake)
  and adds a digest with its handle as context. The paste still reaches the model
  this turn, and the added context says so. What it buys is that the model can cite
  and re-read regions by handle, and that the handle survives compaction.
- `block` stores the paste and stops the prompt before any model call. The user is
  shown the handles and told to resend the message with a handle in place of the
  paste. The block message contains handles, sizes and counts, never any pasted text.
- `off` does nothing and stores nothing.

`mode` is a privacy control, so it fails toward `off`: it is trimmed and
case-folded, and anything that is not exactly one of the three values (a typo, a
non-string, an `[intake]` that is not a table) means `off`. So does a `ctx.toml`
that does not parse, that is a directory, or that is a dangling or looping
symlink. An internal error, an unusable state directory or a handle that does not
resolve lets the prompt through unchanged; `block` happens only after every paste is
stored and every handle resolves.

Stored prompt text is kept **verbatim and unredacted** in this machine's ctx state
directory for the workspace (see `[store]` above) for `[store] retention_days`,
then it is eligible for `ctx gc`. The state root and its `workspaces/` directory are
mode `0700` and files are `0600`, which is what protects the content; the blob and
manifest subdirectories below them are not individually `0700`. Redaction
applies to what the model is shown, not to the stored bytes. Nothing leaves the
machine. The gate does not store into the repository unless `[store] backend =
"local"`; when the state directory is unusable the prompt goes through unstored.
Advise mode records no token saving, because nothing was avoided.

## `[redaction]` — secret redaction

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Enable secret redaction in model-visible output. |
| `patterns` | full built-in set | Active redaction patterns. The set includes `url-credentials` (the `user:password@` part of a URL such as `postgres://admin:pw@host/db`, the user possibly empty: `redis://:pw@host`) and `bearer-token` (`Bearer` followed by 16 or more token characters, as in an `Authorization` header; a short JWT there too). A bare `password=…`/`secret=…` pair is not redacted: in source code it is usually a variable (`connect(password=password)`), which a pattern would blank. |

A guard rail worth knowing: if `patterns` is set to something that isn't a list
(a bare string typo, say), straitjacket rejects it and falls back to the full
default set — a typo can't silently disable redaction.

### What is guaranteed

A secret that matches an enabled pattern is masked in model-visible text, wherever
that text is cut, taken apart or transformed first: digests, chunk-map labels and
rows, range reads (`ctx get --bytes`, `--lines`, `--span`), search results, `ctx q`
(and the MCP `q` op), `ctx compress`, and the commands that show text stored by an
earlier call (`debt list`, `collab`, `task`, `relay`, `lsp`, `orchestrate`). That holds
when a width cut, a byte-piece boundary or a window edge falls inside the secret.
Redaction runs before the cut, the line split or a template that replaces digits, not
after. A multi-line private key is masked as a block, so a window that starts inside
one does not show its body lines. Stored bytes are never redacted; only what the model is
shown is.

A masked secret looks like `[ctx:redacted:<pattern>:<hash of the whole match>]`
wherever the text may change width. Where a width must be kept (a clip that a budget
already measured, or a range answer whose header declares its bytes), only the visible
part of a secret that crosses the cut is blanked, one `*` per byte. A private-key body
line in a digest is shown as `[ctx:redacted:private-key]`. A `redaction: applied
[...]` note names the patterns whose marker reached the text shown. With `enabled =
false`, or a pattern removed from `patterns`, nothing is blanked for it.

```text
  first signal stdout:L3001: ERROR: deploy step failed with xxxx…xxxx ***************
```

A capped capture's cuts (the end of its stored head and the start of its stored tail,
see [Output that never stops](CLI.md#output-that-never-stops)) have nothing stored
past them, so a secret cut there may have lost the part its pattern needs (`AKIA`
plus sixteen characters, `ghp_` plus twenty). So a reader blanks, one `*` per byte,
the run that ends at the head's last stored byte and the one that starts at the tail's
first stored byte when the tail starts inside a line, whatever they hold. A run goes
up to the nearest space, tab, line break, quote or `<`/`>`: no pattern's secret part
holds one of those, so a URL password with `$` in it or a bearer token with `~` lies
inside its run. The stored tail is also blanked up to the end of its first `-----END
... PRIVATE KEY-----` line when no BEGIN line comes before it. Then each blanked span
grows over every match of an enabled pattern, judged on the bytes as stored, that
crosses or touches it, so blanking never takes from a pattern the words it needs
(`Bearer`, a URL's scheme, `aws_secret_access_key`, a BEGIN line) and leaves the
rest of the secret to be shown: a tail that starts `Bearer <token>` is blanked
whole. The readers that blank are `ctx get` of a `run:` stream (it says so on a
page with room for it: `note: bytes 2035:2048 redacted (*)`), the digest and
`ctx search` (which name the blanked bytes), `ctx q`, `ctx compress` (its text, and the
`blob:` it stores for `retrieve`), an inline `ctx run --json` result and a semantic
map's model view. A `blob:` read of the stream's own blob shows what is stored, as
for any blob.

That is a real line from `ctx run -- cat` on a file whose line holds a synthetic
`ghp_` token (36 random characters) that crosses the digest's display width: the
visible part of the token is blanked at the same width, and no prefix of it is shown.

**Not a goal.** An argument echoed back in the same call to the caller who supplied it is
not redacted: a command quoted in a hook ask or deny message, or the suggested
`ctx run` line. The caller already holds it, and a suggested command must be exact to be
useful.

**Limits.** These are stated in the `ctx.textutil` module and measured:

- A run of token characters longer than 64 KiB is not judged at a cut, so a byte piece
  inside a token that long shows raw token characters. Unbounded tokens (JWT, `sk-`,
  `ghp_` and similar) up to 60 KiB are fully masked. At a capped capture's cut, only
  the 64 KiB of the run nearest the cut are blanked, and a span grows only over the
  matches found within 64 KiB more.
- At a capped capture's cut, benign text is blanked too: a stored head or tail that is
  one run (a long base64, hex or minified line) is all `*`, up to 64 KiB of it.
- At a capped capture's cut, a secret whose value does not touch the cut is not
  blanked when the words that identify it were not stored: a tail that starts
  `rer <token>` (the rest of `Bearer`) or `_key = <value>` shows the value.
- A window inside a private-key block is masked only when its BEGIN line is at most
  16 KiB behind the window.
- Fixed-shape secrets are judged on 1,024 characters around a cut: the second half of a
  SendGrid key, or an `aws_secret_access_key=` value, further than that from the shown
  text is not recognised.
- A token directly adjacent to a non-ASCII letter is not matched, because the shared
  patterns are word-boundary anchored and Python treats that letter as a word character.
- A secret disguised so that no pattern matches it is not detected anywhere.

## `[scopes]` — named monorepo roots

Define named scopes so `--scope <name>` selects a subtree:

```toml
[scopes.payments]
roots = ["services/payments", "libs/payments-common"]
```

Each `[scopes.<name>]` needs a `roots` list; a non-list `roots` is ignored.

## `[aliases]` — multi-workspace routing

Map `ws:<alias>` selectors to other workspace paths (absolute, or relative to
this root):

```toml
[aliases]
api = "../api-service"
```

Then address across workspaces with `ws:api/repo:src/main.py`.

## Secret denials and `.ctxignore`

A fixed built-in denylist always blocks capture of secret-bearing paths — you
cannot remove these, only add to them:

```
.env  .env.*  **/.env  **/.env.*  .git  .git/**  **/.git  **/.git/**
**/secrets/**  **/credentials/**  **/*.pem  **/*.key  **/id_rsa*
**/id_ed25519*  **/.aws/**  **/.config/gcloud/**  **/.ssh/**
```

Credential files are refused by name as well, by the same list the shell guard uses
(`src/ctx/secretpaths.py`), in any letter case, at any depth and with a backup suffix
(`.npmrc.bak`, `.netrc~`, `.NPMRC`): `.netrc`, `_netrc`, `.npmrc`, `.pypirc`,
`.git-credentials`, `.terraformrc`, `terraform.rc`, `.docker/config.json`,
`.kube/config`, `.config/gh/hosts.yml`/`.yaml`, `.cargo/credentials(.toml)`,
`.gem/credentials` and `*.tfvars(.json)`. A template copy is not a credential file:
a suffix `.example`, `.sample`, `.template` or `.tmpl` (`.npmrc.example`,
`terraform.tfvars.sample`); `.dist` and `.defaults` copies are credential files, since a
real default login sits there. A project's own `.npmrc` or `.pypirc`
can hold a registry token as literally as the one in your home directory, so it is
treated the same. `*.tfvars` is included because Terraform variable files are where
provider passwords and keys conventionally go (GitHub's Terraform `.gitignore` excludes
them for that reason); a plain one costs a prompt. (`.env` keeps its older glob
rule above, under which `.env.example` is refused too.)

`.ctxignore` at the workspace root **adds** to that list — one glob per line,
`#` comments and blank lines ignored. It is additive only: nothing you write can
remove a built-in secret or `.git/**` denial. `ctx init` seeds it with the secret
list plus common noise (`node_modules`, `.venv`, `dist`, `build`).

Tier-1 rescue is off unless you opt in on the Claude proxy (`ctx wrap claude
--rescue-pct 70 -- ...` or `ctx proxy --rescue-pct 70`). `--rescue-pct T` opens an
epoch whenever the conversation's working budget is at least T% full and there is
an old large result or a dead block not yet elided. Fullness is per conversation:
the prompt size the conversation's own last response reported (unless some of its
request's blocks went as they came because their archive could not be written;
before its first response, or on a rewound branch, an estimate of the request as it
will be sent: frozen blocks at stub size, images at about a full-size image's tokens, documents by
their size or, sent by URL or file id, as a page), so a subagent is never
rescued because the main session is full. Keep T at
70 or above: in the [break-even receipt](../evals/release-delta-break-even-2026-12-07.md)'s
360-request session, a T of 25 opened an epoch on 262 requests and a T of 50 on 142,
each rewriting the cache, at 3.1 and 2.2 times the cost of no rescue under the
API's 20-position cache lookback. `--rescue-break-even` (alone, or with `--rescue-pct`) opens
one only when it pays for the cache it rebuilds: dead content (superseded Reads and
edit payloads, resolved failed edits) is elided at any fullness, old large results
only from T% on, and from `max(T, min(T + 15, 90))`% the threshold plan opens
regardless of cost. Without `--rescue-pct` there is no such ceiling: only dead
content is ever elided. Break-even prices the cache rebuild from the shipped price
table plus the repository's pricing override; `ctx wrap` passes the repository to
the proxy, and a hand-run `ctx proxy` takes it as `--workspace-root`. Each epoch's
trigger is on the `wire.jsonl` record of the request that opened it, as
`rescue_epoch`; a request the relay drops (no upstream response, or the client gone
before the headers) has no record, so its trigger is not written (the epoch itself is counted in `rescue.json`'s
`epochs`). A response the upstream cuts short is recorded with the usage relayed before
the cut, and the client sees it fail, as a direct one would, rather than end as if it
were whole: a body framed by its `Content-Length` stays so (a cut falls short of it),
and any other goes to an HTTP/1.1 client chunked, its last chunk sent only once the
upstream's body ended whole (an HTTP/1.0 client gets it close-delimited, and its
connection is reset at a cut); a `Content-Length` that does not frame the body (beside
chunked framing, or unreadable) is not relayed. A `204` or `304` ends at its headers
whatever they say, and a pooled upstream connection with anything to read (bytes
sent past the end of its last answer) is closed, not reused. Up to 32 interim `1xx` responses (`103 Early Hints`) are skipped
like `100 Continue`. See [Lossless rescue](LOSSLESS-RESCUE.md).

Tier-1 rescue keeps the full bytes of every elided block under
`<state_dir>/elided/`. A newly created directory is `0700` and newly written blobs are
`0600` (pre-existing ones keep their mode; ctx does not chmod them), but they are
verbatim copies: elision moves content out of the prompt and does not redact it, so
treat that directory like the transcript it came from.

## Linked worktrees, private ledgers, and window telemetry

When running multiple branches or agents in parallel across linked Git worktrees
(e.g. `git worktree add` or a worktree orchestrator):

- **Shared immutable CAS store (`commondir`)**: linked worktrees resolve the
  repository's common Git directory (`commondir`) so every worktree of the same
  repo derives the same `workspace_id` and shares one immutable CAS store
  (`blobs/`, `manifests/`, `catalog.sqlite3`). Handles minted in one worktree
  (`run:<id>`, `blob:<id>`, `checkpoint:<id>`) resolve directly in sibling
  worktrees without re-running commands. Mutable derived indexes (trigram index,
  facts DB, SCIP index) stay isolated per worktree. Note: setting
  `[store] backend = "local"` disables cross-worktree sharing (each worktree
  gets its own `.ctx/store/`).
- **Git-clean worktrees (`CTX_PRIVATE_LEDGERS_ALL` / `CTX_PRIVATE_LEDGER_PREFIXES`)**:
  set `CTX_PRIVATE_LEDGERS_ALL=1` (truthy: `1`, `true`, `yes`, `on`) to route
  session ledgers into the store instead of writing `.ctx/` files inside the
  working tree. To restrict private routing to specific prefixes, set
  `CTX_PRIVATE_LEDGER_PREFIXES` (comma-separated relative prefixes).
- **External context-window telemetry (`CTX_WINDOW_FILE`)**: point
  `CTX_WINDOW_FILE` at a JSON file updated by an API gateway or proxy (for
  example `{"window_pct": 84, "model": "claude-sonnet-4", "contained_tokens": 18200}`).
  Hooks and retrieval tighten budgets automatically under pressure, suggest
  `ctx checkpoint` once the window itself reaches `80%`, and surface the
  metrics in `ctx statusline` and `ctx stats --session`. Budgets follow
  `budget_pct` when the file has it. Otherwise it is computed from
  `context_tokens` (or `last_input_tokens`) against the working budget (below)
  when `context_limit` is larger than that budget; in every other case the
  file's own `window_pct` is used as written, and only a file with no
  `window_pct` is computed from its tokens and `context_limit`. Malformed or
  non-finite values (`NaN`/`Infinity`, or a number too large for a float) fail
  open and are ignored.
- **Working budget (`CTX_WORKING_BUDGET_TOKENS`)**: every output-trimming
  rule (guard budgets, `ctx run`'s inline cap, `ctx get`'s result budget,
  digest engagement and opt-in rescue) measures pressure against
  `min(context window, 200000)` tokens, which the proxy writes to
  `window.json` as `working_budget` and `budget_pct`. On a 1M-window model
  that is the same point in the session as on a 200K one, so a session is
  trimmed from about 140K prompt tokens rather than 700K. Set a positive token
  count to move the cap, or `window` to trim against the full context window.
  Read by the proxy (`ctx wrap`), which writes `budget_pct`, and, for a
  `window.json` without `budget_pct`, by every process that reads it: the
  hook, `ctx run`, `ctx get`, the resolver, digest engagement, `ctx ladders`,
  `ctx doctor` and `ctx stats`. Warnings about the window itself (the status
  line's mark, the checkpoint hint) still use the real `window_pct`.

## Verifying your configuration

```bash
ctx doctor                 # validate the install, store, hooks, and classifier
ctx doctor --antigravity   # also validate the Antigravity plugin
ctx doctor --json          # machine-readable JSON check report
```

`ctx doctor` prints one `✓`/`✗` per check (including linked-worktree sharing,
session ledger mode, and window telemetry) and exits non-zero if any fail. See
[Troubleshooting](TROUBLESHOOTING.md) for what each failing check means.

---

[Getting started](GETTING-STARTED.md) · [CLI guide](CLI.md) · [Troubleshooting](TROUBLESHOOTING.md) · [Concepts](CONCEPTS.md)

## MCP server `env_mode`

Each configured stdio MCP server entry (for example in `.mcp.json`, `.codex/config.toml`, `.gemini/settings.json`, or `.ctx-surface/backends.json`) accepts `"env_mode"`:

- `"inherit"` (current default): forwards the ambient process environment merged with `env`, emitting one deterministic warning on stderr naming secret-like ambient variables (never their values) on each spawn.
- `"allowlist"`: restricts inherited ambient variables to essential runtime/locale/TLS/proxy variables (`PATH`, `HOME`, `USER`, `LANG`, `TZ`, `TMPDIR`, `XDG_*`, `SSL_CERT_*`, `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY`/`ALL_PROXY`, etc.) plus variables explicitly declared in the server's `env` block (expanded before filtering).

Any unrecognized `env_mode` value raises `ValueError` at spawn time rather than inheriting secrets silently. A future release plans to change the default from `"inherit"` to `"allowlist"`; see [CAPABILITY-SURFACE.md](CAPABILITY-SURFACE.md#backend-mcp-environment-inheritance-env_mode).

## Hardened git and `CTX_GIT_TRUST_LOCAL_CONFIG`

Sidecar git calls (`src/ctx/safegit.py`) run with `core.fsmonitor`, `core.hooksPath`, `core.pager`, `log.showSignature`, `diff.external`, `diff.*.textconv`, config-defined hooks (`hook.<event>.enabled`), and promisor transports disabled, and drop inherited repo-steering `GIT_*` variables while keeping system and global git config trusted.

Before content-touching, merge, or network git subcommands (`status`, `diff`, `add`, `checkout`, `stash`, `worktree`, `reset`, `apply`, `blame`, `merge`, `fetch`, etc.), `safegit` also inspects repository-local config (`git config --local --list -z --show-origin`, plus `config.worktree` when `extensions.worktreeConfig` is enabled) and refuses if a key the subcommand can execute is set (`filter.<name>.clean`/`.smudge`/`.process` — including `filter.lfs.*` written by `git lfs install --local` — `merge.<name>.driver`, or `core.sshCommand`). System and global config remain trusted. Set `CTX_GIT_TRUST_LOCAL_CONFIG=1` (`1`, `true`, `yes`, or `on`) only for trusted repositories that require local filter, merge, or SSH drivers.
