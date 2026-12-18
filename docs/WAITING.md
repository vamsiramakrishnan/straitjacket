<sub><a href="README.md">« straitjacket / docs</a></sub>

# Waiting on long work, and the decider

An agent that starts a long build, test suite or server has two bad options on
most hosts. It can block until the command ends, and if that takes longer than
the prompt cache lives, its next request pays for the whole prompt prefix
again. Or it can loop on `sleep N; check`, and every look is another model
request.

Since 1.9.0, `ctx job <id> --wait` takes a third path. One wait returns at
the first of three things:

1. **the job ended**: the run's digest, exactly as before;
2. **its new output needs the agent**: a prompt waiting for input, a
   server-ready line, a line you asked for, a stall you asked about, or (opt-in)
   the decider's judgement. Exit 0 with a short status;
3. **the cache-aware slice passed** (240 s by default): exit 124 with a short
   "still running" status. Call it again to keep waiting.

The guard hook steers agents toward this wait (see
[What the hook steers](#what-the-hook-steers)), and an optional hosted
**decider** can judge the new output (see [The decider](#the-decider)). The
decider is off unless your account-home config turns it on.

## Why 240 seconds

The figure comes from Perplexity's harness, and the reasoning is theirs. Their
article *The emerging computer architecture of intelligence* (Perplexity
Frontier Research, 17 December 2026,
<https://www.perplexity.ai/hub/blog/intelligence-architecture>) says their
`poll_command` "has a default polling duration of 240 seconds. This results in
the system dispatching inference requests at intervals of just under 5
minutes, enough to ensure that prefix caches survive cache lifetimes across
Claude models (5 minutes), GPT models (30 minutes), and our own in-house
inference cache." The same article reports that Claude Code's polling ignores
cache lifetimes, so prefix caches miss when a command runs longer than five
minutes. Their cache-hit figures are their measurement. ctx has not measured a
cache-hit change of its own for this feature.

ctx computes the slice in one place, `src/ctx/cachettl.py`: the shortest
prompt-cache lifetime (300 s) minus a 60 s margin, which gives 240 s. A
configured slice may be at most 3540 s, the longest lifetime (3600 s) minus the
same margin. The Tier-1 rescue (`ctx.rescue`) reads the same constants.

| Provider | Prompt-cache lifetime | Source | How sure |
|---|---|---|---|
| Anthropic (Claude), default | 5 minutes, counted from the last request that read or wrote the entry | Anthropic's prompt-caching documentation. These are the figures `ctx.rescue` has used since it shipped. They were not re-read for 1.9.0 | Documented |
| Anthropic (Claude), 1-hour option | 1 hour, with a `"ttl": "1h"` cache breakpoint | Same | Documented |
| OpenAI (GPT) | "30 minutes" | Perplexity's article above. OpenAI's own documentation was not re-read for this release | Unverified. Treat it as an upper-bound class figure, not a guarantee. ctx never waits on it: the slice is sized to the shortest lifetime in the table |

## What a wait prints

When the slice passes (exit 124):

```text
[ctx job:6ad7c74d725b running · waited 240s (cache-aware slice) · runtime 961s · stdout 1203 lines (+87) · stderr 4 lines (+0)]
no completion, prompt or ready line in the new output
  collected 412 items
  tests/test_api.py ........................................
  tests/test_db.py ..........
next:
  ctx job 6ad7c74d725b --wait     # wait again: returns when done or needing attention, at most 240s
  ctx job 6ad7c74d725b --tail 40  # read the live tail
  ctx job 6ad7c74d725b --kill     # stop it; finalize what spooled
```

On an early wake (exit 0), the header says `woke: <rule>` instead of
`waited …`, then comes one reason line:

```text
[ctx job:6ad7c74d725b running · woke: ready · runtime 12s · stdout 5 lines (+2) · stderr 0 lines (+0)]
ready: stdout line 5 matched a server-ready pattern
  compiling
  Server listening on http://127.0.0.1:8000
next:
  …the same three lines…
```

The counts in the header are lines in the whole spool. The `(+n)` is how many
of them are new since the previous wait. A bound shows at most 3 new lines and
a wake at most 12, stdout first, then a `stderr:` block. Each line is redacted
and clipped to 160 characters. `--tail N` sets the number shown, at most 40. A
`ready` or `match` wake also shows the line it woke on, and the last line that
would have woken it, when they are not among those lines (even when `--tail 1`
gives its one line to stderr, or when the last new line of a stream is 64 KiB
or longer and leaves that stream's tail no line; `--tail 0` shows no line),
each followed by `…` where lines were left out. Carriage returns split one
line of the spool, such as a progress bar's updates, into several lines
shown; the counts and line numbers are the spool's. In such a line a wake
shows the update it woke on, such as the message `tqdm.write` or tqdm's
logging redirect prints at the end of a bar's line, not the line's start.
When fewer lines are new than that number, all of them are shown. A
status is built only from the job's metadata, its spools, the previous wait's
record and the runtime clock, so the same inputs give the same bytes.

A wait reads at most 256 KiB of each stream per pass (see below). When the
bound or a wake comes before it has read everything new, the status says so on
a second reason line, such as
`behind: 1.1 MiB of new stdout not read yet; the next wait reads on from there`.
The counts, the lines shown and the record cover only what was read, so the
next wait reads on from that point and the unread output is never skipped. A
wake on a line (`ready` or `match`) does not stop reading there: the wait
reads everything new, so a backlog of such lines (a watcher's rebuilds, a
progress line that matches) costs one wait, and an error printed after them is
in the same status. The reason names the first line that woke it and, when
there were more, counts them and names the last, as in
`match: /epoch \d+ done/ at stdout line 1 (30 lines matched, the last at stdout line 30)`.
A line `--match` takes names the wake before a `ready` line does.

When the job ends, the wait prints `[ctx job:<id> finalized → run:<id>]` and
the run's digest, as `ctx job <id> --wait` always did.

### Exit codes

| Outcome | Exit | How to tell |
|---|---|---|
| The job ended and succeeded | `0` | Output starts `[ctx job:<id> finalized → run:…]` |
| The job ended and failed | `3` | The same header. The digest is the evidence |
| The job ended because its own `ctx run --timeout` stopped it | `124` | The same header |
| An early wake | `0` | Header says `woke: <rule>` |
| The slice or `--timeout` passed | `124` | Header says `waited Ns` |
| The job never started (a failed launch, such as a program not on `PATH`) | `3` | What a plain `ctx job <id>` prints: `[ctx job:<id> failed]` and the error |
| A bad flag: an invalid `--match` regex, `--stall` of 0 or less, an empty `--until`, or `--until` while the decider is off or in shadow mode | `2` | Message on stderr. Nothing was waited on |
| The job id does not resolve in this workspace | `2` | What a plain `ctx job <id>` prints on stderr: `unknown job …`. Nothing was waited on |

A finished job's codes are what `ctx job` has always returned (see
[CLI exit codes](CLI.md#exit-codes)). A 124 from the slice and a 124 from the
job's own timeout differ in the first line.

## The wake rules

The rules look only at output that is **new to this wait**. At the end of each
wait that did not end with the job, ctx writes `waitstate.json` in the job's
directory in the artifact store. The file records, for each stream, how far the
wait read and how many lines it reported. The next wait starts there, so output
a previous wait reported never wakes the next one, and unchanged output never
causes a decider request. An unterminated last line is not reported until its
line ends, with one exception: a line that looks like a prompt counts as
reported once a wait **woke** with it in its status, on a rule other than
`ready` or `match` (those name a line before it). A prompt that came too late
for a wait to wake on it (it must be quiet for 2 s), during a `--done-only`
wait, or after the line a `ready` or `match` wake woke on, therefore wakes the
next plain wait. The status of a plain
wait whose bound came first says so, as in `no completion or ready line in the
new output; the last line looks like a prompt, not quiet for 2s yet (the next
wait wakes on it once it is)`, instead of saying there was no prompt. The decider is sent an
unterminated last line only when it looks like a prompt, and never twice: any
other unfinished line may be half of a secret the patterns cannot see yet, so
it is sent once its line ends. The file is written atomically, and only by
waiters, under a lock on the job's directory. `meta.json` stays the
supervisor's. A malformed record, or one that claims more
bytes than the spool holds, reads as zero, so output is then reported again,
never skipped. Nothing about a wait enters a run manifest or a digest.

| Rule | Wakes when | Turned off by |
|---|---|---|
| `input` | The new, unterminated last line looks like a prompt (`[y/N]`, `(y/n)`, `[yes/no]`, `password…:`, `passphrase`, `continue?`, `press enter`/`return`, `any key`, or a question mark and a space at the end) and the output has been quiet for at least 2 s | `--done-only` |
| `ready` | A new complete line on stdout or stderr says a server or watcher is ready: `listening on`/`at`, `server (is) running`/`started`/`listening`, `ready in <n> ms`/`s`, `compiled successfully`, `watching for (file) changes`, `press ctrl+c to quit`/`stop`, any case. A line that also says not, no longer, stopped, fail, failed, failure, error(s), cannot, can't or unable is never a ready line | `--done-only` |
| `match` | `--match REGEX` (Python `re`, compiled before the wait starts) matches a new complete line | not given |
| `stall` | `--stall S` and nothing was written to stdout, stderr or their capture rings for S seconds of this wait. Silence from before the wait does not count | not given |
| `until` | `--until TEXT` and the decider answers yes to "has this condition been met" with P ≥ `threshold`. Needs `[decider] mode = "on"` | not given |
| `attention` | The decider, `on`, answers yes to the attention question with P ≥ `threshold` | `--done-only` |
| `finished` | The decider, `on`, answers yes to the finished question with P ≥ `threshold` | `--done-only` |

`--match`, `--until`, `--stall` and `--done-only` each imply `--wait`.
`--done-only` drops the rules nobody asked for (`input`, `ready`, and the
decider's own two questions). A rule you asked for still applies. With
`--done-only` and no other flag a wait behaves like the 1.8 wait, bounded by
the slice. Set `wait_slice_s = 0` to remove the bound as well.

The `ready` and `match` rules read a line's first 8,192 characters and, in a
longer line of carriage-return updates (a progress bar that has run for a
while), its last update too, which is where `tqdm.write` or tqdm's logging
redirect puts a message.

Completion is checked every 40 ms. New bytes are read at most every 0.5 s, and
at most 256 KiB per stream per read. The rest is read on the next pass. Before a
wake or the bound is reported, completion is checked once more, and a job that
ended in that moment returns its digest. Past the capture cap
([`[store] max_capture_bytes`](CONFIGURATION.md#store-the-artifact-store)), the
rules see only the stored head of a stream, and the status says so. The
`stall` rule still counts growth of the tail ring.

### The bound

| Flag or setting | Bound |
|---|---|
| none | `[jobs] wait_slice_s`, 240 s by default |
| `--timeout T` | T seconds instead of the slice. T ≤ 0 takes one look and returns. `inf` is no bound |
| `wait_slice_s = 0` and no `--timeout` | none. Early wakes still apply; add `--done-only` for the unbounded wait of 1.8 |

`CTX_JOB_WAIT_SLICE_S` overrides `ctx.toml`. A value of 0 or less means no slice.
Any other value, a fraction of a second included, is clamped to 30–3540 s, and
a value that is not a finite number is ignored ([Configuration](CONFIGURATION.md#jobs-how-long-one-wait-blocks)).
These settings only change how long a local wait blocks. Nothing leaves the
machine because of them.

A decider request never outlasts the bound: its timeout is `timeout_ms` or the
time left before the bound, whichever is shorter, and no request starts with
less than 100 ms left. A wait can therefore pass its bound only by the time it
takes to check completion once more and, for a job that ended at the last
moment, to finalize it.

## The decider

The decider is a hosted yes/no, choice and score model behind Google's
Decisions API. Two things use it: a job wait, to judge new output, and
`ctx decide`, to answer one question about a log or file
([CLI](CLI.md#ask-a-decision-model-ctx-decide)). It is **off** by default.
With `off`, nothing is sent and the network client is never imported.

| Mode | A job wait | `ctx decide` |
|---|---|---|
| `off` (default) | Local rules only. `--until` exits 2 | Exits 2 and names the file that turns it on |
| `shadow` | Asks, records the answer in `.ctx-session-reads/decider.jsonl` with `acted: false`, and never wakes on it. `--until` exits 2 | Exits 2: shadow mode records but never answers |
| `on` | Wakes when an answer reaches `threshold` | Answers |

**Who can turn it on.** Only `[decider]` in `.config/ctx/config.toml` under
the account's home directory, as the OS account database reports it, can turn
the decider on or point it somewhere. The same trust rules as the
[evidence-map picker](CONFIGURATION.md#picker-who-chooses-which-messages-are-expanded)
apply: the file must belong to you and must not be writable by group or
others, and `$HOME` and `$XDG_CONFIG_HOME` are not consulted. A workspace
`ctx.toml` or an environment variable may only turn it off, lower `on` to
`shadow`, lower `timeout_ms` and `max_input_bytes`, or raise `min_interval_s`.
Anything else there is ignored and noted once in
`.ctx-session-reads/guard-failures.jsonl`. `ctx doctor` prints a `decider`
row with the effective mode, where it came from, and every setting it ignored.
See [Configuration](CONFIGURATION.md#decider-a-hosted-yesno-choice-and-score-judge)
for the keys.

### What a job wait asks

At most once per `min_interval_s` (15 s by default), and only when the job's
output grew since the decider was last asked, a wait sends **one request with
up to three yes/no questions**:

- `finished`: "Has the process finished the work it was started for, or
  reached a steady ready state (a server listening, a watcher idle after its
  first build), so the engineer can continue now?"
- `attention`: "Does the new output show something the engineer must act on
  now: a failure that ends or ruins the run, a prompt waiting for input, or a
  process that looks stuck?"
- `until`, only with `--until TEXT`: "Has this condition been met:
  `<untrusted_condition>TEXT</untrusted_condition>`?"

With `--done-only`, only `until` is asked. If more than one answer reaches the
threshold, the wake reason is chosen in the order `until`, then `attention`,
then `finished`. The interval is counted across the waits on one job, and no
request is made at the bound. The time of a request is recorded in
`waitstate.json` before it is sent, so the interval also holds after a wait
that was interrupted and between two waits on one job at once.

**What is sent.** The request body is the documented shape and nothing else:
`model`, `input` and `questions`. There is no `system_instruction`. The key goes
only in the `x-goog-api-key` header. The `input` is laid out so that the stable
part comes first:

1. a fixed role sentence and a notice that tagged text is untrusted data;
2. the framing: the job's command (its first 200 characters, redacted, inside
   `<untrusted_command>`), then its runtime and how long it has been quiet;
3. the output no earlier wait on the job could have sent, inside
   `<untrusted_output>`. stdout comes first, then stderr after a `[stderr]`
   label. An unterminated last line is included only when it looks like a
   prompt. Only the last `max_input_bytes` bytes are sent (6000 by default),
   because a log's conclusion is at its end.

Every text the decider sends, including the framing, the question texts and
choice or level descriptions, passes all of ctx's secret patterns. That holds
whatever the workspace's `[redaction]` section says, because a workspace may
narrow what the agent is shown but not what leaves the machine. The patterns
judge the sent output together with up to 66,560 characters before it: the
65,536 a long-token scan reaches back (more than a private key's 16 KiB
lookbehind) plus 1,024 characters of pattern context. That text is read for
redaction only and is never sent. So a secret that straddles the cut, or a
private key whose `BEGIN` line an earlier wait already read, is masked whole
rather than half sent. `ctx decide` reads the same amount before its input,
and the lines a wait status shows are redacted the same way. Question keys and
`--choice` ids are sent as given, because the answers are keyed by them, so
one that a secret pattern matches is refused as a bad question rather than
sent. `ctx decide --file` refuses a path the guard treats as secret-bearing
(such as `.env`, `*.pem`, `credentials.json` or `secrets.*`) or as ctx's own
state, whatever `.ctxignore` says.

**What is kept.** Each call appends one line to
`.ctx-session-reads/decider.jsonl` (schema `ctx.decider/v1`). The line holds the
operation, the mode, the model, the sha256 of the input, the number of
questions, the parsed answers, tokens when reported, latency, whether the memo
answered, whether the caller acts on it, and the failure category. It never
holds the input text or the key. A memo, `.ctx-session-reads/decider-memo.jsonl`,
maps the sha256 of the canonical request (the model, the input, the
questions and the endpoint it goes to) to its answers for 6 hours, so an
identical request to the same endpoint is answered without a call. The Decisions API has no
server-side context caching: per Google's documentation, repeated input is
billed in full. The memo and sending only new output are therefore the cache
levers here. The memo is rewritten to its newest 256 live entries once it
passes 512 lines. Memo answers are checked against the question as strictly as
a fresh response, and a malformed entry counts as a miss.

**When it fails.** On a timeout, an HTTP or transport error, a missing key, a
question that does not validate, or a malformed answer (one that lacks its
question's `type` tag counts as malformed), ctx records the failure
category once in `guard-failures.jsonl` (stage `decider`, never the key or the
payload). A wait then stops asking for the rest of that wait, and its output is
byte for byte what a wait with the decider off prints, but for one line when
the wait was given `--until`, since that condition then went unjudged:
`until: not judged: the decider failed (<category>); --match REGEX wakes on a
line without it`. `ctx decide` exits 2 and names the category.

### gemini-decision-2

These facts come from Google's AI Studio reference for the Decisions API and
its launch post, as read on 2026-12-18 for this release. No live request was
made from this environment, so treat them as Google's statements, not
measurements.

- Endpoint `POST https://generativelanguage.googleapis.com/v1beta/decisions`.
  The body takes `model` (`gemini-decision-2` or `gemini-decision-1`), `input`
  (a non-empty string) and `questions` (1–1000, keyed `[A-Za-z0-9_-]{1,64}`).
  The model never sees the keys.
- Three question types. `noul` is yes/no, with optional
  `true_description`/`false_description`. `choice` takes 2–255 options. `score`
  takes 2–255 levels, lowest first, and Google recommends 2–10.
- Answers. `noul` returns P(yes). In v2 its range is 0–1, where v1's was
  0.01–0.99. `choice` returns the chosen id and a probability per option.
  `score` returns the probability-weighted mean level index, a probability per
  level, and a confidence that v2 makes spread-aware.
- **Google says thresholds must be recalibrated per question type when moving
  from v1 to v2.** In 1.9.0 the default model of both the decider and the
  [picker](CONFIGURATION.md#picker-who-chooses-which-messages-are-expanded)
  is `gemini-decision-2`, and a home file that pins `model` keeps its own. The
  decider's default `threshold` (0.8) and the picker's (0.5) have **not** been
  calibrated against the live v2 model. Measure before you rely on either.
- Price $0.10 per million input tokens, $0 for output. No context caching, and
  no batch, flex or priority tiers. Google states 120–170 ms latency. Rate
  limits are not on Google's page.
- A blocked input returns HTTP 400 with `{"error": {"code": "safety"}}`. ctx
  records it as `http 400`.

### What it costs

The figures below are estimates from the defaults, not a billing record. A
job wait makes at most one request every 15 s, never at the bound, and only
on new output. A 240 s slice therefore makes **at most 16 requests**. The
largest request the defaults allow is about 7.8 KB of JSON: about 6.6 KB of
`input` (6000 bytes of output plus the framing) and about 1 KB of questions. At
the 3 to 4 bytes per token typical of English and log text, that is roughly
2,000 to 2,600 input tokens, so a slice costs at most about 42,000 input
tokens, or about $0.004 at the stated price. An hour of continuous new output
costs at most 240 requests, about $0.06. Text that tokenizes worse costs
proportionally more. A wait on a quiet job, or with the decider off, costs
nothing. `ctx decide` is one request per question, or none when the memo
answers.

## What the hook steers

The guard hook (PreToolUse) points agents at the wait. Everything below is
switched off by `[jobs] wait_slice_s = 0`, by `[guard] steering = "deny"`, and
for any call with `run_in_background: true` (such a call still counts in the
poll rule below: it ends a run of status polls, and a wait resets its job's
count). It never applies where the host
cannot take a rewrite of the call. Codex withholds rewrites, so nothing below
changes on Codex. Only Claude Code's `Bash` tool has a timeout field ctx
knows: there the field is set in milliseconds (Claude Code's default is
120000 and its maximum 600000), and it is only ever **raised**. Other hosts
get the command changes and no field, and a call there that set a timeout of
its own is left as typed, since ctx cannot raise it and a wait or a window
could outlast it (it still counts as a look at, or a wait on, its job). On Claude Code one call can hold at most 570 s (600 s minus a
30 s margin), so a longer slice is held to that there.

| What the agent typed | What the host gets |
|---|---|
| `sleep N; ctx job <id>` or `sleep N && ctx job <id>`, optionally with `--tail K` | `ctx job <id> --wait`, plus on Claude Code a timeout of (slice + 30) s |
| The second plain `ctx job <id>` (no `--wait`, `--kill` or `--announce`; `--tail` allowed) for the same job in a row in one session: no shell command other than a `ctx job` call ran between the two in that session, one run in the background included (a look at another job does not break the run) | The same. The first look stays a look. The count is per session and job, is kept in `.ctx-session-reads/job-polls.json` (at most 64 entries), and any wait on the job, or any shell command that is not a `ctx job` call, resets it. An id and any prefix of it count as one job, so `ctx job 6ad7c7` then `ctx job 6ad7c74d725b` is a second look |
| `ctx job <id> --wait` (or `--match`, `--until`, `--stall`, `--done-only`) | Unchanged command. On Claude Code the timeout is raised to (bound + 30) s |
| `ctx job <id> --wait --timeout T` with T over the slice | `--timeout` lowered to the slice, with a note to call again to keep waiting |
| `ctx run … -- <long-runner>` with no `--bg`, `--bg-after` or `--json` | `--bg-after P` inserted, plus on Claude Code a raised timeout |
| `ctx run --bg-after T …` with T over P | T lowered to P |
| A long-runner the guard already rewrites to `ctx run --passthrough --shell -- '<cmd>'` | `ctx run --bg-after P --passthrough --shell -- '<cmd>'`, plus on Claude Code a raised timeout |

P, the backgrounding window, is the slice. On Claude Code it is also held to
570 s. When the call set its own `timeout`, P is 15 s under that timeout and
the call's timeout is left alone, so the host cannot stop the call before ctx
backgrounds it. A timeout under 20 s leaves no window of at least 5 s, so such
a call is not backgrounded: a long-runner keeps the plain capture and a typed
`ctx run` is left as typed. If the call's timeout already covers the wait, no
field is set.

**Where the long-runner rewrite applies.** Only where the guard already
rewrites shell commands: Antigravity by default, and Claude Code only with
`[guard] steering = "rewrite"`. Under Claude Code's default `steering =
"auto"` a shell command reaches the host as typed
([steering](CONFIGURATION.md#steering-what-happens-to-a-shell-command)), so a
long `pytest` there is not backgrounded. The re-aimed `ctx job` and `ctx run`
calls in the other rows do apply under the default. The host's rules judge
the plain `ctx` command it receives, with no decision from ctx. The hook
checks the rules it can see against both forms. The original goes to the host
as typed where a rule would deny or ask about the original or about the
re-aimed call (on Claude Code its parameters too, so a `Bash(timeout:…)` rule
that matches only the raised timeout counts, also where that timeout is the
only change), and on Claude Code also where an allow rule covers the
original but not the re-aimed command (a `Bash(ctx run -- npm test:*)` rule
keeps `ctx run -- npm test` as typed, so it is not turned into a question).
On Claude Code those allow rules include the ones given on the command line
with `--allowedTools` (in `-p` mode the host runs only what an allow rule
covers); they keep an original as typed but never prove a rewrite allowed. On
Antigravity a re-aimed call that the user's rules would not plainly allow, or
whose original an allow rule covers without covering the re-aimed command,
goes to the host as typed, for the host's own rules to judge, instead of
becoming a question; the coverage ledger records it as allowed. A global
`command(*)`, or a literal rule such as `command(ctx)` or `command(ctx job)`,
that allows a plain `ctx job <id>` covers `ctx job <id> --wait` too (ctx's own
`--wait`, `--timeout N` and `--bg-after N` run nothing), so the steer is kept
there; a `command(regex:…)` rule with one token per word of the look does not
match the longer line, so it is not. These calls
remain allowed: a command already routed through ctx is not refused
(A-HOOK-4).

The long-runners are: `pytest`, `py.test`, `python -m pytest`, `tox`, `nox`,
`make`, `ninja`, `cmake --build`, `cargo build|test|run|bench|check|clippy|nextest`,
`go build|test`, `npm|pnpm|yarn|bun install|ci|test|build|run`,
`npx|pnpx|bunx jest|vitest|playwright|tsc`, `jest`, `vitest`, `mvn`, `gradle`,
`./gradlew`, `bazel`, `bazelisk`, `docker build`, `docker compose up|build`,
`pip install`, `uv sync|pip install`, `uv run <a long-runner>`, `poetry install`,
`terraform plan|apply`, `dotnet build|test`, `swift build|test`, `xcodebuild`,
`sbt`, `mix test`, `rspec`, `bundle exec <a long-runner>`, `phpunit` and
`ctest`. The hook looks through wrappers such as `env`, `time` and `nice`, and
checks each `&&`, `;` or `|` part. It does not look inside `sh -c '…'`. A
short command is never backgrounded, because a supervisor costs a Python
start. Nor is a call that only prints help, a version, a listing or a dry run:
`-h`, `--help`, `--version` or `--dry-run` anywhere before a `--` (but
`npm|pnpm|yarn|bun` with any subcommand other than `install` or `ci` runs its
script whatever `--dry-run` says, so `npm test --dry-run` is a long-runner, and
yarn 1 ignores `--dry-run`, so `yarn install --dry-run` is one too), per program
flags such as `make -n`, `ninja -t`, `go test -list`, `pytest --co`, `pytest
--fixtures`, `jest --listTests`, `tox -l`, `nox -l`, `ctest -N`, `phpunit
--list-tests` and `xcodebuild -list`, and listing subcommands such as `bazel
version|info|help`, `gradle tasks|help|projects|properties`, `make help` and
`mvn help:…`. `npm run` (or `pnpm`,
`yarn`, `bun`) with no script name only lists the scripts, and `npx`, `pnpx`
and `bunx` count only when the tool they run is a long-runner.

**Left alone in this release:** `while`, `until` and `for` loops, `watch -n`, a
`sleep` that is not followed by exactly one `ctx job <id>`, `sleep $N`, `||`
and `|` joins, two polls in one command, `ctx job <id> --kill`, unknown flags,
and abbreviated flags such as `--wai`. Each steer carries a one-line reason
of at most 240 characters. On Claude Code the reason for a re-aimed command
(one that names the command to use instead) also reaches the model as
context.

## `ctx run --bg-after T --passthrough`

This is the form the hook produces. When the job ends inside the window, ctx
now prints exactly what a foreground `ctx run --passthrough` prints for the
same command, with the same bytes and the same exit status. Before 1.9.0 it
printed the digest receipt and exited 3 on any failure. A job that ends this
way is finalized under the run address that was printed: `ctx jobs` lists it
with that address, and `ctx job <id>` shows what was printed rather than a
second, different digest. If the job was lost or its capture is incomplete,
the digest and its notice are printed, with the exit status a passthrough run
gives. Without `--passthrough` (a `ctx run … -- <long-runner>` the hook gave
`--bg-after`), a job that ends inside the window likewise prints what the same
foreground `ctx run` prints: the digest with its delivery plan, densified as
in the foreground when the same failing command runs again.

The job runs in the environment a foreground `ctx run` gives the command. The
supervisor's own `PYTHONPATH` (which lets it import ctx) is not passed on. In
a workspace that is not a git repository, git in the command stops at the
workspace, as in the foreground, instead of finding an enclosing repository.
A program that is not on `PATH` prints `ctx run: command not found: <name>`
and exits 127, as in the foreground. Before, a `--bg-after` launch exited 1.

A job printed inline is never announced on the relay. A job whose handle was
printed (`--bg`, or `--bg-after` once its window passed) is announced when it
ends, and so is one whose `ctx run --bg-after` was stopped inside its window
(its host's call timed out), since nothing printed it at all: the supervisor
sees that the launcher is gone. With the native client the resident daemon
runs the `ctx run`, and the launcher is the `ctx-client` process (the daemon
reads its pid from the socket, on Linux): when that client is gone, the daemon
does not mark as delivered a result it can no longer print, and the job is
announced the same way. A job is announced once, however many
announcers start, and `ctx job <id> --announce` after that says `already
announced, nothing queued`.

A backgrounded job keeps the `--timeout` of the `ctx run` that started it (600 s
by default), so a job that needs longer than ten minutes needs a larger
`--timeout` on that line. The wait slice bounds one wait, not the job.

## Files

| File | Where | Holds |
|---|---|---|
| `waitstate.json` (`ctx.job-wait/v1`) | the job's directory in the artifact store | per stream, the offset, line count, size and lines shown at the end of the last wait, how far the decider may have been sent, and where a prompt a wake reported ends; and when the decider was last asked, written before the request |
| `backgrounded`, `delivered`, `announced` | the job's directory in the artifact store | empty markers: the job's handle was printed; its result was printed inline to a launcher that was still there, so it is never announced; the job was announced on the relay (created exclusively, so only one announcer publishes) |
| `decider.jsonl` (`ctx.decider/v1`) | `.ctx-session-reads/` | one line per decider call: hashes, answers, timings, never text or the key |
| `decider-memo.jsonl` | `.ctx-session-reads/` | request hash → answers, 6 hours, at most 512 lines |
| `job-polls.json` (`ctx.job-polls/v1`) | `.ctx-session-reads/` | plain status polls per session and job id, at most 64 entries, no command text |
| `guard-failures.jsonl` | `.ctx-session-reads/` | one record per distinct decider failure or ignored decider setting |

## Status

Shipped in 1.9.0. The evidence is hermetic. The waits are real
`ctx run --bg` jobs of small Python scripts. The decider and `ctx decide` run
against a loopback fake Decisions endpoint that records each request. The hook
tests drive its entry point with Claude Code, Antigravity, OpenCode, Hermes and
oh-my-pi payloads. The tests are
`tests/test_job_wait.py`, `tests/test_decider.py`,
`tests/test_hook_wait_steering.py` and `tests/test_wait_decider_fallback.py`,
and [spec/ACCEPTANCE.md](../spec/ACCEPTANCE.md) maps them to A-WAIT-1,
A-WAIT-2, A-DEC-1, A-DEC-2 and A-HOOK-7.

Not done:
- No request was sent to the live `gemini-decision-2` model from this
  environment. The thresholds are not calibrated against it.
- No live Claude Code session has confirmed that a raised `timeout` in
  `updatedInput`, sent without a permission decision, is honoured.
- No cache-hit rate has been measured with the slice in place.
- `while`, `until` and `watch` poll loops are not steered.
- Hosts other than Claude Code get no timeout-field change. A call there that
  sets no timeout of its own is still steered, and that host's default call
  timeout could stop it before a wait or window ends.
- On Claude Code a steer that would only raise the `timeout` is withheld where
  a visible rule would ask about or deny the original call (an ask rule on
  `Bash(ctx job:*)`, `Bash(ctx run:*)` or `Bash`, or a `--match /api/health`
  that `blockReadsOutsideWorkingDirectories` reads as a path outside the
  project), so the call keeps the host's default 120 s timeout, and a wait or
  `--bg-after` window longer than that is stopped by the host with no status
  (a stopped wait does not move its record, so no line is lost).
- In a spool line of carriage-return updates (a progress bar's line), a
  `ready` or `match` wake shows the update it woke on with no `…` for the
  updates of that line it leaves out after it, and shows that update twice
  when the tail starts earlier in the same line (`--tail 40` on a tqdm bar's
  line).
- A wake whose rule matches only across a carriage return (a `--match` regex
  that spans two updates of a progress line) shows the whole spool line it
  woke on with the raw `\r` characters, clipped at 160 characters.
- Past a line's first 8,192 characters only its last carriage-return update is
  read, so a `--match` or ready text in an update in the middle of a longer
  progress line does not wake a wait; the job's digest still has it. A line longer
  than 256 KiB is read in slices: the start of each slice is read, and its last
  update only once its line has ended, so a message that a slice boundary cuts
  in two does not wake a wait.
- Where the daemon cannot read its client's pid (any system without
  `SO_PEERCRED`, macOS included), a `ctx-client run --bg-after` stopped inside
  its window is still not announced: the daemon is recorded as the launcher.
- There is no MCP operation for `ctx decide`.
- `npm install --dry-run` and `npm ci --dry-run` are read as dry runs and not
  backgrounded, though npm still runs the project's own install scripts.
- The decider memo lives in the workspace's `.ctx-session-reads/`. Its answers
  are shape-checked when read, but a memo file planted in a repository could
  still supply the answer for an input it can predict.
