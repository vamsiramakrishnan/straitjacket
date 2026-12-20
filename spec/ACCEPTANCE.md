# CTX v0.1 acceptance suite

A release is not conformant until every MUST below is automated.

Each MUST carries a stable, append-only id (`[A-DET-1]`; never renumber or
reuse one). [`acceptance-map.json`](acceptance-map.json) maps every id to the
tests that enforce it, or to a stated reason in `gaps` when no test does, and
`scripts/check_docs_facts.py` fails on an unmapped, stale or dangling id.

## Determinism

- [A-DET-1] MUST produce byte-identical digest output for identical artifact bytes, profile, policy, focus, and normalized invocation metadata.
- [A-DET-2] MUST remain identical across locale, timezone, absolute clone path, and process restart.
- [A-DET-3] MUST sort JSON keys and result coordinates canonically.

## Capture

- [A-CAP-1] MUST preserve stdout and stderr separately.
- [A-CAP-2] MUST retain non-zero exit code, signal, timeout, binary output, and invalid UTF-8.
- [A-CAP-3] MUST leave no partially published manifest after crash; temporary writes are atomic.

## Budgets

- [A-BUD-1] MUST cap every digest, search, get, stats, and MCP response.
- [A-BUD-2] MUST reject or continue an oversized `get` request rather than returning it whole.
- [A-BUD-3] MUST enforce per-turn cumulative retrieval budget when a conversation ID is available.
- [A-BUD-4] MUST name, after a `ctx get --lines` or `--bytes` page that does not reach the end, the window that starts after the last line or byte shown (for a line longer than the page, that whole line as `--bytes P:Q (all of Lk)`), so that following `next:` reads every stored line and byte in order, skipping only a capped capture's dropped middle.
- [A-BUD-5] MUST declare a search walk stopped at its 5,000-file cap, in `ctx search` and in a `ctx q` search stage, with how many files it read of how many and a narrower search.

## Evidence plans

- [A-PLAN-1] MUST reject invalid plans statically with closed-vocabulary reasons (cycles via forward references, node/fan-out ceilings, guard grammar, capability class per tier) before any execution.
- [A-PLAN-2] MUST persist every executed node result as an addressable content-addressed blob and declare every skipped or failed node with a typed reason in the digest.
- [A-PLAN-3] MUST produce byte-identical investigation digests for an observe-only plan re-run against an unchanged worktree.
- [A-PLAN-4] MUST reject execute-class ops on the MCP tier and refuse `ast.rewrite.apply` when the generation changed since preview.
- [A-PLAN-5] MUST render the counterevidence section in every outcome, including its empty form.
- [A-PLAN-6] MUST carry a `fails` q.pipe node's no-captured-run note into the plan's conclusion line, unless a `test.run` node from whose output the fact tier read a test result ran before the census join.
- [A-PLAN-7] MUST validate a q.pipe node's fact stages (`fails`, `in-changed`, `decls`, `shared-cause`) the same in a fresh process as after a query.

## Repository behavior

- [A-REPO-1] MUST pass Git repo, plain folder, monorepo scope, nested repo, submodule, symlink escape, deleted file, renamed file, and changed-after-search fixtures.
- [A-REPO-2] MUST resolve the longest containing workspace in a multi-root hook payload.
- [A-REPO-3] MUST refuse ambiguous roots.
- [A-REPO-4] MUST never emit an absolute workspace/store path in a stable digest.

## Handles and retention

- [A-HND-1] MUST detect ambiguous short IDs.
- [A-HND-2] MUST scope handles to workspaces.
- [A-HND-3] MUST retain artifacts referenced by active leases/checkpoints during garbage collection.
- [A-HND-4] MUST not delete artifacts when the Antigravity plugin is uninstalled.

## Hook behavior

