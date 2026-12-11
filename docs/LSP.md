# Language servers and safe edits

Reduce exploratory and refactor turns by letting `ctx` query your installed
language servers for definitions, references, hover types, fresh diagnostics,
cross-file renames, and code actions — instead of running multi-turn grep,
whole-file read, and manual search-and-replace loops. No model or GPU service is
called.

In a controlled 9-file Python refactor replay
([receipt](../evals/lsp-edit-comparison-2026-10-29.md)), LSP semantic rename cut
scripted tool calls from 14 to 7 and saved 18.7% tool-result tokens (4,295 →
3,491) plus 589 argument tokens compared with discovery/read/explicit edits,
while leaving 3 unrelated same-name files untouched. (Live agent turn counts and
billing require separate measurement.)

`ctx refs` automatically tries LSP after the SCIP index and before the
Jedi/textual fallback. Direct `ctx lsp` commands disclose missing servers and
failures explicitly:

```sh
ctx lsp hover src/example.py:4:7
ctx lsp refs repo:src/example.py:Example.method
ctx lsp diagnostics src/example.py:1:1
```

Positions use one-based lines and UTF-16 columns. The server registry covers
Python, TypeScript/JavaScript, Go, Rust, C/C++, C#, Java, Kotlin, Lua, PHP, Ruby,
Scala, shell and Swift. Install the corresponding server on PATH. Registry
coverage is not certification of every server. Local replay covers Pyright and
the TypeScript, Go and Rust combinations listed below.
`CTX_LSP_SERVERS` accepts a JSON map from language IDs to candidate command arrays.

## Reuse and freshness

On POSIX, separate ctx invocations use a private, user-owned Unix socket to reuse
one server per workspace and configuration. Requests are serialized and
event-driven (`Condition` wait/notify instead of polling loops). Changed open
files receive versioned incremental UTF-16 `didChange` hunks when the server
advertises incremental sync (`textDocumentSync.change == 2`, falling back to full
text for kind `1`). A Linux inotify `ChangeJournal` keeps warm project state
proportional to changed files (falling back to full reconciliation on overflow,
ignore/config changes, or subdir edits). When ctx already knows which files
changed (after `ctx edit` or a native edit hook), the broker refreshes only
those `changed_paths` and preserves warm cached diagnostics for untouched files;
generic queries still refresh the watched project set. Processes expire after
120 idle seconds.
`CTX_LSP_IDLE_S` sets an idle period capped at 600 seconds. `CTX_LSP_REUSE=off`
uses one process per call. Non-POSIX systems use that path too.

The broker caps documents, file sizes, messages, and the watched file set. A
server failure discards the session; the next request starts a fresh one. Reuse
does not cache semantic answers. Server configuration/environment and ctx source
changes select a different session. The socket never accepts executable commands.
Native edit hooks query the broker strictly in warm-only mode (`warm_only=True`,
with non-blocking background warmup) so a cold server start never blocks a hook.

Diagnostics count as fresh only when the server reports the current document
version, or returns a full pull-diagnostic response for the synchronized file.
Receipts also check the file digest before and after diagnostics. Unversioned or
missing push reports cannot establish a clean result. `ctx lsp diagnostics`
returns exit 3 for issues, stale reports or unavailable diagnostics.

A full pull response can cover only the server's native checks. Matching-version
push diagnostics are included when available, but an empty response does not
replace a project compiler or test run. TypeScript language server 6.0.2 sends
unversioned diagnostics; ctx reports their freshness as unavailable even when
the displayed message is useful.

After a ctx-owned edit (and on native Claude Code / Codex edits when
`[guard] post_edit_diagnostics = true`, the default), available warm LSP checks
join the existing builtin syntax checks and compute a line-shift-aware
**diagnostic delta** (`+introduced / -resolved`, suppressing unchanged
pre-existing warnings). When a public symbol signature or export changes (checked
via `ctx.skeleton` / stdlib `ast`), the warm broker checks up to 8 1-hop
referencing callers and reports only newly broken call sites. Clean edits emit
zero bytes of extra context. The transaction shares an eight-second scheduling
allowance, with short per-request deadlines; an unavailable check is recorded,
never called a passing LSP check. Inspect the per-provider receipt: an aggregate
clean result can reflect the builtin check while another provider is unavailable.
Diagnostics describe edited files and bounded 1-hop callers, not a complete
project build. Behavioral verification remains separate with `ctx edit verify`.

## Automatic exploration enrichment

On `SessionStart` and native `Read`, `Grep`, and shell `rg`/`grep` calls
(`[guard] exploration_lsp = true`, the default), hooks do not wait until the
first edit to start a language server:

1. **Non-blocking warmup:** at `SessionStart` (selecting a non-empty,
   non-`__init__.py` workspace source file) or on the first read/search of a
   workspace code file with an installed server on `PATH`, the hook triggers
   background broker warmup (`warm_only=True, warm_background=True`) and emits
   0 bytes without blocking.
