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

The default `command-output` profile disables only `RUN_COMMAND` and supplies
three asynchronous tools: `run_command`, `ctx_get`, and `ctx_search`. Native file
reading, discovery and editing remain available. A command result is one
`ctx.command-result/v1` JSON object; small complete stdout/stderr stay separate,
and large output remains retrievable by its full run address.

Use `--tool-profile full` to disable all five flooding builtins and add bounded
file viewing, directory search, directory statistics, corpus file discovery and
finite `ctx_query` composition. Empty files are discoverable. `ctx_query` accepts
the observation pipeline grammar, not arbitrary CLI commands.

`--tool-profile code` is opt-in. It is `full` without `view_file` and
`search_dir`, plus `ctx_code(script, timeout_seconds=120)`: the same five
builtins are disabled, and `run_command`, `ctx_get`, `ctx_search`, `ctx_repair`,
`ctx_navigate`, `ctx_query`, `ctx_investigate`, `list_dir` and `find_file` stay
(`--no-navigation` and `--no-composition` remove theirs as before). See
[The code profile](#the-code-profile-opt-in).

`CREATE_FILE`, `EDIT_FILE`, `ASK_QUESTION` and `FINISH` remain native in every
profile.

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
Every other tool is allowed by a wildcard rule that is not named `allow_all`;
in the SDK that name alone switches off workspace containment, so containment
stays on.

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
  regex hits, one per matching line.

`ws` sees the files ctx's corpus sees: `.gitignore`, `.ctxignore` and the
built-in deny list apply, credential files are excluded, and so are
`.ctx-session-reads/` and the SDK's `.agdata/`. A path outside that set is
refused with an error naming `ws.files()`. Credential-looking environment
variables (`*_API_KEY`, `*_TOKEN`, `*_SECRET`, `*_PASSWORD` and the other
names ctx treats as secrets) are not passed to the script. The script still
runs with the worker's OS authority: `ws` confines what it reads, not what
`open` can reach. This is bounded capture, not a sandbox.

The advice to search, filter and count inside the script and print only the
answer is in the `ctx_code` docstring, which is part of the tool surface. The
system instruction is byte-identical in every profile.

Why it is opt-in: the pre-registered comparison (12 runs, `gemini-4-hydrogen`,
2026-12-18) did not meet its criteria. With a prototype of `ctx_code`, the
model searched only through scripts in 4 of 4 runs (5 of its 31 scripts were
themselves per-line regex searches through `ws.search`). Correctness did not
differ, because every finished answer in every arm was exactly right, and the
code arm also changed the system instruction, so the run cannot say what
caused the shift.

Not measured: this profile as shipped (advice in the docstring only, no system
sentence, scripts in a subprocess); any model other than `gemini-4-hydrogen`,
including the launcher default `gemini-3.6-flash`; edit or fix tasks, which may
need the removed file views; repositories larger than the 42-file fixture; and
dollar cost, which the comparison did not control for caching. n = 2 per cell.

## Use

```bash
python -m venv /tmp/agy-venv && /tmp/agy-venv/bin/pip install google-antigravity ctx-harness
GEMINI_API_KEY=... /tmp/agy-venv/bin/python contrib/ctx-agy/ctx_agy.py \
    --add-dir . --model gemini-3.6-flash --evidence-output evidence.tar -p "fix the failing test"
```

It lives in `contrib/` and runs from its own venv because the SDK conflicts with
the system PyJWT — it is deliberately not imported by `ctx` itself. Release
wheels also carry this shim as package data so the managed launcher does not
depend on a source checkout.

`--no-contain` runs the same agent with the native builtins instead, which is
the A/B baseline. The safety policy above applies to it too.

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