- [A-HOOK-1] MUST emit exactly one JSON object on stdout for every code path.
- [A-HOOK-2] MUST emit `{"decision":"allow"}` on internal failure in default guarded mode.
- [A-HOOK-3] MUST deny a known unbounded raw command with an executable `ctx run` remediation.
- [A-HOOK-4] MUST allow a command already routed through `ctx`.
- [A-HOOK-5] MUST use `force_ask` for configured outside-root and secret-path cases.
- [A-HOOK-6] MUST not depend on current working directory for locating the runtime.
- [A-HOOK-8] MUST run as typed, in every steering mode, a `grep` over one existing regular workspace file whose own options print at most one line for it (`-c`, `-l`, `-L`, `-q`, in any spelling GNU grep accepts), when the grep is the whole line or follows a `cd` the hook follows, the shell expands or drops none of its words, it reads no standard input or second file (`-`, `-f`, `--exclude-from`), and the file is not outside the workspace, a secret, a device or a path the hook cannot place.
- [A-HOOK-9] MUST NOT hand a host a rewrite that cuts what the command prints (the single-file `grep -m 25` cap) unless the note saying what it cut reaches the model on that host; elsewhere the line is captured whole.
- [A-HOOK-10] MUST ask about (refuse on Codex), with the reason that ctx cannot tell whether the path resolves outside the workspace, a relative read or one through `$PWD`, `~+`, `$OLDPWD` or `~-` made after a change of directory the hook does not follow, or on a line that may set `PWD`. The hook follows a `cd` to one literal existing directory (also behind `NAME=VALUE`, `command` or `--`, with `-P` or `-L`, and as `cd "$PWD/DIR"`) through `;`, `&&`, `||`, `|` and newlines and into subshells, groups, substitutions and loop and `if` bodies, with quoted text read as text; a subshell or substitution keeps its `cd` to itself. It does not follow `cd -`, `pushd`, `popd`, `builtin cd`, `chdir`, a `cd` that may fail or not run, a plain `cd` with `..` after a link, a part that names `PWD`, `OLDPWD`, `CDPATH`, `HOME` or `BASH_ENV` other than as `$NAME` or `${NAME}` (`unset CDPATH`; for the parts after it), a `cd` or such a name in a loop or `if` (the whole line) or in a group (after the group), or a `cd` on a line that also holds `$((…))`, `((…))`, a function, a background `&`, `&>`, `{fd}`, a comment, a here-document, `exec` or `set -r` (the whole line). A change of directory counts also when the word that makes it stands behind redirections in any spelling, on a line the splitter can split (a `$'…'` or backquoted here-document delimiter leaves the line unsplit: asked about on Antigravity and dsh only), or has one written onto it (`<& 0 source s.sh`, `{fd}<f . ./s.sh`, `source<f s.sh`) or behind `time -p`. `eval`, `source`, `.`, `alias`, `trap`, `enable`, `declare -n`, `mapfile` or `readarray` with a callback, and a builtin that sets a name the hook cannot read (`read "$N"`, `export C${X}DPATH=/x`; a redirection's target, a here-string's word and an option's value of `read` or `mapfile` are not names) lose it for the parts after them, not for their own redirections (`mapfile -t L < a.txt; echo "${L[0]}"` and `read -r x < "$f"; cat a.txt` get no question). A read or a change of directory counts too inside a here-document a shell runs as its script, the shell found past assignments whatever their values hold, redirections, the wrappers the hook unwraps (`env bash <<EOF`, also `env -S`), quotes, `rbash` and a variable that names a shell (`$SHELL`, `${SHELL:-…}`, `$BASH`, `$0`) and the shells of `busybox`, or `source` or `.` (or a shell) given a path to the descriptor the here-document feeds or an operand that is not a plain word naming a regular file outside `/dev` and `/proc` (`/dev/stdin`, or `/dev/fd/N`, `/proc/self/fd/N`, `/proc/thread-self/fd/N`, `/proc/$$/fd/N`, `/proc/$BASHPID/fd/N`, `/proc/<pid>/fd/N` or `/proc/<pid>/task/<tid>/fd/N`, with `//`, `/./` and `..` folded, where N is 0 or the number of an `N<<` or `N<<<` on the same command), with the delimiter taken as the word after quote removal; such a script starts where the shell runs, in a wrapper's directory behind `env -C`, `sudo -D` or `run0 -D`, and lost behind `sudo -i` or a directory the hook cannot name. A shell given a plain word that names a regular file outside `/dev` and `/proc` as its script, or a `-c` script of plain words that sets no variable and whose programs only copy, sort or count their input, does not run its here-document, unless a pipe follows it on the line or another part of the line runs a shell, `source`, `eval`, a wrapper, a runner or a program by path, sets a variable or names a file it writes; and a `cd` in a body no shell runs moves nothing. A read counts inside a literal here-string a shell reads, starting where that shell runs, as a `-c` script does (`bash <<< 'cat ../f'`, `cd .. && bash <<< 'cat f'`), and inside each substitution of a body under an unquoted delimiter (`cat <<EOF` with `$(cat ../f)` in it), or of a here-string's word fed to another program, each starting where the command runs, whose body under any quoted delimiter is data. Not covered (known gaps): a shell that is not the program of the command holding the redirection (a group or subshell, `eval` of a string or of words, a function, a pipe into a shell, an `exec` redirection, a shell named by a substitution or by a variable other than `$SHELL`, `$BASH` and `$0`, a wrapper the hook does not unwrap such as `sudo -s`, `su`, `flock`, `unshare`, `setpriv`, `prlimit` or `script`), a shell's here-string that is not literal or stands in a substitution, a substitution inside arithmetic, what a body's substitution runs beyond its reads and the safety rules, and a substitution in a wrapped shell's body that reads outside (asked about on Antigravity and dsh only). Where the directory is lost, these are left unjudged and the line gets the decision of its other parts: a relative file, or one through `$PWD`, redirected into a program that is not a reader; a relative read in a body's substitution; a relative read in a here-string word's substitution (asked about on Antigravity and dsh, as a line ctx cannot split); and a relative read after a `cd` in or before the here-document script of a shell not named plainly.
- [A-HOOK-11] MUST judge a read path, a `cd` target and a wrapper's directory where the kernel opens them, following symbolic links before `..`, and ask about as outside the workspace a path written on the line that it cannot resolve that way (one holding a NUL or a lone surrogate, one reaching `/proc` as written or through a link, or one past 40 links).
- [A-HOOK-12] MUST judge a program a wrapper moves from the directory it runs in (`env -C`/`--chdir`, `sudo -D` and `run0 -D` from that directory, `sudo -i` from the target user's home, `ctx run --cwd` from the root ctx finds where it starts, by the same markers at any depth, and each `ctx run` inside another from where the outer one runs it), start a wrapped shell's here-document or here-string script in that directory, and treat as a lost directory (A-HOOK-10) a wrapper directory it cannot name, `sudo -i` for a wrapped shell's script, a `find -exec` start point it cannot expand (behind any of find's leading options, or read with `-files0-from`), and the root of a `ctx run --cwd` that ctx would take from git or that the line may change before ctx starts (a part that is not a `cd` or a test, a `>`, a substitution, or a name of `ctx.toml`, `.git` or `gitdir`).
- [A-HOOK-13] MUST read a wrapper's options as the wrapper reads them, so that an option's value is never taken for the program and an option that picks the program or writes a file (`env -S`, `env -P`, `sudo -s`, `time -o`) keeps the wrapper as the command judged.
- [A-HOOK-14] MUST give a file a program reads by option (grep `-f` and `--exclude-from`, diff `--exclude-from` and `-X`, rg `--ignore-file`) the Read tool's decision.
- [A-HOOK-15] MUST run a grep bounded only by `-m` (the 25-match cap, or its own `-m N` with N at most 25) as typed only when it is the whole command line (also behind `sudo` or `time`) and that cap bounds what it prints within `max_inline_bytes`.
- [A-HOOK-16] MUST ask about, on Antigravity and dsh, a line that joins a part ctx does not vouch for (a part it asks about alone, a git subcommand that changes something or reaches the network, `mkdir`, `touch`, a `sh -c` script, a `find` that deletes, writes or runs a program that is not a reader, a `ctx` command other than those below) to a part whose output ctx would capture, and a shell script ctx cannot find among the shell's options or cannot split, rather than run or capture it, finding both with the line's redirections taken off (`mkdir -p out 2>/dev/null; cat f`, `2>/dev/null bash -o pipefail -c '...'`), also where such a shell stands alone in `( )`, `{ }`, a `for` loop or a here-document body's substitution; likewise a shell behind a wrapper or in double quotes reading a here-document, a shell named `$SHELL`, `${SHELL…}`, `$BASH` or `$0` whose `-c` script or here-document plain `bash` would get asked about, and `source` or `.` of a here-document through a descriptor path; and keep 1.9.0's question, on a line with a wrapper 1.9.0 did not read through (`time -p`, `sudo -n`, `env -C DIR`, `env -u NAME`) wherever it stands, for a path made at run time, a count of a file outside the workspace or of such a path, and a function fed a here-document. A part inside a word's command substitution, a part that prints nothing and only sets shell state (`:`, `set` with operands, `export` or `declare` with names, `unset`, `unalias`, `shopt -s`, `alias N=V`), and a part that needs no question (a read-only git query, `ctx view`, `ctx map`, `ctx job` that does not act on the job, a `ctx run -- X` whose X needs none, a `find -exec` of a reader that meets no secret, link out or file that is not regular, a runner or workspace script whose output goes to a workspace file) run in the workspace behind no wrapper that moves or elevates it, with its output only to another stream, `/dev/null` or a workspace file that is not a secret, `ctx.toml` or under `.git`, does not count, unless another part of the line names a place outside the workspace or a secret or spells an expansion. Not covered (known gaps): such a shell behind `ctx run --`; a part that ctx asks about alone but captures once a redirection to `/dev/null` stands on it (`sh c.sh 2>/dev/null; cat f`, `rm -rf x 2>/dev/null`); and, behind those wrappers, `du`, `stat` and `ls` of a path made at run time or outside, a count in a `-c` script and a count in a here-document body's substitution, which run as typed or are captured.
- [A-HOOK-17] MUST keep a leading `!` in front of a refusal's `ctx run` line, and, when an `env`, `sudo` or `doas` option or `bwrap` in front of the program has the line named whole, keep `time` with its options in front and put assignments behind `env`, so that the named line runs what was typed.
- [A-HOOK-18] MUST NOT approve on Claude Code a `ctx q` whose `fails` stage can run the test suite (any `fails` source other than `fails run:<id>`).
- [A-HOOK-19] MUST judge `ctx run COMMAND` written without `--` as it judges `ctx run -- COMMAND`.
- [A-HOOK-20] MUST judge the parts after a declaration that only lists variables (`export -p`, `declare -p`, `typeset`, `readonly` or `local` with no names) as it judges them on a line of their own.

## Skill and plugin

- [A-SKL-1] MUST be discoverable from `.agents/skills/ctx-harness/SKILL.md` in standalone mode.
- [A-SKL-2] MUST be discoverable from `.agents/plugins/ctx-harness/skills/ctx-harness/SKILL.md` in plugin mode.
- [A-SKL-3] MUST fail doctor checks when both are installed.
- [A-SKL-4] MUST validate `plugin.json`, `hooks.json`, and `mcp_config.json` as JSON.

## Security and redaction

- [A-SEC-1] MUST strip ANSI/control sequences from model-visible output.
- [A-SEC-2] MUST redact configured secret fixtures deterministically.
- [A-SEC-3] MUST record that redaction occurred without printing the secret.
- [A-SEC-4] MUST prevent `../` and symlink workspace escape unless explicitly authorized.
- [A-SEC-5] MUST NOT run repository code from an observe-only surface (the MCP `q` op, `ToolSession.query`, a plan's `q.pipe`); a stage that would run the test suite names the command instead.
- [A-SEC-6] MUST blank, one `*` per byte, the bytes beside a capped run stream's cuts that may belong to a cut secret (the run up to the nearest space, tab, line break, quote, `<` or `>` that ends the stored head, the one that starts the stored tail unless the tail starts a line, a private key's body whose BEGIN line was not stored, and every redaction match that crosses or touches those) in `ctx get` of its `run:` stream (CLI and MCP), the digest, `ctx search`, `ctx compress` and the blob it stores for `retrieve`, the inline `ctx run --json` and SDK tool result, and a semantic map's model view.
- [A-SEC-7] MUST say which bytes beside a capped capture's cuts it blanked: `note: bytes A:B redacted (*)` on a `ctx get` page (except a `--bytes` page too small to hold it and one byte), a `blanked:` line in `ctx search`, and a `blanked (*) by redaction:` line in the digest.

## Code verbs

- [A-REFS-1] MUST add to a semantic rung's `refs` answer for a Python symbol every Python member access of the name that the rung did not return, found with a parser (never in a comment, string or docstring), marked as added and counted in the engine label, and leave another language's answer as given.
- [A-REFS-2] MUST keep every row the engine returned ahead of added rows through every cap and later stage, and declare each drop with its own count.
- [A-REFS-3] MUST print `ctx refs`, `ctx q` and MCP `refs` output byte-identical to the ladder without the member pass when the engine already returned every access.
- [A-REFS-4] MUST declare, with a count and a command that finds the rest, any Python file the member pass could not parse and any scan it could not finish, without losing the engine's own answer because of one.
- [A-REFS-5] MUST print the member pass's NUL-byte and unparsed-file notes after the answer, naming files inline only while a note is at most 512 bytes; past that, the NUL-byte note names a `ctx get blob:` listing whose every command reads the file it names, and the unparsed-file note names no file, only its search.
- [A-REFS-6] MUST hold the engine's sites to the result budget (at least one shown), count the sites left out, and end an answer that cannot hold one site at a `ctx get blob:<id> --bytes 1:<n>` read of the whole answer.

## SDK worker and code evaluation

- [A-AGY-1] MUST, when the caller passes no policies, hand the Antigravity SDK a non-empty policy list with no rule named `allow_all`, keep workspace containment on, deny `run_command`, `ctx_repair` and `ctx_code` with a reason that names `--approve-commands`, and approve them by name only with that flag.
- [A-AGY-2] MUST name in the `--json` record the policy that applied, pass a caller's policies through unchanged, refuse policies together with `approve_commands`, and launch an orchestrated `antigravity-sdk` node without approval.
- [A-AGY-3] MUST compose the `code` tool profile as `full` without `view_file` and `search_dir` plus `ctx_code`, keep the system instruction byte-identical across profiles, and have the launcher refuse that profile without `--approve-commands` or with `--no-contain`.
- [A-AGY-4] MUST enable in a contained run only the native builtins ctx-agy names for its profile (`create_file`, `edit_file`, `finish`, and `view_file` in `command-output`).
- [A-EVAL-1] MUST return from `ToolSession.eval` the typed result `run` returns (inline or a digest with an address, exit status, timeout), count it as a call and not a retrieval, replay a durable key, stop the child on cancellation, and never read two different scripts as a re-run.
- [A-EVAL-2] MUST run an eval script in a fresh `python -I` process that never imports ctx, without credential-like environment names, recording `python3 -I -` and the script as a blob, with no host path in the manifest, the view, an error or a traceback.
- [A-EVAL-3] MUST give an eval script only ctx's corpus file set, minus credential files and session state, refuse any other path, read globs as `find_file` does and number lines as `ctx get` does.
- [A-EVAL-4] MUST quote the workspace root as `<ws>` in a `ws` refusal only where the path reaches the root, in any spelling `ws` accepts, and quote every other part of the path as typed.
- [A-EVAL-5] MUST refuse, in well under a second, with a `PermissionError` that names the limit and quotes the path by its length only, a `ws` path longer than 4095 bytes, one whose reading follows more than 40 symbolic links, or one that takes more than 262,144 name lookups.

## Waiting and deciders

- [A-WAIT-1] MUST return from an agent wait on a background job within the cache-aware slice (default 240 s, under the shortest prompt-cache lifetime) with a compact status, unless an explicit timeout is given or the slice is configured off.
- [A-WAIT-2] MUST wake a wait early only on output new to it (a prompt, a ready line, a requested match, a decider judgement), a requested stall, or completion, never on output a previous wait already reported.
- [A-DEC-1] MUST send nothing to a decision endpoint unless the account-home config sets the decider to `shadow` or `on`; a workspace or environment setting can only turn it off, lower it to `shadow`, or reduce what it sends and how often.
- [A-DEC-2] MUST fall back to the local wake rules, with byte-identical output (but for one line saying that an `--until` condition went unjudged), when the decider times out, errors, lacks a key or answers malformed.
- [A-HOOK-7] MUST steer a sleep-then-poll or a repeated status poll of a background job to one cache-aware wait where the host applies rewrites, and on Claude Code raise the Bash tool's timeout above the wait, or fit the wait inside a timeout the call set, so the host cannot kill it first; on another host, a call that sets a timeout of its own (which ctx can neither read nor raise) MUST be left as typed.

## Quality evaluation

Run at least four arms on CI debugging, incident logs, code search, and large structured API results:

1. raw inline;
2. post-hoc compression;
3. CTX digest plus retrieval;
4. source-side filtering plus CTX fallback.

Report zero-hop answer rate, evidence recall, final correctness, retrieval hops, model-visible tokens, cached/uncached input where available, and end-to-end latency.