2. **Warm symbol enrichment:** once a warm broker is listening, bare-identifier
   searches (`Grep` or `rg`/`grep`) resolve the highest-signal definition coordinate
   in workspace-confined code and attach a compact `<= 760`-byte `[ctx lsp:...]`
   card in `additionalContext` (exact definition, hover type signature, and
   semantic caller count + non-import caller snippets across up to 6 caller files,
   replacing the passive `CTX_NAV_GOVERNOR` nudge). On `Read`, enrichment emits 0
   bytes on clean files unless cached LSP diagnostics overlap the read line range
   or an active working-set symbol is defined in that range.
3. **Determinism, condition waits & deduplication:** enrichment never mutates canonical
   `digest_output` (`run:<id>`), uses `threading.Condition` waits instead of
   polling in `diagnostic_report`, pipelines caller-diagnostic checks, keeps
   the warm LSP client alive across client disconnects or soft RPC timeouts while
   honoring per-request deadlines, deduplicates per session until an edit bumps
   the workspace edit epoch (`explore-lsp.json` under private state ledgers),
   runs within a tight deadline (`CTX_EXPLORE_LSP_BUDGET_MS`, default 300 ms,
   clamped to 30–800 ms), and can be toggled off via `CTX_EXPLORATION_LSP=0`
   or `[guard] exploration_lsp = false`. On Antigravity, where `PostToolUse`
   returns `{}`, the card rides the next `PreInvocation` step once as an
   `ephemeralMessage`.

## Rename and code actions

```sh
ctx lsp rename src/example.py:4:7 --new-name better_name --out rename-plan.json
ctx edit preview rename-plan.json
ctx edit apply rename-plan.json

ctx lsp actions src/example.py:4:7
ctx lsp actions src/example.py:4:7 --action-index 0 --out action-plan.json
ctx edit preview action-plan.json
ctx edit apply action-plan.json
```

Planning does not edit source. Code-action indices refer to the response obtained
while planning, so inspect the preview before applying. Commands, unresolved
actions, annotations and file create/delete/rename operations are refused. Symbol
rename edits the contents of existing files and emits minimal anchored hunk spans
rather than whole-file replacements. Each target must have been observed before
the server request, remain inside the workspace and pass current exclusion
policy. Versioned edits must match the session's known version. UTF-16 ranges are
validated, overlapping edits are refused, and original CRLF bytes are preserved.

Semantic plans seal complete source-file hashes (`exactFiles = true`) and refuse
any changed target, including an added import above the old text. They do not use
span relocation. The observation is limited to existing text files in the
target's language, up to 4096 files and 32 MiB. Other-language edits are refused
rather than guessed. Multi-file apply uses the existing cooperative CAS
transaction: editors that do not participate in that protocol can still race a
filesystem write.

## Evidence and remaining work

Run the model-free replays:

```sh
python -m evals.lsp_edit_loop --output evals/lsp-edit-loop-local.json
python -m evals.edit_diff_plane --output evals/edit-diff-plane-local.json
python -m evals.explore_lsp --output evals/explore-lsp-local.json
python -m pytest tests/test_lsp.py tests/test_lsp_edit_loop.py tests/test_lsp_incremental.py tests/test_explore_lsp.py -q
```

See the [Smart LSP & Diff-Only Edit Plane replay](../evals/edit-diff-plane-2026-11-29.md)
for measured incremental `didChange`, minimal-hunk plan, line-shift diagnostic
delta, post-edit diff-since-last-read, and epoch-compaction receipts (model-free),
the [Automatic Warm-LSP Exploration Enrichment replay](../evals/explore-lsp-2026-12-09.md)
for background warmup latency, `1.84x` single-RPC `explore_symbol` speedup,
compact `143 B` card emission, and `0 B` steady-state deduplication, plus the
[v1.7.0 local N=10 microbenchmark](../evals/v17-perf-2026-12-10.md) (`52.47 ms`
first warm grep with `555 B` snippet card; `362.94 ms` post-edit caller-impact
delta) and the [6-scenario live Antigravity SDK A/B](../evals/antigravity-v17-ab-2026-12-10.md).

The replay compares three fresh-server lookups with three reused-server lookups,
checks equal answers, introduces an error, then performs and executes a cross-file
rename. It records latency, response bytes, process reuse and verification status.
It does not measure autonomous coding success, agent turns or model cost. Those
remain null rather than inferred from lookup speed. Task-separated agent replays
are required before policy promotion.

The [complex edit comparison](../evals/lsp-edit-comparison-2026-10-29.md) includes
both an explicit-edit workflow and direct Jedi rename as non-LSP baselines.
It separates measured tool-traffic tokens from hypothetical billing scenarios.

Run the additional language checks with installed servers and compilers:

```sh
python -m evals.lsp_languages --output evals/lsp-languages-local.json
```

The [local receipt](../evals/lsp-languages-2026-10-29.json) records versions,
fixture and implementation hashes, cross-file rename, unchanged unrelated names,
stale-plan rejection, an intentionally failing compiler check and restored
executable behavior. The pinned combinations are TypeScript 6.0.3 with
typescript-language-server 6.0.2, Go 1.27.3 with gopls 0.21.1, and Rust with
rust-analyzer 1.93.1. The installed-server CI workflow repeats these checks.

The default gate requires successful edits and compiler/runtime verification;
diagnostic freshness has a separate result. Add `--require-fresh-diagnostics`
to require that stronger gate, which the pinned TypeScript server cannot satisfy.
This verifies small fixed fixtures, not arbitrary projects or every refactoring.
