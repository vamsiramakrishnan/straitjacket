# Antigravity SDK worker

A shim over the **`google-antigravity` Agent SDK**. Its asynchronous tools use
the provider-independent [Tool SDK](../../docs/TOOL-SDK.md), including typed
command status, bounded retrieval, cancellation and capsule export.

## Choose a worker

Use native `agy` for interactive work or a resumable CLI conversation. It
can rewrite selected tool inputs. Its post-tool hook leaves output in the
transcript. The SDK worker owns its command tools and bounds their results
before returning them to the model. It authenticates with `GEMINI_API_KEY`.
See [Gemini model selection](../../docs/NATIVE-AGY-SESSIONS.md#choose-a-gemini-model)
for Hydrogen, Neon, Carbon and Argon.

## What it replaces

The default `command-output` profile replaces `RUN_COMMAND` with ctx's own
asynchronous tools: `run_command`, `ctx_get`, `ctx_search` and `ctx_repair`,
plus `ctx_navigate` unless `--no-navigation`, and `ctx_query` (finite
composition) and `ctx_investigate` (observe-only evidence plans) unless
`--no-composition`. Native file reading (`view_file`) and editing remain
available. A command result is one `ctx.command-result/v1` JSON object; small
complete stdout/stderr stay separate, and large output remains retrievable by
its full run address. `ctx_query` accepts the observation pipeline grammar,
not arbitrary CLI commands, and runs none of the repository's code: `fails
last` with no captured test run names the command to run instead of running
the suite, which would run the repository's own `conftest.py` and tests (only
the CLI's `ctx q` runs it).

Use `--tool-profile full` to disable all five flooding builtins and add bounded
file viewing, directory search, directory statistics and corpus file discovery
(`view_file`, `search_dir`, `list_dir`, `find_file`) to those tools. Empty files
are discoverable.

`--tool-profile code` is opt-in and needs `--approve-commands`: `ctx_code` runs
scripts, which the default policy refuses, and the profile has no `view_file`
or `search_dir`, so without the flag the run would have fewer file views than
`full` and a tool refused on every call. The launcher refuses that combination
(exit 2) before it starts the agent. It also refuses `--tool-profile code` with
`--no-contain` (exit 2): an uncontained run has no ctx tools, so the profile
would change nothing. The profile is `full` without `view_file` and
`search_dir`, plus `ctx_code(script, timeout_seconds)` (default 120 s, or the
run's per-call limit if that is lower; the docstring states both numbers). The
per-call limit is `ToolSession.call_timeout`: the run's timeout capped by the
durable task's per-call seconds, which is 600 s for the default
`--timeout 900`, or the task's own limit with `--task-id` (60 s for a task it
creates). The same five builtins are disabled, and `run_command`, `ctx_get`,
`ctx_search`, `ctx_repair`, `ctx_navigate`, `ctx_query`, `ctx_investigate`,
`list_dir` and `find_file` stay (`--no-navigation` and `--no-composition`
remove theirs as before). See [The code profile](#the-code-profile-opt-in).

A contained run keeps these native builtins and no others: `create_file`,
`edit_file` and `finish` in every profile, and `view_file` in
`command-output`. `ctx-agy` hands the SDK that list as `enabled_tools`, which
switches every other builtin off, including any that a later SDK adds, and it
turns subagents off. In google-antigravity 0.1.24 that leaves out
`search_web` and `read_url_content` (which can send workspace content over the
network), `invoke_subagent`, `run_workflow` and `schedule` (agents and
scheduled work outside ctx's tools), and `generate_image`. A run that disables
only the tools ctx replaces would have all six, each allowed by the wildcard
rule below. 0.1.24 leaves `ask_question` out of its default set, and
`NATIVE_BUILTINS` does not list it, so no profile has it. Its native
`list_directory`, `search_directory` and `find_file` are deprecated and off by
default, so `command-output` has no native discovery tool.

## Commands and the safety policy

google-antigravity refuses to start an agent that has write tools and no
policy ("Write tools or MCP servers are enabled without a safety policy").
Before this release `ctx-agy` passed an empty policy list, so every launch
failed in under a second, before any model call.

A print-mode run has nobody to confirm a command. So when the caller passes no
`policies=`, the tools that run commands or code are refused: `run_command`
(ctx's own and, with `--no-contain`, the native builtin of the same name),
`ctx_repair` and `ctx_code`. The model sees the reason: the run was started
without `--approve-commands`, so it should answer with the read-only tools.
Every other tool the run has (ctx's own tools and the native builtins
[listed above](#what-it-replaces)) is allowed by a wildcard rule that is not
named `allow_all`; in the SDK that name alone switches off workspace
containment, so containment stays on.

`--approve-commands` (`run(..., approve_commands=True)`) approves those tools by
name, still without an `allow_all` rule. A library caller's own `policies=`
list is passed through unchanged; passing both is an error. The `--json` record
names which applied: `"policy": "confirm-commands"`, `"approve-commands"` or
`"caller"`.

Orchestrated `antigravity-sdk` nodes are launched without `--approve-commands`,
as Claude Code and Codex nodes get no blanket approval either. Such a node
starts and answers with read-only tools. The [workflow ablation
runner](../../evals/workflow_ablation.py) passes the flag, because its tasks
need commands.

## The code profile (opt-in)

`ctx_code` runs one Python 3 script through `ToolSession.eval`
([Tool SDK](../../docs/TOOL-SDK.md#run-a-python-script)): a fresh `python -I`
process, the script on stdin and stored as a blob, typed exit status and
timeout, and a digest with a `run:` address for large output instead of a cut.
The script finds `ws` in its globals:

- `ws.files(glob="**/*")`: sorted repository-relative paths, with globs read as
  `find_file` reads them (a pattern without `/` matches at any depth);
- `ws.read(path, start=1, end=None)`: lines `start..end` of one file, as a string;
- `ws.search(pattern, path="", glob=None)`: a list of `{"path", "line", "text"}`
  regex hits, one per matching line. A file is decoded as `ws.read` decodes it
  (UTF-8, undecodable bytes replaced). A binary file (a NUL byte in its first
  8 KiB, as `ctx search` judges it) or one that cannot be read is skipped,
  listed in `ws.skipped` with its reason, and named in one stderr line when the
  script ends, even if the script replaced `sys.stderr`.

Both number lines as `ctx_get`, `ctx search` and `grep -n` do: only a newline
ends a line, so a form feed or U+2028 inside a line does not shift the numbers
and a `line` from `ws.search` is the line `ctx_get` returns.

`ws` opens only regular files and never waits on a FIFO or a device. An error
from `ws.read` names the repository-relative path, not the host path.

A path is repository-relative, or absolute inside the workspace: `ws.search(p,
os.getcwd())` searches everything. The root may be spelled as `os.getcwd()`
gives it, as the session was opened, or through a symlink to it, with `repo:`,
extra leading slashes (`//` reads as `/`, as the OS reads it), `.` or `x/..`
on the way. An error quotes the workspace root as `<ws>` in every such
spelling, also where one follows parts that lead to `/` (`..` parts that climb
there, or a symlink to `/`: `../..<ws>/x`) or a repeated `repo:` tag
(`repo:repo:<ws>/x`). The parts are read as `ws` reads an absolute path,
lexically: `..` undoes the name before it even where that name is a symlink,
and a climb after the root counts from the root as it was spelled. Anywhere
else it names another path and is quoted as given: with the root at `/srv`,
`srv/x.py` and `lib/srvutil.py` stay as typed. A path longer than 4095 bytes,
or an absolute one whose reading follows more than 40 symbolic links (numbers
taken from Linux's PATH_MAX and ELOOP count; a link that a later `..` cancels
still counts) or would take more than 262,144 name lookups (which a symbolic
link into a very deep directory, followed again and again, reaches), is
refused. All three are `ws`'s limits, the same on every platform. Such a
refusal, or any other whose quote would cross the second or third limit,
quotes the path by its length only (`<a path of 5000 bytes>`), never its
text. A path no file can have (a NUL
byte, or a surrogate that escapes no byte, such as `\ud800`, in a part that a
later `..` does not cancel) is refused with the same `PermissionError`; a
surrogate escape that names a non-UTF-8 file (`caf\udce9.py`, as `ws.files()`
lists it) reads that file. A backslash is part of a file name on POSIX, not a
separator, so every name `ws.files()` returns can be passed to `ws.read` and
`ws.search`.

`ws` sees the files ctx's corpus sees: `.gitignore`, `.ctxignore` and the
built-in deny list apply, credential files are excluded, and so are
`.ctx-session-reads/` and the SDK's `.agdata/`. A path outside that set is
refused with an error naming `ws.files()`.

Credential-looking environment variables (`*_API_KEY`, `*_TOKEN`, `*_SECRET`,
`*_PASSWORD` and the other names ctx treats as secrets) are left out of the
script's environment, so a script does not print one by accident. That is not
a security boundary. The script runs as the worker's user and can read the
worker's own environment, `GEMINI_API_KEY` included (on Linux,
`/proc/<parent pid>/environ`), and `--approve-commands` also approves
`run_command`, whose commands get the full environment. The script runs with
the worker's OS authority: `ws` confines what it reads, not what `open` can
reach. This is bounded capture, not a sandbox.

