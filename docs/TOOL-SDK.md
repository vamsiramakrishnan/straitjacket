# Embed Straitjacket at the tool boundary

Use `ctx.sdk.ToolSession` when your harness owns its Python tools. Use
`ctx run --json` when the harness lives in another interpreter or language.
Both return command termination explicitly and keep complete captured streams
addressable. Neither requires a provider SDK or calls a model.

## Capture, then retrieve

```python
import asyncio
from ctx.sdk import ToolSession

async def investigate():
    session = ToolSession(".", timeout=600, max_tokens=1200)
    result = await session.run(["pytest", "-q"])
    print(result.to_json())
    if result.command_exit_code != 0:
        failures = await session.search(result.ref, "FAILED|AssertionError")
        print(failures)
    await session.export("task-evidence.tar")

asyncio.run(investigate())
```

`run` accepts argv or an explicit Bash command string. Prefer argv for a single
executable. `working_directory` is confined to the session workspace, including
symlinks. This embedding boundary always keeps one root, even if the CLI policy
permits outside reads. `timeout_seconds` must be finite, positive and no greater than the
session timeout. Without durable execution this caps each command. With
`durable=True`, commands, reads, plan leaves and repair checks share the existing
`TaskRuntime` allowance; see [Durable sessions](#durable-sessions).

The caller controls authentication, tool registration and permission decisions.
Commands retain the caller's OS authority. Directory confinement does not sandbox
an executable. This API adds no command-execution operation to the bounded MCP
server.

## Read the termination fields

| Field | Meaning |
|---|---|
| `command_exit_code` | Child's exit code; null when it died by signal |
| `signal` | Signal name, including the signal used during timeout/cancellation |
| `timed_out` | Capture deadline expired |
| `cancelled` | Caller requested cancellation while the command was running |
| `output_limited` | Durable capture reached its byte cap, when true |
| `ref` | Full `run:` address, suitable for retrieval or capsule export |
| `delivery` | `inline` for complete small text, otherwise `digest` |
| `stdout`, `stderr` | Separate sanitized text streams in inline mode |
| `digest` | Bounded profile output in digest mode |
| `redactions` | Named redaction rules applied to inline text, when present |

The Python `native_exit_code` property maps signal termination to `128 + signal`
and timeout to `124`. It is distinct from `command_exit_code`. Launch failures
raise `ExecutionError`; an executable that never started has no command exit code.
Invalid requests raise before launch.

A subprocess integration receives the same successful-result schema:

```bash
ctx run --json -- pytest -q
```

Exactly one JSON object is printed for a captured command. CLI process status
remains `0` for child success, `3` for child failure/signal and `124` for timeout.
A missing executable returns `127` with `error: launch_failed`, a null reference
and null command status. `--json` rejects `--bg`, `--bg-after` and `--passthrough`
before execution. Argument/workspace errors retain the normal CLI error path.
The wire schema is [command-result-v1.schema.json](../spec/schemas/command-result-v1.schema.json).

## Choose delivery without losing evidence

`delivery="auto"` inlines only complete text streams inside the configured
byte and line limits **and** the result budget after JSON serialization and
sanitization. Empty output remains a complete result. No newline is appended to
either captured stream. ANSI/control stripping and redaction apply to the view;
raw stored bytes remain unchanged. Binary streams, timeout/cancellation and large
or expensive-to-escape output use existing profile digests and delivery policy.
`delivery="digest"` forces that path.

Digest content uses the shared resolver, failure budget, engagement filter and
bounded backstop. The JSON result is also checked after escaping. Its wire cap is four times the
result-token budget in bytes, with a 512-byte floor for status and a retrievable
omission notice. Budgets
are estimated bytes-to-token limits, not a provider tokenizer guarantee. Wrapping
small commands still adds capture and schema overhead; measure total task behavior
before choosing to wrap every tool.

## Compose retrieval

```python
text = await session.get(result.ref + "#stderr", start_line=20, end_line=50)
hits = await session.search(result.ref, "warning:", context=3, fixed=True)
view = await session.query("refs Foo | group file | top 3 | get --context 5")
```

`retrieve(op, ref=..., selector=..., patterns=..., options=...)` exposes the typed
observe operations used by MCP. It cannot run commands, edit files, send messages
or change the workspace. `query` uses the existing finite query grammar; a quoted
pattern remains one pattern. `fails last` with no captured test run returns the
command to run instead of running it: only the CLI's `ctx q` runs the suite
itself, because that runs the repository's own `conftest.py` and tests. Large
reads and searches declare omissions and continuations. Each worker owns its
SQLite connection; concurrent calls never mutate process-wide cwd, environment
or another call's budgets. Use `env={...}` for child-only environment overlays.
Values are not recorded in manifests or telemetry.

## Save an Agent SDK session

`record_messages` saves the messages of a Claude Agent SDK session, so a later
session can search it instead of being told it again:

```python
messages = [m async for m in claude_agent_sdk.query(prompt=task)]
record = await session.record_messages(messages, label=task)
record.ref            # run:<id>, a transcript: get, search and stats read it
record.messages_ref   # blob:<id>, every message as one JSON object a line
await session.search("runs:", "semicolon")   # this session and every saved run
```

It takes the SDK's message objects or their stream-json form, and imports no
SDK. `ctx agent` does this by itself.

## Cancel and move evidence

Cancelling the coroutine signals capture, kills its owned process group and
waits for cleanup before propagating `asyncio.CancelledError`. Partial streams
are published when capture started; their handle remains in `session.handles`.
Repeated caller cancellation cannot detach that cleanup worker. Processes that
intentionally escape the group with `setsid()` remain outside this guarantee.
Retrieval workers finish their existing bounded operation before cancellation
propagates; they do not have the command transport's interruption points.

`session.export(path)` uses the existing capsule closure over observed immutable
handles. Import it with `ctx capsule import`. The capsule contains raw evidence
and invocation metadata; treat it as captured logs. Mutable repository paths
become portable only when a retrieval has actually snapshotted their content.
Non-durable session handles are in memory; export them before discarding the session.
Artifact retention follows normal store policy.

## Measure delivered bytes and preserve provider uncertainty

`audit/tool-calls.jsonl` records operation, producer, elapsed time, actual
serialized delivery bytes, captured bytes for runs, typed termination and
expansion. It records no commands, patterns, output or environment values.
Existing `ctx gain` telemetry receives the actual command envelope size, once,
instead of crediting a digest that was never delivered. Bytes are not provider
usage or billed spend.

`ctx.tooltelemetry.usage_record` preserves SDK prompt, cache, candidate, thinking
and total counters. Input semantics are `unknown` by default. Set `includes_cache`
or `excludes_cache` only when the provider path establishes that relationship.
Missing counters remain null; invalid or contradictory counters are declared.
No price card or billing assumption is inferred.

## Compact model delivery

`await session.run_model(argv)` returns a compact text view with a canonical
run address, explicit termination and separate stdout/stderr labels. It records
the bytes of that view. `await session.run(argv)` still returns `CommandResult`;
`to_json()` retains the machine schema and `to_model()` renders its compact view.
Rendering a returned object yourself does not retroactively change telemetry.
Both views are sanitized and budgeted. Any further body cut declares omitted
bytes and a continuation. The model view has the same 512-byte metadata floor
as the JSON view. Complete captured streams remain available at the run address.

## Run a Python script

```python
result = await session.eval("print(len(ws.files('**/*.py')))")
view = await session.eval_model(script, timeout_seconds=120)
```

`eval` and `eval_model` mirror `run` and `run_model`: the same `CommandResult`,
termination fields, delivery, working-directory confinement, cancellation,
durable operation keys and telemetry. A large output becomes a digest whose
`run:` address `get` and `search` read. The script runs in a fresh
`python -I` process (`sys.executable`), fed on stdin and stored as a blob. The
manifest records `python3 -I -` and an `eval` section with `script`
(`sha256:` of the script blob), `lines` and `files` (`sha256:` of the list of
files the script could see), as `ctx py` records its scripts. No host path
reaches the manifest or the digest. Telemetry and `metrics` count an eval as a
call, not a retrieval.

The script finds `ws` in its globals:

| Call | Returns |
|---|---|
| `ws.files(glob="**/*")` | Sorted repository-relative paths that match `glob` |
| `ws.read(path, start=1, end=None)` | Lines `start..end` of one file, as a string |
| `ws.search(pattern, path="", glob=None)` | `[{"path", "line", "text"}]`, one per line the regex matches; `glob` filters the paths below `path` |
| `ws.skipped` | `[{"path", "reason"}]`: the files `ws.search` skipped so far, by path |

The file set is computed in the calling process with ctx's rules: the corpus
files (`.gitignore` in a git workspace, `.ctxignore`, the built-in deny list),
without credential files and without `.ctx-session-reads/` or `.agdata/`. The
child never imports ctx; it receives the list in a temporary file outside the
workspace, which is deleted after the run. `ws.read` and `ws.search` refuse a
path outside that set with a `PermissionError`, also one no file can have (a
NUL byte, or a surrogate that escapes no byte, such as `\ud800`, in a part that
a later `..` does not cancel: `ws` reads `.` and `..` lexically, so
`src/\x00/../a.py` is `src/a.py`); a surrogate escape that names a non-UTF-8
file (`caf\udce9.py`) reads it, as below. A path
is repository-relative, or absolute inside the workspace (`os.getcwd()` is the
root, so `ws.search(p, os.getcwd())` searches every file). The root may be
spelled as `os.getcwd()` gives it, as the session was opened, or through a
symlink to it, with `repo:` before it, extra leading slashes (`//` reads as
`/`, as the OS reads it), `.` or `x/..` on the way; an error quotes the root as
`<ws>` in each of those spellings, never the host path. It also quotes as
`<ws>` any of those spellings where the parts before it lead to `/`, by `..`
parts that climb there or through a symlink to `/` (`../..<ws>/x`, whether
the root follows as `os.getcwd()` gives it, through a symlink, or with `.`,
`//` or `x/..` inside it), or after a repeated `repo:` tag
(`repo:repo:<ws>/x`). The parts are read as `ws` reads an absolute path:
lexically, so `..` undoes the name before it even where that name is a
symlink, and a climb after the root counts from the root as it was spelled
(`/proc/self/cwd/../../../<root>/x` is `<root>/x` to `ws`, and is quoted
`<ws>/../../..<ws>/x`). Anywhere else the root's spelling names another path
and is quoted as given: with the root at `/srv`, `srv/x.py`, `lib/srvutil.py`,
`../srvdata` and `/srv-old` are quoted as typed, and `/srv/srv/x.py` as
`<ws>/srv/x.py`; so is a path that only the OS would resolve to the root
(`/a/S/../srv/x.py`, with `/a/S` a symlink to `/opt`, a sibling of the root,
is outside the workspace to `ws`, which reads it as `/a/srv/x.py`). Three
limits, all `ws`'s own and the same on every platform, bound what one path
can cost. Two take their numbers from Linux: a path longer than 4095 bytes
(Linux's PATH_MAX, 4096, counts the terminating NUL) is refused, and so is an
absolute path whose reading follows more than 40 symbolic links (Linux's ELOOP
count; a link that a later `..` cancels still counts), as in
`ws.read(<a path of 5000 bytes>): longer than 4095 bytes, ws's limit (Linux's PATH_MAX)`.
The third: `ws` looks each name up by its whole resolved path, one
lookup per part, so a symbolic link into a very deep directory, followed again
and again, costs that depth for every name below it; an absolute path whose
reading would take more than 262,144 lookups is refused when it gets there
(`… takes more than 262144 name lookups to resolve, ws's limit`). Such a
refusal, and any other whose quote would cross the second or third limit,
quotes the path by its length only, never its text; within them a path is
read and quoted in one pass over its parts. On POSIX
a backslash is part of a file name, not a separator, so every name
`ws.files()` lists can be read. A traceback shows only
the script's own `<stdin>` frames, and quotes the source line the compiler
numbered. A file name that is not UTF-8 (`caf\xe9.py` on disk) is listed the
way `os.walk` returns it, with surrogate escapes (`'caf\udce9.py'`), and that
string reads the file; the stored file list keeps the bytes on disk. That
holds where ctx walks the tree itself (no git, no `fd`). The `fd` listing names
the file with a replacement character, so `ws.search` declares it unreadable,
and the git listing drops it; `search` and `corpus` read the same listings.

`ws.read` and `ws.search` number lines as `get`, `search` and `grep -n` do:
only a newline ends a line, and one trailing carriage return is dropped from
each. A form feed, `\x1c`, U+2028 or a lone carriage return inside a line does
not start a new one, so a `line` from `ws.search` is the line `get` returns.

`ws` opens a file non-blocking and reads it only if it is a regular file, so a
FIFO or a device in the tree cannot stall a script; the file list leaves such
files out, and a file that becomes one during the run is refused. An `OSError`
from `ws.read` names the repository-relative path, never the host path.
`ws.search` decodes a file as `ws.read` does (UTF-8, undecodable bytes
replaced), so it finds what `search` finds in a legacy-encoded file. A binary
file (a NUL byte in its first 8 KiB, the test `search` uses) or a file that
cannot be read is skipped, never silently: it is listed in `ws.skipped` with
its reason (`binary`, `not a regular file`, `unreadable: <error>`), and when
the script ends one stderr line gives the count and the first five paths, for
example `ws.search skipped 1 file (1 binary): blob.bin; ws.skipped lists each
with its reason`. That line and the traceback go to the stderr the child
started with, so a script that replaces `sys.stderr` (to silence warnings, say)
does not hide them.

A glob is read in ctx's one dialect (`ctx.pathglob`), as `ctx search --glob`
and `corpus --glob` read it: `*` and `?` stay within one directory, `**`
crosses directories, and a pattern without `/` matches a file name at any
depth, so `ws.files("*.py")` lists every Python file. The child runs that
module's source, which is stdlib only, in a private namespace.

The child's environment drops every variable whose name looks like a
credential, by ctx's existing rule (`*API_KEY*`, `*TOKEN*`, `*SECRET*`,
`*PASSWORD*`, `*CREDENTIAL*`, `*_KEY` and the like). Values are never read for
anything else or logged. The session's `env` overlay is applied afterwards, so
a variable passed on purpose is kept. `run` is unchanged and still passes the
caller's environment.

The scrub keeps a script from printing a key by accident; it is not a security
boundary. The child runs as the caller's user, so it can read the caller's own
environment (on Linux, `/proc/<parent pid>/environ`). In the ctx-agy worker,
`--approve-commands` also approves `run_command`, whose commands get the full
environment. The script has the caller's OS authority, as a command does: `ws`
confines what the script reads through it, not what `open` reaches.

## Navigate and compose

```python
small = await session.navigate("src/config.py")
outline = await session.navigate("src/large.py", mode="outline")
body = await session.navigate("src/large.py", symbol="Parser.parse")
span = await session.navigate("src/large.py", start_line=40, end_line=60)
```

Auto mode reads a file of at most 200 lines directly; larger files get the
existing cached skeleton, with parser disclosure and symbol coordinates.
An explicit range or symbol requests its body directly. Ambiguous or absent
symbols refuse with a navigation hint. Snapshot capture is bounded to 4 MiB;
larger/binary artifacts remain available through ordinary retrieval selectors.
Snapshots keep old evidence stable after edits. Navigation introduces no initial
context pack and no prerequisite outline for a requested range.

`session.query(pipeline)` composes the existing finite query algebra in one
bounded response. `session.investigate(plan)` runs an observe-only `ctx.plan/v1`
plan through the existing executor. Its leaf operations share a durable root's
step allowance. Execute-class plan operators remain rejected on this surface.
Query/plan limits, aggregate budgets and addressed omissions still apply.

## Durable sessions

```python
from ctx.task_runtime import ExecutionLimits

session = ToolSession(".", durable=True,
    limits=ExecutionLimits(max_steps=200, wall_seconds=900, call_seconds=120))
result = await session.run(["python", "-m", "pytest", "-q"], operation_key="reproduce-1")
task_id = session.task_id
# After a process restart:
resumed = ToolSession(".", task_id=task_id)
same = await resumed.run(["python", "-m", "pytest", "-q"], operation_key="reproduce-1")
assert same.ref == result.ref
```

Each worker owns a store connection and acquires the existing task execution
lock. Calls within a durable session serialize; other coordinators receive
`task_already_running`. Non-durable command calls can still run concurrently.
Named completed operations replay their immutable result. Reusing a name with
different inputs refuses. Use a new name for a new probe after an edit. Automatic
names identify new calls; they cannot establish exact replay after a host restart.
Limits are immutable on resume. Default `ExecutionLimits` allow 128 steps,
300 seconds total, 60 seconds per call and 256 KiB of capture per command.
Capture-limit, timeout and cancellation flags remain visible.
`session.call_timeout` is the longest one call can run: the session `timeout`,
capped by the task's `call_seconds`. A `timeout_seconds` above it (up to
`timeout`) is accepted and stopped at `call_timeout`, typed `timed_out`; the
remaining wall budget can stop a call sooner. A tool surface that states a
timeout should state this number.