The advice to search, filter and count inside the script and print only the
answer is in the `ctx_code` docstring, which is part of the tool surface. The
system instruction is byte-identical in every profile.

Why it is opt-in: the pre-registered comparison (12 runs, `gemini-4-hydrogen`,
2026-12-18; [receipt](../../evals/agy-code-profile-2026-12-18.md)) did not meet
its criteria. With a prototype of `ctx_code`, the model searched only through
scripts in 4 of 4 runs (5 of its 31 scripts were themselves per-line regex
searches through `ws.search`). Every answer that finished was exactly right in
every arm, but 2 runs timed out with no answer, one of them in the code arm.
Counted as failures, the code arm scored 1 of 2 on the second task against
2 of 2 for `full`, so the correctness criterion is undetermined. The code arm
also changed the system instruction, so the run cannot say what caused the
shift.

Not measured: this profile as shipped (advice in the docstring only, no system
sentence, scripts in a subprocess, and a different `ws`). The measured helper
read globs with `pathlib`, so `ws.files("*.py")` listed top-level files only and
`ws.search(glob="src/*.py")` matched any `src/` directory; its `files` and
`search` hid all dot-files, its `read` read any file in the tree, `search`
skipped non-UTF-8 files without saying so, and both numbered lines with
`str.splitlines()`, which also breaks at form feeds and U+2028. The shipped
`ws` reads globs as `find_file` does, relative to the search path, lists
dot-files such as `.gitignore`, refuses files outside ctx's corpus, declares
what `ws.search` skips and numbers lines as `ctx_get` does. A script written
against the measured helper can return a different answer. Also not
measured: any model other than `gemini-4-hydrogen`, including
the launcher default `gemini-3.6-flash`; edit or fix tasks, which may need the
removed file views; repositories larger than the 42-file fixture; and dollar
cost, which the comparison did not control for caching. n = 2 per cell.