Commands and edit applications have mutation authority. An interrupted operation
with unknown outcome blocks further mutations, even with `retry_failed=True`.
Reconcile it through the existing `TaskRuntime.perform(..., reconcile=...)`
contract before continuing. Reads can continue while budget remains. Cancellation
waits for owned command cleanup and persists partial evidence. This session
accounts for tool work; the caller must also route model invocations through
TaskRuntime to share model-call/token/cost reservations.

Handles persist in the `tools.session` checkpoint and remain exportable after
restart. To enable read reuse, explicitly supply `context_epoch="host-context-1"`.
Complete delivered lines are tracked by coordinate and content, with their
source snapshot. Subsequent reads emit changed and unseen lines; previously
delivered lines are counted and have a full-read continuation. Insertions may
cause conservative re-emission. Truncated or transformed coordinates receive no
reuse credit. Memory eviction also causes re-emission.

Call `session.set_context_epoch(new_epoch)` whenever model context is lost,
compacted or restored differently. `fresh=True` forces a complete read. A resumed
session reuses delivery state only with the same explicit epoch. Without an epoch
signal, reads always return full content: the library cannot infer model memory.

## Repair with evidence

`session.repair(failure_ref, request=anchored_request, targeted=[Check(...)],
regression=[Check(...)], witnesses=[...], operation_key="repair-1")` connects a
completed failing run, an existing CAS edit transaction and exact-byte checks.
Alternatively pass `edit_receipt=receipt_ref` for an already applied transaction.
These two inputs are exclusive. Check and witness validation precedes mutation.
The first targeted behavioral check must rerun the failing argv; checks use the
failure's working directory and the session's child environment overlay.