## Use

```bash
python -m venv /tmp/agy-venv && /tmp/agy-venv/bin/pip install google-antigravity ctx-harness
GEMINI_API_KEY=... /tmp/agy-venv/bin/python contrib/ctx-agy/ctx_agy.py \
    --add-dir . --model gemini-3.6-flash --approve-commands \
    --evidence-output evidence.tar -p "fix the failing test"
```

Fixing a test means running it, so the example passes `--approve-commands`;
without it the worker refuses its command tools
([safety policy](#commands-and-the-safety-policy)).

It lives in `contrib/` and runs from its own venv because the SDK conflicts with
the system PyJWT — it is deliberately not imported by `ctx` itself. Release
wheels also carry this shim as package data so the managed launcher does not
depend on a source checkout.

`--no-contain` runs the same agent with the SDK's default builtins instead,
which is the A/B baseline: in 0.1.24 `view_file`, `create_file`, `edit_file`,
`run_command`, `invoke_subagent`, `run_workflow`, `generate_image`,
`search_web`, `read_url_content`, `schedule` and `finish`. The safety policy
above applies to it too, so the wildcard rule allows all of them but
`run_command`. The launcher refuses `--no-contain` with `--tool-profile code`.

A build containing the public Tool SDK is required; the historical 0.39.0
release cannot import it. The managed launcher loads only the parent ctx package,
keeping its broader site-packages out of the provider environment.

`--usage-input-semantics` defaults to `unknown`; raw prompt, cache, candidate,
thinking and total counters remain available without invented zeroes or a billing
assumption. Use `includes_cache` or `excludes_cache` only with evidence for the
chosen provider path. `--json` includes that usage record.

## Historical measurement

Fixture: a failing test whose cause is one anomalous line in a 4,000-line log
(the `quiet` scenario from
[`antigravity_sdk_eval.py`](../../evals/antigravity_sdk_eval.py)), `gemini-3.6-flash`:

| arm | input tokens | correct |
|---|--:|:--:|
| `--no-contain` (native builtins) | 130,246 | ✓ |
| contained (ctx-backed tools) | 107,900 | ✓ |

This run used 17% fewer input tokens. Both arms answered correctly. The sample
contains one task on Gemini 3.6 Flash. The [tier comparison](../../evals/antigravity-3.6-flash-vs-3.5-flash-lite-2026-07-25.md)
shows how often the agent searched the log in that experiment.

## Managed install

The shim is wired as the distinct, first-class `antigravity-sdk` host. Install
or repair its isolated environment with:

```bash
ctx wrap antigravity-sdk
```

This never replaces the vendor `agy` CLI and is intentionally excluded from
`ctx setup`, because creating a virtualenv and downloading an SDK is an
explicit networked action.