The returned `ctx.repair-verification/v1` object names the failure, applied edit,
verification proof, input hashes and targeted/regression roles. It stops on a
failed check or changed inputs and never counts unrun regression checks as
passing. Passing proofs are revalidated by `validate_verification` at handoff;
changing an edited or witness file makes them stale. Witness paths are explicit:
this is evidence for the selected checks and inputs, not a whole-repository proof.
The SDK adds no edit/command capability to bounded MCP.
`repair_model(...)` returns a bounded summary with the full proof address and
records its actual delivery size. The default integration's `ctx_repair` accepts
one observed anchored span and explicit targeted/regression shell commands; it
has the same local mutation/command authority as `run_command`.

## Antigravity integration and evaluation

The Antigravity shim uses compact delivery by default. Its `command-output`
profile replaces command execution and adds `ctx_get`, `ctx_search`, `ctx_repair`,
`ctx_navigate` (not with `--no-navigation`), `ctx_query` and `ctx_investigate`
(not with `--no-composition`); the native `view_file` stays.
`--tool-profile full` also replaces file discovery and viewing (`view_file`,
`search_dir`, `list_dir`, `find_file`). A contained run
keeps only the native `create_file`, `edit_file` and `finish` (and `view_file` in
`command-output`), passed to the SDK as `enabled_tools`: every other builtin is
off, among them `search_web`, `read_url_content`, `invoke_subagent`,
`run_workflow`, `schedule` and `generate_image` in google-antigravity 0.1.24, and
any a later SDK adds. `--no-contain` keeps the SDK's default builtins as the
native baseline.
`--tool-profile code` (opt-in) drops `view_file` and `search_dir` from `full` and
adds `ctx_code`, which runs a script through `eval_model`; the launcher refuses
it without `--approve-commands` or with `--no-contain`. The
[ctx-agy README](../contrib/ctx-agy/README.md#the-code-profile-opt-in) gives the
evidence and what is unmeasured.
`find_file` uses the corpus file-set operator so empty files are discoverable.
Without `--approve-commands`, `run_command`, `ctx_repair` and `ctx_code` are
refused by the SDK policy with a reason the model sees, because a print-mode
run has nobody to confirm them; see
[Commands and the safety policy](../contrib/ctx-agy/README.md#commands-and-the-safety-policy).
`--evidence-output` exports the session capsule. `--usage-input-semantics` labels
usage assumptions; default `unknown` preserves raw reports.

The shim opens a durable tool task (4,096 steps, the agent wall deadline and
8 MiB capture per command). `--task-id` reopens its journal, without claiming
to restore the provider conversation. Reuse stays off unless the host supplies
`--context-epoch` and honors context resets. `--result-format json`,
`--no-navigation` and `--no-composition` provide isolated ablations.
Reported custom tool calls and delivery bytes exclude native builtins.
`model_requests` and `all_tool_calls` remain null when the provider does not
expose those observations; aggregate usage is not a turn count.

The 0.40.0 release candidate contains these APIs; the historical published
0.39.0 benchmark pin does not. The [matched evaluation runner](../evals/WORKFLOW-ABLATION.md)
pins the wheel contents, provider SDK, model, corpus and task commits before
live work. [Model-free receipts](../evals/workflow-2026-10-18.md) establish local
delivery and evidence behavior; live cost/quality/turn reductions remain unmeasured.

## Timeouts and `ToolOutcomeUnknown`

If a non-read-only tool call is written to the backend MCP server and times out or loses stdout before replying (`CTX_SDK_TIMEOUT` / `CALL_TIMEOUT_S`), `sdk_runtime.call` raises `ToolOutcomeUnknown` (a subclass of `ToolError`) with `"outcome unknown: the call may still be running; check its effects before retrying"` instead of a generic error. The backend connection is closed after sending a best-effort `notifications/cancelled` so subsequent calls respawn cleanly. Read-only tools (`readOnlyHint: true`) continue raising plain `ToolError`.

`sdk_runtime.call` derives the target server, tool, confirmation requirement, and verified `argv`/`env`/`cwd` strictly from the on-disk SDK record and live approved MCP configuration (`argv_sha256`-checked). Caller `arguments` pass through solely as the tool's JSON-RPC payload and cannot override `server`, `tool`, `_remote`, `command`, `argv`, or confirmation checks.
