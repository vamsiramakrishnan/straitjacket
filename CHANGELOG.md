# Changelog

All notable changes to ctx-harness are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versioning is 0.x
with a minor bump per mechanism wave (see CONTRIBUTING.md).

## [Unreleased]

- **Antigravity: ctx asks far less when you allow every command.** With `command(*)` in the global settings and no deny or ask rule, ctx still asked about most commands it rewrites (anything with an option, a pipe or `&&`), which ended an unattended session. It no longer does. It still asks about a chain with a part it cannot analyse, such as `ctx run … && python -c '…'`. With any deny or ask rule nothing changes.
- **Opt-in: a broken test run ends sooner.** With `[tests] quick = true`, a pytest command for the whole suite runs the tests the last edit can reach first. If one fails, the run ends there; if they pass, the rest follows, so a green result is always the whole suite's. It uses pytest-testmon, which has to be installed in the project, and leaves suites under 30 seconds alone. It works on Claude Code and Antigravity, and on Codex for commands it runs through `ctx run` ([how](docs/CONFIGURATION.md#tests-fewer-tests-between-edits)).
- **A quiet pytest run is no longer reported as "tests: 0 · passed 0".** It happened when the warnings quoted a source line with an `=` in it. The exit code and the saved output were right.
- **Stopping an ACP worker that has already exited no longer fails** with a broken pipe error.

## [1.12.0] - 2026-12-28

- **Plugins for Claude Code, Codex and Antigravity.** Each installs ctx's hooks, skill and search tool from this repository, for every project at once ([how](docs/GETTING-STARTED.md#or-install-a-plugin)). ctx itself still has to be installed. A plugin's hook steps aside where the project's own settings already run the same one, and without ctx the plugin changes nothing and says so. They are generated from what `ctx setup` uses (`scripts/build_plugins.py`), and a test keeps them equal.
  - **Start fresh, on Claude Code.** When a new session would be cheaper within five requests, two buttons above the prompt offer it: **Start fresh** and **Not now**. The new session opens with what was said, as after `/clear`. `/fresh` does it at any time. It judges price only, so nothing happens without your choice.
  - Evidence: run on Claude Code 2.1.358 and Codex 0.180.0 against stand-in model APIs, and on Antigravity 1.6.4 with one real model call. *Not done:* no test in the Claude, Codex or Antigravity desktop apps, or on Windows.
- **Digests say the same in fewer words.** A run digest is about 20% shorter by default: status, size and what was omitted share the header line, each quoted line appears once, and the commands to read more share one line. In 112 small tasks per layout both gave 107 right answers, the short one for 35% fewer input tokens ([receipt](evals/digest-layout-2026-12-28.md)). The stored digest is unchanged, and `[budgets] digest_layout = "full"` delivers it as before. Scripts that parse the `coverage:` or `next:` blocks need `"full"`; the `[ctx run:… profile=…]` bracket is the same.
- **A re-run no longer claims "full evidence inline" when lines were left out.** It says the digest is fuller than last time, still not everything.
- **`ctx search runs:` searches every saved output**, newest first, and names the command that printed each match. `cmd:TEXT` and `exit:fail` narrow it, or list runs on their own. The skill mentions it; its body loads on use, so the prefix manifest was regenerated without a `PREFIX_VERSION` bump.
- **Agent SDK sessions are saved and searchable.** `ctx agent` keeps its messages as a transcript under a `run:` handle, with the exact messages beside it, and `ToolSession.record_messages` does the same for your own SDK app.
- **The website has a new home page and docs look.** By day it is typewriter paper, by night a long exposure of a rushing log, and the choice carries over between home page and docs. Any of the 20,001 lines of the field-needle log can be fetched on the page. In the dark docs, the current page is readable in the side menu again.

## [1.11.0] - 2026-12-27

- **`/clear` on Claude Code keeps what was said.** The new session opens with your earlier requests and the agent's closing replies, at most 9,000 characters, and without the files and command output that make a session expensive. In agent tests on sessions of 26 requests this passed 28 of 30 tasks that needed the old session, against 29 for staying and 6 for starting empty, at half the cost of staying. The two failures needed something seen only in command output. A second `/clear` starts empty; `[session] carry = "off"` turns it off. Run `ctx install claude` again to add the hook. See [Configuration](docs/CONFIGURATION.md#session-what-crosses-clear).
- **Opt-in log: would a new session have done?** With `[decider] sessions = "shadow"` in your account-home config, ctx asks a hosted decision model at each Claude Code prompt whether the request still needs the session, and records the answer without showing it to anyone. `ctx decide --session-report` compares the answers with what the agent did next. Off by default, with its own switch because it sends the words you typed, redacted ([configuration](docs/CONFIGURATION.md#shadow-log-would-a-new-session-have-done)).
- **Measured: what a new session loses.** In 48 small agent tasks per arm, a new session given the old one's messages passed 47; staying passed 48, and starting with nothing passed 24. After sessions of 26 requests, messages still carried what was said, but not what was only found in command output; passages picked by a decision model carried both (30 of 30 planted needs). On 445 task boundaries from four fresh repositories, the log's file question ranked needed sessions above unneeded ones with an AUC of 0.83. ctx does not carry messages over yet ([write-up](evals/session-switch-2026-12-27.md)).

## [1.10.0] - 2026-12-21

- **On Antigravity, a command asked about only for its output size runs captured once you approve it.** 1.9.0 asked about `apt-get install -y gcc`, `diff -u a b` or `mkdir -p b && make`, named the `ctx run` line that would bound the output, and then ran the raw command. In 10 metered Terminal-Bench runs (2026-12-21), 47 of 368 commands went that way and returned 235,388 characters, single installs and builds up to 44,151. The question is still asked. The approved line is now `ctx run --bg-after 240 --passthrough --shell -- '<the same command>'`, and the reason says so.
  - Asks about secrets, paths outside the workspace and container escapes are unchanged, and a deny rule of yours that the command could match still refuses it.
  - `ctx run` gives a command no keyboard input, so a line that may want some still runs as typed: `sudo`, a database shell, `… login`, `--interactive`, `apt-get install` without `-y`. So does every asked line with `[jobs] wait_slice_s = 0` or `steering = "deny"`, and on agy before 1.5.4.
- **Running a passing test or build command again no longer doubles the inline limit.** ctx took any re-run for a sign that its digest had hidden something, and raised the limit from 16 KB to 32 KB. After an edit, `pytest -rA` printed 26,000 characters of `PASSED` lines each time. A passing test, build or lint run now keeps the usual limit and prints the denser digest above it. A failing one keeps the raised limit.
  - Evidence for both items: hermetic tests (`tests/test_hook_ask_capture.py`), and the commands recorded in those runs put through the new hook: 37 of the 47 now carry a capture, for 224,226 of the 235,388 characters. *Not done:* no run of the native `agy` CLI, whose own prompt shows the ask; and `npm init` and `docker run -it`, which 1.9.0 already captures, still get no input.
- **The Antigravity SDK worker starts again, and refuses commands unless approved.** google-antigravity 0.1.24 refuses an agent that has write tools and no safety policy. `ctx-agy` passed `policies=[]`, so every `ctx-agy -p` launch, and every `antigravity-sdk` node of `ctx orchestrate`, failed in under a second before any model call. When the caller passes no `policies=`, the tools that run commands or code are now denied with a reason the model sees: `run_command` (with `--no-contain`, the native one), `ctx_repair` and `ctx_code`. A wildcard rule that is not named `allow_all` allows the rest, so the SDK keeps workspace containment on. `--approve-commands` (`run(..., approve_commands=True)`) approves those tools by name. A caller's `policies=` passes through unchanged, and passing both is an error. The `--json` record names the policy that applied: `confirm-commands`, `approve-commands` or `caller`. `ctx orchestrate` gives SDK nodes no approval, as it gives Claude Code and Codex nodes none. `evals/workflow_ablation.py`, whose tasks run commands, passes the flag, and `ctx wrap antigravity-sdk` names it.
  - A contained run now enables only the native builtins it names: `create_file`, `edit_file` and `finish`, plus `view_file` in the `command-output` profile, with subagents off, so a builtin a later SDK adds stays off too. 1.9.0 switched off only the tools ctx replaces, which left 0.1.24's other defaults on: `search_web`, `read_url_content`, `invoke_subagent`, `run_workflow`, `schedule` and `generate_image`. `--no-contain` keeps the SDK's default set.
  - `--timeout` bounds the whole model turn. In google-antigravity 0.1.24, `chat()` returns at once and the reply streams in through `text()`, which 1.9.0 left unbounded too: before the fix, a `--timeout 300` code-profile run went on until its runner killed it at 420 s. With `--timeout 40` the turn now stops at 41 s with `timed_out` true (live, below).
- **Read-only surfaces no longer run the test suite.** In a pytest-shaped workspace with no captured run, `fails last` ran `<python> -m pytest tests -q` in the workspace. It did so from the MCP `q` op and `ToolSession.query` as well, and from a plan's `q.pipe` once a query had loaded the stage. An unapproved `ctx-agy` run could therefore execute a `conftest.py`, or a workspace `pytest.py` that `-m` imports ahead of the installed pytest, written with the native file tools. Only the CLI's `ctx q` runs the suite now. Everywhere else the stage names the command and says that surface does not run tests.
  - Claude Code's hook no longer approves a `ctx q` whose `fails` stage can run the suite, as 1.9.0 approved `ctx q 'fails last'`. Only `fails run:<id>` is sure to read a captured run rather than run the suite. Such a line now gets no decision, so Claude Code asks as it does for any command. Every other `ctx q` stays approved.
  - A plan's `q.pipe` that comes out empty names the stage it went empty at, as `ctx q` does, and an empty `fails` says why. On the observe-only tier (`ctx_investigate`, the MCP `investigate` op, `ToolSession.investigate`) it says that surface does not run tests and gives the `ctx run -- python -m pytest tests -q` line. Under `ctx plan run` it says to add a `test.run` node before it. The conclusion line repeats that note (`none — f: no captured test run …`) instead of saying that no failing test locates in a changed symbol. The exception is a plan where a `test.run` node ran before the census join and the fact tier read a result from its output (failing tests, or a pass, fail or error). The node records that result as `derived_outcome`, and a re-derived run keeps it.
  - A plan's `fails`, `in-changed`, `decls` and `shared-cause` stages now validate in a fresh process. 1.9.0 rejected them as unknown stages until a query had loaded them.
- **Opt-in `code` tool profile for the SDK worker** (`--tool-profile code`). The launcher refuses it, with exit 2, without `--approve-commands` (which `ctx_code` needs) and with `--no-contain` (which has no ctx tools). The profile is `full` without `view_file` and `search_dir`, plus `ctx_code(script, timeout_seconds)`, backed by the new `ToolSession.eval` / `eval_model` (docs/TOOL-SDK.md).
  - The script runs in a fresh `python -I` process, fed on stdin and stored as a blob. The manifest records `python3 -I -` and an `eval` section (script blob, line count, file-list blob), so no host path reaches a manifest or a digest.
  - Exit status and timeout are typed as for `run`. Large output becomes a digest with a `run:` address. An eval counts as a call, not a retrieval.
  - The default timeout is 120 s, never above the per-call limit the run applies, and the docstring states both numbers.
  - The script gets `ws.files` / `ws.read` / `ws.search` / `ws.skipped` over the file set ctx's corpus sees. That set honours `.gitignore`, `.ctxignore` and the deny list, and leaves out credential files, `.ctx-session-reads/` and `.agdata/`. The parent computes it and hands it over through a temporary file outside the workspace.
  - Globs are read as `find_file` reads them, and lines are numbered as `ctx get` and `grep -n` number them.
  - `ws` opens only regular files, non-blocking. `ws.search` skips binary or unreadable files and lists each in `ws.skipped` and on stderr.
  - Errors name repo-relative paths. They quote the workspace root as `<ws>` only where the path reaches it, in any spelling `ws` accepts: as `os.getcwd()` gives it, as the session was opened, through a symlink, after `repo:`, `//`, `.` or `x/..`, or after parts that climb to `/`. A name that only looks like the root is quoted as typed (`srv/x.py` with the root at `/srv`). Absolute paths inside the workspace, `os.getcwd()` included, are accepted, and on POSIX a name containing a backslash reads.
  - Three limits bound what one path can cost. They are `ws`'s own and the same on every platform:
    - 4095 bytes (Linux's PATH_MAX, which counts the NUL);
    - 40 symbolic links followed (Linux's ELOOP count);
    - 262,144 name lookups.

    A path past one is refused in well under a second. The `PermissionError` names the limit and quotes the path by its length only: `ws.read(<a path of 5000 bytes>): longer than 4095 bytes, ws's limit (Linux's PATH_MAX)`. A path no file can have (a NUL byte, or a surrogate that escapes no byte) is refused like any path outside the set.
  - A traceback shows only the script's own frames.
  - Credential-like variables are left out of the script's environment. This keeps a script from printing a key by accident; it is not a security boundary.
  - The advice to print only the answer lives in the `ctx_code` docstring. The system instruction is byte-identical in every profile.
  - Why it is opt-in: the pre-registered comparison (12 runs, `gemini-4-hydrogen`; receipt `evals/agy-code-profile-2026-12-18.md`, with a model-free replay) did not meet its criteria. Scripts replaced grep-like calls in 4 of 4 runs, but correctness was undetermined (2 runs timed out), and the arms also differed in a system sentence.
- The evidence for the three items above is hermetic: a fake SDK that copies 0.1.24's safety check and policy precedence, real `python -I` children, and real planted `conftest.py` / `pytest.py` payloads. A live check on 2026-12-19 ran the launcher `ctx wrap antigravity-sdk` writes against google-antigravity 0.1.24 and `gemini-4-hydrogen`, once per case ([evals/agy-code-profile-live-2026-12-19.md](evals/agy-code-profile-live-2026-12-19.md), replayed by `python evals/agy_code_profile.py --live`). The default run started and the model quoted the refusal of `run_command`. With `--approve-commands` the command ran. `--tool-profile code --approve-commands` answered the T1 task exactly (14 of 14 call sites, 7 `ctx_code` scripts). Without approval the launcher refused `code` with exit 2. That first check ran before the native-builtin allowlist, the `q.pipe` notes and fresh-process validation, `ws`'s path spellings and limits, and the `--timeout` fix. A second check on the same page ran the pull request with those changes in, and with the `--timeout` fix for two of its three T1 runs, with the same results: the refusal quoted, the command run, T1 exact again (`P=1.00 R=1.00`, 7 scripts, in 823 s with three HTTP 503 retries from the provider), `code` refused without approval and with `--no-contain`, and `--timeout 40` stopping a code-profile turn at 41 s. The record names the commit each run used.
- *Not done* for the three items above:
  - The pre-registered comparison of the code profile was not re-run with the shipped profile. The profile ran live once, with no comparison, and the measured prototype differed from what ships (pathlib globs, hidden dot-files, unconfined reads, `splitlines` numbering).
  - The first live check did not include the native-builtin allowlist, the `q.pipe` notes and fresh-process validation, or `ws`'s path spellings and limits. The second ran the launcher, both policies and the code profile with them in, but checked none of them live on its own: that the allowlist keeps the other builtins off, for example. No decision of ctx's shell hook ran live on any host. Both live checks ran the SDK worker, which does not run those decisions. It does call the wrapper unwrapping the hook uses (`gate_policy.unwrap_argv`, which now also takes off `time -p`): `run_command` uses it to recognise re-runs, and `run_command` and `ctx_code` use it to size inline output. No live command had a wrapper for it to take off: in each check `run_command` was asked to run exactly `python3 -c "print(6*7)"`, and `ctx_code` ran each script as `python3 -I -`.
  - No live `ctx plan run`, and no live Claude Code session for the `ctx q` approval change.
  - `run_command`'s environment is not scrubbed, and `--approve-commands` approves it with the full environment.
  - `ws` still lists files such as `secrets.json` that the hook's secret-path guard flags.
  - A non-UTF-8 file name is dropped from `ws.files` in a git workspace and listed with U+FFFD under fd. Under fd, a name with a backslash is also listed with `/` (read from the code; fd was not installed here).
  - `run_command`'s default `timeout_seconds` is not capped by the per-call limit under `--task-id`.
  - The invocation schema has no `eval` key.
  - `ws.read` refuses a `pathlib.Path`.
  - The comparison's arm runner is not committed.
  - macOS was not run. `ws` applies 4095 bytes and 40 links there too, though macOS's own limits are lower (1,024 bytes, 32 links).
- **A grep that prints one line per file runs as typed.** 1.9.0 put `-m 25` into every single-file grep it steered, counts included. On Antigravity, `grep -c worker big.log` over a 20,000-line file ran as `grep -m 25 -c worker big.log` and printed 25. Claude Code with `steering = "rewrite"` got the same rewrite, and `steering = "deny"` refused the call on every host.
  - Now such a grep runs as typed on every host and in every steering mode. It must be over one existing regular workspace file, with options that print at most one line for it, and be the whole line or follow a `cd` the hook follows. `test -d sub && cd sub && grep -c foo f.js`, which 1.9.0 captured, runs as typed.
  - The options are `-c`/`--count`, `-l`, `-L` and `-q`/`--quiet`/`--silent`, their abbreviations, and clusters such as `-nc` and `-Hc`. They are read as GNU grep 3.11 reads them: a cluster ends at an option that takes a value (`-ec` is the pattern `c`, `-C3` is context 3), and an ambiguous abbreviation is grep's own error.
  - The line is captured whole instead in these cases:
    - an ambiguous abbreviation;
    - the shell would expand or drop one of grep's words (an unquoted glob, `~`, `#`);
    - grep reads standard input or a second file (`-`, `-f`, `--exclude-from`);
    - `--help` or `-V` among the options;
    - the operand is a directory or a missing file.
  - An outside, secret or device path, a path the hook cannot place, and a file grep reads by option get the Read tool's decision. `grep -c --exclude-from=.env worker big.log`, which 1.9.0 capped, is asked about (refused on Codex).
  - The `-m 25` cap on a plain grep (`grep PATTERN FILE`, `-e PAT FILE`, `-f F FILE`) now goes in right after the word `grep`, and the rest of the line runs as typed. 1.9.0 rebuilt the line from the words left after removing wrappers and assignments. So `LC_ALL=C grep -i 'école' u.txt` lost its locale and matched ÉCOLE, `sudo` was dropped, and `env --chdir=sub grep TODO notes.txt` read a different notes.txt.
  - The cap's reason is one line. It says grep stopped after 25 matching lines (with `-v`: lines that do not match), and gives the `grep -c` line that counts them all and the `ctx run` line that returns them. On Claude Code with `steering = "rewrite"` it also goes to the model as context. 1.9.0 showed 25 of 40 matches there with no sign of the rest.
  - A grep's own `-m N`, with N at most 25, now runs as typed, except under `steering = "deny"`. 1.9.0 captured it on Antigravity and refused it on dsh.
  - The cap and a grep's own `-m` are trusted only where they bound what grep prints. All of these must hold:
    - the grep is the whole line (also behind `sudo` or `time`);
    - there is no `-o`, `-z`, `-a`, `--binary-files=text`, `--color` or trailing context, and `-B` is at most 14;
    - the output fits `max_inline_bytes` (16,384 by default), counted with grep's prefixes and group separators by reading up to 4 MiB of the file.

    Anything else is captured whole. `grep foo huge.log` over a 5 MB file, which 1.9.0 capped on Claude Code under `rewrite`, becomes `ctx run --passthrough --shell -- 'grep foo huge.log'`.
  - These cases are now captured whole instead of capped:
    - trailing context (`-A`, `-C`, `-NUM`): with `-m`, grep prints matches after the 25th as context lines;
    - an option after the file (`grep worker big.log -c`): under `POSIXLY_CORRECT` grep reads it as a second file, and the hook cannot see that variable;
    - a grep behind `env` with an option, or behind `bwrap`;
    - every steered single-file grep on opencode, hermes and omp, whose plugins apply a rewrite's arguments and drop its note;
    - every steered single-file grep on Antigravity 1.5.4 and later. agy applies a rewrite as an `allow` with an `overwrite` and shows the model its own fixed notice and the output, not the reason (the live 1.5.5 record, evals/agy-rewrite-live-2026-11-11.md). So a capped line showed 25 matching lines and nothing about the rest. Legacy Antigravity and dsh get a refusal whose reason names the capped line, the `grep -c` line and the capture.
  - Audited and left unchanged: the `ctx run --passthrough` capture (runs the line verbatim, keeps the child's exit status), the native Grep `head_limit` (content mode only), the read windows (each names `ctx get --lines`), `--bg-after`/`--timeout` steering, and collapse.
  - The evidence is hermetic. Hook payloads for Claude Code, Antigravity, Codex, opencode, hermes and omp go through the hook, and where a test says so the result is executed with GNU grep. docs/HOST-CAPABILITIES.md lists the shapes the cap reaches.
  - *Not done:*
    - No live run on Antigravity, opencode, hermes or omp.
    - The note does not reach the model through those three hosts' PostToolUse output; their after-hook payloads were not available to check.
    - The Read narrowing on opencode, hermes and omp (a 240-line `limit`) still drops its note the same way.
    - The option table is GNU grep's; BSD and busybox grep were not checked.
    - `head -n N` of a file with a very long line runs as typed and is not bounded by bytes, as in 1.9.0: `head -n 2 big.js` prints a 2 MB first line.
- **The hook judges a read where the program opens it, and asks when it cannot tell which directory that is.** 1.9.0 let each of these run as typed on Antigravity and dsh, with no decision on Claude Code and Codex, while the command read a file outside the workspace or a secret: `command cd .. && head -n 3 outside.txt`, `cd nosuchdir; head -n 3 ../outside.txt`, `CDPATH=/ cd etc && head -n 3 hosts`, `head -n 3 link/../outside.txt`, `head -n 3 ~+/../outside.txt`, `cd .. && head -n 3 /proc/self/cwd/outside.txt`, `env --chdir=link/.. head -n 3 outside.txt`, `ctx run --cwd link/.. -- head -n 3 outside.txt`, `timeout --signal KILL 5 head -n 3 ../outside.txt`, `find $(pwd)/.. -exec head -n 1 {} \;`, `export -p; cat .env` and `ctx run cat .env`. Each is now asked about on every host, and refused on Codex, which has no ask.

  In this item, *asked everywhere* means just that. *Asked on Antigravity and dsh* means the hook gives Claude Code and Codex no decision, so their own permission rules apply. *Captured* means Antigravity runs the line through `ctx run --passthrough`, dsh and Antigravity's legacy payload refuse it and name the `ctx run` line to use, and Claude Code and Codex get no decision. docs/TROUBLESHOOTING.md gives each host's decision for the lines below, with more spellings.
  - **Directory.** The hook follows a `cd` to one literal existing directory, also behind `NAME=VALUE`, `command` or `--`, with `-P` or `-L`, and as `cd "$PWD/sub"`. It follows it through `;`, `&&`, `||`, `|` and newlines, and into subshells, groups, `$(…)`, backticks and the bodies of loops and `if`. A subshell or a substitution keeps its own `cd`. Quoted text is not read as shell structure. So `(cd sub && cat a.txt)`, `cd sub && for f in *.txt; do head -n 1 "$f"; done`, `cd sub && grep -n "for" a.txt` and `echo $(cd /etc && pwd); cat a.txt` are captured, as in 1.9.0, and `(cd .. && cat outside.txt)` is asked everywhere. `cd -P` resolves links before `..`. `cd -L` takes `..` from the name as written when every name before it is a directory. The directory is lost:
    - after `builtin cd`, `pushd`, `popd`, `cd -`, `cd` alone, `cd ~`, a `cd` to a name made at run time, and `chdir` as the word a part runs;
    - after a plain `cd` whose `..` comes after a link (`cd sub/lnk/..`), which bash takes the other way under `set -P`;
    - after a `cd` that may fail or may not run (behind `!`, `time` or `||`, in a pipeline, behind an assignment to `CDPATH`, `OLDPWD`, `HOME` or `PWD`, or with a redirection that may fail), and at the end of the `&&` list that holds it;
    - after a part that names `PWD`, `OLDPWD`, `CDPATH`, `HOME` or `BASH_ENV` other than as `$NAME` or `${NAME}`, outside quotes or as an argument of a builtin that sets names (`unset CDPATH`, `HOME=/tmp npm test`, even `grep -n HOME README.md`; `CDPATH= cd sub` is followed);
    - after a group whose `cd` moves the shell past its end (`{ cd sub; }; cat a.txt`), and on the whole line when a loop or `if` holds a `cd` or one of those names;
    - on the whole line when a line with a `cd` also holds `$((…))`, `((…))`, a function definition, a background `&`, `&>`, a `{fd}` redirection, a comment, a here-document, `exec` or `set -r`, whose structure the hook does not read (`case` leaves the line unsplit instead: asked on Antigravity and dsh); on a line with a here-document, a `cd` in quotes counts too (`cat > out.txt <<EOF` … `EOF`, then `echo "cd .."; cat a.txt`);
    - after a part whose program is a word made at run time; after `eval`, `source`, `.`, `alias`, `trap`, `enable` and `declare -n`; after `mapfile` or `readarray` with a `-C` callback; and after a builtin that sets a name the hook cannot read: `read`, `mapfile` or `readarray` whose name is made at run time (`read "$N"`, `read -r x$i`, `read -$o x`), or `export`, `declare` and the like with a name that is not literal (`export C${X}DPATH=/x`). The other words of `read` and `mapfile` are not names: `read -r x < "$f"; cat a.txt` and `read -p "go? " x; cat a.txt` are captured, as in 1.9.0.

    A relative read after that is asked everywhere, with the reason "ctx cannot tell whether this path resolves outside the active workspace", except the reads listed in the fifth *Not done* item. The shell opens a part's own redirections before the part runs, so `mapfile -t L < a.txt; echo "${L[0]}"` is captured, as in 1.9.0.
  - **`$PWD` and `~+`** name the directory the hook follows, in a flat list of simple commands only. They name none on a line that is not a flat list (`for f in a.txt; do head -n 3 "$PWD/$f"; done`, `(cd sub && head -n 3 "$PWD/a.txt")`), that names `PWD` other than as `$PWD` or `${PWD}`, that holds arithmetic (`$[...]`, an array subscript, `let`), or that has `unset`, `export`, `declare`, `typeset`, `readonly`, `local`, `read`, `printf`, `mapfile`, `readarray`, `getopts` or `wait` with an option or a word that is not literal. A path through `$OLDPWD`, `~-` or a `PWD` expansion the hook does not compute is asked about wherever it stands.
  - **Links.** A read path, a `cd` target and a wrapper's directory are resolved where the kernel opens them, links first, so `..` after a link climbs from the link's target. A path the hook cannot resolve that way is asked about as outside the workspace, on the Read tool too: one holding a NUL or a lone surrogate, one reaching `/proc` as written or through a link, or one past 40 links. So `cd -P sub/lnk/.. && cat a.txt`, with `sub/lnk` pointing at the workspace, reads beside the workspace and is asked everywhere; 1.9.0 captured it.
  - **Wrapper directories.** The hook judges where a wrapper runs its program: under `env -C`/`--chdir`, `sudo -D` or `run0 -D`, in that directory; under `sudo -i`, in the target user's home; under `ctx run --cwd`, in the directory ctx resolves from the root it finds where it starts, so `cd .. && ctx run --cwd . -- head -n 3 outside.txt` is asked about. The hook finds that root as ctx does: a `ctx.toml` file, a `.git` directory or a `.git` file that starts with `gitdir: `, at any depth. It loses the root where ctx would ask git, and on a line that names one of those markers or may change files before ctx starts: a part other than a `cd` or a test, or a `>`, `<(`, `$(` or backtick (`cd sub && rm ctx.tom? && ctx run --cwd . -- …`). A `ctx run` inside another, or behind `find -exec`, starts where the outer one runs it.

    A shell's here-document or here-string script behind one of these wrappers starts in the wrapper's directory. So `env -C .. bash <<EOF` with `head -n 3 outside.txt` in the body is asked everywhere, where 1.9.0 captured it, and `env -C sub bash <<EOF` with `cat ../a.txt` gets no read question (it is asked on Antigravity and dsh as a wrapped shell, see *Unvouched parts*). Behind `sudo -i`, or a directory the hook cannot name, the script starts lost. A directory the hook cannot name (`env -C "$X"`) loses where the program reads, and so does a `find -exec` under a start point it cannot expand or reads with `-files0-from`. find's start points are read behind its leading options (`--`, `-D`, `-O`) and after a `,`; in 1.9.0, `find -- .. -exec cat {} +` ran as typed on Antigravity and dsh. `ctx run COMMAND` without `--` is judged as `ctx run -- COMMAND`.
  - **Wrapper options** are read as each wrapper reads them, so an option's value is not taken for the program. `sudo -n cat big.log` and `env -C sub grep -n worker big.log`, which 1.9.0 asked about on Antigravity and dsh, are captured. An option that picks the program keeps the wrapper as the program and is asked about on Antigravity and dsh: `env -S'cat big.log'` and `env -P./bin head -n 3 a.txt` ran as typed there in 1.9.0. On a line with a wrapper 1.9.0 did not read through (`time -p`, `sudo -n`, `env -C DIR`, `env -u NAME`), wherever the wrapper stands (after `!`, `{`, `(`, a keyword, another part or a backslash-newline), three things the hook does not judge keep 1.9.0's question on Antigravity and dsh: a path made at run time (`sudo -n cat $(echo ../outside.txt)`, `ls; time -p cat $(echo ../outside.txt)`), a count of a file outside the workspace or of such a path (`time -p wc -l $(echo ../outside.txt)`, `env -u X wc -l ../outside.txt`), and a function fed a here-document (`time -p f() { bash; }; f <<EOF`). The exceptions are in the fourth *Not done* item.
  - **Files read by option** get the Read tool's decision: grep `-f`/`--exclude-from`, diff `--exclude-from`/`-X` and rg `--ignore-file`. A FIFO named there is asked everywhere. 1.9.0 captured `rg --ignore-file` with a FIFO on Antigravity, capped `grep --exclude-from` with one through its `-m 25` rewrite, and gave Claude Code and Codex no decision for those or for diff's.
  - **Redirections** are taken off before the program is looked for, wherever they stand and however they are spelled, on a line the hook can split. A file redirected in is judged whatever the program is, since the shell opens it: into a reader, or into a group (`{ cat; } < f`), as the reader's operand; into any other program, where the hook can place it, so a file outside the workspace or a secret is asked about. A relative file where the directory is lost, and a device, are left unjudged, so `cd "$D" && wc -l < a.txt` and `tr -dc a-z < /dev/urandom | head -c 8` are captured, as in 1.9.0 (see *Not done*). 1.9.0 captured each of these, while it read the file beside the workspace: `<& 0 cat ../outside.txt`, `{fd}<a.txt cat ../outside.txt`, `cat<a.txt ../outside.txt`, `2>/dev/null bash -c 'cat ../outside.txt'`, `<<EOF bash` with `cat ../outside.txt` in the body, `head -n 3 '>' ../outside.txt` (a quoted `'>'` is a word), `tr -d z < ../outside.txt`, `read x < ../outside.txt`, `cd sub && while read l; do echo "$l"; done < ../../outside.txt`, and `<& 0 source s.sh; head -n 3 outside.txt`, `{fd}<a.txt source s.sh; …` and `source<a.txt s.sh; …` where `s.sh` runs `cd ..`. Each is now asked everywhere. So is `time -p source s.sh; cat outside.txt`, which 1.9.0 asked about only on Antigravity and dsh: `time` with `-p` (and `--`) is taken off like `time` alone.
  - **Here-documents.** A here-document is the script of the shell that runs it. The hook finds that shell past assignments, whatever their values hold, past redirections and the wrappers it unwraps (`env`, also its `-S` string, `command`, `exec`, `nice`, `nohup`, `timeout`, `time -p`, `sudo`; a long option that may be an abbreviation is read both ways), under quotes (`"bash"`, `b\ash`), as `rbash`, as the shells of `busybox` (`busybox sh`, `ash`, `bash`, `hush`), and as a variable that names a shell (`$SHELL`, `${SHELL:-bash}`, `$BASH`, `$0`). A bare `busybox <<EOF` is not a shell and is captured, where 1.9.0 asked everywhere; busybox 1.36.1 prints its help and reads nothing there.
    - Two kinds of shell take the body as input and do not run it. One is a shell given a script file: a word the shell takes as written that names a regular file, found from where the command runs without passing through `/dev` or `/proc`. The other is a `-c` script of plain words (no `$`, backquote, glob, brace or `~`) that sets no variable and whose programs only copy, sort or count their input (`cat`, `tee`, `sort`, `wc`, …; not `jq` or a checksum program). Either has its body judged as the script after all when a pipe follows it on the line, or when another part of the line runs a shell, `source`, `.`, `eval`, a wrapper, a runner or a program named by a path, sets a variable, or names a file the shell writes. So `bash -c 'cat > out.txt' <<EOF` and `bash s.sh <<EOF`, with `cat ../outside.txt` as text in the body, are captured, where 1.9.0 asked everywhere, and a `$(…)` in such a body is still judged. Every other shell has its body judged as 1.9.0 judged it: `bash /dev/stdi? <<EOF`, `bash "$f" <<EOF`, `bash -c 'cat' <<EOF | bash` and `bash -c 'cat > s.sh' <<EOF && bash s.sh`, with `cat ../outside.txt` in the body, are asked everywhere, and `bash -c 'cat $(cat)' <<EOF` with a path in the body is asked on Antigravity and dsh. A line 1.9.0 asked about only because of such a body now gets the decision of its other parts, so a hole those parts already had in 1.9.0 can show (*Not done*).
    - `source` or `.` of the standard input reads the here-document as a script too: `/dev/stdin`, `/dev/fd/0`, `/proc/self/fd/0`, `/proc/thread-self/fd/0`, `/proc/$$/fd/0`, `/proc/$BASHPID/fd/0`, `/proc/PID/fd/0` or `/proc/PID/task/TID/fd/0`, also with `//`, `/./` or `fd/../fd` in the path, and any operand that is not a plain word naming a regular file outside `/dev` and `/proc` (`. /dev/std[i]n <<EOF`, which 1.9.0 captured with `cat ../outside.txt` in the body). A shell or `source` given `/dev/fd/N` or `/proc/self/fd/N` reads the here-document or here-string on descriptor N (`. /dev/fd/3 3<<EOF`, `bash /dev/fd/3 3<<< '…'`).
    - The delimiter is the word with its quotes taken out (`<<\EOF`, `<<E"O"F`, `<<'E O F'`, `<<E\ O`). A `$'…'` or backquoted delimiter leaves the line unsplit, since bash and dash read `<<$'EOF'` differently: it is asked on Antigravity and dsh, as in 1.9.0.
    - A literal here-string a shell reads is its script as well. It starts where the shell runs and follows its own `cd`, as a `-c` script does: `bash <<< 'cat ../outside.txt'` and `cd .. && bash <<< 'cat outside.txt'` are asked everywhere, while `cd sub && bash <<< 'cat a.txt'` is asked on Antigravity and dsh as a line ctx cannot split, as in 1.9.0. The command substitutions in a here-string's word fed to any other program are judged as a body's are (`cat <<< "$(cat ../outside.txt)"`).
    - In a body under an unquoted delimiter, each `$(…)` and backtick runs before the program reads the body. It is judged for what it reads and against the safety rules (a secret, a device a reader opens), in a subshell that starts where the command runs and follows its own `cd`: `cat <<EOF` with `$(cd .. && cat outside.txt)` in it is asked everywhere. Two exceptions: a relative read where the directory is lost is not judged (fifth *Not done* item), and a shell behind options ctx does not read, or with a script ctx cannot split, is put to you as written (see *Unvouched parts*). Under any quoted delimiter the body is data. A `cd` in a body no shell runs moves nothing: `cat > build.sh <<'EOF'` with `cd sub && make` in the body, then `cat a.txt`, is captured.
    - The script of a shell named any other way than plainly gets the decision of its own parts. A read outside the workspace or a secret is asked everywhere. A part ctx asks about alone (`apt-get update`, `rm -rf build`) makes the line asked on Antigravity and dsh. A script that holds neither is captured as a variable or with a backslash (`$SHELL <<EOF` with `python3 train.py`), and asked on Antigravity and dsh behind a wrapper or in double quotes (see *Unvouched parts*). A relative read after a `cd` in such a script, or before it on the line, is not judged (fifth *Not done* item). A command word in a body judged as a script that names a secret is asked about as a secret (`bash <<EOF` with `.env` in the body; see *Not done*).

    1.9.0 captured each of these, while it read the file beside the workspace: `env bash <<EOF`, `"bash" <<EOF`, `X='a b' bash <<EOF`, `$SHELL <<EOF`, `$0 <<EOF`, `rbash <<EOF`, `. /dev/stdin <<EOF`, `source //dev/stdin <<EOF`, `source /proc/$BASHPID/fd/0 <<EOF` and `. /dev/fd/3 3<<EOF` with `cat ../outside.txt` in the body, and `cat <<EOF` with `$(cat ../outside.txt)` in it. It asked about `bash <<< 'cat ../outside.txt'`, `bash /dev/fd/3 3<<< 'cat ../outside.txt'`, `bash <<\EOF` and `cat <<< "$(cat ../outside.txt)"` only on Antigravity and dsh. Each is now asked everywhere. What a body's substitution prints does not change the line's decision: `git commit -F - <<EOF` with `$(git log -1)` in the body is still captured.
  - **Names bound again, `BASH_ENV` and aliases.** A variable bound again holds each value it may hold, and the hook judges every one: after a `for` or `select` list, `unset`, `printf -v` with a literal `%s` format, `+=`, an assignment among other words of `export`, `declare`, `local`, `readonly` or `typeset`, and an assignment in front of a special builtin. So `f=a.txt; for f in ../outside.txt; do :; done; cat "$f"`, `f=a.txt; unset f; cat "${f:-../outside.txt}"` and `printf -v f '%s' ../outside.txt; cat "$f"`, which 1.9.0 captured, are asked everywhere. The file `BASH_ENV` names (`ENV` for an interactive `sh`) is judged as a read when it stands in front of a shell or is assigned before a later part runs one: `export BASH_ENV=../outside.txt; bash -c true`, which 1.9.0 ran as typed, is asked everywhere, and `export BASH_ENV=.env; bash -c true` is asked as a secret. An alias defined on one line and used on a later one is judged by its value there: `alias c='cat ../outside.txt'`, then `c` on the next line, which 1.9.0 asked about on Antigravity and dsh, is asked everywhere.
  - **Unvouched parts.** A line that joins a part ctx does not vouch for to a part whose output ctx would capture is asked on Antigravity and dsh. The reason names the part and a `ctx run --shell -- '…'` line that runs the whole with bounded output. Such parts are a part ctx asks about alone (`rm`, `cp`, `mv`, `sh c.sh`); git subcommands that change something or reach the network (`add`, `commit`, `checkout`, `switch`, `fetch`, `pull`, `push`, `stash` other than `list` and `show`, and `branch`, `tag`, `remote` or `config` that make, delete or set); `mkdir`; `touch`; a `sh -c` script; a `find` that deletes, writes or runs a program that is not a reader (`-delete`, `-ok`, `-fprint`, `-exec rm`); and ctx's own commands other than those below (`ctx run -- git push`, `ctx job ID --kill`, `ctx plan`). 1.9.0 ran `git add -A && git status` and `git pull && npm install` as typed there. Three kinds of part do not count:
    - a part inside a word's `$(…)` or backticks, whose output becomes the word (`git commit -m "$(cat <<'EOF' … EOF)"` runs as typed);
    - a part that prints nothing and only sets shell state (`:`, `set -euo pipefail`, `export CI=1`, `unset`, `unalias`, `shopt -s`, `alias N=V`);
    - a part that capture does not take in but that needs no question: a read-only git query (`git branch -a`, `git stash list`, `git tag -l`, `git remote -v`, `git config --get user.name`, `git worktree list`, `git merge-base`, `git clean -n`), `ctx view`, `ctx map`, `ctx job` without `--kill`, `--announce` or `--until`, a `ctx run -- X` whose X alone needs no question, a `find … -exec` of a reader (`wc`, `cat`, `grep`, `md5sum`, …) that meets no secret, link out or file that is not regular, and a runner or workspace script whose output goes to a workspace file (`npm test > test.log 2>&1; grep -n FAIL test.log`). It must run in the workspace behind no wrapper that moves or elevates it (`sudo git branch -a` counts), and send its output only to another stream, `/dev/null` or a workspace file that is not a secret, `ctx.toml` or under `.git`. It counts again when another part of the line names a place outside the workspace or a secret, or spells an expansion (`git branch -a && echo "$HOME"`). Otherwise such a line gets 1.9.0's decision: it runs as typed, or is captured (`git tag -l 2>&1 | tee tags.txt`).

    These are put to you the same way, and the reason says which:
    - a shell script ctx cannot find among the shell's options (`bash -o pipefail -c '…'`) or cannot split (`bash -ec 'case …'`), with or without a redirection, also alone in `( )`, `{ }`, a `for` loop or a here-document body's substitution. 1.9.0 asked about a shell behind options on Antigravity and dsh, as an unknown output bound, only when it stood alone with no pipe or redirection (`bash -o pipefail -c 'cat a.txt'`); it captured it with a pipe or a redirection, and alone in `( )`, `{ }`, a `for` loop or a body's substitution;
    - a shell behind a wrapper or in double quotes reading a here-document (`sudo bash <<'EOF'`, `env CI=1 bash <<'EOF'`, `timeout 60 bash <<'EOF'`, `env busybox sh <<EOF`), as plain `bash <<EOF` was in 1.9.0;
    - a shell named `$SHELL`, `${SHELL…}`, `$BASH` or `$0`, or behind `env`, whose `-c` script or here-document `bash` would get asked about (`$SHELL -c 'rm -rf dist && npm run build'`, `$SHELL <<EOF` with `apt-get update`, `$SHELL -c 'cat $(cat)' <<EOF`);
    - `source` or `.` of a here-document through the standard input or `/dev/fd/N`, whatever the body (`source /dev/stdin <<EOF` with `X=1`), as `source s.sh` is.

    A redirection on a part that runs as typed alone (`mkdir`), or on a shell behind options, does not hide it: `mkdir -p out 2>/dev/null; cat a.txt` is asked on Antigravity and dsh. On a part ctx asks about alone, a redirection to `/dev/null` still does (see *Not done*). Claude Code and Codex get no decision for any of these, since their output gate bounds what a command prints. docs/TROUBLESHOOTING.md ("part of this command is something ctx cannot vouch for") says what to write instead.
  - **Refusals.** The `ctx run` line a refusal names keeps a leading `!` in front. When an `env`, `sudo` or `doas` option or `bwrap` in front of the program can change what it reads, the line is named whole: `time` with its options stays in front and assignments go behind `env`, so it runs what was typed. For `time -p FOO=1 env -C sub cat big.log`, 1.9.0 named `ctx run -- -p FOO=1 env -C sub cat big.log`; it now names `time -p ctx run -- env FOO=1 env -C sub cat big.log`. Any other line is named as its program alone, without the wrappers and assignments in front (see *Not done*).
  - **Stricter on purpose.** These lines read only inside the workspace and now get a question they did not get in 1.9.0. Each comes with what to write instead, which gets no question. docs/TROUBLESHOOTING.md has them as tables with more spellings.
    - Captured in 1.9.0 (run as typed where marked), now asked everywhere (refused on Codex), because the hook cannot tell which directory the read is in:
      - `cd -`: `cd .. && cd - && cat a.txt` (write `cat a.txt`);
      - a `cd` to a name made at run time: `cd "$(git rev-parse --show-toplevel)" && head -n 5 a.txt`, run as typed (write `head -n 5 a.txt` from the top of the workspace);
      - `&>` or `&>>` on a line with a `cd`: `cd sub && cat a.txt &>/dev/null` (write `>/dev/null 2>&1`);
      - a comment, a background `&`, `$((…))`, a function, a `{fd}` redirection, a here-document, `exec` or `set -r` on a line with a `cd`: `cd sub && cat a.txt # show it` (write `cat sub/a.txt # show it`);
      - a `cd` in a loop, an `if` or a group, read after it: `if cd sub; then cat a.txt; fi`, `{ cd sub; }; cat a.txt` (write `cat sub/a.txt`, `cd sub; cat a.txt`);
      - a plain `cd` with `..` after a link: `cd sub/lnk/.. && cat a.txt` (write `cd -L sub/lnk/..`);
      - the end of an `&&` list that holds a `cd`: `make && cd sub; cat a.txt` (write `make && env -C sub cat a.txt`);
      - `$PWD` on a line that is not a flat list or may set `PWD`: `(cd sub && head -n 3 "$PWD/a.txt")` (write the read without `$PWD`);
      - a wrapper directory or `find` start point named by a variable: `env -C "$X" head -n 3 a.txt` and `env -C "$X" bash <<EOF` with `cat a.txt` (write the directory: `env -C sub cat a.txt`, which 1.9.0 asked about on Antigravity and dsh), and `find "$DIR" -name '*.txt' -exec head -n 1 {} \;`, run as typed (write `find sub …`);
      - a part that names `CDPATH`, `HOME`, `OLDPWD`, `PWD` or `BASH_ENV` before the read: `HOME=/tmp npm test; cat a.txt` (write `cat a.txt; HOME=/tmp npm test`), and a `-c` script behind `BASH_ENV`: `BASH_ENV=sub/a.txt bash -c 'cat a.txt'` (write `bash -c 'cat a.txt'`);
      - `alias`, `declare -n`, a `mapfile -C` callback, or a builtin that sets a name it cannot read, before the read: `alias ll='ls -l'; cat a.txt`, `read -r "$n" < a.txt; cat a.txt`, `export C${X}DPATH=/x; cat a.txt` (put the read first: `cat a.txt; read -r "$n" < a.txt`);
      - `/proc/self/cwd`: `head -n 3 /proc/self/cwd/a.txt`, run as typed, is asked as outside (write `head -n 3 a.txt`);
      - `ctx run --cwd` beside another part: `git status && ctx run --cwd sub -- head -n 3 a.txt` and `ctx run --cwd sub -- cat a.txt && cat big.log`, run as typed (write `git status && head -n 3 sub/a.txt`, or the `ctx run` on its own).
    - Asked on Antigravity and dsh in 1.9.0, now asked everywhere (refused on Codex) for the same reason:
      - `pushd`: `pushd sub && cat a.txt` (write `cd sub && cat a.txt`);
      - `source`, `.`, `eval` or `trap` before a read: `source .venv/bin/activate && cat a.txt` (write `cat a.txt` as its own command; to run the virtualenv's Python, `.venv/bin/python …`);
      - a here-document script on a line with a `cd`, or with a `cd` in it: `cd sub && bash <<EOF` with `cat a.txt` (write `cd sub && bash -c 'cat a.txt'`);
      - `((…))` or a loop that holds a `cd`: `while true; do cd sub; break; done; cat a.txt` (write `cat sub/a.txt`);
      - a `-c` script that starts lost, in a restricted shell or behind a wrapper option: `rbash -c 'cat a.txt'`, `bash -r -c 'cat a.txt'` (write `bash -c 'cat a.txt'`), `env -C sub sh -c 'head -n 3 a.txt'` (write `env -C sub head -n 3 a.txt`).
    - Captured or run as typed in 1.9.0, now asked on Antigravity and dsh, with no decision on Claude Code and Codex (see *Unvouched parts*):
      - an unvouched part joined to a captured one, also behind `env CI=1`, `timeout`, `nice`, `command` or `sudo`: `git add -A && git status`, `git pull && npm install`, `mkdir -p out; cat big.log`, `touch src/__init__.py && pytest -q`, `git commit -m "$(cat <<'EOF'` … `EOF` `)" && git log --oneline -1`, `mkdir -p src/utils && cat > src/utils/__init__.py <<'EOF'`, `find . -name '*.pyc' -delete && pytest -q`, `sudo git branch -a && git status`, all run as typed (write `git add -A && ctx run -- git status`, or two commands);
      - the same with a redirection on the unvouched part: `git stash 2>/dev/null; cat a.txt` and `git add -u 2>&1 | tee build.log`, captured, and `rm -rf build > x.log 2>&1; cat x.log`, run as typed (write `git stash 2>/dev/null; ctx run -- cat a.txt`, or `ctx run --shell -- '…'`);
      - ctx's own commands that count: `ctx run -- git push && git status`, `ctx job ID --kill && cat big.log`, `ctx plan … && git status`, run as typed (write `git push && ctx run -- git status`);
      - a part that needs no question beside one that spells an expansion: `git branch -a && echo "$HOME"`, run as typed (write `git branch -a; ctx run -- echo "$HOME"`);
      - a `sh -c` script joined to a captured part: `cd sub && git status && sh -c 'wc -l a.txt'`, run as typed (write `wc -l a.txt` without `sh -c`);
      - a shell behind options with a pipe or a redirection, alone in `( )`, `{ }`, a `for` loop or a body's substitution, or with a redirection joined to a captured part: `bash -o pipefail -c 'make | tee log'`, `bash -o pipefail -c 'pytest -q' 2>&1`, `{ bash -o pipefail -c 'npm test'; }`, `bash -o pipefail -c 'npm test' 2>/dev/null; echo done` (write `bash -c 'set -o pipefail; …'` with the rest as typed);
      - a shell script ctx cannot split: `bash -ec 'case x in x) cat a.txt;; esac'`, also in `{ }` (write `ctx run -- bash -ec '…'`);
      - a wrapped or double-quoted shell reading a here-document: `sudo bash <<'EOF'` with `apt-get update`, `env CI=1 bash <<'EOF'`, `timeout 60 bash <<'EOF'`, `env busybox sh <<EOF`, `"bash" <<EOF` (write `ctx run -- sudo apt-get update`, `env CI=1 bash -c 'npm ci && npm test'`, `timeout 60 bash -c 'npm test'`);
      - a shell named by a variable, or behind `env`, whose script `bash` would get asked about: `$SHELL -c 'rm -rf dist && npm run build'`, `$0 -c 'rm -rf build'`, `$SHELL <<EOF` with `apt-get update`, `$SHELL -euo pipefail -c 'npm ci && npm test'`, `$SHELL -c 'cat $(cat)' <<EOF` with `a.txt` in the body (write `ctx run --shell -- 'rm -rf dist && npm run build'`, `$SHELL -c 'set -euo pipefail; npm ci && npm test'`, `cat a.txt`);
      - `source` or `.` of a here-document: `source /dev/stdin <<EOF` with `X=1`, `. /dev/std[i]n <<EOF` with `ls` (write the body as commands);
      - `rbash <<EOF` with `cat a.txt` (write `bash -c 'cat a.txt'`).

    A device a reader opens in a here-document body's substitution (`cat <<EOF` with `$(head -c 5 /dev/zero)` in the body), which 1.9.0 captured, is asked everywhere, as `head -c 5 /dev/zero` on its own line was in 1.9.0.
  - The evidence is hermetic. Hook payloads for Claude Code, Codex, Antigravity (both payload shapes) and dsh go through the hook, with the lines run under bash 5.2 and dash where a test says so. The 1.9.0 decisions above were re-checked against 57ff133. A differential fuzz at the head of this change generated 16,000 lines, 10,000 from seed 1313 and 6,000 from seed 4242. They are built from `cd`, `pushd`, `source`, `eval`, redirections, here-documents and here-strings, quotes, substitutions, wrappers (`time -p` before `!`, groups and line breaks among them), shells (`busybox` and glob, variable and link script operands among them), `-c` scripts that copy their body or make a path from it, loops, groups, rebound names, `BASH_ENV`, aliases, runners that write a log, ctx's own commands, `find -exec`, git queries, and paths through links, `.env`, `~` and `$PWD`. Each line was decided on every host and run under bash and dash with strace. 6,091 and 3,608 of them opened a file outside the workspace or `.env`. The hook let 216 and 123 of those run or be captured on Antigravity and dsh, against 650 and 391 for 1.9.0 and 379 and 233 before the last three hook changes. All but 12 and 5 of them got through 1.9.0 too; sorted roughly by pattern, most are counts of a file outside (`wc`, `cksum`, `cmp`), paths made at run time and script files the hook does not read, and the rest lost directories, `$PWD`, `eval`, `$HOME`, git reading files it is given and functions fed a here-document. The 12 and 5 fall under the *Not done* items on script files, on `ctx run` beside `sudo -E` and on wrapped counts. On Claude Code and Codex the hook gave no decision for 694 and 380 more such lines, which those hosts' own rules decide. zsh, ksh and mksh were not fuzzed or run.
  - *Not done:*
    - Approved read-only command spellings that run a program the model chooses are not judged.
    - Claude Code approves `ctx refs`, `ctx map` and `ctx view` itself.
    - Positional parameters in `bash -c` scripts are not judged: `bash -c 'cat "$1"' x ../outside.txt` is captured.
    - A read path made at run time is not judged, as in 1.9.0. `head -n 3 $(echo ../outside.txt)` (quoted, or with backticks) runs as typed on Antigravity and dsh, and `cat $X`, `head -n 3 "$X"`, `cat "$1"` and `cat "$@"` are captured. Behind a wrapper 1.9.0 did not read through, three kinds of line are looser than 1.9.0, which asked on Antigravity and dsh: `du`, `stat` and `ls` of such a path or of `..` (`time -p du -sh $(echo ..)` and `time -p stat $(echo ../outside.txt)` are captured, and `time -p ls $(echo ..)` and `time -p ls ..` run as typed); a count in a `-c` script (`time -p bash -c 'wc -l ../outside.txt'` runs as typed); and a count in a here-document body's substitution (`time -p cat a.txt; grep a <<EOF` with `$(wc -l ../outside.txt)` in the body is captured). A `cd` to such a path does lose the directory.
    - Where the directory is lost, these reads are not judged, and the line gets the decision of its other parts. This holds after anything in the *Directory* list above (`cd -`, a `cd` to a directory it cannot name, a `cd` in a pipeline or a loop, `pushd`, `source`, a `mapfile -C` callback, a part that names `CDPATH` or `HOME`, a quoted `cd` on a line with a here-document):
      - a relative file redirected into a program that is not a reader: `cd "$HOME" && wc -l < .bashrc`, `cd - && wc -l < ../outside.txt`, `cd -P .. | wc -l < ../outside.txt`, `command cd .. > out.txt | tr a-z A-Z < ../outside.txt`, `while read l; do cd -P ..; done < ../outside.txt` and `mapfile -C 'cd ..;:' -c 1 L < a.txt; wc -l < outside.txt` are captured, and `pushd sub && wc -l < ../../outside.txt` is asked on Antigravity and dsh, as a line with `pushd` is;
      - the same through `$PWD` into `read`, `mapfile` or a `while` loop (`read -r x < "$PWD/../outside.txt"; echo "$x"`) or into `source` (`source "$PWD/../outside.txt"`): captured;
      - a relative read in a here-document body's substitution: `cd sub && cat <<EOF` with `$(cat ../../outside.txt)` in the body, and `cat <<EOF` with `$(cd "$D" && cat ../outside.txt)` or `$(source s.sh; cat outside.txt)` in it, are captured, and so is `$(cat "$PWD/../outside.txt")` in a body, where `$PWD` names no directory;
      - a relative read in a here-string word's substitution: `cd .. && cat <<< "$(cat outside.txt)"` leaves the line unsplit and is asked on Antigravity and dsh;
      - a relative read after a `cd` in the script of a shell not named plainly, or before its here-document: `env bash <<EOF` with `cd sub` and `cat ../../outside.txt` in the body is asked on Antigravity and dsh, as a wrapped shell; `$SHELL <<EOF` and `b\ash <<EOF` with that body, and `$SHELL <<EOF` with `sort "$PWD/../outside.txt"`, are captured;
      - a device redirected into a program that is not a reader (`tr -dc a-z < /dev/urandom | head -c 8`, `python3 x.py < /dev/zero`): captured.
    - The hook does not read script files. A shell given one does not run its here-document, so `bash c.sh <<EOF` and `busybox sh c.sh <<EOF`, where `c.sh` reads `../outside.txt` itself or runs its standard input as a script, are captured, where 1.9.0 asked (everywhere, or on Antigravity and dsh) only because it judged the body. These lines read outside the workspace and are looser than 1.9.0. With a secret's name in the body the line is still asked everywhere (`bash s.sh <<EOF` with `.env`). The same goes for any line 1.9.0 asked about only because of a data body: its other parts now decide it. `cat < a.txt; command cd .. && source "$PWD/a.txt" 2>/dev/null || env -C . ls ..//outside.txt`, which 1.9.0 asked about only because of `env -C .`, is captured.
    - The data-body rule is cautious where it gives up: any pipe after such a shell, anywhere on the line, has its body judged, so `bash -c 'cat > out.txt' <<EOF` with `Hello world`, then `ls | wc -l`, is asked on Antigravity and dsh, as in 1.9.0, though it reads nothing. A file that a shell given a script file writes and an interpreter then runs is not followed: `bash s.sh <<EOF` with `cat ../outside.txt`, then `python3 out.py`, is asked on Antigravity and dsh, where 1.9.0 asked everywhere.
    - A command word in a body judged as a script that names a secret is asked about as a secret on every host (refused on Codex): `bash <<EOF` with `.env` in the body, which 1.9.0 asked about on Antigravity and dsh. bash looks such a word up on `PATH` and does not open `./.env`.
    - A script a shell reads on its standard input is not judged when the shell is not the program of the command that holds the redirection. With `cat ../outside.txt` as the script:
      - a group or subshell takes the here-document (`{ bash; } <<EOF`, `( bash ) <<EOF`), `eval` runs a string or words that hold one (`eval 'bash <<EOF …'`, `eval bash <<EOF`), a function runs the shell (`f() { bash; }; f <<EOF`), or the shell runs behind a wrapper the hook does not unwrap (`sudo -s`, `su`, `flock F bash`, `unshare bash`, `setpriv bash`, `prlimit bash`, `script -qc bash /dev/null`): captured, as in 1.9.0; behind `time -p` the function line is asked on Antigravity and dsh, as in 1.9.0;
      - the shell is named by a substitution (`$(echo bash) <<EOF`), reads a pipe (`cat <<EOF | bash`, `echo 'cat ../outside.txt' | bash`), or gets the here-document from an `exec` redirection (`exec <<EOF … EOF` then `bash`): asked on Antigravity and dsh as a part ctx cannot vouch for;
      - a here-string whose word is not literal (`bash <<< "$X"`), one inside a substitution (`echo $(bash <<< '…')`), and one on a line that also holds a here-document leave the line unsplit: asked on Antigravity and dsh;
      - a wrapped shell whose here-document body holds `$(cat ../outside.txt)` (`env bash <<EOF`, `env -C sub bash <<EOF`) is asked on Antigravity and dsh, not everywhere.
    - A shell named by a variable other than `$SHELL`, `$BASH` and `$0` is not judged: `X=bash; $X <<EOF` with `cat ../outside.txt` in the body, and `X=bash; $X -c 'cat .env'`, are captured. Treating every program named by a variable as one ctx cannot vouch for would ask about `$PYTHON -c 'print(1)'`, `"$CC" -c x.c` and `$EDITOR f`, which 1.9.0 captured.
    - A string `eval` runs is not judged: `eval 'cat ../outside.txt'` is asked on Antigravity and dsh, and with a redirection in the string (`eval 'cat link/outside.txt 2>/dev/null'`) it is captured.
    - `source` or `.` of a file outside the workspace is asked on Antigravity and dsh only (`source ../outside.txt`, `source .e*`), and `. ~/.bashrc 2>/dev/null` and `source "$HOME/.bashrc"` are captured.
    - `BASH_ENV` is judged only where it is assigned a literal value: `export BASH_ENV; BASH_ENV=../outside.txt bash -c true` and `export BASH_ENV=a.txt; cd ..; bash -c true` run as typed, as in 1.9.0. The file it names is not read, a shell that a program other than a shell starts (`make`, a script) is not seen, and `bash --rcfile FILE` and `--init-file FILE` are not judged (`bash --init-file ../outside.txt -i` is asked on Antigravity and dsh, as in 1.9.0). An alias's value gets only the Read rule's decision.
    - A here-document body read by a program that is not a shell is data (`python3 - <<EOF`), and a substitution in a body is judged only for what it reads and the safety rules: `cat <<EOF` with `$(sh c.sh)` in the body is captured, though `sh c.sh` alone is asked on Antigravity and dsh.
    - A substitution inside arithmetic is not looked into: `echo $(( $(wc -c < ../outside.txt) ))` and `echo $((cat ../outside.txt) )` are captured.
    - A redirection to `/dev/null` still turns a part ctx asks about alone into one it captures, as in 1.9.0: `rm -rf x 2>/dev/null` and `sh c.sh 2>/dev/null; cat a.txt` are captured, where `rm -rf x` and `sh c.sh; cat a.txt` are asked on Antigravity and dsh.
    - A part that needs no question still counts behind `sudo`, as `ctx run --shell`, `ctx plan`, `index`, `relay`, `decide` or `compress`, as a `find` over more than 5,000 entries, and as a `find` with `-o`, parentheses or a comma in a tree that holds a secret. `git config --get` and `git config NAME` print global and system values too. A runner may read `.env` by itself: `docker compose logs api > test.log 2>&1; grep -n FAIL test.log` runs as typed, as in 1.9.0, and docker compose opens `.env`.
    - `ctx run -- make && sudo -E cmp lib/a.txt a.txt` runs as typed, where 1.9.0 asked on Antigravity and dsh because it took `-E` for the program (`git status | sudo -E cmp lib/a.txt a.txt` is captured). With `ctx run -- bash c.sh`, where `c.sh` reads outside the workspace, the line reads outside.
    - Behind `ctx run --`, the script of a shell behind options is not judged: `ctx run -- bash -o pipefail -c 'cat ../outside.txt'` runs as typed on Antigravity and dsh, as in 1.9.0.
    - Arithmetic through `test -v` with a quote-split subscript, and `set -P` or `set -o physical`, are not modelled, so `$PWD` after them is still taken as the logical directory.
    - `${v:-default}` of a variable not assigned on the line is taken as its default.
    - A line the splitter cannot split (`case x in x) cat ../outside.txt;; esac`, a here-string in a substitution) is asked on Antigravity and dsh. A line that only its here-strings keep unsplit is judged with them taken out, so `<<< x cat ../outside.txt` is asked everywhere, while a line that reads nothing the Read rule asks about keeps the unsplit decision (`cd sub && bash <<< 'cat a.txt'`).
    - A `ctx run --shell` string is split as words, not read as a shell line: `ctx run --shell 'true; cat ../outside.txt'` runs as typed on Antigravity (both payload shapes) and dsh.
    - `find -L`, and links under a start point, are not followed: a file find reaches through a link is judged as if it lay under the start point. The files find hands its program are not judged either: `find . -name '\.env*' -exec cat {} +` runs as typed, as in 1.9.0.
    - `wc` and `md5sum` are not content readers, so `wc -l ../outside.txt` runs as typed, as in 1.9.0, except behind a wrapper 1.9.0 did not read through (*Wrapper options*). A file redirected into them is judged where the hook can place it: `wc -l < ../outside.txt` is asked everywhere.
    - `git add -A` hashes every file it stages, `.env` included, and runs as typed, as in 1.9.0. `git config --file ../outside.txt --list` runs as typed, as in 1.9.0.
    - A few lines are stricter than 1.9.0 though they read nothing outside the workspace. `bash -c 'cat > out.txt' <<EOF` with `ls ../../outside.txt` in the body, then `git branch -a 2>&1 | tail -20`, is asked on Antigravity and dsh, where 1.9.0 captured it. Five fuzz lines that join a body judged as a script to a rebound name, `BASH_ENV` or an alias are asked everywhere (refused on Codex), where 1.9.0 asked on Antigravity and dsh or captured them; strace showed no outside read for four of them.
    - A refusal's `ctx run` line drops the wrappers and assignments in front of a program unless one of them is an `env`, `sudo` or `doas` option or `bwrap`. `time -p cat big.log` and `FOO=1 cat big.log` name `ctx run -- cat big.log`, and the question about `LC_ALL=C sort big.log` names `ctx run -- sort big.log`, which sorts in another locale. 1.9.0 dropped the assignments and a bare `time` too.
    - A redirect in a refused line is named as an argument: `xargs cat < list.txt` names `ctx run -- xargs cat '<' list.txt`, as in 1.9.0.
    - Claude Code and Codex get no decision for any line above that is asked on Antigravity and dsh only, or captured.
    - zsh, ksh and mksh were not run, only bash 5.2 and dash. macOS was not run, and no live host.
- **`refs` no longer reports a confident census of 1 for a method reached through untyped receivers.** pyright, jedi and scip-python resolve a member access through the receiver's type, and an untyped parameter has none. In the Antigravity experiment, `ctx q 'refs charge'` printed `rows (census): 1` (the definition alone) in 2 of 2 runs, on a fixture with 24 `.charge` accesses. Now, when a semantic rung (SCIP, a language server, jedi) answers for a Python symbol, `ctx refs`, `ctx q 'refs …'` and the MCP `refs`/`q` ops add every Python member access of the name's last component (`<expr>.charge`, called or not) that the engine did not return. The accesses are found with `ast`, so comments, strings and docstrings never count.
  - The added rows are candidates, because the receiver is not checked: `d.get` on a dict joins `refs Store.get`. The header counts the accesses, and the lines when the two differ (`4 .charge member accesses on 2 lines …`). Each added line is marked `· via ast`. In `ctx q` the added rows carry `via: ast` and come after the engine's rows. The census line counts them, and the engine label is printed under the census whatever stages follow; `where via!=ast` gives the engine's answer alone.
  - Every `ctx q` source now declares each drop with its own count and stage, not only `refs`: `callers charge | top 1` used to give top's cut the source's reason (`unscoped: …`) and now says `2 at callers: unscoped: … + 3 at top: declared`.
  - Candidates never displace the engine's answer. `ctx refs` prints the engine's sites first and gives the candidates only the budget left after the coverage block. The `refs` stage drops candidates first at its 200-row cap. `group` ranks groups holding engine rows first, and a later `where` ranks them again over the rows it keeps. Each drop is declared with its own count and stage. `top` counts the engine rows it cut; rows derived by `files`, `count`, `distinct`, `histogram` and `outline` are not counted as engine rows.
  - The engine's own sites are held to the result budget too. They take what the header leaves, at least one, and the coverage block counts what was left out (`next: ctx refs charge --path <subtree>`). When not even one site fits, the answer ends at `next: ctx get blob:<id> --bytes 1:<n>`, which pages the whole answer at any budget from the 64-token MCP minimum up. `ctx q` ends a cut answer the same way, over the CLI as over MCP.
  - Which symbols: the pass runs when the engine's answer cites a Python file. An answer citing only another language is kept as given, for example gopls for a Go method that shares a name with a Python one. When the engine returns nothing, the pass runs only if a Python file defines or assigns the name, or the scan could not rule that out.
  - Nothing is skipped silently. A Python file that names the symbol but does not parse is counted and named (the first three, then how many more), with a search that reads it as text. That covers syntax errors, newer syntax, source nested too deeply for CPython's parser (which raised `MemoryError` and failed the whole command), and a NUL byte after the first 8 KiB.
  - A file with a NUL byte in its first 8 KiB, which `ctx search` skips as binary, gets a note of its own. Both notes print after the answer, on one line, and the stored `ctx.q/v1` answer keeps the NUL note as `note`. A note names its files inline only while it is at most 512 bytes. Past that, the NUL note names a `ctx get blob:<id>` listing, and the unparsed note names no file, only its search. For each file, the listing gives the line the name first occurs on, a `ctx get` span of the file and a `grep -ano` command that lists every access.
  - A scan capped at 5,000 files, or one that failed, says so with the same search. `ctx refs --path` counts only inside the subtree.
  - Lines are counted the way the parser counts them, so a bare `\r` also ends a line. A file with a UTF-8 BOM parses, and the `ctx diag` py_compile fallback no longer reports a BOM file as `U+FEFF`.
  - When the engine already returned every access, the output is byte-identical to 1.9.0.
  - Cost: one parse per Python file that spells the name, per call. It was measured on 2026-12-19 and 2026-12-20 on fresh clones of the pull request's tree: 844 Python files as the pass walks them (847 at the head), 4 cores, CPython 3.13, best of 3 calls of the scan alone, in 26 series: seven on earlier commits of the pull request, fifteen on a later one, two on a later one still and two at the head. The times vary from series to series on the same machine. The counts move a little with every commit, so the `get` counts are rounded; those below are the head's.
    - `put_blob`: 0.42 to 0.63 s (130 accesses on 128 lines in 63 files).
    - `get`: 1.9 to 2.8 s (about 7,600 accesses on about 6,600 lines in about 490 files).
    - In the seven earlier series, the common names `get`, `append`, `name`, `path` and `run` took 1.6 to 2.3 s.
  - Evidence: hermetic tests with stand-in language-server and SCIP rungs, plus local runs of pyright-langserver on this repository.
  - Not done: bare-name uses (`charge(x)` through a parameter bound to the method) are not searched, though the label names the search that lists them. Statically typed languages are left to their servers. There is no parse cache across calls. The Antigravity experiment was not re-run against the fix. `ctx diag` still checks only the first 200 `.py` files and no `.pyi` stubs.
- **`ctx search` and `ctx q` say when the 5,000-file walk stopped.** In 1.9.0, a Python scan that reached its cap printed `scanned: 5,002 targets · 5,000 lines` and `matches: 0`, and `ctx q` said the evidence it reads may not exist yet. Now `ctx search` prints `scanned: 5,000 of 5,002 targets` and a `capped:` line that names a narrower search (`ctx search repo:billing '\.charge\b' lang:python`), keeping the workspace alias and the context and max-matches options. A `ctx q` search stage says `search scanned: 5,000 of 5,002 files · capped: …`, and an empty answer says there was no match in the files the walk read.
  - Evidence: hermetic tests over 5,002 generated files.
  - Not done: the walk still reads only the first 5,000 files in path order; the note names a narrower search, not the rest.
- **`ctx get` paging reaches every line and byte.**
  - In 1.9.0, a `--lines` page that fit whole named no `next:`: a 300-line run showed `--lines 1:240 of 300` and stopped.
  - Over MCP, a page that `maxTokens` narrowed could skip lines or name itself as `next:`. At 64 tokens, `--lines 1:300` of a run whose lines hold keys showed 4 lines and named `--lines 241:300`, which then named itself. `--bytes` crept forward a few bytes at a time: an 8,030-byte read took 2,008 pages at 65 tokens.
  - Now `next:` always names the window after the last line or byte shown, at the width the page was asked, and pages are sized by what they print after redaction. A line longer than the budget is named as `--bytes P:Q (all of Lk)`, then the next `--lines` window. A capped capture is followed from its head to its stored tail, with only the dropped middle skipped. A window named inside the head stops at the head's end.
  - The 300-line read now takes 75 pages at 64 tokens and the 8,030-byte read 43 at 65, with no line or byte skipped. Budget cuts end on a UTF-8 character boundary.
  - Evidence: hermetic tests over the CLI and over the MCP `get` op at `maxTokens` 64 and up.
  - Not done:
    - The `--bytes P:Q (all of Lk)` read starts at the line's first byte, so it reads again the part of the line the `--lines` page showed. It shows raw bytes, control sequences included, and its `next:` chain runs on past the line.
    - At MCP `maxTokens` 64, a `--bytes` request that starts inside the dropped middle of a one-line capture can be refused with the budget it needs, where the same window asked from the stored tail is served. 1.9.0 answered such a request with a page that showed no bytes and whose `next:` skipped them or repeated the request.
    - Small budgets still take many pages.
- **Secrets cut by a capped capture stay hidden in `ctx get` of its `run:` stream (CLI and MCP), the digest, `ctx search`, `ctx compress` and the blob it stores for `retrieve`, the inline `ctx run --json` and SDK tool result, and a semantic map's model view. `ctx get`, `ctx search` and the digest name the hidden bytes.** Under `[store] max_capture_bytes`, the stored head ends and the stored tail starts mid-stream. A secret cut there could lose the part its pattern needs, so its stored rest was shown. In 1.9.0, `--bytes 2030:2048` of such a run ended `AKIAQWERT`, and the tail page started with a GitHub token's body.
  - Now the bytes beside each cut are blanked with one `*` per byte, so offsets, widths and line counts do not move. Three things are blanked:
    - the run up to the nearest space, tab, line break, quote or `<`/`>` that ends the stored head, and the one that starts the stored tail unless the tail starts a line;
    - a private key's body whose BEGIN line was not stored;
    - the whole of every redaction match that crosses or touches either of those, judged on the bytes as stored.
  - The readers that blank are `ctx get` of a `run:` stream, the digest, `ctx search`, `ctx q`, `ctx compress` (its text and the `blob:` it stores for `retrieve`), an inline `ctx run --json` result and a semantic map's model view.
  - `ctx get`, `ctx search` and the digest say which bytes they blanked. A `ctx get` page that shows blanked bytes says `note: bytes A:B redacted (*)`. A `--bytes` page too small for that note and one byte goes without it. `ctx search` adds a `blanked:` line naming the bytes and counting the matches there it did not show. The digest names them on a `blanked (*) by redaction:` line after `not stored:`.
  - Benign text beside a cut is blanked too. A stored head or tail that is one run (a long base64, hex or minified line) is all `*`, up to 64 KiB. Each page of a blanked line carries the note, so small budgets take more pages.
  - Evidence: hermetic tests over eight cut shapes. They cover `ctx get` (CLI, and MCP at 64 and 300 tokens), the digest, `ctx search`, `ctx compress` with its `retrieve` read, the inline tool result that `ctx run --json` and the SDK print, and the semantic map's view. `ctx q` reads a `run:` stream through `ctx search`'s reader (read from the code; no test of its own).
  - Not done:
    - `ctx view` of a capped stream names the stream's blob, and `ctx get blob:<sha>` shows its stored bytes unblanked; `ctx q 'records blob:<sha> --jsonl'` reads them unblanked too. Both were checked, the second on JSON Lines whose private key had its BEGIN line in the dropped middle.
    - The `blanked:` count is taken on the stored bytes, so repeated searches can test guesses about the blanked text one pattern at a time.
    - The `aws-secret-key` pattern misses the JSON form (`"aws_secret_access_key": "…"`), so that value shows at a cut and everywhere else, as in 1.9.0.
    - A secret whose identifying words were not stored and whose value does not touch the cut (a tail starting `rer <token>`) is still shown.
    - The inline `ctx run --json` result, the semantic map's view and `ctx compress`'s JSON blank the bytes but carry no note.

## [1.9.0] - 2026-12-18

- **Cache-aware wait.** `ctx job <id> --wait` now returns at the first of three things. If the job ended, it prints the digest with the exit codes `ctx job` always gave. If its new output needs attention, it exits 0 with a compact status. If the `[jobs] wait_slice_s` slice passes, it exits 124 with a compact "still running" status. The slice defaults to 240 s, a minute under the shortest prompt-cache lifetime, following Perplexity's `poll_command` rationale ([docs/WAITING.md](docs/WAITING.md)). `--timeout T` replaces the slice (`inf` is no bound). `wait_slice_s = 0` (or `CTX_JOB_WAIT_SLICE_S=0`, or any value of 0 or less) removes the bound, and with `--done-only` as well a wait is the unbounded 1.8 wait; a positive fraction is clamped to 30 s, not read as 0. Because a wait can now wake early, an exit 0 from `ctx job <id> --wait` no longer always means the job succeeded: read the header. A wait on a job that never started prints what `ctx job <id>` prints and exits 3. A wait records what it reported in the job's `waitstate.json`, so a line never wakes two waits; a prompt counts as reported only once a wait woke with it in view on a rule other than `ready` or `match`, so one that came in a wait's last 2 s, during a `--done-only` wait, or after the line a ready or match wake woke on, wakes the next wait, and the status of the wait it was too late for says the last line looks like a prompt. A `ready` or `match` wake reads on past the line it woke on: its status shows that line and the last line that would have woken it, wherever they are (after a progress bar's carriage-return updates, on a stream whose last new line is 64 KiB or longer, and with `--tail 1` too), and its reason counts them, so a backlog of ready or matching lines costs one wait and an error after them is in the same status. In a line of carriage-return updates it shows the update it woke on, such as the message `tqdm.write` or tqdm's logging redirect prints at the end of a bar's line, not the line's start. The `ready` and `match` rules read a line's first 8,192 characters and, in a longer line of carriage-return updates, its last update too, so such a message wakes the wait however long the bar ran before it. A line `--match` takes names the wake before a ready line. A wait reads at most 256 KiB of each stream per pass; one that returns before it has read all the new output says so on a `behind:` line, and the next wait reads on from there. Nothing about a wait enters a manifest or a digest. The `next:` lines of `ctx run --bg` and `ctx job` say what `--wait` now does.
- **A tail of fewer lines than asked is all of them.** With L lines and a tail of N, where N/2 < L < N, a wait's status, and `ctx job <id> --tail N` when the last 64 KiB of a spool held fewer than N lines, showed only the last N−L: a wake over 11 new lines showed one, and the next wait never showed the others. They now show all L.
- **Wake rules.** Built-in rules wake on `input` (a prompt-looking last line after 2 s of quiet) and on `ready` (a server- or watcher-ready line; conservative, with near-miss negatives tested). New flags add `--match REGEX`, `--stall S`, `--until TEXT` and `--done-only`. Each implies `--wait`, and an invalid value exits 2 before any waiting.
- **Decider** (`[decider]`, off by default). A hosted Decisions API judge. A job wait asks it whether the job has `finished` or needs `attention`, plus `until` for `--until`, and wakes at P ≥ `threshold` (0.8). Only `[decider]` in the account-home config can turn it on or point it somewhere. A workspace `ctx.toml` or the environment can only turn it off, lower it to `shadow`, or reduce what it sends and how often.
  - It sends only the documented request shape (`model`, `input`, `questions`, no `system_instruction`), with the key only in the `x-goog-api-key` header. The input is the tail of the output no earlier wait could have sent (at most `max_input_bytes`, 6000). An unterminated last line is sent only when it looks like a prompt, and never twice, so a secret still being written is not sent half. Question keys and choice ids, which are sent as given, are refused when a secret pattern matches them. It is redacted with every secret pattern whatever the workspace's `[redaction]` says, judged with up to 66,560 characters before it, so a private key or long token whose start an earlier wait read is masked whole. `ctx decide` reads the same context before its input.
  - A request's timeout is `timeout_ms` or the time left before the wait's bound, whichever is shorter, and none starts with less than 100 ms left, so a wait does not run past its bound for a request.
  - An answer must carry its question's `type` tag; one without it is malformed.
  - It asks at most once per `min_interval_s` (15 s) and only when the output grew, so a 240 s slice makes at most 16 requests. The time of a request is recorded before it is sent, so the interval holds across an interrupted wait and between waits on one job at once.
  - Repeat requests to the same endpoint are answered from a 6-hour local memo. `.ctx-session-reads/decider.jsonl` records hashes and answers, never text or the key.
  - A timeout, an HTTP error, a missing key or a malformed answer is recorded once. The wait then prints exactly what a decider-off wait prints, plus one `until: not judged` line when it was given `--until`.
  - A workspace `mode = false` or `mode = 0` (TOML, unquoted) turns it off, as the words do.
  - `ctx doctor` shows a `decider` row.
- **`ctx decide QUESTION [--file PATH] [--choice ID[=DESC] …] [--score LEVEL …] [--json]`** asks one yes/no, choice or score question about stdin or a workspace file. A yes exits 0 and a no exits 1; a choice or score answer exits 0. It exits 2 when the decider is not `on`, on bad input, and on any request failure. Only the redacted tail is sent, and stderr says when the input was cut. `--file` refuses a secret-bearing path (`.env`, `*.pem`, `credentials.json`, `secrets.*`, …) or ctx's own state, whatever `.ctxignore` says.
- **Hook steering toward the wait (A-HOOK-7).** `sleep N; ctx job <id>`, and the second plain `ctx job <id>` in a row for one job in one session (no other shell command between, one run in the background included), become `ctx job <id> --wait`. This is the one change under the default `steering = "auto"` on Claude Code: these few calls of ctx's own are re-aimed, with no decision. A `ctx job` wait keeps its `--timeout` within the slice. On Claude Code's Bash the tool `timeout` is raised (never lowered) above the wait, and one call holds at most 570 s.
  - A model-typed `ctx run … -- <long-runner>` gets `--bg-after P`. With the call's own Claude Code timeout, P is 15 s under it; a timeout under 20 s leaves no window, so such a call is not backgrounded. On other hosts a call that sets its own timeout is left as typed, though it still counts as a look at, or a wait on, its job.
  - A long-runner the guard already rewrites gets `--bg-after P` too. The guard rewrites shell commands on Antigravity, and on Claude Code only with `steering = "rewrite"`.
  - Re-aimed ctx commands stay allowed (A-HOOK-4) and go to Claude Code with no permission decision. They are withheld wherever a visible rule would deny or ask about the original or the re-aimed call (on Claude Code its parameters too, such as the raised `timeout`, also where that timeout is the only change), and where an allow rule (including `claude --allowedTools`) covers the original but not the re-aimed command. On Antigravity a re-aimed call the user's rules would not plainly allow, or whose original an allow rule covers without covering the re-aimed command, goes to the host as typed instead of becoming a question, and the coverage ledger records it as allowed. A global `command(*)`, `command(ctx)` or other literal rule that allows a plain `ctx job <id>` covers its `--wait` form too, so the steer is kept there.
  - A poll counts toward the repeat rule under any prefix of the job id, so `ctx job 6ad7c7` then `ctx job 6ad7c74d725b` is a second look.
  - A call that only prints help, a version, a listing or a dry run (`--help`, `--version`, `--dry-run`, `make -n`, `make help`, `pytest --co`, `go test -list`, `ctest -N`, `xcodebuild -list`, `bazel info`, `gradle tasks`, `npm run` with no script, and the like) is not backgrounded. A package script is: `npm test --dry-run` and the like (`pnpm`, `yarn`, `bun`, any subcommand but `install` and `ci`) run the script whatever `--dry-run` says, and yarn 1 ignores the flag, so `yarn install --dry-run` installs and is backgrounded too.
  - Steering is off with `wait_slice_s = 0`, `steering = "deny"` or `run_in_background: true`.
- **`ctx run --bg-after T --passthrough` fidelity.** A job that ends inside the window now prints exactly what a foreground `ctx run --passthrough` prints, with the same bytes and the same exit status, and is finalized under the run address it printed. Before, it printed the digest receipt and exited 3 on any failure. Without `--passthrough` it likewise prints what the foreground `ctx run` prints, delivery plan and re-run densification included. Recording what was printed and any other finalizer take a lock on the job, so the digest and `finalized.json` always name one run.
- **Background jobs run like foreground ones.** A `ctx run --bg`/`--bg-after` job no longer inherits the supervisor's `PYTHONPATH`, and in a workspace that is not a git repository its git stops at the workspace, as in the foreground. A program that is not on `PATH` exits 127 with the foreground's `command not found` message; before, `--bg-after` exited 1. Only a job whose handle was printed is announced on the relay (a `--bg-after` job that ends inside its window used to be announced too), or one whose `ctx run --bg-after` was stopped inside its window, so nothing printed it. Through the native client that launcher is the `ctx-client` process, whose pid the daemon reads from the socket (Linux); when it is gone the daemon does not mark the result delivered, and the job is announced; an `announced` marker makes the announcement happen once however many announcers start, and `ctx job <id> --announce` after that says `already announced, nothing queued`.
- **The native `ctx-client` never runs a `ctx run` twice.** It waited 120 s for the daemon's answer and then ran the command again locally. It now waits the run's own `--timeout` or `--bg-after` plus 60 s. It asks the daemon to say it took a `ctx run` before it starts it: when a run the daemon took loses its answer, the client says so and exits 1 instead of running it again; when the daemon closes the connection without taking it (a daemon that is stopping), the client runs it locally, once.
- **Picker default model** is now `gemini-decision-2` (it was `gemini-decision-1`). A home file that pins `model` keeps its own. Google advises recalibrating thresholds when moving from v1 to v2.
- **One source for cache lifetimes.** `src/ctx/cachettl.py` holds the 5-minute and 1-hour lifetimes and the 60 s margin. `ctx.rescue` imports them, with values unchanged, and the wait slice is derived from them.
- The skill's long-runner item and `references/verbs.md` teach the new wait. Only the invocation-loaded skill body changed, so the prefix manifest was regenerated without a `PREFIX_VERSION` bump: no resident prefix bytes changed and no cold cache write follows.
- Acceptance adds A-WAIT-1, A-WAIT-2, A-DEC-1, A-DEC-2 and A-HOOK-7, each mapped to tests. The evidence is hermetic: real `ctx run --bg` jobs of small scripts, a loopback fake Decisions endpoint, and hook payloads.
- *Not done:*
  - No live `gemini-decision-2` call was made from this environment; every decider test uses a loopback fake.
  - The thresholds (decider 0.8, picker 0.5) are not calibrated against the live v2 model.
  - The picker still sends `system_instruction`, which Google's documented request shape does not list.
  - `while`, `until` and `watch` poll loops are not steered.
  - There is no MCP operation for `decide`.
  - `npm install --dry-run` and `npm ci --dry-run` are read as dry runs and not backgrounded, though npm still runs the project's own install scripts.
  - Hosts other than Claude Code get no timeout-field adjustment; there a steered call that set no timeout of its own can still be stopped by the host's default call timeout.
  - On Claude Code a steer that would only raise the `timeout` is withheld where a visible rule would ask about or deny the original call (an ask rule on `Bash(ctx job:*)`, `Bash(ctx run:*)` or `Bash`, or a `--match /api/health` that `blockReadsOutsideWorkingDirectories` reads as a path outside the project), so the call keeps the host's default 120 s timeout, and a wait or `--bg-after` window longer than that is stopped by the host with no status (a stopped wait does not move its record, so no line is lost).
  - In a spool line of carriage-return updates (a progress bar's line), a `ready` or `match` wake shows the update it woke on with no `…` for the updates of that line it leaves out after it, and shows that update twice when the tail starts earlier in the same line (`--tail 40` on a tqdm bar's line).
  - A wake whose rule matches only across a carriage return (a `--match` regex that spans two updates of a progress line) shows the whole spool line it woke on with the raw `\r` characters, clipped at 160 characters.
  - Past a line's first 8,192 characters only its last carriage-return update is read, so a `--match` or ready text in an update in the middle of a longer progress line does not wake a wait; the job's digest still has it. A line longer than 256 KiB is read in slices: the start of each slice is read, and its last update only once its line has ended, so a message that a slice boundary cuts in two does not wake a wait.
  - Where the daemon cannot read its client's pid (no `SO_PEERCRED`, macOS included), a `ctx-client run --bg-after` stopped inside its window is still not announced. A `ctx-client` of this release talking to an older daemon, which sends no acknowledgement, falls back to running a run whose connection closed unanswered, as 1.8 did.
  - When every daemon connection worker stays busy for longer than a `ctx run`'s reply timeout (at least 120 s; 16 long runs at once, say), `ctx-client` gives up on the acknowledgement, says the daemon took the run and exits 1, and the daemon, which refuses a run it can no longer acknowledge, never runs it: the command runs zero times under a message that says it was taken.
  - Under Claude Code's default `steering = "auto"`, shell long-runners are not backgrounded.
  - No live Claude Code session has confirmed that a raised `timeout` sent without a permission decision is honoured.
  - No cache-hit change has been measured.

## [1.8.0] - 2026-12-18

- Verify Anvil coverage against the complete MCP tool list before attributing an SDK to Anvil. Reject truncated responses, preserve output schemas, and show generated Python parameter aliases in skill signatures.
- Add a local AIPlex budget check that uses the generated SDK before and after an allowed request and a denial.

## [1.7.1] - 2026-12-15

- Keep the capture limit consistent across configuration, stream handling and installation guides. The default remains 64 MiB per stream.
- Verify that the installed CLI can recover a failing line using the README commands and preserve the same evidence across different read sizes.

## [1.7.0] - 2026-12-10

- **Hot-path latency & allocation cuts:** removed synchronous `fsync()` on ephemeral session-read ledgers and edit-baseline indices, cached validated `StoreLocation` entries with mode/policy/state-root invalidation, bounded `_GITIGNORE_VERIFIED` lookups, short-circuited unchanged small re-reads, and skipped `< 1024` B reads in `_try_read_delta` before opening `Store()`. Measured `post_tool_use_read_inproc` at `3.635 ms` p50 (`4.498 ms` p95 vs `27.1 ms` in `v1.6.0` = `7.46×` faster) in [`evals/v17-perf-2026-12-10.md`](evals/v17-perf-2026-12-10.md).
- **Exact JSON distributions & addressable diff spans:**
  - `JsonProfile` (`src/ctx/digest/jsonprof.py`) computes exact full-array distributions up to `50,000` rows with zero-omitted flagged counts and prints `(all fields complete in table)` when all columns fit without noise omission (`json_v1_800row_exact`: `43.994 ms` p50, `85,541 -> 1,193 B`).
  - `GitDiffProfile` (`src/ctx/digest/moreprofs.py`) indexes every changed file with exact 1-based `L{s}-L{e}: {path} (+{fa}/-{fd})` spans (`<= 24` files inline; top 16 `largest changes:` above 24) and emits a `ctx get ... --lines` follow-up hint.
- **Speculative `SessionStart` LSP warmup & caller-snippet semantic cards (`<= 760` B):**
  - `_run_session_start` triggers non-blocking LSP workspace pre-warming preferring non-empty non-`__init__.py` source files (`fallback_rel`).
  - `explore_lsp` expands semantic cards to `<= 760` B with compact non-import caller snippets (up to 6 distinct caller files / 4 snippet lines; `max_refs=20` grep / `12` read) and uses `_safe_code_rel` extension pre-filtering and `LEDGER_DIR_NAME` in `_WARM_SKIP_DIRS`.
  - Replaced polling waits in `lsp.Client.diagnostic_report` with `threading.Condition`, pipelined `caller_diagnostics`, and hardened `lsp_service.serve()` against client `BrokenPipeError`/`OSError` and soft RPC timeouts while enforcing request deadlines on `explore_symbol` (`first_grep_ms=52.47 ms`, `post_edit_delta_ms=362.94 ms`, `caller_impact_detected=True`).
- **Resident native `ctx-client` + CLI daemon routing:** extended `native/ctx-client` and `src/ctx/daemon.py` across `run`, `get`, `search`, `stats`, `diff`, `map`, `code`, and `graph` with background module pre-warming and `SystemExit` handling (`cli_run_passthrough_daemon`: `56.262 ms` vs `288.579 ms` cold = `5.13×`; `cli_get_daemon`: `11.212 ms` vs `226.543 ms` = `20.21×`; `cli_search_daemon`: `9.765 ms` vs `231.928 ms` = `23.75×`).
- **Test & eval harness reliability:** fixed `resolve_ctx_bin()` in `evals/acciobench/config.py` to check symlinked virtualenv `bin` directories before dereferencing `sys.executable`, and updated `tests/test_priced_context.py::test_oversized_read_reason_carries_price_and_menu` (`CTX_NO_CTAGS=1`) for hermeticity on hosts with `universal-ctags` and no `[code]` `tree-sitter` extra.
- **Verification & live Antigravity SDK A/B:**
  - Full repository suite: `9,291 passed, 151 skipped, 0 failed` (`9,442` test items across 344 files), plus `CTX_REQUIRE_NATIVE=1` native parity (`12 passed`) and release doc/SVG/link/swallowed-error/distribution gates.
  - 6-scenario live Antigravity SDK A/B (`gemini-4-hydrogen`, [`evals/antigravity-v17-ab-2026-12-10.md`](evals/antigravity-v17-ab-2026-12-10.md), [`evals/antigravity-v16-ab-2026-12-10.md`](evals/antigravity-v16-ab-2026-12-10.md)): `6/6` passed on both arms; Straitjacket cut tool-delivered bytes `404,079 -> 91,458 B` (`-77.4%`), billed tokens `711,239 -> 388,661` (`-45.4%`), API cost `$0.406788 -> $0.306065` (`-24.8%`), and wall time `126.418 -> 123.891 s` (`-2.0%`), winning 6/6 scenarios on tokens and cost (including `large_repo_bugfix` `-52.0%` tokens / `-23.4%` cost and `code_review` `-23.6%` tokens / `-16.0%` cost). Across the 4 shared `v1.6.0` scenarios, local tool latency dropped `8,450.23 -> 6,533.09 ms` (`-22.7%`) and wall time dropped `60.775 -> 56.128 s` (`-7.6%`).
  - *Not done:* live Antigravity trials were `n = 1` per scenario on `gemini-4-hydrogen`; non-Python LSP servers (`typescript-language-server`, `rust-analyzer`, `gopls`) and non-Linux daemon transports were verified in hermetic unit/contract tests rather than re-measured live.

## [1.6.0] - 2026-12-10

- **Automatic warm-LSP pre-warming, exploration enrichment, and docs/Pages refresh** (`src/ctx/explore_lsp.py`, `src/ctx/lsp.py`, `src/ctx/lsp_service.py`, `src/ctx/hook.py`, `src/ctx/config.py`, `src/ctx/sessiondir.py`, `scripts/check_distribution.py`, `tests/test_explore_lsp.py`, `tests/test_config_hook_parity.py`, `evals/explore_lsp.py`, `evals/explore-lsp-2026-12-09.json`, `evals/explore-lsp-2026-12-09.md`, `README.md`, `evals/README.md`, `docs/`, `site/`):
  - **Single-roundtrip `explore_symbol` RPC & background warmup:** added `'explore_symbol'` to `lsp_service._SUPPORTED_OPERATIONS` combining `definition`, `hover`, and `references` (`includeDeclaration=False`, skipping `wait_settle` and enforcing workspace/symlink/exclusion confinement) in one Unix-socket round trip, plus `--seed <rel>` background broker pre-warming (`ensure_warm_background`, `warm_for_file`) triggered on the first cold code `Read` or `Grep` without blocking the hook.
  - **Zero-bloat exploration enrichment & Antigravity staging:** added `src/ctx/explore_lsp.py` with definition-prioritized hit ranking, UTF-16 column conversion, multiline hover compaction, self-definition exclusion from `refs:`, redaction-safe `<= 520` B `[ctx lsp:...]` cards in `PostToolUse` `additionalContext` (Claude Code / Codex) or staged in private `explore-lsp.json` and drained once via Antigravity `PreInvocation` `ephemeralMessage`, per-session dedup invalidated by `edit_epoch`, `0 B` emitted on clean `Read`s / non-identifier queries / cold or missing servers / repeated lookups, suppression of passive `CTX_NAV_GOVERNOR` when an LSP card is emitted, zero mutation of canonical `run:<id>` digests, and `[guard] exploration_lsp` (`CTX_EXPLORATION_LSP=0`, `CTX_EXPLORE_LSP_BUDGET_MS` default `300`, clamped `30–800` ms).
  - **Docs & GitHub Pages refresh:** updated `README.md`, `docs/*.md`, `evals/README.md`, `site/src/content/docs/docs.mdx`, `site/scripts/sync-docs.mjs`, and the 3D landing page (`site/home/` -> `site/public/`) to `v1.6.0` with warm-LSP documentation and receipts.
  - Evidence: hermetic (`33` suites: `932` passed / `8` skipped for missing `ctx` beside pytest interpreter and unbuilt optional Rust binaries; `91` post-guardrail-fix targeted `bounds_adoption`/`evidence_line_width`/`explore_lsp`/parity/hot-path/install/raw-clip/acceptance tests passed; `ruff`, `check_swallowed_errors` PASS at `475` across `92` files, and `check_docs_links` PASS across `537` refs), deterministic local replay (`evals/explore-lsp-2026-12-09.md`: cold `Read` `140.748 ms` p50 / `0 B` ready in `230.661 ms`, `explore_symbol` `12.106 ms` vs 3 RPCs `22.258 ms` = `1.84x`, warm `Grep` `29.914 ms` p50 / `143 B` / `2` semantic callers vs `6` raw hits, clean `Read` & duplicate `Grep` `0 B`), and real `pyright-langserver` smoke check (`47.97 ms`, `181 B`). Not done: live LLM end-to-end turn/cost evaluation.

## [1.5.0] - 2026-12-09

- **6-priority latency & architecture wave: resident hook/command daemon, zero-dep Rust launcher, proportional LSP ChangeJournal, cheap small/passthrough path, strict edit deadlines & async shadow scoring, single-pass capture & memoized rescue stubs, and parallel observe batching** (`src/ctx/daemon.py`, `native/ctx-client/`, `src/ctx/cli.py`, `src/ctx/hook.py`, `src/ctx/task_context.py`, `src/ctx/installer.py`, `src/ctx/data/native-hooks/hermes.py`, `src/ctx/data/native-hooks/bridge.mjs`, `src/ctx/lsp.py`, `src/ctx/lsp_service.py`, `src/ctx/commands/execute.py`, `src/ctx/digest/__init__.py`, `src/ctx/digest/picker.py`, `src/ctx/digest/base.py`, `src/ctx/digest/pytestprof.py`, `src/ctx/store.py`, `src/ctx/execution.py`, `src/ctx/rescue.py`, `src/ctx/proxy.py`, `src/ctx/controllers/investigation_contract.py`, `src/ctx/controllers/investigation.py`, `src/ctx/task_runtime.py`, `src/ctx/plan_exec.py`, `scripts/check_distribution.py`, `.github/workflows/ci.yml`, `tests/test_lsp_perf.py`, `tests/test_fast_small_paths.py`, `tests/test_deadlines_and_async_shadow.py`, `tests/test_capture_and_rescue_perf.py`, `tests/test_daemon_and_client.py`, `tests/test_batched_investigation_and_plan_parallel.py`):
  - **Resident daemon, zero-dep Rust `ctx-client`, and socket host bridges:** added resident `AF_UNIX` daemon (`src/ctx/daemon.py`, `0700` dir / `0600` socket) with pre-warmed fast and heavy worker lanes (`ping`, `hook`, `run`, `shutdown`), thread-local `_APPLY_ROOT` and `_GATE_STATS` in `ctx.task_context`/`ctx.hook`, in-memory policy cache (`_MEM_POLICY_CACHE`) in `_load_guard_policy`, direct socket IPC in Hermes (`hermes.py`) and Node/JS (`bridge.mjs`) hooks, and stdlib-only Rust CLI client `native/ctx-client` with transparent subprocess fallback. Local N=10 benchmark: cold hook subprocess `71.552 ms` -> direct socket `hook_daemon_rpc_post` `1.686 ms` p50 (`42.4x`), `hook_daemon_rpc_pre` `2.490 ms` p50 (`28.7x`), and Rust `ctx-client` `4.903–5.661 ms` p50 (`12.6–14.6x`).
  - **Event-driven LSP transport & Linux inotify `ChangeJournal`:** replaced `Client.request`/`wait_settle` polling loops with `threading.Condition` wait/notify, added `_doc_stats` skip on unchanged `Client.open()`, and extended `lsp_service` with a bounded Linux inotify `ChangeJournal` falling back to full reconciliation on queue overflow, ignore/config changes, or subdir edits (`lsp_mock_request` `10.416 ms -> 0.357 ms` p50, `lsp_open_unchanged` `0.503 ms -> 0.141 ms` p50, 1,000-file full scan `753.819 ms` vs 1-file targeted refresh `1.799 ms`).
  - **Cheap small-output & passthrough path:** converted digest profile registry to lazy loading (`_LazyProfiles`, static `extractor_epoch`), targeted `cli._build_parser(only_command)` so single commands skip building unrelated subparsers, skipped unused digest rendering on verbatim `ctx run --passthrough`, and ordered `SessionReadLedger` budget checks ahead of disk reads in `_try_read_delta` (`passthrough_warm_cli` `108.836 ms -> 60.226 ms` p50, `passthrough_subprocess` `466.424 ms -> 283.869 ms` p50).
  - **Strict edit-hook deadlines & async shadow scoring:** enforced hard 0.6 s pre-edit and 1.2 s post-edit LSP deadlines (never granting extra per-file tail budget after expiration while updating `SessionReadLedger.note_edit` via `_record_ledger_only`), and moved `shadow`-mode picker scoring to a bounded daemon pool (`_MAX_CONCURRENT_SHADOW = 8`, drained in `read_ledger`).
  - **Single-pass capture metadata, memoized rescue stubs, and fast pytest scanning:** added `Store.put_blob_from_file_with_meta`, cached `StreamView.text_lines` by text identity, memoized immutable rescue stubs via bounded `_STUB_CACHE` (excluding `_SIZING_SHA`), added precompiled `_SIG_CLASS_RE` + substring guards in `pytestprof`, and recorded `ms["rescue"]` telemetry spans in `proxy.py` (`rescue_200_blocks` `715.863 ms -> 18.600 ms` p50 (`38.5x`), `digest_1mb` `149.709 ms -> 90.440 ms` p50).
  - **Batched controller observations & parallel observe plan waves:** added schema-validated `"batch"` action (1..8 read-only ops) to `investigation_contract` / `investigation.py` backed by `TaskRuntime.perform_batch` (atomic step-budget/duplicate checks, durable `running -> done` ledger rows, per-worker `Store` isolation, deterministic replay) and added dependency-aware parallel `observe` waves + parallel `observe` `foreach` execution in `plan_exec.py` preserving `when` guards and `SKIPPED: plan_halted` semantics (`plan_4step_chain_seq` `118.001 ms -> plan_4step_wave_parallel` `44.678 ms` p50, `2.64x`).
  - Evidence: hermetic (`check_swallowed_errors` PASS at 475 across 92 files, `check_docs_links`, `fix_docs_svgs --check`, `gen_addressable_evidence_visuals --check`, `sj_canary`, targeted cross-unit L1–L6 sweeps, broad hook/install/rescue/proxy/LSP suites, and local N=10 synthetic/hermetic benchmarks passed). Not done: live model end-to-end controller runs, full remote CI matrix, and full unsharded repo suite outside the CI jobs triggered on push.

## [1.4.0] - 2026-12-09

- **Payload-aware gating, lossless MCP gateway persistence, AST call-site lifting, semantic JSON tabular projection, live task focus, and generalized ambiguity reranker** (`src/ctx/gate_policy.py`, `src/ctx/surface_gateway.py`, `src/ctx/hook.py`, `src/ctx/toolresult.py`, `src/ctx/commands/execute.py`, `src/ctx/replay.py`, `src/ctx/task_context.py`, `src/ctx/digest/__init__.py`, `src/ctx/digest/callsite.py`, `src/ctx/digest/searchprof.py`, `src/ctx/digest/pytestprof.py`, `src/ctx/digest/jsonprof.py`, `src/ctx/digest/picker.py`, `src/ctx/digest/decision_client.py`, `src/ctx/config.py`, `src/ctx/sessiondir.py`, `docs/CONFIGURATION.md`, `tests/test_gate_policy.py`, `tests/test_callsite_intelligence.py`, `tests/test_json_projection.py`, `tests/test_unit_reranker.py`):
  - **Lossless MCP gateway persistence:** `surface_gateway._bound_result` now persists oversized text outputs via `Store` + `digest_output` and fits them within `max_bytes` via `clip_redacting` rather than lossy head truncation, falling back to bounded clipping only when no workspace store is attached.
  - **Unified hot-path-safe gate policy:** added stdlib-only `ctx.gate_policy` (`resolve_gate`, `shadow_pressure`, `command_intent`, `verdict_coverage_complete`, `record_gate_event`) shared across `hook._emission_gate`, `toolresult._inline_thresholds`, `execute._passthrough_fits`, and `Gateway.call`. Default caps widen to 24–32 KiB for explicit projections, failing non-flood outputs, starvation-latched commands, and high turn carriage while never widening explicitly tightened caps and never lowering direct read answers (`Read`, `Grep`, `Glob`, `cat`, `sed`, `git diff`, `git show`). Adds opt-in `[budgets] verdict_coverage_gate` (default `false`) and `gate-telemetry.jsonl` reporting via `replay.gate_telemetry_report`.
  - **Live focus & micro-intent:** extended `task_context` with hot-path-safe working-set tracking and `extract_tool_intent` / `current_focus_context`; expanded auto-focus in `digest` from `text/v1` to `("text/v1", "search/v1", "json/v1", "jsonl/v1")` while keeping headless/unfocused digests identical.
  - **AST call-site search lifting & failure locus hydration:** added `ctx.digest.callsite` (`lift_search_matches`, `hydrate_failure_loci`), lifting confined workspace search matches into symbol-anchored cards with role census, enclosing signatures, redacted ±context, and warm-only callgraph callers, plus hydrating real `pytest/v2` failure loci while leaving synthetic fixtures untouched.
  - **Semantic JSON/JSONL tabular projection & ambiguity reranker:** upgraded `JsonProfile`/`JsonLinesProfile` to hoist constant columns, demote URL/opaque noise columns, emit categorical distributions, surface anomaly/focus rows with exact `--json-pointer`/`--lines` addresses, and preserve 3-column head output; generalized `PickerRun.rerank_units` and `DecisionClient.score` (optional question) to invoke the scorer only on ambiguous top-K pools across `search/v1` and `json/v1`.
  - Evidence: hermetic (`check_swallowed_errors`, `check_docs_links`, and targeted pytest suites passed). Not done: live remote HTTP `DecisionClient` scoring calls, compiled native Rust binary parity tests, and full unsharded repository pytest run outside the targeted suites.
- **Opt-in break-even rescue trigger and block freezing by id (#87)** (`src/ctx/proxy.py`, `src/ctx/rescue.py`, `src/ctx/wrap.py`, `docs/CONFIGURATION.md`, `docs/LOSSLESS-RESCUE.md`).
- **Wrap signal-handler race fix (#89) & CI testmon/sharding improvements** (`src/ctx/wrap.py`, `.github/workflows/ci.yml`, `tests/_cli_harness.py`).

## [1.3.3] - 2026-12-06

- **Fix: hardened git program paths found in a second review, read-only fsmonitor gate, and release-delta receipt** (`src/ctx/safegit.py`, `src/ctx/worktree_isolation.py`, `docs/LEARNING-FROM-FREEHAND-AND-FX.md`, `evals/release-delta-unreleased-2026-12-06.md`, `evals/release-delta-unreleased-2026-12-06.json`, `tests/test_safegit.py`):
  - **Hooks defined in config (git 2.54+):** `hook.<event>.enabled=false` becomes a per-hook switch once the repository gives the event's own name a `.command` or `.parallel` (for example `hook.post-index-change.command`). On every git from 2.54, `safegit.command` / `safegit.run` now queries git (`--show-scope --null`) for every configured hook name with `.event`, `.command`, or `.parallel` (including the empty name of a plain `[hook]` section) and disables each by name, returning `Refusal("hooks_unknown")` when git's version cannot be told, when config listing fails, or for `worktree` when repository-local/worktree config has an `includeIf`. `PersistentWorktree.git` now uses `safegit.command` so it enforces both per-name hook disabling and `check_inert_config`.
  - **Signature verifiers (`%G?` in `format.pretty`):** `PRELUDE` now sets `gpg.program`, `gpg.ssh.program`, and `gpg.x509.program` to `/dev/null` alongside `log.showSignature=false`.
  - **Submodule child-git spawning:** `PRELUDE` now sets `diff.submodule=short`, `submodule.recurse=false`, and `status.submoduleSummary=false`, closing `diff.submodule=diff` invoking a submodule's `diff.external` and `reset` recursing into submodules.
  - **Lazy fetch and relative `PATH`:** `GIT_ALLOW_PROTOCOL` is now `ctx/none` (closing empty-helper `::x` URLs that an empty value still allowed), and relative `PATH` entries are stripped from git's own environment.
  - **Stricter fsmonitor alignment & read-only subcommand fast path:** `config.worktree` is read only when `core.repositoryformatversion` is present (0 or 1); `core.bare=true` gives `false`; repository discovery stops at filesystem boundaries; the worktree directory is included in ownership checks; non-normal `GIT_CONFIG_SYSTEM` gives `false`; symlinked `HEAD` marks include the symlink target; `_git_version` caches per binary and working directory without caching failures; and subcommands that never compare the worktree with the index (`_WORKTREE_BLIND`: `rev-parse`, `log`, `show`, `blame`, `cat-file`, etc.) skip the `fsmonitor_setting` memo check (60–90 µs of Python between git calls).
  - **Release-delta receipt:** added `evals/release-delta-unreleased-2026-12-06.md` (and `.json` record) measuring the post-1.3.0 fixes against v1.2.2 and v1.3.0.
  - Residual: clean/smudge filters are handled via `check_inert_config` (since 1.3.2); a version manager's shim that lets the repository pick the git binary, explicit `submodule` commands, and concurrent `.git/config` TOCTOU remain outside `safegit`.

## [1.3.2] - 2026-12-06

- **Shared atomic-write leaf module and `A-CAP-3` crash fault-injection test** (`src/ctx/_atomic.py`, `src/ctx/store.py`, `src/ctx/edit_delta.py`, `src/ctx/read_delta.py`, `src/ctx/mcp_sdk.py`, `src/ctx/rescue.py`, `spec/acceptance-map.json`, `docs/ARCHITECTURE.md`, `tests/test_atomic_write.py`): added stdlib-only leaf module `src/ctx/_atomic.py` (`atomic_write` and `fsync_dir`, importing only `os` at module scope so hook-reachable paths pay zero import overhead), migrated the five private helpers in `store.py`, `edit_delta.py`, `read_delta.py`, `mcp_sdk.py`, and `rescue.py` while preserving `0600` modes, `mcp_sdk`'s skip-identical boolean return, and `RescueState`'s per-thread `.{pid}.{tid}.tmp` suffix and batched directory fsync; added in-process and hard-exit (`os._exit(137)`) crash fault-injection tests against `store.py` verifying the last good generation survives with no partial manifests; moved `A-CAP-3` from `gaps` to `tests` in `spec/acceptance-map.json`. Evidence: hermetic. Not done: the remaining standalone `os.replace` call sites outside these five helpers were intentionally not migrated in this change, and real power-loss hardware / non-POSIX directory-fsync durability was not tested.

- **Hardened git inert-config check before content-touching, merge, and network verbs** (`src/ctx/safegit.py`, `src/ctx/worktree_isolation.py`, `docs/CONFIGURATION.md`, `docs/ARCHITECTURE.md`, `tests/test_safegit.py`): defined `_CONTENT_VERBS` and the documented `_VERB_EXEC_KEYS` verb-to-key table (mapping filter drivers `filter.<name>.clean`/`.smudge`/`.process` to worktree/index content-touching verbs, `merge.<name>.driver` to merge verbs, `core.sshCommand` to network verbs, and noting why `alias.*` never applies), added `check_inert_config()` reading `git config --local --list -z --show-origin` (plus `--worktree` when `extensions.worktreeConfig` is enabled) with bounded timeouts before `safegit.run` and `PersistentWorktree.git`, returned a deterministic `Refusal` naming `git lfs` (propagated as `WorktreeIsolationError("git unavailable: ...")`), added explicit trusted-repo opt-in `CTX_GIT_TRUST_LOCAL_CONFIG=1`, kept system/global config trusted, and updated `safegit.py`'s Known residual docstring. Evidence: hermetic. Not done: submodule operations (nested `.gitmodules` / submodule-local config) are not handled because `safegit` runs no submodule commands, and concurrent TOCTOU modification of `.git/config` between the pre-check and exec remains a residual race.

- **Audit and guardrail tests against caller-overridable MCP routing** (`tests/test_surface_gateway.py`, `tests/test_mcp_sdk.py`, `docs/CAPABILITY-SURFACE.md`, `docs/TOOL-SDK.md`): audited `Gateway.call` (`mcp__` branch), `MCPBackend.call`, `serve_gateway`, `sdk_runtime.call`, and generated `ctx_sdk` wrappers and confirmed no caller-overridable routing (`_remote`, `server`, `tool`, `command`, `argv`) exists — `arguments` passes through solely as JSON-RPC `params.arguments` while server, tool, confirmation policy, and spawned `argv` come exclusively from validated names/records and approved live specs; added guardrail tests pinning this invariant across both `Gateway.call` and `sdk_runtime.call`. Evidence: hermetic. Not done: downstream third-party backend MCP servers' own internal interpretation of their tool arguments is outside `ctx`'s trust boundary.

- **Environment-variation determinism matrix and canonical ordering acceptance tests (`A-DET-2`, `A-DET-3`)** (`tests/test_determinism_matrix.py`, `spec/acceptance-map.json`): added a subprocess golden matrix asserting byte-identical handles, manifests, digests, and search outputs across varied `TZ`, `LANG`/`LC_ALL`, `PYTHONHASHSEED`, copied repository clone paths, and fresh interpreter restarts against shared and isolated stores; added canonical JSON key-order and coordinate-sorting assertions across invocation, snapshot, checkpoint, and investigation manifests, search/query/plan derived JSON blobs, and search/corpus result sets; moved both `A-DET-2` and `A-DET-3` from `gaps` to `tests` in `spec/acceptance-map.json`. Evidence: hermetic. Not done: non-POSIX locales not installed in the container image (e.g., Windows codepages or locale-specific LC_COLLATE builds) were not tested.

- **Swallowed-error AST ratchet** (`scripts/check_swallowed_errors.py`, `scripts/swallowed_errors_baseline.json`, `.github/workflows/ci.yml`, `CONTRIBUTING.md`, `tests/test_swallowed_errors.py`): added a stdlib-only AST checker counting every broad `except` / `except Exception` / `except BaseException` handler whose body contains no `raise` against per-file limits in `scripts/swallowed_errors_baseline.json` (479 handlers across 92 modules at seed; `# fail-open: <reason>` on the `except` line exempts handlers only in documented fail-open modules in `FAIL_OPEN_MODULES`, and `--update` only lowers counts), wired it into the `minimal` CI job, left `.ctx-debt.jsonl` untouched (reserved for `ctx debt` runtime/architectural debt records), and added regression tests with planted handlers. Evidence: hermetic. Not done: existing baseline handlers in `src/ctx/` remain recorded to be narrowed or annotated over time, and handlers catching narrower base classes or delegating exception swallowing into called helper functions are not tracked by the AST scan.

- **Docs facts: remove stale `~60 modules` claim and enforce module-count consistency** (`CONTRIBUTING.md`, `scripts/check_docs_facts.py`, `tests/test_acceptance_map.py`): removed the outdated `"~60 modules"` and `"flat package"` phrasing from `CONTRIBUTING.md` (where `src/ctx/` now spans 157 top-level modules and 231 Python files across subpackages), added `_check_module_count_claims()` in `scripts/check_docs_facts.py`, and added a regression test ensuring module-count claims do not drift. Evidence: hermetic. Not done: `CHANGELOG.md` historical entries are intentionally excluded from module-count checks, and prose outside top-level `*.md` and `docs/**/*.md` is not scanned.

- **Timed-out MCP calls report outcome unknown** (`src/ctx/surface_gateway.py`, `src/ctx/sdk_runtime.py`, `docs/CAPABILITY-SURFACE.md`, `docs/TOOL-SDK.md`, `tests/test_surface_gateway.py`, `tests/test_mcp_sdk.py`): separated `MCPBackend._rpc_exchange` into `"not_sent"`, `"sent_no_response"`, `"error"`, and `"ok"`; on `"sent_no_response"`, sends best-effort `notifications/cancelled`, closes the backend for clean respawn, checks `readOnlyHint` (consulting `tools/list` if not cached), keeps plain errors for read-only calls, and returns `outcome unknown: the call may still be running; check its effects before retrying` with `_meta.outcomeUnknown = true` for mutating/unannotated calls, surfaced in `sdk_runtime.call` as `ToolOutcomeUnknown(ToolError)`. Evidence: hermetic. Not done: gateway tool telemetry does not separately classify `outcomeUnknown` outcomes, and host-owned direct MCP spawns outside `ctx` remain governed by the host.

- **Hook allowlist and chain-splitter parity tests** (`tests/test_hook.py`): added structural parity checks enforcing synchronization across `ctx.hook._VERB_FLAGS`, `ctx.hook._MCP_GET_SELECTOR_KEYS`, `ctx.hook._MCP_OP_OPTION_KEYS`, and `ctx.mcp.TOOL_SCHEMA` selector/option descriptions, plus deterministic differential parity tests comparing `ctx.hook._split_simple_chain` against `ctx.shsplit.split_segments` over valid chained commands, quoted operators, and bailout meta-characters. Evidence: hermetic. Not done: `ctx.hook._split_simple_chain` still skips empty `;;` or shell control keywords (which are outside its simple-chain target) rather than acting as a full POSIX parser.

- **Partial host usage stays partial, not zero** (`src/ctx/usage.py`, `docs/TASK-EXECUTION.md`, `tests/test_usage.py`, `tests/test_pricing_unpriced.py`): documented guaranteed (`input_tokens`, `output_tokens`) vs optional (cache/turn) counters per host (`parse_claude_json`, `parse_codex_jsonl`, `parse_antigravity_sdk_json`, `coerce_usage`), separated turn/optional defaults via `_turns` and `_opt_counter` while preserving PR #83 Haiku 5.5 estimation and `_TOKEN_CEILING` clamping, added `ActualUsage.unreported_fields` and `.partial`, kept `cost_usd=None` (`cost_basis="partial_unpriced"`) when a guaranteed counter is omitted without a host-reported dollar figure (propagating `status="partial"`, `unreported_fields`, and `TaskNode.cost_complete=False`), and updated five synthetic tests in `tests/test_pricing_unpriced.py` to specify explicit `0` counters instead of omitting them. Evidence: hermetic. Not done: host adapters that do not emit usage JSON (such as ACP) still record usage as absent (`None`), and downstream `ctx statusline` rendering was not altered to display per-field gaps.

- **Backend MCP `env_mode` (`inherit` warn-first and `allowlist`)** (`src/ctx/surface.py`, `src/ctx/installer.py`, `src/ctx/surface_launch.py`, `src/ctx/surface_gateway.py`, `docs/CAPABILITY-SURFACE.md`, `docs/CONFIGURATION.md`, `tests/test_surface.py`, `tests/test_surface_gateway.py`): added `ServerSpec.env_mode` (default `"inherit"`, opt-in `"allowlist"`), filtered ambient environment down to safe OS/locale/TLS/proxy vars plus declared `spec.env` under `"allowlist"`, emitted one deterministic stderr warning per spawn naming secret-like ambient variable names (never values) under `"inherit"`, persisted and enforced `env_mode` across `.ctx-surface/backends.json` snapshots without letting snapshots weaken live `"allowlist"`, and displayed `env_mode` in `ctx surface inventory`, `ctx surface explain`, and gateway `surface_index`. Evidence: hermetic. Not done: flipping the default from `"inherit"` to `"allowlist"` is deferred to a future major/minor change after warn-first rollout; host-owned spawns outside `ctx` (such as direct Claude Code / Codex stdio launches) are governed by the host, not `spawn_params`.

- Harden `ctx.proxy` (`_RelayHandler`) against DNS rebinding and browser CSRF by rejecting any `Origin` header or non-loopback/empty/duplicate `Host` header (allowing only `127.0.0.1`, `localhost`, `[::1]` with optional port, and missing `Host` for HTTP/1.0 clients) before reading the request body, returning deterministic `403 Forbidden` with `Connection: close` and leaving `window.json`, `wire.jsonl`, and `rescue.json` untouched (`docs/ARCHITECTURE.md`, `tests/test_proxy.py`). Breaking setups: clients reaching the proxy through a non-loopback `Host` header (for example, a container pointing at the proxy via `host.docker.internal` or a custom hostname) are now refused with `403`. Evidence: hermetic. Not done: HTTPS/TLS proxy listener mode does not exist and was not tested; live browser CORS preflight was not executed.

- **Third-party notices for vendored SCIP files** (`THIRD_PARTY_NOTICES.md`, `pyproject.toml`, `scripts/check_distribution.py`, `src/ctx/_vendor/__init__.py`, `tests/test_vendor_notices.py`, `docs/SUBSTRATE.md`): recorded the verified upstream origin (`https://github.com/scip-code/scip` tag `v0.10.0`, commit `1c2b6db7e560d5233c944f36e4ac1377cc6963fc`, no upstream `NOTICE` file) and verbatim Apache-2.0 `LICENSE` for `src/ctx/_vendor/scip.proto` and `src/ctx/_vendor/scip_pb2.py`, shipped `THIRD_PARTY_NOTICES.md` in both sdist and wheel (`ctx/THIRD_PARTY_NOTICES.md`), asserted it in `scripts/check_distribution.py`, and added a test covering every file under `src/ctx/_vendor/`. Not done: optional runtime extras such as `protobuf` are separate packages installed by users and are not covered by `THIRD_PARTY_NOTICES.md`.
- **Release-delta runners** (`evals/release_delta/`): nine model-free runners that compare two source trees on the same inputs, with a receipt for v1.2.2 → v1.3.0 (`evals/release-delta-1.3.0-2026-12-06.md`). The rescue and pressure-signal runners hand rescue the value each tree's own proxy hands it (`last_budget_pct` where the proxy has one). The pressure-signal runner reads the ladder rung through `ladders.measure`, as `ctx ladders` does, and records an error instead of a rung when a cell hits more than one. The rescue timing runner adds a `steady_settled` cell: a steady request that arrives after the archive's file timestamps have settled.
- **Fix: 1.3.0 regressions measured by that receipt** (still present in 1.3.1).
  - **Trimming follows a working budget, not the window** (`src/ctx/proxywindow.py`, `src/ctx/proxy.py`, `hook`, `toolresult`, `_retrieval/get`, `engagement`, `resolver`, `ladders`, `installer`, `commands/retrieve`, `statusline`): 1.3.0 read the real 1M window of Opus, Sonnet and Haiku 5.5, which moved every output-trimming rule from about 140K prompt tokens to 700K: a 12 KB Bash result cost 3,000 prompt tokens at 250K instead of 266, and opt-in rescue at `--rescue-pct 70` cost 1.8× (2.6× on Haiku 5.5) over a long session. The proxy now also writes `working_budget` and `budget_pct` (prompt tokens over `min(window, 200000)`) to `window.json`, and the guard, `ctx run`'s inline cap, `ctx get`'s budget, digest engagement, the resolver, the pressure ladder and rescue follow it. `window_pct` stays the real window, and the status line mark and checkpoint hint still use it. The doctor prints both numbers when they differ, as does `ctx stats --session` for a `CTX_WINDOW_FILE` gateway. `CTX_WORKING_BUDGET_TOKENS` moves the cap; `window` restores 1.3.0's trimming, except for a `window.json` without `window_pct` (next item).
    - A `window.json` with no `budget_pct` (an older proxy, or a gateway named by `CTX_WINDOW_FILE`) is recomputed from its token count when the working budget is smaller than its `context_limit`, or when it has no `window_pct` at all. Otherwise its own `window_pct` is used as written, as 1.3.0 did. A file with tokens and a limit but no `window_pct` now applies pressure; 1.3.0 applied none.
    - Every reader of these numbers (the guard, `ctx run`, the ladders, the status line, `ctx stats`, the doctor) ignores booleans, NaN, infinities and integers too large for a float. Such a value applies no pressure instead of raising.
    - The pressure ladder's rungs follow the factor the guard scales its budgets by (`proxywindow.pressure_factor`), so they move with a configured `window_pressure_pct`, and the floor rung starts where that factor reaches a quarter: 107.5% full at the default 70, not 100%.
  - **Faster rescue archiving** (`src/ctx/rescue.py`): an epoch's blobs are written as one batch. Up to 8 threads each write, fsync and close one temporary file; every rename comes after every data fsync; then `elided/` gets one best-effort directory fsync (POSIX only) before any stub is sent, where 1.3.0 fsynced the directory after each blob. If no thread can be started the batch is written on the calling thread. A blob this process has already hashed is re-checked by file identity (device, inode, size, mtime, ctime) instead of being re-read and hashed on every request, but only once its timestamps are older than that check by more than the filesystem's timestamp granularity (2 s on whole-second timestamps, else 50 ms), since a same-size rewrite within one tick keeps every field. Until then, as in the requests just after an epoch, it is hashed as in 1.3.0. A blob found intact by hashing that this process has not yet recorded after a directory fsync (one another request renamed, or one from an earlier run) gets that fsync before its stub. `elided/` permissions are checked once per request, not once per blob.
  - **Aggregate Haiku 5.5 pricing** (`src/ctx/pricing.py`, `src/ctx/usage.py`): 1.3.0 priced aggregate usage (a host's result envelope in the usage summary, `ctx gain`) at base rates, about 4× low on long-prompt sessions. With a request count (Claude Code's `num_turns`), the usage summary now estimates the long card's share. It assumes the prompts grew evenly up to about the cache-write total, held between the mean and twice the mean prompt. Measured on synthetic sessions: a cached session that never passes 100K is priced at base rates unless its largest prompt is within about one request's uncached input of the line (up to about 1.3× high there) or its cache was rewritten whole after an expiry (up to about 4× high). One that grows evenly across 100K lands within 15% of the per-request sum from about 30 requests, and within 0.7× to 1.4× at 10; one that jumps across it can read as low as 0.4×. Usage with no cache tokens assumes even growth from about zero; a single request is exact, and other sessions read from about 0.3× to about 4×. Without a request count (Codex, whose turns are user turns, and `ctx gain`) base rates stay, and the caveat says the figure may be up to 5× low. Either way a named `pricing_caveats` entry bounds the error. The scorecard is exact, as in 1.3.0.
  - **Price rows** (`src/ctx/pricing.py`, `scorecard`, `orchestrator`, `commands/admin`): an id such as `claude-opus-6` that matches only the bare `opus` row is listed in `unpriced_models`. A `.ctx-prices.json` row whose rates are not prices (`"TBD"`, `null`, negative, infinite, or too large for a float) or that lacks one of the four rates (a missing rate read as $0 and counted as priced) is skipped, and the model it matched is listed too. In 1.3.0 a bad row raised out of the usage parser and failed the node launch; the scorecard, which now reads `.ctx-prices.json`, does not fail on one either. A family row in the repository's own `.ctx-prices.json` counts as priced. The scorecard and `ctx gain` print "price row missing, generic or unusable (estimated rates)" for listed models. The scorecard now applies the repository's `.ctx-prices.json`, and the orchestrator prices a node by its catalogue model id, not the launch alias.
  - **Corrupt host usage** (`src/ctx/usage.py`): a count of `Infinity`, `NaN` or an integer too large for a float in a host's usage envelope no longer raises out of the usage parser and fails the node launch, as it has since at least 1.2.2. Counts are held to 10^15, and a host dollar figure that is not finite is ignored.
  - **fsmonitor: git's own daemon kept, no program passed on** (`src/ctx/safegit.py`): hardened git still turns fsmonitor off by default, now with the empty value (`core.fsmonitor=`), which is off on every git version; before git 2.36, 1.3.0's `false` named a hook command. It keeps git's own daemon when the effective setting is a boolean true and the git that runs is 2.36 or later. A hook program is never passed on, from the repository's config or the user's own global or system config: git runs it with the worktree as its directory, so a relative path, a bare name on a relative `PATH`, or even `/bin/sh` (run as `/bin/sh 2 <token>`, which executes the repository's file `2`) runs a file the repository chose, and whether an absolute path resolves into the repository can change between any check and git's exec. A user whose global config names a watchman hook loses fsmonitor in sidecar git calls, as in 1.3.0; their own `git status` is unchanged. Plain `[include] path` entries in the global and system config are followed. The repository is the one git finds: a `.git` directory counts only when git would call it a git dir (a `HEAD` that is a symlink into `refs/`, or whose first 255 bytes are `ref:`, git's blanks and `refs/`, or a 40-digit object id; and `objects` and `refs` it may search in the common dir), else the walk passes over it as git does; a `.git` file must read exactly `gitdir: <path>` and name a git dir; and a bare repository, or a git dir the walk starts in, turns it off. The trusted files are the ones git reads: `GIT_CONFIG_GLOBAL` alone when set (empty: none), `$XDG_CONFIG_HOME/git/config` only when that variable is not empty, nothing from `HOME` when it is unset, and `GIT_CONFIG_SYSTEM` with `.` and `..` folded as git folds them. An `[includeIf]` in any file read, any include in the repository's config, a `.git`, git dir or common dir another user owns, an empty `commondir` (git dies on it), an `extensions.worktreeConfig` that is not a boolean (git dies on it, or reads `0b1` through its libc), a config location relative to git's working directory, more than 64 config files or 4 MiB of config in one answer (includes can fan out), a `.git` that is neither a directory nor a regular file or whose `stat` fails for another reason than not being there (git 2.56 refuses such a repository; 2.43 passed over it), a file that is not a regular file of at most 1 MiB (an absent file or `/dev/null` reads as empty), or a line with more than 100 section headers turns it off. The config is read in time linear in its size (1 MiB of `[a]` on one line took about 55 s before the header walk was fixed, inside `argv`, before `run`'s timeout starts), and values are read as git reads them: CRLF line endings fold as git folds them, an integer boolean may have leading whitespace, as git's `strtoimax` allows, and an include path holding a tab, a carriage return (read as a space by git 2.43 and as itself by git 2.56) or a byte that is not UTF-8 turns it off on every version. The answer is memoized per process: a later git call in the same repository re-checks the identity of every file and directory the answer read (device, inode and owner; size and timestamps for files; group and mode for the rest) instead of reading and parsing the config again: about 30 µs instead of 100–130 µs a call, measured on a small repository whose setting is in its own or the global config. The git version an answer used is asked once per binary, keyed by its path and identity, so a git replaced at the same path is asked again. Each identity comes from the same `stat` as the decision it supports, so a `.git` created during the walk is seen on the next call. A file is trusted unchanged only once its timestamps are older than the answer by the filesystem's timestamp granularity (rescue's rule). An answer that failed (any path it could not `stat` included), found no repository, or followed a `~name` include (which reads the user database) is not kept. A write that moves no `stat` field, such as a store through a shared writable mapping, is not seen; every answer, stale or not, is off or git's own daemon.
- **Fix: hardened git ran programs the repository named, in four ways 1.3.0 and 1.3.1 missed** (`src/ctx/safegit.py`). Found while reviewing the fsmonitor change. Each has a test; the end-to-end one for hooks defined in config needs git 2.54 or later and is skipped on older git.
  - **Signature verifiers:** with `log.showSignature` on in any config, `log` and `show` of a signed commit ran `gpg.program` (or `gpg.ssh.program`, `gpg.x509.program`), which the repository can name. The prelude now sets `log.showSignature=false`.
  - **Lazy fetch:** in a partial clone, reading an object it lacks (`show`, `log -p`, `blame`, `diff`) made git fetch it through the promisor remote's transport, which the repository names: an `uploadpack` program, an ssh command, `ext::`. The environment now sets `GIT_ALLOW_PROTOCOL` empty, which overrides every `protocol.*.allow`, and `GIT_NO_LAZY_FETCH=1` (git 2.44+), which stops the fetch before it starts.
  - **Hooks defined in config:** git 2.54 runs `hook.<name>.command` for each `hook.<name>.event`, which `core.hooksPath` does not turn off, and `git diff` can write the index, which fires `post-index-change`. The environment now sets `hook.<event>.enabled=false` for every hook event (git 2.55+) through `GIT_CONFIG_COUNT`. On git 2.54, which has no per-event switch, `run` first asks git for the names of the hooks defined in config and turns each off by name, except for subcommands that fire no hook; when git cannot say, `run` returns the new Refusal `hooks_unknown` instead of running unhardened.
  - **A relative git:** `run` starts git with the repository as its working directory, so a relative `PATH` entry (`.`, `bin`, an empty one) or a relative `CTX_GIT` ran the repository's own `git`. Relative `PATH` entries are skipped, and `CTX_GIT` is taken from this process's directory.

## [1.3.1] - 2026-12-05

- **Stateright formal verification & differential conformance (`formal/stateright/`, `tests/test_stateright_conformance.py`)**:
  - Added three exhaustive Stateright models (`RouteOrchestratorModel`, `EditTxModel` with `LinearizabilityTester` over cooperative multi-file transactions, and `RelayModel`) plus JSON/JSONL trace emitters and a Python differential conformance test suite.
- **Model-checked bug fixes (`src/ctx/orchestrator.py`, `src/ctx/relay.py`)**:
  - `run_route`: refuse launching `attempt > max_attempts` when resuming after a crash while attempt `max_attempts` was open, recording a `stop_blocked` steward decision instead.
  - `_compact_locked`: keep unexpired broadcast signals (`to == "*"`) and their delivery receipts until TTL expiry rather than dropping them on first delivery.
  - `_compact_locked`: check the latest watch expiry per `watch_id` before dropping expired `unwatch` tombstones so unwatched subscriptions are not resurrected.

## [1.3.0] - 2026-12-05

- **Lessons from Microsoft FreeHand and Vercel fx.** Ideas were borrowed, not code. Design review: `docs/LEARNING-FROM-FREEHAND-AND-FX.md`.
  - **Current Claude prices and context windows** (`src/ctx/data/model-prices.json`, `src/ctx/pricing.py`, `src/ctx/data/model-catalog.json`, `src/ctx/catalog.py`, `src/ctx/proxy.py`):
    - Every versioned Claude price row was checked against the live pricing page, and every Claude context window against the live models page, on 2026-12-05. Each row names its page in `source`, and the price table's note records the check. The five price rows added that day (Opus 4.5, 4.1 and 4, Sonnet 4.5 and 4) and every Claude window row also carry the fetch date.
    - Each Claude model from Fable/Mythos 5.x down to Opus 4, Sonnet 4 and Haiku 4.5 now has its own row, ahead of the old bare `opus`/`sonnet`/`haiku` fallbacks.
    - Price corrections: Opus 5.5 had been priced at $15/$75 per MTok (it is $4/$20), and Opus 4.5 at $15/$75 (it is $5/$25).
    - In the price matcher, model ids and match strings are normalised the same way: dotted versions, a trailing `[1m]` and gateway prefixes. A dated suffix is passed over by the boundary match, and the window lookup strips it. A match ending in a digit no longer runs into another digit, so `claude-opus-5` does not price `claude-opus-55`.
    - Haiku 5.5's second rate card (prompts over 100,000 tokens: $0.50/$2.50) is applied per request where per-request usage exists (the scorecard reading `wire.jsonl`). Sites that only see aggregates keep base rates and name the gap in `pricing_caveats`.
    - `pricing.price_match` reports a fallback. The scorecard, usage summary and `ctx gain` list fallback-priced models as `unpriced_models`.
    - Context windows come from `catalog.context_window_for`. Before, the proxy assumed 200K for every model, and gave Sonnet 5 1M only when its id carried `[1m]` or the request sent the 1M beta header. Now Opus 4.6+, Sonnet 4.6+, Haiku 5.5 and Fable/Mythos are 1M, and Opus 4.5 and earlier, Sonnet 4.5 and earlier, and Haiku 4.5 are 200K.
    - An unknown model still reads as 200K, with the new additive `window_known: false` in `window.json`. The doctor row then says the window is assumed.
  - **Claude host lineup** (`src/ctx/hosts.py`): `claude-opus-5-5`, `claude-sonnet-5-5` (default) and `claude-haiku-5-5` (coordinator). CLI aliases are unchanged. The old ids `claude-opus-4.8` and `claude-sonnet-4.6` no longer name host models. A routed node that pins one of them together with a host falls back to the best eligible model on that host; one that pins only the model is routed across all unattended hosts.
  - **Crash-safe lossless rescue** (`src/ctx/rescue.py`, `src/ctx/proxy.py`, `docs/LOSSLESS-RESCUE.md`):
    - `rescue.json` is written atomically and keeps `rescue.last_good.json`. A damaged file moves aside to `<name>.corrupt` (`rescue.json.corrupt` or `rescue.last_good.json.corrupt`).
    - Recovery, reset, save failure and archive write failure are named in `degraded_reason`, each with a stderr line. A busy lock makes the proxy observe-only, which its startup banner says. Nothing resets silently.
    - A second proxy on the same state directory becomes observe-only and says so in its banner.
    - Elided bytes are archived before the stub is sent. A damaged archived blob is repaired, the blob rename is made durable, and a block whose stub would not be smaller stays verbatim. A resolved failed edit is the one exception: it is elided for what it says, not for its size.
    - `elided/` is kept 0700 (tightened if an older version made it wider) and blobs are written 0600. Elision does not redact content.
    - New counters appear in `wire.jsonl` only when nonzero, so the wire is byte-identical otherwise.
  - **Lost background jobs** (`src/ctx/jobs.py`, `src/ctx/commands/execute.py`):
    - A job whose supervisor died is reported as `lost` (`orphaned_reason=supervisor_gone`) instead of a fake SIGKILL timeout. Unless a `--kill` was requested for it, its digest starts with a pinned notice that it may have partly run and its effects should be checked before running it again. A job that was killed still reads as timed out, with no notice.
    - A capped stream's saved tail is rebuilt from the tail ring, which the supervisor now checkpoints, as it would be for a finished job. When the ring cannot be trusted, the digest says `output incomplete` instead of `output (complete)`, and the manifest gains an additive `outputIncomplete` key.
    - The status line reads `lost (ctx stopped supervising it)` instead of `signal None`.
    - `--kill` on an already-lost job no longer turns the loss into a timeout.
    - A dead supervisor that has not been reaped (a zombie) now counts as gone.
    - `job_status` prints `quiet Ns: no new output` after 60 seconds of silence.
    - The capped-capture line warns against a blind rerun.
  - **Hardened git for every sidecar git call** (`src/ctx/safegit.py`; `workspace`, `worktree_isolation`, `api_contracts`, `searchq`, `pack`, `execution`, `facts`, `plan_exec`, `scorecard`, `astgrep`, `filesets`, `native_prewalk`):
    - A repository's own config cannot run a pager, hook, fsmonitor, external diff or textconv program, including through `git blame`.
    - Inherited repo-steering `GIT_*` variables are dropped. System and global git config are still read, so `safe.directory` keeps working.
    - A static test forbids bare git subprocesses. The doctor has a `git hardening` row.
    - A failed git listing is named (`walk`, or `repos[].degraded` in contracts) instead of silently walking the tree.
    - Known gap: clean and smudge filter drivers still run.
  - **Search `rev:` filter** (`src/ctx/searchq.py`): a value starting with `-` is refused. Before, `rev:--output=<path>` could make `git log` write a file. This predates this release.
  - **Rules name their enforcers** (`.github/workflows/ci.yml`, `spec/ACCEPTANCE.md`, `spec/acceptance-map.json`, `scripts/check_docs_facts.py`, `CONTRIBUTING.md`):
    - The Tier-0 `sj_canary` set runs as its own fast CI job. It now includes the jobs, secret-retrieval and store-fallback tests. A test fails if a required file loses its mark or the docs describe a different set.
    - Every MUST in `spec/ACCEPTANCE.md` has a stable id mapped to tests or to a named gap with a reason. The docs check fails on an unmapped, stale or malformed entry, and on a MUST bullet in any other shape.
  - **Model-free eval gates** (`evals/prefix_break.py`, `tests/test_prefix_break.py`, `tests/test_digest_needles.py`):
    - A prompt-cache prefix-break check proves that rescued requests extend each other between declared epochs, message for message, compared as canonical JSON with `cache_control` markers removed. Envelope re-serialisation is reported separately.
    - Planted needles at the head, middle and tail of 2×, 10× and 100× cap output must be shown or reachable by an exact handle.
  - **Tracebacks keep their exception line** (`src/ctx/digest/text.py`): `<Name>Error:` and `<Name>Exception:` lines (including pytest's `E` gutter) rank as decisive. Before, that line ranked as no signal, so it survived only by landing in the head or tail window. In the needle gate's planted tracebacks it never did, which is how the gate found this.
  - Tests no longer depend on an ambient `GITHUB_TOKEN` (`tests/test_mcp_sdk.py`).
  - **Not done:**
    - Ranked (BM25) search over saved evidence. Evidence search today is literal. A new op in the ctx MCP tool changes a cached-prefix asset, so it needs a `PREFIX_VERSION` bump.
    - Typed overflow handling.
    - An opt-in model-visible meter.
    - Per-tier engagement profiles. The lean-model list is still one flat list.
    - A flight recorder and `ctx trace`.
    - Read-only adapters for other harnesses' recorded session logs. Today ctx reads recorded logs from two hosts only: Claude Code transcripts (`ctx replay`) and a Codex rollout's final token total (`ctx statusline codex --rollout`).
    - A general A/B harness for any change, with alternating arm order and a paired pass-rate delta. Today's are experiment-specific: `evals/cache_ab.py` and `evals/edit_matrix.py` alternate arm order, and `evals/acciobench` reports a paired solve-rate delta in fixed order.
    - Boundary and CLI-shape registries, and latency budgets.
    - The Haiku 5.5 long-context card in the status line.

## [1.2.2] - 2026-12-05

- Language-server shutdown now terminates and reaps the direct child when the host installs a custom `SIGCHLD` handler or process-group signaling fails. A child that ignores TERM receives KILL after two seconds.
- Language-server shutdown also handles launchers whose descendants keep stdout open. Shell permission checks preserve quoted file operands when parsing redirections.

## [1.2.1] - 2026-12-02

- **Redaction-safe text clipping** (`src/ctx/anvil_bridge.py`, `src/ctx/mcp_sdk.py`, `src/ctx/skill_catalog.py`):
  - Replaced four raw substring slices in `_clip`, `_clean`, `_summary`, and `render_list` with `textutil.clip_redacting(...)` so truncated reason strings, tool descriptions, and skill summaries cannot leave partial credential prefixes across cut boundaries (`tests/test_no_raw_text_clips.py`).

## [1.2.0] - 2026-12-02

- **Hierarchical capability surface.** Raw MCP servers are reachable only through SDKs, SDKs only through skills, and skills only through one search. Docs: `docs/CAPABILITY-SURFACE.md`.
  - **One skills search** (`src/ctx/skill_catalog.py`, `ctx skill search|load|list`, MCP ops `skill_search` / `skill_load`):
    - Deterministic ranking over every user, workspace and catalog skill and every generated MCP SDK card.
    - Card ids are `<origin>:<scope>:<name>`. When two skills share an id, the first is used and the others are listed as shadowed.
    - Descriptions are redacted before they become search terms.
    - `PREFIX_VERSION` goes from 13 to 14. The resident prefix is about 952 tokens, under the 1,000 limit.
  - **MCP servers become SDKs** (`src/ctx/mcp_sdk.py`, `src/ctx/sdk_runtime.py`, `ctx skill sdk-build`):
    - Each stdio server becomes a generated `ctx_sdk.<server>` module, a `ctx.sdk.server/v1` record and a skill card.
    - A tool not marked `readOnlyHint` requires `confirm=True`.
    - Environment values are never stored.
    - A call is refused if the server's argv changed since the build.
    - `ctx py` can import `ctx_sdk`. The original script is still recorded as the provenance.
  - **Optional Anvil compiler** (`src/ctx/anvil_bridge.py`): `--anvil auto|require|never` runs `anvil adopt` to add intent examples and confirmation requirements. It can only make a tool stricter.
  - **Changes before the session starts** (`ctx wrap <host> --surface hierarchical`, or `[surface] wrap = "hierarchical"`):
    - Claude Code: `skillOverrides: "off"` for every non-kernel skill, and a strict MCP config containing only `ctx`.
    - Codex: a private `CODEX_HOME` for the session, with `[[skills.config]] enabled = false`.
    - Antigravity: a locked swap of its config, restored byte for byte on exit.
    - The wrap receipt reports hidden skills, hidden servers and anything still visible.
  - **Quarantine and restore** (`src/ctx/surface_quarantine.py`, `ctx setup --global --hierarchical`, `ctx surface restore`):
    - Moves are recorded in a ledger with tree hashes.
    - A path that is occupied again is never overwritten.
    - A crashed session is restored on the next launch.
- **Complete inventory** (`surface.skill_roots`):
  - `ctx surface inventory` now reads `~/.gemini/skills`, `~/.codex/skills`, `~/.agents/skills` and the Antigravity user MCP config.
  - On a typical Antigravity VM the skill count went from 0 to 8.
  - Supporting files are counted in their skill's deferred tokens instead of being listed separately.
- **Not done:**
  - Live runs of the hierarchical launch against Claude Code, Codex and Antigravity. The evidence so far is hermetic only (fake host binaries and fake MCP servers).
  - Wrapping remote MCP servers.
  - A persistent pool of SDK backends.
  - Hiding host plugin skills.
  - Support for Hermes, oh-my-pi, OpenCode and dsh (refused).

## [1.1.1] - 2026-12-01 (PyPI release)

Security, prompt-boundary, and reliability hardening release:

- **Antigravity SDK HITL Policy Safety** (`contrib/ctx-agy/ctx_agy.py`):
  - Removed unconditional `policy.allow_all()` from `LocalAgentConfig` so shell-executing
    tools (`run_command`, `ctx_repair`) preserve SDK human-in-the-loop confirmation by
    default, while allowing callers to pass explicitly scoped `policies`.
- **Self-Approval & Shell Permission Hardening** (`src/ctx/hook.py`, `src/ctx/ccperm.py`):
  - Hardened `_ctx_self_approved` and `_printed_read` to reject foreign/aliased MCP
    `workspace` parameters, validate MCP `options`/`selector` keys against `_VERB_FLAGS`
    and `_PATH_FLAGS` (demoting `store` to `path` whenever path-bearing options are
    present), and extract/check workspace path targets for Bash and MCP `q`, `map`, `def`,
    and `refs` instead of returning `[]`.
  - Fixed `_rewrite_stays_in_workspace` to inspect the post-`_apply_rewrite` `rewrite`
    field (returning `_untouched(decision, ws_root)` when `cwd` is outside `ws_root`).
  - Replaced raw regex splitting in `ccperm.liberal_segments` and `ccperm._file_args`
    with quote-aware `shsplit.split_segments` and POSIX `shlex` redirect extraction so
    quoted metacharacters (e.g. `cat "/outside/a;b"`) remain intact and unparseable
    quoting fails closed with `"ask"`.
- **Code Reference Secret/Ignore Enforcement** (`src/ctx/codeverbs.py`):
  - Enforced `ws.is_ignored(...)`, `is_credential_file(...)`, and private-key line masking
    in `_jedi_refs` and `cmd_refs`, snapshotting files before emitting source lines so
    policy-excluded or unreadable files are dropped rather than returned unredacted.
- **Cross-Section Prompt Boundary Escaping** (`src/ctx/orchestrator.py`,
  `src/ctx/digest/decision_client.py`, `src/ctx/collab.py`):
  - Passed sibling `extra_escape_tags` to all multi-section `wrap_untrusted(...)` calls in
    `route_task`, `_node_prompt`, `DecisionClient.score`, and `handoff_packet`.
- **Runtime Reliability & Logic Fixes** (`src/ctx/collab_sessions.py`, `src/ctx/proxy.py`,
  `src/ctx/lsp.py`, `src/ctx/query.py`, `src/ctx/controllers/investigation.py`,
  `src/ctx/global_setup.py`, `src/ctx/digest/intakeprof.py`):
  - Guarded shallow session roots (`len(root.parents) <= 3`) in `collab_sessions._event`.
  - Raised `EOFError` on truncated client request bodies in `proxy._RelayHandler._read_exact`
    instead of forwarding partial payloads upstream with the original `Content-Length`.
  - Checked `p.poll() is None` before `os.killpg` in `lsp.Client.close` and moved
    `self._dead.set()`, `stdin`/`stdout`/`stderr` cleanup, and `self._proc = None` into
    `finally` with `OSError` guards.
  - Replaced fragile `files_seen[-1]` check in `query._stage_history` with a bounded
    `tracked_files` set so interleaved hits enforce `HISTORY_FILE_CAP` consistently.
  - Caught `InvestigationError` in `controllers/investigation.py:run` so invalid operator
    or repair preconditions record `"action.refused"` instead of aborting as `"interrupted"`.
  - Refused symlink traversal via `write_safely` in `global_setup.apply_git_exclude`,
    fixed missing `import os` in `hosts.antigravity_cloud_vm_path`, added `-P` isolation
    to `tools_install` `pip` fallback, and cleaned up minor identifier typos in `intakeprof.py`.

## [1.1.0] - 2026-11-30 (PyPI release)

- **Precomputed Depth-3 Reach Index** (`src/ctx/callgraph.py`, `ctx.callgraph/v2.4`):
  - Precomputes scoped reverse-edge depth 1–3 caller reach (capped at 256 callers per
    seed with exact BFS fallback for larger hubs) and caches it in the existing per-workspace
    callgraph store (zero daemon).
  - Turns `ctx impact --depth 1..3` into `O(seeds × reach)` dict lookups with exact
    mathematical parity against full BFS (measured on this repo: 5,336 indexed nodes,
    0/120 parity mismatches, 0.12 ms vs 3.78 ms full BFS).
- **Cross-Repo API Contracts** (`src/ctx/api_contracts.py`, `ctx contracts`):
  - Discovers and normalizes HTTP routes (`http::METHOD::/path/{param}`), gRPC RPCs
    (`grpc::Service.Method`), GraphQL operations (`graphql::Type.field`), pub/sub topics
    (`topic::name`), and environment variable contracts (`env::KEY`, template files & code
    only — raw `.env` files are excluded and values are never read or emitted).
  - Scans the current workspace, configured `[aliases]` repos, and repeatable `--repo PATH`
    arguments (deduplicating nested subdirectories), classifying `cross_repo`, `matched`,
    `orphan_provider`, and `orphan_consumer` contracts with redaction before path normalization
    and linear-time regexes.
- **Speculative Edit Previews & Atomic Shadow LSP Overlay** (`src/ctx/lsp.py`,
  `src/ctx/lsp_service.py`, `src/ctx/edit_transactions.py`, `ctx edit preview --speculative`,
  `ctx edit replace --speculative`):
  - Evaluates planned edits entirely in memory (zero disk writes, zero `didSave` or watch
    events, zero persisted diagnostic receipts) using Tier 1 builtin syntax + public-signature
    diffing and Tier 2 atomic `shadow_diagnostics` over the reused LSP broker.
  - Restores previously open documents with monotone LSP versions, closes shadow-opened
    documents, taints/invalidates cross-file diagnostic caches, and fails closed (tearing
    down the broker client) on any restoration error.
- **Lossless `CX1/1` Compact Wire Format** (`src/ctx/wire.py`, `--wire cx1`, `--compact`,
  `CTX_WIRE=cx1`, `ctx mcp --wire cx1`, `evals/wire_cx1_bench.py`):
  - Pure-stdlib, deterministic, type-exact round-trippable wire format (`CX1/1`) with
    `@tbl` tabular compression and symmetric `MAX_DEPTH = 128` safety bound.
  - Opt-in on structured CLI commands (`gain`, `doctor`, `contracts`, `pack`, `run --json`,
    `edit`) and MCP `pack` without adding any MCP tools or changing `TOOL_SCHEMA` / prefix
    hashes. Measured across 7 representative `ctx` payloads: 58.1% smaller than pretty JSON
    and 39.5% smaller than compact JSON (7/7 lossless round-trip; non-tabular nested dicts
    can be slightly larger than compact JSON).
- **Upgraded `ctx gain` Dashboard, Safe Global Skill Preservation & One-Line Installer**
  (`src/ctx/commands/admin.py`, `src/ctx/global_setup.py`, `scripts/install.sh`):
  - `ctx gain` now renders `Today`, `Last 7 days`, and `All time` 16-block bar charts with
    honest dual-bound USD avoided (uncached input ceiling + hot-cache-read floor), filters
    non-byte `plan` receipts, tolerates hostile/corrupt telemetry lines, and adds `-v`/`--verbose`.
  - `ctx setup --global` preserves existing unmanaged `~/.gemini/skills/ctx-harness/SKILL.md`
    unless `--force` is passed, fails closed on malformed JSON/TOML and symlinks, quotes
    executables safely, and strips only ctx-owned Antigravity hooks.
  - Added portable POSIX one-line installer `scripts/install.sh` (`uv` → `pipx` → `pip`,
    validating `--version` / `--extra` and running `ctx setup --global && ctx tools install --auto`).

## [1.0.0] - 2026-11-30 (PyPI release)

First major release of `ctx-harness`, establishing clean semantic versioning above
the historical `0.x` PyPI releases (`0.44.0` / `0.45.0`) with the frictionless
two-command onboarding (`uv tool install 'ctx-harness[full]'` and
`ctx setup --global && ctx tools install --auto`).

## [0.45.0] - 2026-11-30 (PyPI release)

Bumps the package version above the historical 0.44.0 PyPI release so plain
`uv tool install 'ctx-harness[full]'` and `pip install 'ctx-harness[full]'`
resolve the latest release with no version pin.

- **Frictionless Packaging & `[full]` Meta-Extra** (`pyproject.toml`):
  - Added `ast-grep-cli>=0.30` to `[code]` so `ast.rewrite.preview` and
    `ast.rewrite.apply` work out of the box via pure Python wheels with no npm.
  - Added `[full]` meta-extra (`code,map,fast,image,scip`) while keeping
    `semgrep` out of the shared Python environment to avoid OpenTelemetry
    dependency conflicts.
- **User-Global Setup & Git-Clean Repo Installs** (`ctx.global_setup`, `ctx setup --global`, `ctx setup --git-exclude`):
  - `ctx setup --global` installs user-global Antigravity hooks
    (`~/.gemini/config/hooks.json`), global MCP config
    (`~/.gemini/antigravity-cli/mcp_config.json`), statusLine, global
    `ctx-harness` skill (`~/.gemini/skills/ctx-harness/SKILL.md`), and
    private-ledger defaults (`~/.config/ctx/config.toml`).
  - `ctx setup --git-exclude` idempotently adds ctx-harness repo files to
    `.git/info/exclude` so external repositories stay `git status`-clean.
- **Unified Companion Tool Installer** (`ctx.tools_install`, `ctx tools status`, `ctx tools install`):
  - Detects repository languages (`--auto`) or installs `--all`, `--lsp`,
    `--scip`, `--semgrep` (isolated `uv tool` / `pipx` env), and `--ast-grep`,
    printing a unified status table.
- **Private Ledgers via Config** (`ctx.sessiondir`, `ctx.installer`):
  - Added `[store] ledgers = "private" | "repo"` support in `ctx.toml` and
    `~/.config/ctx/config.toml` (written by `ctx setup --global`), eliminating
    the need to export `CTX_PRIVATE_LEDGERS_ALL=1` in shell profiles.
- **Antigravity Cloud VM Detection** (`ctx.hosts`, `ctx.installer`):
  - `ctx wrap detect` and `ctx doctor --antigravity` now detect Antigravity
    Cloud VMs (`/opt/antigravity` or `~/.gemini/skills`), clearly distinguishing
    native hook mode (`agy` CLI) from Cloud VM skill+sidecar mode, and surface
    companion tool (`ast-grep`/`semgrep`) and global hook status.

## [0.7.0] - 2026-11-29 (PyPI release)

Install this release with `python -m pip install 'ctx-harness==0.7.0'`.
Python version ordering places the previously published 0.44.0 above 0.7.0.

- **Smart LSP & Diff-Only Edit Plane** (`ctx.lsp`, `ctx.lsp_service`, `ctx.lsp_edits`,
  `ctx.post_edit_diagnostics`, `ctx.edit_delta`, `ctx.read_delta`,
  `ctx.edit_transactions`, `ctx.mcp_edits`, `ctx.hook`, `ctx.config`,
  `evals/edit_diff_plane.py`):
  - **Incremental UTF-16 LSP sync & minimal-hunk refactor plans**: reused language
    servers advertising `textDocumentSync == 2` receive minimal reverse-ordered
    UTF-16 ranged `textDocument/didChange` deltas (with `O(N)` common prefix/suffix
    trimming and bounded worst-case work on repetitive large files) and targeted
    `workspace/didChangeWatchedFiles` refreshes for `changed_paths`; LSP rename and
    code-action edit plans emit per-hunk minimal spans instead of whole-file
    replacements, with strict LSP 3.17 CRLF/CR/LF line splitting.
  - **Line-shift diagnostic deltas & 1-hop caller impact**: `PreToolUse` snapshots
    bounded file baselines, public symbol signatures, and warm-only cached LSP
    diagnostics without cold-spawning; `PostToolUse` and `ctx edit --apply` emit
    only newly introduced or resolved diagnostics (suppressing shifted pre-existing
    noise and emitting 0 bytes on clean edits), warm cold LSP brokers asynchronously
    in the background with zombie-free reaping, preserve pre-`didChange` caller
    diagnostic baselines across cross-file push notifications, and run 1-hop caller
    impact checks whenever public symbols change signature or are removed/renamed.
  - **Lossless diff-since-last-read**: per-session `SessionReadLedger` projects
    overlapping re-reads of edited files as unified diffs with refreshed
    `L<start>:<end>@<anchor>` handles and `ctx get blob:<id> --lines` recovery
    pointers (or concise unchanged pointers for byte-identical re-reads), deferring
    ledger commits until delivery is confirmed so budget-rejected or paginated reads
    never mark unseen lines as seen.
  - **Supersession-aware rescue & checkpoint diff pinning** (`ctx.rescue`,
    `ctx.checkpoint`): `ctx rescue` compacts superseded native edit tool calls
    (`Edit`, `Write`, `MultiEdit`, `NotebookEdit`, `replace_file_content`,
    `apply_patch`) and stale `Read` snapshots into frozen lossless epochs carrying
    diff summaries and retrieval handles while keeping the latest post-edit state
    verbatim; `ctx checkpoint` pins `edit_diffs` summaries across compaction.
  - **Config & deterministic replay evaluation**: new `[guard]` toggles
    `post_edit_diagnostics` and `read_diff_dedup` (default `true`, with
    `CTX_POST_EDIT_DIAGNOSTICS` / `CTX_READ_DIFF_DEDUP` env overrides) and
    model-free deterministic replay benchmark (`evals/edit_diff_plane.py` +
    `evals/edit-diff-plane-2026-11-29.json`).
- **Unified multi-worktree CAS context plane & confinement hardening**
  (`ctx.workspace`, `ctx.store`, `ctx.codeindex`, `ctx.facts`, `ctx.scip_index`,
  `ctx.sessiondir`, `ctx.proxywindow`, `ctx.capsule`, `ctx.mcp`, `ctx.sdk`,
  `ctx.statusline`, `ctx.commands.*`):
  - Linked git worktrees derive one shared `workspace_id` from git commondir for
    cross-worktree immutable CAS handle resolution while keeping mutable indexes
    worktree-scoped, `codeindex` lock-safe, and `ctx.toml` discovery bounded at the
    nearest `.git`.
  - Confinement hardening across `ctx compress`, `ctx mcp` (`--workspace` /
    `--lock-workspace`), `ctx pack @`, `ctx_edit` (`.git/**` denied), LSP secret
    and symlink exclusions, multi-hop intra-workspace symlinks, capsule manifest
    validation, bearer-token redaction in `ctx init`, `CTX_PRIVATE_LEDGERS_ALL=1`
    ledger redirection, and fail-open `CTX_WINDOW_FILE` telemetry.
  - CLI, MCP, and Python SDK upgrades: MCP `ToolAnnotations` (preserving resident
    prefix at 912 tokens), `ctx doctor --json` / `ctx gain --json`, non-blocking
    `--help` fast paths, `CtxError` hierarchy, top-level SDK exports
    (`ToolSession`, `CommandResult`), and sidecar-first documentation positioning.

## [0.6.1] - 2026-11-28 (PyPI release)

Install this release with `python -m pip install 'ctx-harness==0.6.1'`.
Python version ordering places the previously published 0.44.0 above 0.6.1.

- **Security — workspace MCP approval & gateway snapshot hardening** (`ctx.surface`,
  `ctx.surface_gateway`): `mcp_server_specs()` now always resolves project
  approval status even when `user_scope=False`; `probe_surface()`,
  `_mcp_server_commands()`, and `gateway_backend_specs()` refuse to execute
  unapproved workspace-scoped `stdio` MCP servers (`.mcp.json`,
  `.cursor/mcp.json`, `.codex/config.toml`, `.agents/plugins/*/mcp_config.json`,
  or explicitly disabled project entries). Gateway snapshot entries in
  `.ctx-surface/backends.json` now require exact full-`argv` parity with an
  approved live server before inheriting live `env` / `cwd` and ignore
  snapshot-injected `env` / `cwd` overrides.
- **Security — prompt-injection boundary isolation** (`ctx._prompt_safety`,
  `ctx.digest.decision_client`, `ctx.orchestrator`, `ctx.agent`, `ctx.collab`):
  untrusted commands, intents, candidate excerpts, worker
  tasks/goals/checkpoints/inbox notes/continuations, coordinator task inputs,
  collab handoff goals/steps, and `<context-pack>` payloads are redaction-safely
  bounded, delimiter-escaped against tag breakout, wrapped in explicit
  untrusted-data tags, and followed by Sandwich Defense instruction trailers.
  `DecisionClient.score()` also validates response keys strictly against the
  allowlisted candidate IDs.
- **Security — shell guard & workspace-root hardening** (`ctx.shsplit`,
  `ctx.hook`, `ctx.ccperm`): `${...}` parameter expansion scanning is now
  quote-, escape-, and brace-nesting-aware (rejecting embedded command
  substitutions and preventing quoted `}` from smuggling trailing commands).
  `_resolve_workspace_root()` no longer falls back to model-controlled
  `tool_input` paths when `workspacePaths` is absent. `_host_allow_keeps_base()`
  never withdraws device/FIFO (`_NOT_FILE_READ_REASON`) prompts, enforces
  refusal/deny/ask/`blockReadsOutsideWorkingDirectories` checks first, drops the
  built-in `READ_ONLY` lexical fallback, and trusts only user/managed (Claude
  Code) and global (Antigravity) allow rules rather than repo-committed project
  rules.
- **Reliability — subprocess, worktree, collab & SQLite lifecycle**
  (`ctx.surface_gateway`, `ctx.lsp_service`, `ctx.lsp`, `ctx._retrieval`,
  `ctx.worktree_isolation`, `ctx.collab_sessions`, `ctx.wrap`, `ctx.rundiff`):
  `MCPBackend.close()` and `lsp_service.request()` startup-timeout cleanup now
  close stdio pipes, wait after `SIGTERM`, escalate to `SIGKILL` + reap on
  timeout, and clear abandoned handles. `lsp_service.request()` and
  `collab_sessions.launch()` propagate the imported `ctx` package root in
  `PYTHONPATH` alongside `-P` so runfiles/non-site-packages layouts resolve
  cleanly. `lsp.symbol_position()` and cross-workspace `_routed_workspace()`
  always close `Store` handles in `finally`, with `_routed_workspace()` passing
  the target workspace's `retention_days` and entering
  `redaction_scope(target.config.redaction)`. `PersistentWorktree.capture()`
  now validates, confines, and includes newly created untracked files in
  captured diffs. `collab_sessions.worker()` and `recover()` record nested
  result `conversation_id`s and coalesce JSON `null` responses safely.
  `wrap._with_collapse_tool_removal()` passes comma-joined
  `--disallowedTools Grep,Glob` and detects `--disallowedTools=`.
  `rundiff` now indexes streams with strict newline `index_lines()` so bare `\r`
  or Unicode line breaks never desynchronize failure spans or multi-line
  private-key redaction ranges.
- **Reliability — lock-safe relay compaction & strict plan parsing** (`ctx.relay`,
  `ctx.plan_ir`): `relay.append()` and `relay.gc()` now serialize on a stable
  sidecar lock file (`relay.jsonl.lock`) and compact via unique `NamedTemporaryFile`
  + `fsync` + `os.replace`, preventing lost appends across inode replacement.
  `plan_ir.parse_plan()` strictly validates `cap` (rejecting booleans, floats,
  and non-integers) and `emit.rank_by` / `emit.sections` (requiring lists of
  strings) with `PlanError`.

## [0.6.0] - 2026-11-28 (PyPI release)

Install this release with `python -m pip install 'ctx-harness==0.6.0'`.
Python version ordering places the previously published 0.44.0 above 0.6.0.

- Zero-dependency stdlib structural symbol extraction (`regex` fallback rung in
  `ctx.skeleton`) for Go, TypeScript, JavaScript, Rust, Java, Kotlin, C, C++,
  C#, Swift, Scala, Ruby, PHP, Lua, and Shell when neither `tree-sitter` nor
  `universal-ctags` is installed (`CTX_NO_REGEX_SKELETON` escape hatch).
  Installing `ctags` or `tree-sitter` automatically invalidates cached `regex`
  skeletons via `_backend_fingerprint`.
- Whole-file `PreToolUse` code outlines for trusted outside-workspace source
  files (`CTX_ALLOW_OUTSIDE_READ_PREFIXES`) via `ctx.skeleton.outline_code_file`
  with pre-slice secret redaction and zero absolute-path leaks.
- Pure-stdlib structured plain-text `PreToolUse` outlines
  (`ctx.digest.textoutline`) for `.txt` / `.text` / `.out` files matching
  aligned columnar tables, delimited section dividers (`--- Title ---`),
  key-value record streams, or timestamped message threads, eliminating silent
  first-page blind pagination on range-style hosts while keeping unstructured
  logs and prose on the existing window path.
- `PostToolUse` line-number wrapper stripping (`strip_line_number_wrapper` in
  `ctx.digest`): uniformly numbered host file-read outputs (`1: `, `1→`,
  `1\t`, plus optional `Showing lines A-B of N` banners) now sniff cleanly as
  `markdown/v1`, `delimited/v1`, `json/v1`, `config/v1`, `markup/v1`,
  `comm/v1`, or `table/v1` while preserving 1-to-1 line coordinates against the
  stored `run:<id>#stdout` artifact.

## [0.5.0] - 2026-11-28 (PyPI release)

Install this release with `python -m pip install 'ctx-harness==0.5.0'`.
Python version ordering places the previously published 0.44.0 above 0.5.0.

- Pure-stdlib knowledge-work digest profiles across documents, spreadsheets,
  presentations, databases, archives, notebooks, markup, configs, and
  communications: `markdown/v1`, universal `delimited/v1`, `ooxml/v1` (`.docx`,
  `.xlsx`, `.pptx`, `.odt`, `.ods`, `.odp`, `.epub`), `sqlite/v1`,
  `archive/v1` (`.zip`, `.whl`, `.jar`, `.tar`, `.tar.gz`, `.gz`),
  `notebook/v1` (`.ipynb` stripping inline base64 images while surfacing
  tracebacks), `markup/v1` (HTML/XML/SVG/RSS stripping scripts and styles),
  `config/v1` (YAML including multi-doc Kubernetes manifests, TOML, INI, HCL,
  SQL, Protobuf, GraphQL), and `comm/v1` (`.eml`, `.mbox`, `.ics`, `.vcf`,
  `.srt`, `.vtt`).
- Unified `ctx get --part` CLI flag and MCP `selector.part` retrieval
  (`sheet:`, `section:`, `slide:`, `slides:`, `cell:`, `cells:`, `table:`,
  `member:`, `comments`, `changes`) with pre-slice multiline secret redaction,
  within-block and cross-block continuation pagination, sparse XLSX row
  coordinate preservation, and whole-file `PreToolUse` structural outlines for
  binary containers and large knowledge-work files.
- Generic host and plugin `CTX_*` environment contracts
  (`CTX_PRIVATE_LEDGERS_ALL`, `CTX_PRIVATE_LEDGER_PREFIXES`,
  `CTX_GUARD_UNKNOWN_COMMAND`, `CTX_ALLOW_OUTSIDE_READ_PREFIXES`,
  `CTX_PASSTHROUGH_FILENAMES`, `CTX_EXTRA_SELF_PATHS`, `CTX_REWRITE_BIN`,
  `CTX_MCP_SELF_SERVERS`, `CTX_ANTIGRAVITY_OVERWRITE_RESULT`,
  `CTX_PRE_INVOCATION_STEP_FORMAT`), native MCP `_meta` workspace resolution,
  and embedded-Python `_self_ctx_paths()` safety.
- `ctx orchestrate --dry-run` and confirmation previews now plan locally for
  general tasks. Execution can still ask a coordinator model to refine the
  route. Automatic coordination selects an unattended host.
- Antigravity routing recognizes explicit Gemini 4 Hydrogen, Neon, Carbon and
  Argon selections. See [model selection](docs/NATIVE-AGY-SESSIONS.md) for
  native CLI slugs, ACP endpoint IDs, SDK model IDs and price estimates.
  The native launcher preserves the selected Gemini 4 effort. The SDK
  launcher isolates its interpreter from the caller's `PYTHONPATH`.
- `ctx compress --cache-prefix` now hashes the prefix bytes it emits after
  applying the configured redaction policy. The serialized prompt uses the
  same visible evidence as the standalone result.
- Added multi-run `acciobench tabulate`, reproducible cache/context A/B
  evaluation, and explicit Gemini 3.7/3.8/4 pricing rows.
- The docs homepage shows how to pass a captured run between workers, with
  guides to delegation, code search, prompt caching, skills and model selection.
- The [decision-model evaluation](evals/decision-models-2026-11-15.md) reports
  the results and limits of the picker experiments.

## [0.44.0] - 2026-11-15

- Digests of text-like command output (`ctx run` and the hook's output gate) carry an
  evidence map: the error-like lines are grouped into distinct messages, the digest states
  exactly how many lines and messages there are and how many are shown, listed or not
  listed, the top three messages appear as excerpts with real line numbers, and the rest
  are listed up to `[budgets] evidence_map_bytes` (1500) with one exact command (the
  `messages` span kind) that lists them all. A collapsed slot shows its unusual values or
  the command that lists them, and a capped parse continues at the line the cap cut.
  Listing pages are sized to the delivery budget before their header, so a header never
  claims rows that were cut. On Claude Code, a failed shell command whose output is over
  the budget gets the same digest as added context; when the host cut the failure text
  and kept no copy, a once-per-session line says so and names
  `ctx run --passthrough --shell -- '<command>'`.
- Optional decision-model picker (`[picker] mode = local|shadow|model`, default `local`,
  which sends nothing and loads no network code). `shadow` also asks a decisions endpoint
  and records both choices while the local digest is delivered unchanged; `model` expands
  the excerpts its yes/no relevance scores choose. Only a file in the account's own home
  (`.config/ctx/config.toml`, owned by you, not group- or world-writable) can turn it on
  or set its endpoint, model and key variable (`GEMINI_API_KEY`, `GOOGLE_API_KEY` or
  `CTX_PICKER_API_KEY`); a workspace `ctx.toml` or the environment can only turn it off or
  lower its limits. In those modes a live delivery sends an intent line, the command and
  redacted candidate excerpts, never the output itself; the call has a 3 s deadline and
  fails open to the local digest. Each digest is recorded in
  `.ctx-session-reads/picker.jsonl` and `ctx replay --picker` reports it. See
  [Configuration](docs/CONFIGURATION.md).
- `ctx search` on a file larger than the 1 MiB index limit, named on its own or in a
  corpus of at most eight files, now scans it directly instead of reporting zero matches;
  a binary file is reported as skipped, and a wider search names the files it did not
  search.
- On Antigravity, standalone text readers (`nl`, `fold`, `sort`, `cut`, `base64` and the
  like), git listings (`ls-files`, `ls-tree -r`, `rev-list`, `grep`) and `ls` with a glob
  are captured like `cat` instead of asking or flooding; forms that write a file, run a
  program, read outside the workspace or are bounded by their own arguments keep their
  earlier decision.
- Well-known credential files are secret paths, through the Read tool and every shell
  reader, at home or in a project: `.netrc`, `_netrc`, `.npmrc`, `.pypirc`,
  `.git-credentials`, `.docker/config.json`, `.kube/config`, `.config/gh/hosts.yml`,
  `.cargo/credentials`, `.gem/credentials`, `.terraformrc`, `terraform.rc` and `*.tfvars`,
  in any letter case and with backup suffixes, not template copies (`.npmrc.example`,
  `.sample`, `.template`, `.tmpl`);
  `ctx get`/`ctx search` refuse the same list.
  A new `bearer-token` redaction pattern blanks `Bearer <16+ token characters>`,
  including a JWT too short for the `jwt` pattern.
- Shell readers (`cat`, `head`, `tail`, `less`, `more`, `grep`, `awk`, `sed`, `sort`, `cut`
  and the other read-only text tools) now get the Read tool's decision for the files they
  open: a path outside the workspace (links and `..` resolved; devices, `/proc`,
  `/dev/stdin`), a FIFO or device inside it, or a secret path asks on Claude Code and
  Antigravity and is denied on Codex, under `sudo`/`doas` too, and is never captured. They
  used to be captured or run as typed (`sudo cat /etc/shadow` was captured with no
  question). A workspace file (named relatively or absolutely), the host's own
  tool-results and scratchpad directories, a pipeline and an output redirect keep their
  decision, as do your allow rules except for a secret path. Literal variables, `for`
  lists, `cd`, globs and wrapper options are followed; an environment variable or a
  substitution keeps its old decision; `$HOME`, `~`, `$PWD`, `${v:-default}`, `$(< f)`,
  `bash -c` scripts, `find -exec <reader>` roots and globs (up to 5,000 entries) are
  followed. A compound command gets its strictest part, and a secret in any part is
  never withdrawn by an allow rule (Claude Code user, project and local settings,
  Antigravity rules, `allow_commands`). The Read tool now asks about a FIFO or device in
  the workspace. On Claude Code and Codex the command's working directory now resolves
  relative paths.
- `ctx run` (and background jobs) store at most `[store] max_capture_bytes` (64 MiB)
  per output stream: past it a stream keeps its head and tail, the middle is dropped and
  counted exactly, and the `capped/v1` digest says `captured X of Y bytes`. Retrieval
  of a capped stream uses the original line numbers and refuses the dropped middle. A
  command whose output passes 16 times the cap is stopped (`outputLimited`). A command
  that never stopped printing used to fill the disk.
- **BREAKING:** on Claude Code and Codex, shell commands are no longer rewritten or
  approved by default. If you upgrade, commands the hook used to approve silently now go
  through the host's own prompts, as they do without ctx. On Claude Code a hook `allow`
  together with a rewritten command overrides your deny and ask rules, and a plain
  `allow` skips the default prompt; the hook sent `allow` with every rewrite and for
  every command it passed through, so installing ctx approved shell commands and MCP
  calls you were never asked about, and a rewritten command escaped rules written for
  the original. Now `[guard] steering = "auto"` (default) leaves a shell command exactly
  as it arrived, the host decides, and the output is bounded after the command runs; on
  Claude Code the gate reads the full output from the host's saved copy (this session's
  own results directory, never through a link, only when the size matches), so a 5 MB
  output is digested whole, and otherwise the digest says its copy is partial and names
  `ctx run -- <command>`. `steering = "rewrite"` opts in to capture at birth: the
  command is rewritten with no decision, the host's prompts and rules then concern the
  `ctx run` wrapper, a rule from a source ctx cannot read does not see the original,
  and ctx only refuses where a visible rule would deny or ask about the original.
  Rewrites are withheld on Codex. Antigravity still rewrites by default because it
  cannot replace output. ctx approves only its own commands, so the follow-up
  commands a digest prints run without a prompt: always those that read only its store by
  a `run:` handle (`get` with `#stdout`/`#stderr` and its range flags, `search`, `stats`,
  `diff`, `intake --chunks`, `view run:…`); only when no `Read` deny or ask rule and no
  outside-directory block is visible in any settings source and nothing leaves the
  workspace, `view <file>`, `get`/`search`/`stats` on paths, `q`, `map`, `def`, `refs`
  and `blob:`/`snapshot:`/`search:`/`checkpoint:` handles; never `run`, other `intake`
  forms or anything that writes (a token that only looks like a handle is never
  approved); a `Read` rule in a source ctx cannot read (managed policy) does not
  bind them, so deny `Bash(ctx:*)` and `mcp__ctx__*` there if that matters. To restore
  the old quiet behaviour, add your own allow rules for the original commands. No ask or
  deny is sent for volume on these hosts any more (unknown output bound, compound
  commands ctx cannot split, `xargs`, `gh` mutations, the python heredoc note); secret
  paths, container escape, in-place edits, repository deny rules, never-ending commands
  such as `tail -f` and steering of native search tools remain. Ledgers that record
  command text, and the policy and permission caches, moved to the ctx state directory
  (a copy an older ctx left in a workspace is moved on first use); a default session
  leaves a few small files under `.ctx-session-reads/` that appear in listings and counts
  as `.git` does. `ctx doctor` gains a "claude code approval" row and `ctx coverage` an
  `approval:` line.
- Answer fidelity: where ctx still rewrites a shell command (Antigravity, and
  `steering = "rewrite"` on Claude Code), the original is passed verbatim to the shell
  as `ctx run --passthrough --shell -- '<original>'`, in the caller's directory, in bash
  or zsh (verified by running it; `/bin/sh` only when neither exists, and said so). The
  substitutions that could not return the original's answer are retired: search to symbol
  lookup, `cat`, `wc`, `head`, `sed`, `find`, `ls -R`/`tree` and the pytest re-run. A
  `cat *.txt` ran with the glob quoted, `grep -rn TOKEN .` became a symbol lookup with one
  of three matches, a whole-suite `pytest` became a lookup of earlier failures and
  `head f.txt` from a subdirectory read the root's file. `[guard] collapse` now governs
  only the steering of native search tools, and the Capture ladder in `ctx ladders`
  receives no records. A compound command is split on every joiner, including newline;
  anything that cannot be split is left alone and the least permitted part decides.
- Security: ctx no longer starts itself in a form that imports it from the workspace,
  and installer writes no longer follow a symlink. `python -m ctx` puts the current
  directory first on the import path, and ctx wrote that form into host configuration
  when `ctx` was not on `PATH`, and used it for background jobs, so a repository with a
  top-level `ctx/` package or `ctx.py` could run its own code as the guard on every
  tool call and as the job supervisor. `ctx.selfcmd` now decides every self-launch: the
  installed entry point by absolute path (a `PATH` hit inside the workspace, or inside
  the outermost enclosing repository, is refused), otherwise `<python> -P -m ctx`. The
  hook treats a command as ctx only as `ctx …` or `<this interpreter> -P|-I -m ctx …`,
  never when a variable assignment or `env` precedes it, so `PYTHONPATH=. ctx …` no
  longer passes as ctx. `ctx setup` upgrades ctx-owned old-form commands for all seven
  hosts and names the file; `ctx doctor` gains a "ctx launch form" check. Plugin files,
  gateway configs, `CLAUDE.md`, `ctx.toml`, `.ctxignore`, the explorer agent and the
  OMP, Hermes and DSH files are written by exclusive create and rename, and a target
  that is a link, or behind a linked directory leaving the workspace, is refused with a
  message naming the file. Existing installs should run `ctx setup`, then `ctx doctor`.
  Not closed: `PYTHONPATH` set in the user's own environment, a different `ctx` earlier
  on `PATH`, and launches wrapped in `uv run`.
- Security: model-visible text is redacted before it is cut, taken apart or transformed,
  in every content-bearing command. A secret that matches an enabled pattern is masked in
  digests, chunk-map labels and rows, range reads (`ctx get --bytes`, `--lines`,
  `--span`), search, `ctx q` and the MCP `q` op, `ctx compress`, and the commands that
  show text stored by an earlier call (`debt list`, `collab`, `task`, `relay`, `lsp`,
  `orchestrate`), including when a width cut, a byte-piece boundary or a window edge
  falls inside it. Before, a token straddling a cut was left as a prefix too short for
  its pattern (`ghp_` plus 19 characters), a token split across two chunk-map pieces
  could be read back in halves, log templates mangled a token before it was matched, a
  window starting inside a private-key block showed key body lines, and `ctx q` and
  `ctx compress` printed matched lines with whole secrets. Multi-line private keys are
  masked as blocks. A masked part shows as `[ctx:redacted:<name>:<hash>]`, or as
  same-width `*` where a width must be kept. With redaction off, or a pattern removed,
  nothing is blanked. Not a goal: an argument echoed back in the same call to the caller
  who supplied it (a command quoted in a hook message, the suggested `ctx run` line).
  Limits: a run of token characters over 64 KiB, a private-key block whose BEGIN line is
  more than 16 KiB behind the shown window, fixed-shape secrets further than 1,024
  characters from the shown text, and a token adjacent to a non-ASCII letter. `ctx get
  --span` is now honoured only on the artifact the reference names. See
  [Configuration](docs/CONFIGURATION.md).
- Hardening that changes documented behaviour: payload text can no longer break a
  digest line (JSON and JSONL keys, PDF version bytes, and CR, U+0085, U+2028 and
  U+2029 are escaped) so tool output cannot plant a `next:` line; a shell command that merely starts with `ctx` is not exempt from either gate unless
  the whole command is one invocation of the ctx the hook runs as, and an MCP server is
  exempt only by exact ctx name; a launch profile that restricts individual tools is enforced
  through the gateway or the whole server is left out, instead of leaving an excluded
  tool callable under a receipt that said the profile was applied.
- `ctx intake [PATH|-]` stores pasted text, a workspace file, stdin or the clipboard
  once and prints a bounded digest with a handle, without a command or tool call to
  hang it on (`--label`, `--name`, `--focus`, `--json`, `--clip`, `--copy`, and
  `--chunks HANDLE --from N` to page every chunk). Receipt schema `ctx.intake/v1`.
  Text uses the existing digest machinery; a large payload no profile claims gets the
  intake-only `chunkmap/v1` table of addressable line- or byte-range chunks with the
  decisive and terminal signal lines. Intake parses at most 32 MiB; the rest is
  stored and named as an unmapped tail with a `ctx get --bytes` continuation, also
  when the cap falls inside a line. Binary is stored under a retention lease and
  described by `binary/v1`. A payload smaller than its digest is printed as-is.
  `PATH` is confined to the workspace and its ignore policy. Command-output digests
  are byte-identical.
- `ctx view TARGET` gives images and video an overview first and zoom on demand:
  `--fit`, `--grid RxC`, `--cell`, `--region`, `--at`, `--range A-B`, `--every`,
  `--count`, `--sheet`, `--scenes`, `--subs`, `--json` (`ctx.view/v1`). Zoom reads
  the original pixels or frames; output is a digest, a workspace-relative file under
  `.ctx-session-reads/media/` and exact `next:` commands. Pillow and ffmpeg are
  optional and a missing one is a declared skip with exit status 1: without ffmpeg
  there is no video support, without Pillow no resizing, grids or contact sheets,
  while ffmpeg alone still gives `--at`, `--scenes` and `--subs`, with frames checked
  structurally before they are written. The target is opened once without following
  symlinks and every engine reads a private copy; ffmpeg is pinned to the sniffed
  demuxer with a `file`-only protocol list, a codec allow-list and a pixel cap, and an
  interrupted view leaves no file or process behind. Token figures are estimates for
  the standard image tier. `binfmt` now recognises MP4/MOV/M4A/HEIC/AVIF, Matroska/WebM,
  WAV, AVI, MP3, FLAC and SVG by container structure.
- Native tool governance is a declared table (`ctx.governance`) mapping each host and
  tool to a route (`rewrite`, `bound`, `deny_steer`, `output_gate`, `observe`,
  `exempt`), read by the hook and pinned to the Claude Code, Codex and Antigravity
  registrations by tests. `ctx coverage [--json] [--host H] [--session ID|last]`
  prints it with what each host cannot govern and the coverage ledger
  (`.ctx-session-reads/coverage.jsonl`, rotated, never arguments or content).
  Fixed with it: Antigravity payloads nest the call under `toolCall` and every call
  was allowed; Claude Code ignores a plain-string `updatedToolOutput` for built-in
  tools (observed on 2.1.322), so a replacement is now sent in the tool's own result
  shape and only when it fits the budget; MCP tools are recognised before native
  names; the PostToolUse matcher is derived from the table (sub-agent tool `Agent` as
  well as `Task`, edit tools included) with a `PostToolUseFailure` stage; the
  installer updates matchers it owns and leaves customised ones. `[guard] mode =
  "strict"` still behaves as `guarded`, and `ctx coverage` says so.
- `ctx wrap claude --surface auto|off|<profile>` and `[surface] wrap` /
  `wrap_min_sessions` apply a capability plan at launch through ephemeral channels
  only, with a `ctx.surface.wrap/v1` receipt at `.ctx-surface/wrap-receipt.json` and
  one stderr line. `auto` relies on Claude Code's own MCP deferral and sets a skill
  with zero invocations to `name-only` through `skillOverrides` once the transcripts
  hold `wrap_min_sessions` (default 5) complete sessions; it never starts a server,
  never touches ctx's own skill, and a caller's `--mcp-config`, `--strict-mcp-config`,
  `--settings` or deferral variables win. A profile can be chosen only on the command
  line. Discovery lists user- and local-scope servers, skills and agents; every
  figure is labelled an estimate.
- Prompt gate for oversized pastes: `[intake] mode = advise|block|off` and
  `threshold_bytes` (default `[budgets] max_inline_bytes`, floor 4096), run by a
  `UserPromptSubmit` hook on Claude Code and Codex. A prompt hook cannot replace or
  shorten the prompt, so `advise` (default) stores the paste through `ctx intake` and
  adds a digest with its handle as context while the paste still reaches the model,
  and `block` stores it and stops the prompt before any model call; the messages name
  handles, sizes and counts, never pasted text. An error, an unusable state directory
  or an unresolved handle lets the prompt through; an unreadable `ctx.toml` or an
  unrecognised mode means `off`. Observed on Claude Code 2.1.322 (context over 10,000
  characters becomes a file path and preview); Codex is contract-tested from its
  documentation only.
- Antigravity on `agy` 1.5.5: a `PreToolUse` `overwrite` rewrites a flooding
  `run_command` in place (a 343,557-byte output reached the model as 988 bytes) and
  bounds `read_file` by its line range; other tools stay deny-and-steer, and an
  `agy` without `hookEventName` keeps that behaviour. The plugin's `hooks.json` was
  rejected whole and no hook ran; it now loads and registers `SessionStart`, which
  carries the once-per-session advisory instead of `PreInvocation`. `ctx.agyperm`
  judges the user's permission rules against the original command, because the host
  checks them against the rewritten one, so a rewrite is never more permitted than
  the original. Real captured payloads are replayed in `tests/test_agy_replay.py`;
  see `evals/agy-rewrite-live-2026-11-11.md`. Tool results still cannot be replaced.
- Intake views for pasted stack traces (`trace/v1`: Python, JavaScript/TypeScript, the
  Java family, Go, Rust, with chains, collapsed frame cycles and a labelled heuristic
  for the user's own code), delimited tables (`delimited/v1`: comma, tab, semicolon,
  pipe, exact counts, sampled statistics labelled as such) and plain unified diffs
  (`udiff/v1`). Each is claimed only when it dominates the payload, applies to intake
  only, and passes every payload string through one quoter that redacts the original,
  cleans, redacts again, then clips; a secret disguised so neither reading matches a
  shared pattern is not detected.
- Media-aware file reads: when the model opens an image or video with the host's own
  file tool, the read guard says what the host will deliver and names the `ctx view`
  command that gets the detail back. New `[media]` section: `image_read`
  (`advise` default, `redirect`, `off`), `video_read` (`steer` default, `off`),
  `file_mentions` (default off; under `ctx wrap claude` routes `@file` mentions through
  `Read`) and `redirect_budget_ms` (6000, clamped to 500-8000). `advise` adds one note
  with the downscale and an estimate with its basis; `redirect` replaces the read with
  a gridded overview and steps aside without Pillow, on error, past the budget, or when
  a visible settings file has a `Read` deny or ask rule. A video or audio read is
  answered with the `ctx view` command and a shell `ffmpeg`/`ffprobe`/`ffplay` call on
  a video gets the same hint once per file per session; on Claude Code 2.1.322 `Read`
  rejects binary extensions before any hook, so only the shell hint runs there. A text
  read the guard narrowed now tells the model it is a window and gives the offset to
  continue. Image token estimates name the tier (`CTX_MODEL`) or a range labelled
  `model unknown`, and `ctx view --json` gains `derived.tokens_before_basis`. Nothing
  was run on Codex; managed-policy and `--settings` rules are not visible to the hook.
- Preview and safely merge Codex TOML and OpenCode JSON/JSONC configuration
  through parsed source edits. Preserve comments and other integrations,
  refuse conflicting values with exact diffs, and track contributions for
  idempotent repair and owned removal. Doctor checks every Codex lifecycle
  stage and detects partial OpenCode JSONC integrations.
- `ctx.pathglob` matching no longer backtracks: it tracks the reachable pattern
  positions and is roughly linear, with the same results as the old matcher on 60,067
  generated glob and path pairs. A `.ctxignore` of ordinary size could cost one image
  read the hook's whole 10 s timeout. `ctx search --glob` and retrieval `--glob` use the
  same matcher.

## [0.43.0] - 2026-11-07

- `ctx.toolresult` classifies command intent (`projection`, `flood`, `standard`),
  scales inline delivery thresholds by proxy-observed `turn_carriage_tokens` when
  the context window is below pressure, measures UTF-8 wire size against the
  configured inline byte budget rather than clamping at 4.8 KB under default
  budgets, and activates engagement before digest bounding so the first truncated
  digest retains its `next:` retrieval address. Explicitly tightened caller token
  budgets remain unchanged.
- `ctx get` absorbs small orphan tail remainders (`<= 40` lines and `<= 2.4 KB`)
  in a single response and scales single-call retrieval toward
  `turn_retrieval_tokens` when `window.json` reports high per-turn prompt
  carriage (`>= 12,000` tokens) below window pressure.
- `ctx.execution` isolates child processes in non-git workspaces from unrelated
  ancestor `.git` repositories via `GIT_CEILING_DIRECTORIES` and skips
  `git status` in `generation_hash` on non-git workspace roots.
- `ctx.residence.WatermarkResidence` compacts older `(model functionCall, user
  functionResponse)` pairs in-place only after eligible carried `thought_tokens`
  cross a configurable watermark, keeping already-compacted prefix turns
  byte-identical across epochs while preserving `state_note` lines, verbatim tool
  outputs up to `max_result_chars`, multimodal `inlineData`/`fileData` parts, and
  optional standard/media epoch ceilings.

## [0.42.0] - 2026-10-29

- Reuse language-server sessions across CLI calls through a private local
  broker, with document updates, project-change notifications, timeouts and idle
  expiry. `ctx lsp diagnostics` reports version-checked errors; ctx-owned edit
  receipts also collect available LSP diagnostics within a bounded allowance.
- `ctx lsp rename` and `actions` produce sealed edit plans for preview/apply.
  Semantic plans refuse any changed source file, out-of-workspace targets,
  resource operations, server commands, unknown versions and overlapping edits.
  Local real-Pyright replay checks reuse, error detection, cross-file rename and
  executable verification; it makes no claim about agent turns or provider cost.
- Real TypeScript, Go and Rust replays verify cross-file rename, stale-plan
  refusal and compiler/runtime checks. Go versions are established before a
  rename is recomputed; Rust startup waits for its workspace load, and matching
  compiler push errors supplement native pull diagnostics. Unversioned
  TypeScript diagnostics remain explicitly unverified.
- `ctx pack` includes snapshot-backed source snippets and scoped static call
  relationships within its rendering budget. Index catalogs reuse branch-local
  symbol/trigram state and refresh dirty files. The local workflow replay uses
  fewer scripted operations but returns more text; no billing win is inferred.
- Session economics import normalized or raw provider usage, separating input,
  cache reads/writes, output, reasoning and tool payloads. Missing observations
  remain unknown, and failed or mismatched sessions cannot produce cost-savings
  claims. Pinned local tool replays cover ctx, Serena, TokenSave and Headroom;
  WozCode is unavailable in the evaluation environment. No model calls are made.

## [0.41.0] - 2026-10-29

- Local query-aware block selection preserves required evidence, heading and
  fence context, and original retrieval addresses. `ctx compress` exposes the
  selector and deterministic prompt-prefix wrapping without provider calls.
- Native agy sessions retain explicit model/conversation identities, durable
  completion events, bounded any/all waits, cancellation and deadline handling.
  Terminal events feed the existing relay; task completion still requires
  separate evidence and verification. Isolated native guide/continuation stages
  require an owned first edit and a passing recorded check.
- Session-private task hints improve focused generic output selection. Quoted
  shell operators remain part of their argument when classifying command chains.
- AlphaEvolve block-selection experiments keep search/holdout/adversarial splits
  separate. No evolved candidate was promoted: the managed trial did not beat
  the seed, and downstream task-quality and cost improvements remain unmeasured.

- **0.40.0 tool workflow candidate**: compact model delivery keeps rich SDK JSON;
  progressive snapshot navigation and default query/plan tools reduce separate
  evidence operations. Explicit context epochs enable content-aware read reuse.
  ToolSession can reopen the existing TaskRuntime journal, sharing allowances
  across reads, commands, plan leaves and CAS repair verification. Unknown
  mutations block retries; verification binds targeted/regression checks to
  exact input hashes. Pinned repeated benchmark profiles and model-free receipt:
  `evals/workflow-2026-10-18.md`. Live cost and turn reductions remain unmeasured.

- **Public tool boundary**: `ctx.sdk.ToolSession` and `ctx run --json` return
  typed command termination and complete small text or bounded evidence.
  Async cancellation stops the owned process group and retains partial output;
  session export uses verified capsules. The Antigravity shim uses this runtime
  with native file tools by default. Signal status mapping, bounded digest reads,
  actual-delivery telemetry and explicit cache/thinking usage records close gaps
  found in the supplied benchmark. Model-free replay and source observations:
  `evals/tool-boundary-2026-10-12.md`. Requires a build containing this change.

- **The decision rule on `ctx agent`** (receipt
  `evals/agentbench/deepswe-decision-2026-09-16.md`, record
  `evals/agentbench/results/deepswe-decision.json`): naive vs the runtime,
  eight DeepSWE tasks, two repeats each, uncapped, $33.20. The runtime earns
  more partial test credit for less money (347 vs 302 fail-to-pass at the
  median of repeats, $8.07 vs $8.53), wins six of eight tasks and costs 16%
  less per turn — and the repeat-to-repeat spread within one arm (median 9
  and 16 tests, worst 42) is larger than the gap between arms (mean +5.6).
  Direction consistent over three runs, magnitude not established. Kept, with
  the claim stated as a lean.

- **`ctx capsule`** (`src/ctx/capsule.py`): evidence that travels. One file
  holding the manifests a set of cited handles names and the blobs they
  reference, so a `run:` address in a pull request still resolves on the
  reviewer's machine and after this container is gone. `export` closes
  transitively and reports any cited handle that resolved to nothing;
  `import` verifies every member against both the capsule index and its own
  content address, and checks completeness against the closure the exporter
  recorded, because a repack that drops a blob and its index row together
  leaves the remaining names agreeing with each other; nothing is written if
  one check fails. Prose-bearing manifests (a checkpoint's goal, decisions
  and hypotheses) are walked for the evidence they cite and left out, named
  in the report, unless `--include-task-text` asks for them. The file carries
  no wall-clock field, so two exports of one task are identical files.

- **memvid, measured before adoption** (`evals/memvid_fidelity.py`, receipt
  `evals/memvid-fidelity-2026-09-16.md`): a `.mv2` capsule looked like the right
  container for portable evidence, so the round trip was checked first. One case
  in seven returns the bytes that were stored: per-line trailing whitespace and
  carriage returns are normalized away, trailing newlines are dropped, and a
  payload below the page threshold has no byte path at all, while
  `verify(deep=True)` passes every check. It can index evidence; it cannot hold
  it.

- **headroom's proof table, rematched** (`evals/headroom_proof_table.py`,
  receipt `evals/headroom-proof-table-2026-09-15.md`): their four seeded
  scenarios, tokenizer and before-count, run through their `compress()` and
  through the emission gate, with the needles each scenario plants counted in
  what the model still sees. headroom: 41% saved, 194/217 needles visible, the
  rest dropped without an address. `ctx`: 98% saved, 31/217 visible, all 27
  hidden needles tried retrieved verbatim for a median 139 tokens each.
  docs/COMPARISONS.md carries the table and the caveats (no model, no task,
  synthetic JSON).

A retrieval substrate for the first ten turns (docs/CODE-SEARCH.md), built
after the DeepSWE receipts showed where a harnessed session spends them:

- **A text index** (`src/ctx/codeindex.py`): Zoekt-shaped trigrams over the
  lowercased bytes, a symbol table and a fingerprint per file, in immutable
  segments under the store — never the worktree. It is a candidate generator
  only: a stat sweep re-indexes what changed before every query (6 ms per 870
  files; 6 s first build), candidates are verified against the live bytes, and
  a regex contributes only the literal runs it must contain. `ctx search`,
  the `q` search stage and `ctx pack` narrow through it; `ctx index --text`
  builds it explicitly above the implicit-build size guard, `ctx index
  --status` and `ctx doctor` report it, `CTX_SEARCH_INDEX=off` disables it.
- **A query language** in the pattern list, one grammar everywhere: `file:`
  `!file:` `lang:` `case:no` `sym:` `type:commit|diff` `after:` `before:`
  `author:` `rev:`. `sym:Name` alone answers the definition sites from the
  symbol table; `type:commit`/`type:diff` return commits as evidence rows
  (hash, date, author, subject, files touched) minted as a `blob:`. New `q`
  stages `commits`, `touched` and `history [--line]` compose git history with
  everything else.
- **SCIP per-file currency**: `ctx index` records each source file's content
  hash, so an edited tree keeps its exact answers for the files that did not
  change and answers the changed ones textually, labelled (`scip (exact) · 1
  changed file via ast (textual)`), instead of discarding the index at the
  first edit. `ctx impls` gains an exact rung from the index's
  `is_implementation` edges; `ctx index --status` names the changed files.
- **`ctx pack "<task>"`**: a ranked, budgeted context pack — files by task
  terms (idf from the index, whole-word counts in the bytes), symbols the
  terms name, paths, and commits whose message names them, each row with its
  reason and outline. Measured by `evals/agentbench/pack_recall.py` against the
  source files DeepSWE reference solutions change: recall@8 0.54 and MRR 0.64
  over 14 tasks, against 0.43 / 0.55 for a keyword-count baseline; the first
  cut lost to that baseline until presence was verified and prose demoted.
- **`ctx agent -p "<task>"`**: ctx as the host on the Claude Agent SDK
  (`[agent]` extra): Bash/Read/Edit/Write/MultiEdit plus in-process `search`,
  `outline`, `get`, `refs`, `pack`, the wrapper's hooks, and with `--pack` a
  pack in the first turn (off by default: uncapped on DeepSWE with haiku the
  packed runtime passed 219 held-out tests to 367 without); the same `claude`
  binary, login and billing; result JSON in the host's shape. A PreToolUse router refuses shell grep with the equivalent
  `search` call, since the model otherwise routes around the index. agentbench
  gains `sdk` and `sdk_nopack` arms, `--max-turns 0` (uncapped, bounded by
  `--session-timeout`, DeepSWE's own three-hour budget) and `--resume` for a
  sweep interrupted mid-way.

Two wrapper defects found by the first DeepSWE v1.1 receipt
(`evals/agentbench/`, haiku, `naive` vs `sj`), where the wrapped arm cost 13-32%
more per session and read 21-33% more input for no outcome gain:

- `ctx wrap claude --proxy` silently cost ~15k cached tokens on every request.
  Claude Code treats a non-Anthropic `ANTHROPIC_BASE_URL` as a gateway that may
  not forward its `tool_reference` beta and turns deferred tool loading off, so
  the prompt carried 41 inline tool schemas instead of 16. The relay forwards
  bytes verbatim, so the wrapper now sets `ENABLE_TOOL_SEARCH=true` when the
  upstream is Anthropic itself; a user's own value or gateway is left alone.
  The prefix-budget manifest never saw this, because the bytes were the host's.
- Hook rewrites now use `ctx run --passthrough`. The agent's own commands
  produce a median of 91-277 bytes, and every routed one came back as a receipt
  (header, command echo, status line) with ctx's exit `3` in place of the
  command's own status; results grew 2-8x and the model re-ran identical
  failing checks. In passthrough mode small, complete output is printed
  verbatim with the `run:` handle on one trailing line, and the exit status is
  the command's; large output still digests, and the artifact is still stored.

- The large-file Read rewrite widened targeted reads. It set `limit` to the
  240-line window unconditionally, so a model that asked for `offset=729
  limit=10` on a 60 KB file got 239 lines: on cattrs the wrapped session
  landed 106 KB of Read results against 74 KB unwrapped, from the guard that
  exists to bound them. A cap now keeps the caller's own smaller `limit`
  (and Grep `head_limit`); it narrows, never widens.
- A whole-file Read of a large code file is answered with the file's skeleton
  (every symbol with kind, line range and a minted span; tree-sitter, ctags
  or stdlib ast) instead of its first 240 lines. Measured on cattrs: the 64 KB
  `converters.py` outlines to ~1k tokens for 83 symbols where the first page
  was ~2.5k tokens showing 14% of the file, and the outline makes the next
  read a range or a `--symbol` fetch instead of the next page. Slice reads
  (offset/limit) and files without a parser are untouched; fail-open.
- Print-mode wraps declare the coding tool surface (`--tools Bash,Read,Edit,
  Write,MultiEdit,Grep,Glob,Agent`). The host's default catalogue on a hosted
  session is 16 tools / 154 KB / ~33k cached tokens on every request, of
  which a headless coding run uses six; measured 45 KB after. `--tools` is
  the one flag that drops a schema from the prompt (`--disallowedTools` on a
  deferred tool makes Claude Code inline all of them). Interactive sessions
  and a caller's own `--tools` are untouched; `CTX_WRAP_NO_TOOL_DIET=1` opts
  out.

Code intelligence, so the outline and the verbs answer for every language the
roster names rather than for Python:

- Tree-sitter grammars for all sixteen skeleton languages. The roster claimed
  sixteen and shipped wheels for five; C, C++, C#, Java, Kotlin, Lua, PHP,
  Ruby, Scala, shell and Swift fell to universal-ctags (absent on most
  machines) and then to nothing. Each now has a grammar wheel in the `[code]`
  extra and a declarative walker whose node and field names were read off the
  grammars (`tests/test_skeleton_languages.py`, one fixture per language);
  functions inside a namespace stay functions, inside a type become methods.
- `ctx lsp def|refs|hover`: a bounded JSON-RPC stdio client for whatever
  language server is on PATH (pyright, jedi-language-server, gopls,
  rust-analyzer, clangd, typescript-language-server ...), one process per
  call, positions in ctx's 1-based `path:line:col` or a skeleton symbol,
  results in `ctx refs` coordinates. `ctx refs` uses it as a rung above jedi
  and the regex floor whenever a server exists, and discloses `engine lsp
  (<server>)`; `CTX_LSP=off` removes the rung, `CTX_LSP_SERVERS` overrides
  the table. `ctx doctor` lists the servers found.

And the mechanisms so that class of defect is measured rather than found by
accident (docs/HOST-CAPABILITIES.md, "Host prefix bytes"):

- The observer proxy records each request's prefix shape (system-prompt bytes,
  tool count, tool-catalogue bytes, deferral marker) in `wire.jsonl` and
  `window.json`; the scorecard prints a `prefix:` line and flags `⚠ prefix tax`
  when a long catalogue rides every request with no deferral.
- `ctx wrap claude --probe-prefix`: one naive and one wrapped single-turn
  session, first-request composition diffed against the declared prefix
  budget; exit 3 on lost deferral or undeclared growth. The agentbench harness
  runs it under `--prefix-parity` before paid arms and stores the verdict.
- `ctx run --passthrough` is pinned by an emission-parity test: small output
  costs the transcript at most the native bytes plus one handle line.

## [0.39.0] - 2026-09-10

`ctx relay` adds a cross-harness relay: the direction the task ledger never
had. The ledger lets harnesses share a record; the relay lets one tell another.
Three append-only schemas (`ctx.watch/v1`, `ctx.signal/v1`, `ctx.delivery/v1`)
under `.ctx-session-reads/relay/`, written with the same lock and torn-line
repair as the task ledger. A signal carries an address and a bounded note,
validated by the grammar `ctx task send` already enforces; prose and output are
refused at the boundary.

Delivery is at the receiving harness's next hook boundary: `report` and
`advise` at post-tool-use and session start, `interrupt` at pre-tool-use as a
`force_ask` naming the address. There is no push and no mid-stream
interruption — an interrupt stops the next tool call, not a token stream, and
the bound is reported rather than implied. A guard `deny` outranks a relay
interrupt, and a `ctx` call is never blocked by one. Antigravity receives the
relay through pre-invocation, its only stage that can carry advisory text.

Two producers ship with it. A backgrounded run announces its `run:` address
when a harness subscribed to the `job` topic before it launched, so a finished
job no longer waits for someone to poll; the supervisor stays dependency-free
and shells out to a detached `ctx job --announce`. An expensive capture (raw
above 32 KiB) publishes its address on the `digest` topic — the artifact store
was always shared across harnesses, what was missing is that the peer knew.

ACP workers participate too, and are the one transport where an interrupt is
more than a tool-call boundary. Their sessions already open with a
session-scoped MCP server, so the relay ops are reachable from inside one; a
queued report is prepended to the worker's prompt at the new `acp-prompt`
stage, since an ACP worker has no `additionalContext` channel; and a queued
interrupt becomes the transport's cancellation source at the new `acp-cancel`
stage, cancelling the turn while it runs rather than stopping the next tool
call. The attempt then fails with the peer's reason and address instead of a
bare cancellation. Participation is per worker: an orchestrated ACP node
subscribes as its host id, and the semantic analysis worker declares no address
and stays unreachable, as a worker running with no tools over frozen evidence
should.

`relay_watch`, `relay_publish` and `relay_pending` join the MCP tool so an
agent can use the relay from inside any harness. That changes prefix-resident
bytes: **PREFIX_VERSION moves 11 → 12, one cold prefix-cache write per model.**
A workspace with no relay pays one `os.path.exists` per tool call and imports
nothing; every relay path in the hook degrades to silence rather than to a
failed tool call. See [the relay](docs/RELAY.md) and
[harness collaboration](docs/HARNESS-COLLABORATION.md).

`ctx replay --gold` scores what an agent actually opened during a recorded
session against human-annotated gold context, at file, block and line
granularity, with evidence density and regret against the gold oracle. New
`ctx.trajectory` reconstructs those regions from a transcript alone: it reads no
ctx state and needs no ctx install, so a session that used ctx and one that did
not are measured by the same instrument. An A/B whose arms are instrumented
differently has decided its result before it runs, and a test pins that a native
`Read`/`grep` trajectory and a ctx `get`/`search` trajectory over identical
regions score identically.

This upgrades the oracle `ctx replay --regret` documents as one-sided. Its
facts-used oracle is a lower bound "since the trajectory only proves a subset of
what was needed"; gold regions are what a human said *was* needed.
`evals/contextbench.py --emit-gold` writes the `ctx.gold/v1` files, and its own
scoring now delegates to `ctx.trajectory` so one metric cannot mean two things.
Verified score-identical against a recorded instance. Design and predictions,
registered before any paid arm:
[`evals/contextbench-ab-design.md`](evals/contextbench-ab-design.md).

Six defects found by automated review before merge, each verified against the
code first. `ctx refs` treated an *unreadable* SCIP index the same as an empty
one, so a truncated or corrupt index made every symbol report zero references
with the ladder suppressed — parse failure now degrades like an absent index.
`ctx index` published whatever an indexer left behind even when it exited
nonzero, installing a silently partial exact tier. `ctx relay gc` snapshotted
the queue before taking the lock it rewrites under, so an append racing the
compaction was discarded. In `ctx.trajectory`, a `ctx def` result was credited
with the full span named in its header even though `cmd_def` renders only the
first ten lines of a long body — free recall for the arm that module exists to
keep honest — and block precision divided gold blocks by retrieved regions,
two different units, which could exceed 1.0. And gold files emitted by
`--emit-gold` carry an empty root, which made `_relativize` refuse every
absolute path, scoring a native arm's `Read` at zero while ctx's relative
output scored fine; `ctx replay` now fills the root from the cwd or
`--gold-root`. The `block P` column in the ContextBench receipt is withdrawn
as a consequence.

`ctx index` builds the compiler-grade index the precise tier was written to
read. ctx has ingested SCIP since M-K4 but never produced one, so outside
repositories that index themselves in CI the exact rung of the `refs`/`def`
ladders was dead code and every answer came from the regex floor.
`evals/refs_precision.py` priced that floor against `rust-analyzer scip` on
`tokio-rs/bytes`: **3,637 reported sites where the compiler says 806**, with the
error concentrated where names are short and common — `buf` reported 754 sites
of which 55 were real. A word-boundary regex cannot separate a reference from
the same letters in a comment or a string literal, so ctx now shells out to the
language's own tooling (`rust-analyzer scip`, `scip-go`, `scip-typescript`,
`scip-python`, `scip-java`) rather than hand-rolling a better approximation.
The index lands in the store's audit area, never the worktree.

Two defects closed with it. `ctx def` never reached the exact tier at all —
`refs` had it and `def` did not, so the two verbs disagreed about how precisely
ctx could answer the same question; a SCIP occurrence is a point, so the
coordinates now come from the compiler and the extent from the skeleton, since
`ctx def` still owes the caller a body. And an authoritative "indexed, no
references" (`[]`) was tested with `if scip_sites:` and thrown away, falling
through to the regex — replacing an exact answer with a wrong one.

That last fix needed a guard of its own, found in review before merge: an empty
SCIP answer is authoritative only while the index still describes the tree, and
nothing kept the two in step, so a symbol added since indexing came back as
`sites: 0` in the exact tier's voice. An index is now checked against the
worktree before use — no source file newer than it, plus a file count for the
indexes ctx writes, since a deletion moves no surviving file's timestamp — and
skipped like an absent one when the tree has moved on, with the engine label
saying why rather than falling back silently. Checking only the files an answer
cites would be cheaper and is wrong: it cannot see a new call site in the file
that changed, leaving the answer confidently incomplete.

`ctx doctor` gains an **exact index** row, which distinguishes a current index
from a stale one. Receipt:
[`evals/refs-precision-2026-09-10.md`](evals/refs-precision-2026-09-10.md).

`--bg` no longer races its own supervisor. Expressed as a zero patience window
it did: `wait_for_done` checks job state before the deadline, so a child that
finished before the first poll finalized inline and the transcript got no job
handle at all — red in CI, never locally. Only `--bg-after` has a window.

`ctx def` and `ctx refs` work outside Python. `evals/verb_coverage.py` asks
whether `ctx map` advertises addresses the verbs can resolve — the map prints
`repo:<path> --symbol <name>` as the address to use next, so if `ctx def`
refuses it the two halves of ctx disagree and the defect is ctx's by
construction, with no corpus or model in the loop. Baseline across six
languages was **18/80**: every Python address resolved, every other one
refused. Now 80/80.

Three defects, in the order the eval surfaced them. `_select_engine()` chose
between jedi and stdlib `ast` without looking at the file's language, though
`skeleton.py` already extracted symbols for 16 languages and `ctx map` was
using it — a third engine now resolves through that same skeleton, so
resolution agrees with discovery by construction, with ctags as a final rung
for what the map advertises but tree-sitter does not model (Go package
constants, struct fields). Skeletons were cached under a key made of the source
blob hash alone, so a parse performed with no ctags on PATH — every symbol
missing — was served forever afterwards and installing the dependency changed
nothing; the key now carries a per-language backend fingerprint. And `ctx refs`
fell back to a word-boundary regex over `**/*.py`, making the ladder's floor its
most language-specific rung: on a Go repository it answered `sites: 0`, a wrong
answer rather than a refusal.

`ctx doctor` gains a **code intelligence** row listing how many languages are
parseable and what is missing. The extras stay optional, so a thin install is
not a failure — but it is no longer silent. Twice in this workstream a missing
`universal-ctags` nearly became a published finding about ctx.
Receipt: [`evals/verb-coverage-2026-09-10.md`](evals/verb-coverage-2026-09-10.md).

`evals/contextbench.py` scores the search lane against human-annotated gold
context, closing the retrieval slot `evals/BENCHMARK.md` reserved. ContextBench
(arXiv:2602.05892) was verified against its actual release first: 500 verified
instances, 58 repositories, 8 languages, 4,597 gold blocks with real line
coordinates. The runner is model-free and reports file/block/line
recall/precision/F1 over a budget ladder. First receipt:
[`evals/contextbench-2026-09-10.md`](evals/contextbench-2026-09-10.md) — the
deterministic probe formulation, not ctx's structural engine, is the binding
constraint: instrumenting the run showed `ctx def` contributing 6 of 1,416
retrieved blocks, so the 4-10x language spread measures the runner's own
fallback scanner. File-level recall is flat across a 16x budget increase,
locating the remaining bottleneck in candidate generation rather than packing. External corpora remain teachers,
never referees; no resolve rate or agent comparison is claimed.

`ctx task prepare/run/resume/show/cancel/apply` adds an opt-in investigation
controller over shared execution services. Registered evidence operations,
semantic subcalls, captured commands, anchored edits and independent checks
share a durable `TaskRuntime` with root budgets, replay identities and retained
artifact dependencies. The controller reproduces a failure in a retained Git
worktree, investigates it, and feeds failed repairs back into investigation.
Passing fixed checks produce a reviewable patch; applying it to the original
checkout remains explicit. Existing ACP endpoints can supply reasoning with
their pinned agent/model. Fixture tests establish execution and recovery
mechanics, not model quality or cost gains. See [Task execution](docs/TASK-EXECUTION.md)
and [ADR 007](spec/adr/007-durable-task-execution.md).

Interrupted semantic calls now retain their reserved wall time even when a
shorter elapsed duration was observed before interruption. Explicit retries
cannot reclaim that uncertain allowance.

`ctx semantic prepare/run/resume/show` adds explicit, depth-one model analysis
over frozen evidence through a caller-configured JSON driver or SDK callback.
File/symbol/paragraph/line partitioning preserves exact model-view coverage;
support and counterevidence citations must belong to the assigned partition.
Findings remain labeled inferences, with unknown selection completeness.
Durable pre-launch reservations, shared call/time/token/cost admission budgets,
explicit retries, process cleanup, bounded output, and retained checkpoints make
partial runs inspectable and resumable. Existing deterministic observation paths
remain model-free. Tests use fixture workers; no live quality, cost, or latency
advantage is claimed. See [Semantic analysis](docs/SEMANTIC.md).

Hermes, Oh My Pi (`omp`), OpenCode, and DeepSeek Harness (`dsh`) now have
explicit MCP integrations, host detection, setup, launch wrappers, and
configuration checks. Existing Claude Code, Codex, and Antigravity integrations
remain available. The adapters preserve model choice and provider settings.
Native plugins gate calls, rewrite inputs, and replace text where the host's
API permits; DSH uses denial with retry guidance for sealed inputs. Explicit
ACP setup enables unattended orchestration with a configured endpoint/model.
The shared `ctx_edit` MCP tool supplies anchored patch and structural rewrite
transactions. ACP notifications do not extend native interception authority. See
[Agent integrations](docs/AGENT-INTEGRATIONS.md) for profile and launch details.
`ctx mcp --workspace` supplies a default workspace for host-started MCP servers.

Agent logos now satisfy the portable SVG gate while the documentation site
serves its own vendored copies. The release instructions include every Docs
integrity check. Cancellation tests retain an observed descendant termination
instead of probing the PID again after it may have been reaped.

The [edit loop](docs/EDIT-LOOP.md) now connects observed snapshot bytes to an
anchored replacement, an immutable apply receipt, and explicit captured checks.
`ctx edit replace` previews by default; `verify` binds behavior and declared
witness files to the applied bytes. Typed refusals carry recovery coordinates,
and all ctx-owned edit entry points record the same outcome telemetry.

Prewalk now requires an attempt-bound applied edit, behavioral verification,
and a complete bounded continuation checklist. `ctx edit expand` previews a
scoped structural rule only after it reproduces a verified example. Paired
edit and prewalk evaluations provide optional per-model/per-shape quality and
total-cost gates through `ctx edit advise` and orchestration policy files.
The fixture uses no model; no live quality or cost improvement is claimed.

Interrupted capture and orchestration waits now terminate their owned process
groups and reap the leader before propagating the exception. The shared
`kill_and_reap` helper covers cancellation as well as timeout; orchestration
also closes settled pipe readers. Regression tests exercise real descendants
through capture and both orchestration timeout modes. See the
[Harness Playbook assessment](docs/HARNESS-PLAYBOOK.md) for the source analysis
and the remaining capture, gateway, composition, and replay work.

## [0.38.0] - 2026-09-05

Three mechanisms taken from two outside designs — the Recursive Language
Model write-up (Zhang et al., 2025) and headlong, the Laude Institute's
bash agent microharness — after mapping both against what the harness
already had. Their core moves (context as a variable the model reads
through code, return by reference, an append-only trajectory that is an
index over retrievable raw entries) are the handle model, the checkpoint
address and lossless rescue respectively, so nothing was taken there. What
was missing was narrower, and each piece is small.

`ctx orchestrate` gains an inactivity bound beside its wall clock,
headlong's `SHELLM_INACTIVITY_TIMEOUT` shape: `[orchestrate] idle_timeout`
(seconds, 0 = off, the default) kills a node that emits nothing on either
stream for that long and raises `ctx.orchestrator.NodeStalled`, while a
node that keeps emitting is still bounded by `node_timeout`. Every byte a
host writes is the beacon, read raw rather than by line so a progress
character counts; Claude nodes switch to `--output-format stream-json
--verbose` only while the bound is on (the default launch argv is
unchanged), and `ctx.usage.parse_claude_json` reads that transcript's last
`type: result` event as the same document `json` mode returned. The
steward's vocabulary grows two failure kinds the improve route's first live
run showed were missing: `stalled` (silent for `idle_timeout`) and
`wall_timeout` (still active when `node_timeout` ran out). Both used to be
`transient_transport` — the harvest node's hour of work was filed as a
transport blip and offered a blind same-model retry. The recovery policy
(production seam and evolution seed, kept identical, with two new evaluator
cases) now escalates a stalled node and never re-runs it blind, and re-plans
a wall-timeout node so the coordinator can split it, retrying the same model
in the same worktree only when nobody can re-plan.

The PreToolUse guard learns headlong's docker broker denylist as a
safety-class `force_ask`: a privileged container, a host namespace
(`--pid/--network/--ipc/--uts/--userns/--cgroupns=host`), a host device,
`--cap-add` of `SYS_ADMIN`/`SYS_PTRACE`/`ALL`, the container-engine socket,
or a bind mount whose source is outside the workspace (`-v`, `--mount
type=bind`; `$PWD` resolves, any other shell variable asks). A named volume
or a mount from inside the workspace keeps the volume-class answer
`docker` always had. One predicate, every door: the plain command, the
`> file 2>&1` shortcut, each chain segment, and `ctx run -- <argv>` — which
was allowed outright because the program was `ctx`, and which the deny
remediation itself points at. Closing that door also gave `ctx run -- cat
secrets.json` the secret-path force_ask the plain command had.

Rescue stubs carry the first line of the block they replaced (bounded to
120 characters, control characters and runs of whitespace collapsed),
headlong's one-line tldr on every summarized entry — except deterministic:
a harnessed tool_result opens with its digest header, and that line is a
pure function of the elided bytes, so a rescued transcript reads as an
index instead of a column of identical placeholders, with no model and no
summary involved. Hash, byte count and retrieval path are unchanged.

## [0.37.0] - 2026-09-03

`ctx.taskledger.append()` now holds one OS-level lock (`fcntl.flock`, the
same idiom already used by `ctx.engagement`'s state file and `ctx.hook`'s
read ledger) across its tail-check and write, closing a gap where two
separate OS processes — not just threads inside one orchestrator — could
race on the same task's ledger file. `ctx.orchestrator`'s own
`threading.Lock` only ever protected concurrent launches within one
`ctx orchestrate` run; a second orchestrator process, or a direct
`ctx task send`, held no lock at all.

Opt-in (`[orchestrate] prewalk = true`, docs/PREWALK.md): a node the router
assigned a frontier model with a mutation role is asked to plan, make one
edit, then hand off — printing a literal sentinel line and ending its turn
rather than continuing the whole task. On that signal the SAME node's next
attempt runs on the cheapest installed model below frontier, in the SAME
worktree with the edit kept (never reset, unlike a failed attempt's retry),
and its prompt carries the frontier attempt's plan and validated edit
forward verbatim — the "free in-context example" a plan document alone
cannot give a cheaper model, without which it routinely re-explores to
trust it. The handback for this is a new, seventh reason,
`prewalk_handoff` — a deliberate success, not a failure, so it bypasses
`choose_recovery` entirely for its own deterministic decision,
`ctx.steward.de_escalation_target` (the literal mirror of
`escalation_target`: cheapest installed model *below* the current tier
rather than above it), recorded as a `ctx.steward/v1` row
(`action: "handoff_cheap"`) before it is acted on like every other steward
decision. Detection is a single ctx-defined literal the model is asked to
print, checked against the raw exit code before any of the existing
failure-classification logic runs — deliberately, since a model narrating
why it is stopping ("the task is not complete yet, handing off") would
otherwise read as a real failure to that classifier. A model that ignores
the instruction degrades safely: it just finishes the task itself, exactly
as it would without prewalk, at no cost regression. No live-model receipt
exists yet for the mechanism's actual cost/quality trade; the mechanism and
its tests are model-free, pinning what the orchestrator does with a given
transcript rather than what a real model writes.

`ctx get --snapcompact` (`src/ctx/snapcompact.py`, Delivery plane): an opt-in
transport swap for a bounded `ctx get` slice — render the already-selected
text as a deterministic monospace bitmap PNG (crisp, no anti-aliasing; same
input always renders the same pixels) instead of emitting it as raw text,
store it via the existing content-addressed blob store, and return its
`blob:` ref in the header instead of the text body. Follows a 2026 blog post
(stencil.so/blog/snapcompact) describing this as a cost-reduction technique
for vision-capable models — dense text rendered as an image and read back by
the model instead of tokenized as text. This ships the deterministic
encoding half only: a real monospace TTF (DejaVu Sans Mono, or the first of
Liberation Mono / FreeMono found on the host; Pillow's own bundled font as a
last-resort fallback), a measured (not assumed) character-cell density, and
a cost estimate that combines this repo's own `ctx.textutil.estimate_tokens`
for the raw side with Anthropic's own documented 28x28px vision-tiling
formula for the image side. It does **not** verify — and cannot verify from
this sandbox — that a live vision model actually transcribes the rendered
image back correctly at the blog's claimed ~2-3x cost reduction; that
requires a real model call. Fully opt-in (`--snapcompact` on `ctx get`, or
`{snapcompact: true}` in the MCP `get` selector); default behavior is
unchanged. Requires the `image` extra (`pip install 'ctx-harness[image]'`);
without it, a clear error names the missing extra rather than a bare
`ImportError`.

The edit-outcome ledger (`ctx.edit_outcomes`, `.ctx-session-reads/
edit-outcomes.jsonl`) now records two more fields on every row: the edit's
**format** — a closed vocabulary derived from the tool name
(`search_replace` for Edit/MultiEdit/str_replace_editor, `whole_file` for
Write/create_file, `patch` for apply_patch, `anchored` for `ctx edit apply`,
`other`) — and the **model** that made it. Published edit benchmarks
(Aider's format ladder, hashline's 16-model comparison, EDIT-Bench) all
report that a model's edit success moves by tens of points on the shape of
the edit alone and that the ranking is per model; a ledger without those
two axes could not say whether the anchored format straitjacket already
ships beats a host's native `Edit` for the model actually in use. The model
comes from `CTX_MODEL`, which `ctx orchestrate` now exports (with
`CTX_HOST`) into every host process it launches; outside an orchestrated
run the hook reads the last named model from a bounded tail of the
transcript the PostToolUse payload points at, and records `unknown`
otherwise — never a guess from an unrelated variable. `ctx edit apply` now
records its own outcome into the same ledger, one row per planned file
(`flavor: "ctx"`, `format: "anchored"`), with its two addressable refusals
mapped onto the needle's two failure kinds (target moved or vanished →
`not_found`; target now has more than one copy → `not_unique`). `edit_summary`
gains `by_model` (per (model, format): counts, classified rows, success and
failure rates, with `unknown` outside the success denominator) and
`models_reporting` / `unlabelled_model_rows`; `summarize_rows` and
`load_rows` expose the same over any row sequence. Old rows without the
fields fold into `unknown` and the tool-implied format. New
`evals/edit_format_by_model.py` replays a ledger into the one table the
question needs — success(anchored) − success(search_replace) per model, in
points, refusing to print a number for a cell under 30 classified rows and
labelling hashline's published +15 average as an external bar it does not
reproduce. No live-model receipt is included: the eval's `--fixture` mode
prints invented numbers and says so, and the real table only exists once
sessions with the hook installed have written rows.

Bug-bash round 17 (evals/bugbash-round17-2026-09-04.md): the S6 cell run
live as a naive-vs-harnessed Claude Code pair. Ten defects, all reproduced
by hand before their fix, regression-tested in
`tests/test_round17_mechanisms.py`:

- `hook.py`: the `cmd > file 2>&1` shortcut returned `allow` ahead of the
  secret-path guard, so `cat .env > out.log 2>&1` was allowed while
  `cat .env` force-asks. Both doors now consult one predicate
  (`_names_secret_path`).
- `config.py`: `[engagement] lean_models = 42` raised `TypeError` out of
  `load_config` on every command's path, and `"sonnet"` became six
  one-letter models. Coerced like every other list field; a non-list keeps
  the shipped default.
- `digest/__init__.py`: `digest_output` hard-coded `exitCode: 0`, so an
  errored over-budget tool result digested as `exit 0` and its stored
  manifest recorded a success. The host's error flag now sets exit 1;
  run identity is (bytes, tool, is_error).
- `ladders.py`: `_epoch_rung` indexed past a ladder narrowed to two rungs
  in ctx.toml (`[x] * 0` still evaluates `x`); guarded like its siblings.
- `repomap.py`: the builtin ranker raised `KeyError` on an import edge to
  a listed-but-unreadable file; it now skips edges to files it never read,
  as the networkx ranker already did.
- `surface_gateway.py`: `_rpc`'s deadline bounded only the first byte —
  `select` then `readline()` blocked without a timeout on a backend that
  wrote half a line and hung. Reads are now raw chunks under the deadline
  with line splitting in the client.
- `evidence_outcomes.py`: the `failing_ids` filter tested the whole result
  and never the match, so one FAILED in a verbose run tagged every passing
  id as failing and blocked `followup_join` from associating the fix.
  Decided per line now.
- `scorecard.py`: `u_read and u_read < max_read` skipped the largest
  invalidation, cache_read collapsing to 0.
- `facts.py`: `fails_sites` served a gc-collected run's census from the
  cached `latest_run` pointer with a dead `run:` citation; the pointer is
  honoured only while its manifest still exists.
- `_retrieval/rg_engine.py`: `follow_symlinks = true` never reached
  ripgrep (`--follow`).
- `worktree_isolation.py` (found by CI on this branch, not by either arm):
  every isolated worktree was created at `<tmp>/repo`, so git derived the
  same worktree id for two parallel wave nodes and one read the other's
  half-written `.git/worktrees/repo` entry. Leaf names now carry the node
  id and a unique suffix, and the three mutating worktree commands share
  one process-wide lock.

The same round's harnessed arm produced zero findings, not from a code bug
but from a harness/print-mode interaction: the main agent fanned out into 7
background bug-hunt agents, then ended its turn to wait for their
completion notifications — a `ScheduleWakeup` call is the last thing in its
transcript, whose tool result says "the harness re-invokes you when the
wakeup fires." Print mode (`claude -p`) is a single-shot process with no
such re-invocation; it instead waits for background subagents up to
`CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS` (default well under ten minutes)
after the main turn ends, then kills them — stderr shows "Background tasks
still running after 600s; terminating," and `subagent_stats` confirms all 7
were system-killed with zero completions, discarding real in-progress work.
The naive arm fanned out the same way and survived because its main agent
kept its own turn alive (polling for its subagents' notifications) until
all six had reported; the harnessed main agent took the wakeup tool's
reply at its word and ended its turn. That tool was present in both
children only because the launch inherited the parent remote session's
environment; nothing ctx injects — the ephemeral `--settings` hooks (33-37
ms per call in the transcript, returning plain allow), the output-discipline
prompt, the observer proxy — told the agent to delegate and wait. `ctx wrap
claude` now defaults `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0` (wait
indefinitely) for print-mode launches, `ctx orchestrate`'s launcher sets the
same default for its `claude -p` nodes (which its own per-node timeout still
bounds), and `evals/matrix_runner.py` sets it for both arms of a pair so the
ceiling is never what a comparison measures; all three are skipped if the
caller already exported the variable. The runner also stops passing the
parent session's identity (`CLAUDE_CODE_SESSION_ID`,
`CLAUDE_CODE_CHILD_SESSION`) to its arms.

Disabling that timer stops it from killing the subagents, but it does not
touch the belief that made the main agent end its turn to wait for them in
the first place — `ScheduleWakeup` is built into this Claude Code build and
cannot be removed from a print-mode child by environment, and its tool
result still promises "the harness re-invokes you," which is false once a
`claude -p` process has nothing left to do. Both print-mode launch points —
`ctx wrap claude` and `ctx orchestrate`'s per-node launcher — now append a
short system-prompt notice telling the agent plainly that this is a
single-shot run with no supervisor, that no wakeup or notification will
re-invoke it, and that if it delegates to background subagents it must stay
in its turn and collect their results before finishing. It shares
`ctx wrap`'s existing opt-out (`CTX_WRAP_NO_DISCIPLINE=1`, or the caller's
own `--append-system-prompt`) and is skipped for interactive sessions. It is
not one of the byte-pinned prefix assets in `tests/test_prefix_stability.py`.
No live re-run of the round-17 scenario has happened yet with this notice in
place — the tests pin the injection, not a model's behavior in response to it.

The harnessed arm re-run on the fixed tree kept its turn and completed all
eight subagents (the lifecycle defect is closed) but hit the 30-turn cap
collecting them, so its eleven findings were read from the subagent
reports directly (evals/bugbash-round17-2026-09-04.md, "Harnessed arm,
re-run"). All eleven reproduced and are fixed, regression-tested in
`tests/test_round17_harnessed.py`; none overlapped the naive arm's ten:

- `_retrieval/get.py`, `_retrieval/spans.py`: bodies were split with
  `str.splitlines()` while the line index counts only `\n`, so a U+2028
  (or `\r`, `\v`, `\f`, `\x1c`, `\x85`, U+2029) shifted every line
  number after it. `ctx.textutil.index_lines` splits the way the index
  counts; search already did.
- `_retrieval/get.py`: an empty blob or stream is now an answer
  (`--lines 1:0 of 0 (empty)`) instead of a refusal whose suggested fix
  refused again.
- `orchestrator.py`: a host launch owns its process group and a timeout
  SIGKILLs all of it (`_run_bounded`), not just the host CLI.
- `commands/execute.py`: a bare `ctx job <id>` on a finished background
  job returns the run's exit code (3 on failure) instead of 0.
- `reflex.py`: every state mutator now holds one flock across its
  read-modify-write, so parallel hooks from one turn cannot lose each
  other's updates.
- `jobs.py`: the launcher records its supervisor's pid; a supervisor that
  dies before the first state write turns the job `failed` instead of
  leaving `--wait` polling forever.
- `installer.py`: `doctor_checks` closes the three stores it opens.
- `worktree_isolation.py`: `"."` as a declared target is refused with the
  module's own error, not an `IndexError`.
- `surface_gateway.py`: hiding a family that is not revealed reports no
  change.
- `engagement.py`: the symbol-grep list keeps the most recent 64, so the
  count no longer freezes.
- `edit_transactions.py`: a failed rename during rollback, or during the
  forward commit, no longer leaks its staged temp file.

The single-shot notice now also says that every blocking wait on
background work spends a turn and prefers foreground subagents; the
re-run spent fifteen of its thirty turns waiting.

`ctx prune`, and `ctx setup --prune`: the capability-surface audit run as
a setup step with a decision rule. The audit (`ctx surface audit`) and the
enforced compile (`ctx surface compile --profile`) had both shipped; what
was missing was the step between them that runs when the harness is
installed. Prune keeps ctx's own kernel and every capability whose
recommended disclosure level is L0 or L1 (read-only, or observed in use),
defers everything at L2 and above (unused, remote-write, destructive),
compiles that selection into each host's minimal launch config with the
existing emitters, and writes `.ctx-surface/prune-receipt.json` with the
per-turn tokens before and after and the repository's shape (languages by
file count, test-runner markers). Nothing is deleted; a deferred
capability stays reachable through the gateway or `--keep <id>`. Preview
by default, idempotent, and the same rule `ctx surface trim` already
recommended. On a terminal it asks instead of deciding: one selector per
group (MCP servers, skills, agents) listing each capability with its tokens
per turn, authority, observed use and the rule's mark; Enter accepts the
marks, `all` / `none` / `1,3-5` / `+2` / `-3` / `?2` adjust or explain;
then the hosts to compile for; then a confirmation. Kernel capabilities are
reported as kept and never asked about. The receipt records whether the rule
or the user decided each one. `--yes` (or a pipe, or `--json`) takes the
rule's answer without questions. `surface_profiles.compile_profile` accepts
a ready `Profile` for callers that decided the selection themselves.

`evals/improve_route.py`: the self-improvement loop round 17 ran by hand,
as one `ctx orchestrate` route -- hunt (explore, strongest model), verify
(reproduce every claim; write a failing test per confirmed one), harvest
(fix exactly what the tests pin), prove (suite and lint) -- with the task
ledger recording each step and a verdict computed from the four nodes'
JSON yields: precision = reproduced / claimed, promotable only when it
clears 0.8, at least one finding survived, and the suite passed on the
harvested tree. Promotable means "review this diff", never merge. Model-
free tests pin the plan's validity under the router's rules and the gate's
arithmetic; a live receipt is recorded when one exists.

The improvement route's first live run (evals/improve-route-2026-09-05.json,
recorded in evals/bugbash-round17-2026-09-04.md): hunt 158 turns on the
frontier model, verify 138 on the standard model, harvest killed at its
hour timeout after making 69 of 70 verify tests pass across 48 files; the
prove step, run by hand, found 3 regressions in the substitution family,
so the gate held the round. The hand review took 47 files and 64 tests and
refused the substitution changes (they re-decide a settled collapse rule),
a replay-metric redefinition, and a process-wide child subreaper. Among
the fixes taken: the collapse rewrite could override a secret-path
force-ask; `classify_read` resolved a relative path against the process
cwd rather than the workspace; the generated `ctx.toml` pinned 3 of 16
redaction patterns; `ctx seq --keep-going` halted on a step that failed to
spawn; `_authority_ok` failed open on a mistyped ceiling; two more
`splitlines()` sites disagreed with the line index; `install_claude`
never added a hook stage an older install lacked; a proxy retry could pop
a second stale pooled connection; `plan_exec` crashed on an explicit
`null` wall budget; `wait_or_kill(proc, 0)` did not kill an orphaned
grandchild whose leader had already exited. The route now runs one
attempt per node with a 100-turn ceiling and labels its cost estimate a
placeholder; the first run cost 57 times it.

Review round on this wave (Codex, four findings, all confirmed and fixed):
prewalk is armed only when the handoff it asks for can happen (a second
attempt allowed and a cheaper unattended model installed), so a compliant
frontier worker is never told to stop after one edit with nobody to hand
to; the cheap handoff attempt is priced against the remaining budget like
any claim instead of passing on `remaining > 0` alone; the call graph
registers a file under every package root it is importable from (an
unbroken chain of package directories), so a nested `pkg.sub.store` keeps
its outer prefix beside a loose file in the source root; and the job
launcher records its supervisor's pid in its own file rather than
read-modify-writing the supervisor's `meta.json`, which raced however many
times it re-read first.

## [0.36.0] - 2026-09-02

Orchestrated harnesses now collaborate over a task ledger, and a run survives
its orchestrator. `ctx orchestrate` writes a per-task, append-only ledger of
six closed-vocabulary rows — task, claim, handback, steward, verdict, inbox —
under `.ctx-session-reads/tasks/`. Every launch is claimed (host, model,
expected turns and cost) and handed back with a typed reason and failure kind,
its checkpoint, turns and actual cost. A handback other than `done` goes to a
deterministic steward: it classifies why the host stopped, offers the recovery
policy only the actions that exist for that node (a stronger installed model,
a coordinator with re-plans left, another attempt), and appends its decision
before acting. The policy is the AlphaEvolve `choose_recovery` seed, evolved
for lever `recovery-escalation` and never wired in, promoted verbatim as
`ctx.recovery_policy`; it replaces the fixed escalate-one-tier-once rule.
A one-shot host's own `permission auto-denied` / read-only-workspace
execution failure stays escalatable, as the acceptance suite always required;
a login failure now stops instead of buying a stronger model, and a stop
chosen because nothing applicable existed is labelled `stop_blocked`, never
`stop_budget`. Budget is checked against ledger actuals, never below the
estimate where an attempt went unpriced, and a claim whose estimate exceeds
what remains is refused before launch; a claim reserves its estimate until
its handback and the check-and-claim is one step under the ledger lock, so
two nodes of one wave cannot both pass against the same balance. Hosts' turn counts are parsed (Claude
`num_turns`, Codex `turn.completed`) and summarized; a node past
`[orchestrate] expected_turns` hands back `over_turns` as a complexity
signal, and `turn_ceiling` > 0 hard-bounds Claude nodes with `--max-turns`.
`ctx orchestrate --resume <task>` (no task argument needed) rebuilds the plan
from the ledger, restores nodes with a `done` handback without re-running
them, and re-runs nodes that were claimed but never handed back; nodes a
coordinator re-plan added are on the ledger as a further task row, so they
are restored too. `ctx task ls|show|inbox|send` and the MCP
ops `task`/`inbox`/`send` read the ledger and hand a node an address — never
content — which reaches it in its prompt. Ledger rows carry no task text or
output: the goal is a `blob:` address, output a `checkpoint:` address, the
inbox ref must parse as an address (with `ctx get` options at most) and is
bounded, and the inbox note is the one sanitized free-text field. Model-free receipt
over injected hosts: resume saved 6 of 16 launches a naive restart makes with
no node run twice; typed recovery spent 43% less than the fixed rule across
seven failure shapes; the claim check held spend inside a budget the estimate
had said was fine. The skill body now tells a node how to read its inbox and
hand addresses forward, and the MCP tool description glosses the three new
ops; both are injected prefix assets, so this intentional change bumps
`PREFIX_VERSION` to 11 and cold-invalidates every user's prompt cache once.

## [0.35.1] - 2026-08-21

The AlphaEvolve evidence is now presented as one receipt-backed benefit ledger
across the README, documentation, and published site. It separates measured
product paths, deterministic safety/coverage gates, scoped canaries, modeled
or inactive candidates, and rejected regressions instead of combining them
into a misleading product-wide percentage. The site adds a discoverable
AlphaEvolve benefits guide and homepage summary. The optimization charter also
reflects the shipped opt-in worktree path and identifies the measured 21k–23k
tiny-task context surface as the next campaign target.

## [0.35.0] - 2026-08-21

The oh-my-pi mechanism wave turns three previously informal orchestration
ideas into bounded contracts. `ctx edit plan`, `preview`, and `apply` seal an
edit against its workspace and source snapshot, relocate only a unique
byte-identical target, preflight the complete edit set, and attach a
content-addressed post-edit diagnostic receipt. Refusals do not leak source or
replacement text. Python, JSON, and TOML syntax checks ship as the stdlib
diagnostic floor; external LSPs remain an injected adapter rather than a
background process owned by ctx.

Opt-in disjoint mutation waves may now execute in isolated Git worktrees.
Every worker declares its allowed targets and emits a typed yield; ctx captures
tracked, untracked, and binary changes as patches, rejects out-of-target
writes, preflights the whole wave, and applies all patches or none. Non-Git,
dirty, nested, overlapping, undeclared, and later mutation waves retain the
serial shared-workspace path. Worktrees are transaction boundaries, not OS
sandboxes.

Archive promotion and streaming-output rules also have frozen, deterministic
evaluators and adversarial gates. They remain inactive experiments until their
matched canaries pass. The implementation ledger and clean-room provenance are
in `docs/OH-MY-PI-INTEGRATION.md`; the dated receipt records live, simulated,
and skipped evidence separately.

The hook now records what happened to the host's own edits. It has always seen
every `Edit`/`Write`/`MultiEdit` — `_tool_kind` classifies them and PreToolUse
allows them through — and never looked at whether they landed, so the rate of
the field's most-cited harness failure was unknown here. A PostToolUse observer
classifies each edit result into a closed vocabulary (`applied`, `not_found`,
`not_unique`, `other_error`, `unknown`) and appends a privacy-safe row: outcome,
tool, host, a path digest and string *lengths*, never the edited content.
Unrecognised host wording stays `unknown` rather than being forced into a
bucket, so a reworded error surfaces as drift instead of a silent mis-count.
Hosts without a PostToolUse payload (Antigravity) contribute nothing, and the
summary reports which hosts it heard from.

A paired model-free receipt measures the ceiling that rate will be judged
against: of failures where the model had the right region but reproduced its
whitespace differently, a content-based repair resolves 76.1% unambiguously and
refuses 21.5% as ambiguous; of the control failures where the model named
different content, it resolves none; and across 1,669 resolutions it never
landed on the wrong region. Arms are reported separately on purpose — how often
each shape occurs is field data the ledger now collects, not something the
simulation can know. No repair mechanism ships in this change; the instrument
ships first and the mechanism waits on its numbers.

## [0.34.0] - 2026-08-20

A `repo:` line address now names content rather than a position. Line numbers
into a live worktree file went stale the moment anything above them changed, so
re-resolving `ctx get repo:m.py --lines 4:5` after an edit returned different
code, exited 0, and said nothing — the one address family that could not keep
the project's own "same address, same bytes" promise, and the one an agent uses
most while editing. `--lines A:B@anchor` appends a short content digest: it
verifies silently, relocates and declares the move when the content shifted,
and refuses with a re-navigation path when the content is gone. Anchors are
minted on `repo:` line reads, on their continuations, and by `ctx def`, which
now labels its frozen `span:` address and its anchored `live:` one separately
instead of offering the snapshot for both — the previous shape returned the
pre-edit body to a reader asking about current code. `--hashlines` renders
per-line content tags (`L40:a3| …`) for naming individual lines. Immutable
handles mint nothing, since their bytes cannot move. The MCP `get` selector
takes the same grammar as the CLI. A dated model-free receipt replays real edit
shapes over this repository's own source: 99.9% of unanchored re-resolutions
returned different content silently, anchored ones answered correctly in 75.8%
of cases (1,454 of 1,455 by following moved content), refused the rest, and
were never wrong, for about 20% overhead on a bare `repo:` line address.

- The artifact store now proves backend writability and uses a sticky,
  doctor-visible workspace-local fallback when managed sandboxes make the
  default user-state directory read-only. Parallel catalog initialization
  retries lock races without masking other database errors. Published install
  docs now use `pip install ctx-harness`, and the field comparison includes a
  dated TokenSave/WozCode/rtk integration-gap ledger. Generated host guidance
  now states the exact `ctx ask` symbol and run-receipt contracts; this
  intentional prefix change bumps `PREFIX_VERSION` to 10.

## [0.33.0] - 2026-08-19

AlphaEvolve now covers setup DevEx, command-span expansion, and four
orchestration policies. Read-only DAG nodes run in bounded parallel waves,
shared-workspace mutations serialize, high-risk verification moves to an
independent capable host when available, and checkpoint handoffs scale from an
exact address to bounded diagnostic evidence. A 269,696-case generated matrix
completed with zero policy failures. The managed setup now has a dedicated
generative-chat engine and assistant; multiple bounded campaigns are recorded
in the dated orchestration receipt. Automatic command capture also preserves
`env`, timeout, and other launcher wrappers instead of dropping their execution
semantics. `ctx setup` is
the short human front door,
and a successful doctor pass records a privacy-safe managed-config fingerprint.
An unchanged repeat takes a verified no-op; upgrades, failures, host changes,
drift, or `--repair` return to idempotent repair and full verification. The
paired local receipt measured 4.42× lower repeat latency, 8.17× less output, and
zero repeat host-config rewrites across 11/11 successful pairs. The guard now
runs bounded/structured queries directly, captures known noisy reads, and keeps
unknown or mutating commands at the permission boundary. Its 57,313-case
generated matrix found and closed a compound-command rewrite bypass, then
completed with zero classification failures. The portfolio now spans 31 levers
and 20 experiment families.

## [0.32.1] - 2026-08-19

The PyPI release workflow now reads the version source with `runpy` instead of
importing `ctx` from an uninstalled `src/` checkout. The first `v0.32.0`
GitHub release proved both artifacts but stopped at that pre-publish tag check;
no files reached PyPI. This patch preserves that public tag and retries the
same verified package through Trusted Publishing.

## [0.32.0] - 2026-08-19

Codex integration now follows the live host contracts exactly. The MCP stdio
fallback separates the Python executable from `-m ctx` arguments instead of
asking Codex to execute a nonexistent filename containing spaces. PreToolUse
pass-through emits `{}`; explicit `allow` is reserved for responses carrying
`updatedInput`, and unsupported ask decisions degrade safely to deny. Re-running
`ctx wrap codex` repairs older complete configs generated by ctx without
rewriting user-managed TOML. The release artifact gate exercises both contracts.

Graduated steering now promotes its first completion-safe live arm. On Claude
Code and Codex, a passive session may run one explicitly named pytest node
natively when that signature has no prior flood, avoiding the fixed capture
and digest tax that made the measured small named-test case worse than naive.
Whole suites and Antigravity remain birth-gated; the fail-closed PostToolUse
gate captures an unexpected flood, selects the command-aware typed digest,
records an intervention, and disables further speculation for that signature.
Privacy-safe decision/result receipts record byte volume, gate activation, and
error status for live evaluation; `[guard].speculative_native = false` restores
always-capture behavior. The matched local receipt measured 20.15% lower median
latency and 46.67% fewer tool-result bytes on the formerly losing named-test
case; the real fallback gate contained a synthetic failure 48.15x. These are
local path measurements, not billed-token or proven production-savings claims.
The full AlphaEvolve-to-product evidence chain is recorded in the
[dated receipt](evals/alphaevolve/2026-08-18-speculative-native.md).

Orchestration receipts now capture real per-attempt usage from Claude's JSON
result, Codex's JSONL events, and the ctx-owned Antigravity SDK record. The
aggregate includes coordinator, failed, escalated, and replan calls; cached
Codex input is normalized before pricing, and unsupported attempts remain
explicitly partial or unavailable rather than appearing free. Prompt-free
route-replay exports carry the same structured measurement.

The AlphaEvolve portfolio now runs six optimization surfaces through one local
search/holdout/adversarial scorecard, including a typed recovery/escalation
policy. The scorecard evaluates the integrated fast-path policy rather than its
deliberately naive search seed and reports interpretable baseline multipliers.
Two bounded managed campaigns found no candidate better than the reviewed
recovery and receipt-informed routing seeds; ties and hard-gate failures remain
unpromoted and are recorded with the negative live prompt result.

AlphaEvolve deployment now spans 24 named production levers through a versioned
registry and 15 bounded experiment families. New completion-gated campaigns
cover capability-surface selection, digest-profile detection, small-result
pass-through and output delivery, retrieval strategy, command/read birth gates,
engagement/reflex behavior, evidence-plan compilation, repository context,
backgrounding, and cache freshness. A shared evaluator scores robust
multiplicative gains only after safety and completion, fingerprints each
dataset, and exposes wave, managed-readiness, counterfactual-shadow, and
promotion reports. Actual-usage accounting, secret/workspace guards, and
receipt integrity are explicitly immutable oracle planes.

### Installable, verifiable releases

`ctx-harness` now builds a self-contained wheel and source distribution. The
wheel carries the Antigravity, Claude Code, and Codex host assets plus the
optional Antigravity SDK shim; version metadata has one source of truth, and a
distribution smoke test installs the wheel outside the checkout before
exercising `ctx --version` and all three host renderers. CI runs that artifact
test rather than relying only on an editable install.

GitHub releases can publish through PyPI Trusted Publishing with a short-lived
OIDC credential. The workflow rebuilds from the tag, checks its version,
validates both artifacts, and publishes only from the protected `pypi`
environment. Local release instructions and first-publish configuration are in
`docs/RELEASING.md`.

The wrapper setup now dogfoods all locally detected hosts. Generated Codex and
Claude wiring stays machine-local, `ctx doctor` validates the public rewrite
contract, streamed proxy connections are safely reusable, and content-addressed
cache keys prevent same-size, timestamp-preserving edits from serving stale
repository maps or guard policy.

The orchestrator and its deterministic fallback now apply the completion-gated
lesson from the AlphaEvolve portfolio: high-confidence explain/inspect, named
test, diff-review, and explicitly small-edit requests use one- or two-node
routes and skip the coordinator instead of always paying for coordination plus
`explore → frontier plan → implement → verify`. Anchored whole-word
normalization avoids the evolved candidate's `latest`/`testimony` substring
bug; ambiguous work keeps the coordinator and full fallback, and every mutation
keeps verification.

Orchestration now records prompt-free route receipts and keeps semantic success
in a separate explicit-evidence ledger for iterative replay. Automatic routing,
escalation, and coordination exclude interactive-only hosts unless explicitly
pinned. A receipt-informed AlphaEvolve campaign found no policy better than the
reviewed fast-path compiler, so generated code remains unpromoted.

A second live replay iteration expanded the corpus to answer, inspect, review,
test, small-edit, and general-feature routes. It found two false-success paths:
coordinator-authored pins could bypass unattended eligibility, and a host could
exit zero while explicitly reporting permission denial, read-only blockage, or
incomplete verification. Coordinator pins are now advisory unless an API caller
explicitly approves interactive pins; mutation plans require a downstream
verifier; explicit failure reports escalate instead of counting as completion.

For low-risk feature work with a named file, named tests, and an explicit
behavioral contract, a live-proven `explore → implement → verify` route now skips
the frontier planning turn. Underspecified and high-risk work retains the full
route. On the matched disposable task this reduced estimated spend by 70.4%,
estimated visible context by 44.2%, model turns by 25%, and wall time by 52.7%
while passing every acceptance test.

An `evals/alphaevolve/` portfolio provides bounded search paths for evidence
selection, context allocation, turn policy, route policy, and naive fast paths.
Seeds are isolated from production, model-free evaluators enforce completion,
determinism, budgets, and timeouts, and cloud execution requires explicit spend
confirmation. Managed winners remain quarantined until holdout and adversarial
gates pass; production integration is a reviewed implementation, never a copy.

### Binary output gets a typed, addressable profile

`ctx run` now detects image, PDF, archive, executable, and unknown binary
output by magic bytes before text profiles run. The complete bytes remain in
the artifact store; `binary/v1` emits bounded structure, exact SHA-256 identity,
and a working run handle instead of replacement-character text.

`ctx image digest` inspects workspace-confined files without inlining their
payload. `ctx image diff` reports deterministic dHash distance and byte
identity for two decodable images when the optional `[image]` extra is
installed. PDF page objects and text operators are explicitly labelled as
byte-scan heuristics; absence is not reported as proof of a scanned document.

### The prefix budget is measured, not narrated

**What the harness actually costs a session: ~708 tokens.** Not the ~3,800 an
earlier reading of this module produced.

`prefix_assets()` tracks five cache-keyed texts, and only some are resident in
every prompt. That distinction lived in a docstring, and the docstring was
misread: summing all five counts the 2,586-token skill body (loaded only when
the skill triggers) and the whole 638-token explorer agent (only its
description enters the parent prompt; the body travels with the subagent). The
result was a **5.4× overstatement of this project's own overhead**, in the
direction that makes it look worse.

Fixed at the root rather than in prose. The split is now data —
`RESIDENT_ASSETS` and `DEFERRED_ASSETS` — with `resident_bytes()` and
`budget_report()` reading it, and `tests/test_prefix_budget.py` holding it to
the published numbers. A new prefix asset must be classified or the suite
fails, so the budget cannot silently stop describing reality.

The resident total also gains a **ceiling**: under 1,000 tokens, asserted.
That is the number a user pays on every session in every repository forever,
so growth in it should require someone to raise the limit on purpose.

Also corrected below: an entry that claimed a cold-cache cost for a skill-body
edit that is not prefix-resident.

### `q` reaches the bounded tier, and the replacement surface triples

**Prompt-cache impact: `PREFIX_VERSION` 8 → 9** (the MCP tool description is a
prefix asset). Same one-time cold-cache cost as the 7 → 8 bump below; users
upgrading across both pay it once.

**The composition algebra is now an MCP op.** `ctx q` — a total pipeline over
typed record streams, 17 stages, joined by `|`, no loops, no recursion, hard
8-stage cap — shipped CLI-only, on the recorded grounds that MCP wiring would
churn the prefix asset. The cost of that deferral was that the sharpest
turn-compressing surface in the harness (locate → narrow → read in *one* call
rather than three round-trips) was reachable only by shelling out, while the
bounded tier got the heavier `investigate` plan interface instead. One enum
entry plus one options key is a far smaller prefix delta than the tool it was
implicitly being weighed against, so: `op: "q"`, `options.pipeline`.

Totality is the whole argument for why it is safe there — statically boundable
cost is exactly the property `ctx py` lacks, and why py stays CLI-only. Bounds
are inherited rather than re-implemented: `run_query` already bounds its render
against `result_tokens`, which `_dispatch` tightens to the caller's
`maxTokens`. A malformed pipeline **raises** rather than returning its teaching
line as content — as content, a failure description reaches the model as a
*successful* result, which is the fail-open shape this codebase keeps finding.

**The replacement surface goes from 3 command shapes to 8.** rtk's breadth idea
vendored: `head -n N`, `sed -n 'A,Bp'`, `wc -l`, `find -name`, and
`ls -R`/`tree` now collapse to their bounded, addressed equivalents. This was
never an architectural gap — a substitution only ships where a bounded `ctx` op
means the *same* thing, and nobody had walked the common commands looking for
those pairs.

The bar is **equivalence, not plausibility**, and it earned its keep
immediately: the first cut generated `corpus --glob X | files`, which is a type
error (`corpus` already emits `files`; the `files` stage consumes `sites`), so
every substituted `find` and `ls -R` would have handed the agent an invalid
pipeline. The equivalence test caught it before it shipped.

Most of `tests/test_substitute_common_commands.py` is negative cases,
deliberately — a recogniser that fires too eagerly answers a question the
operator did not ask, under their own command, which is this project's own
complaint about the lossy filters. So `tail` is **not** handled (`ctx get` has
no from-the-end window; any mapping would guess), `head -c` is not (byte mode
is a different range unit), `find … -exec`/`-delete` are never rewritten (they
have effects), and a flat `ls` is left alone (cheap and honest).

Still unmeasured, and filed as `ctx debt`: which commands agents actually run.
All five rungs were chosen by inspection — the same guessing the field scan
criticised. A command-frequency corpus is the instrument that would replace it.

### The solution ladder gains its missing rung — and a safety exemption

**Prompt-cache impact: none — correcting an earlier claim in this entry.**
This originally said the rule-13 edit cold-invalidates every prompt cache at a
cost of ~56k tokens / ~$0.21 per model. That was wrong. Rule 13 lives in the
skill **body**, which is loaded when the skill triggers and is *not*
prefix-resident; the bump policy is "only when prefix-resident bytes change".
The manifest needed regenerating, the version did not need bumping, and users
pay nothing for this edit. `PREFIX_VERSION` still moved 7 → 8, which is
harmless and is left in place rather than rewritten.

The underlying mistake — reading "tracked as a cache-keyed asset" as
"resident in every prompt" — is the same one that produced a 5.4×
overstatement of this project's own per-session overhead. It is now fixed at
the root: see *The prefix budget is measured, not narrated* below.

A rung-by-rung audit of our ladder against the
[Ponytail](https://www.alphamatch.ai/blog/ponytail-ai-coding-skill-2026)
decision ladder (written up in `evals/field-devex-2026-08-02.md`) found we had
adopted five of six rungs and were missing one: **"is there a native platform
or runtime feature?"** — the rung that catches a hand-written helper for
something the language or host already does. Added.

Also added: an explicit **exemption list**. The ladder does not apply to trust
boundaries, data loss, security, or accessibility; on those four, write the
fuller version. Ponytail carries the same carve-out and we did not, which left
a foreseeable failure where "prefer the one-liner" meets an input-validation
path.

Rung *order* deliberately still differs from Ponytail's: they check stdlib
before installed dependencies, we check *reuse what exists* first. Reaching for
`hashlib` when the repo already exposes a shared helper is the wrong move even
though both are "simple" — not hypothetical, it is exactly the defect an
automated reviewer found in this branch's rewrite guard.

### Field scan: two neighbours added, two devex gaps admitted

`evals/field-devex-2026-08-02.md` — desk research, explicitly not a
head-to-head, and explicitly not permitted to move any published performance
number. Adds **TokenSave** and **wozcode** to `docs/COMPARISONS.md` and records
two places the field beats us:

- **Distribution.** Every peer installs in one step from a published artifact;
  we are `git clone` → `pip install -e .`. `ctx wrap setup` is the best
  onboarding step in the field and is unreachable until that is fixed.
- **Malleability.** Teaching the harness a new output family means editing
  `src/ctx/digest/` and the `_PROFILES` tuple — carrying a fork. Maki's users
  shape their agent from a user-space `init.lua`. A closed profile registry
  caps a system whose whole thesis is that output families are diverse.

Both are filed as `ctx debt`, not fixed here.

### README and docs: the two surfaces you actually install

The MCP server and the skill now have sections explaining what makes them
*good*, not just what they are: one stable tool with an `op` discriminator
(against the 40+-tool alternative, with the prefix-churn argument and the
discoverability cost both stated), bounds declared in the schema *and* clamped
at runtime, no execution surface, and — for the skill — progressive disclosure,
trigger-condition descriptions, numbered scoreable rules, and the honest note
that advisory means bypassable.

### The call graph gets scope, a second language, and its disclosure back

`ctx callers/callees/impact` were the only code verbs that did not ride the
resolution ladder the rest of the harness already uses. They built a private
index that bound a call to `foo` to *every* in-repo `def foo`, and the cost was
measured on this repo: 152 of 2,964 definition names collide, putting **501 of
3,313 definitions (15%) behind an ambiguous name**.

Three defects fell out of that, all reproduced as regression tests in
`tests/test_callgraph.py`:

- **`callees` merged same-named definitions silently.** `ctx callees render`
  unioned the callees of 22 unrelated `render` methods into one 31-call answer
  — `statusline`'s `_fmt_usd` beside `jsonprof`'s `_dominant_array` — with no
  note. `cmd_callers` emitted the ambiguity note; `cmd_callees` never did.
- **A qualified query silently answered the unqualified question.**
  `in_edges` was keyed by *unqualified* callee name, so
  `ctx callers LogTemplateProfile.detect` returned 32 rows labelled "exact by
  name", including `hosts.detect_all` — which calls the unrelated module-level
  `hosts.detect`. Worse, narrowing the target to one definition is what
  suppressed the ambiguity note, so disambiguating successfully hid the warning.
- **`impact` disclosed nothing at all** and walked an unqualified frontier, so
  one collision at depth 1 pulled its whole cone in: `ctx impact put_blob`
  reported 1,902 reached out of 3,313 definitions.

**Resolution is now tiered and its confidence is on every edge.** A call site
binds to a definition in the calling file (`local`), else in a file the caller
*directly* imports (`import`), else repo-wide (`repo`). Only the first two are
stated as fact; `repo` edges are held back by default with their count and the
`--unscoped` flag that resolves them (CONTRIBUTING §4). Direct, not transitive,
is what discriminates: `ctx.hosts` *does* transitively reach
`ctx.digest.logprof` through installer→hook→digest.

Measured on this repo, `ctx callers LogTemplateProfile.detect`:

| | v1 | v2 |
|---|---|---|
| rows | 32, labelled "exact by name" | 1 |
| answer | incl. `hosts.detect_all` (wrong) | `detect_profile` `digest/__init__.py:61` |
| ambiguity note | none | omission count + `--unscoped` |

That single row is the same site `ctx refs LogTemplateProfile.detect` finds via
jedi — the precise answer was already in the tree, and the call-graph verbs
were the only ones not asking for it.

**Nothing here is hand-rolled that a declared dependency already does.** Nodes
outside Python come from `ctx.skeleton` (tree-sitter, 20 extensions,
content-cached); call sites come from one ast-grep pattern (`$F($$$A)`) over
the 16 languages `ctx.astgrep` already maps; the import graph is the one
`ctx.repomap._grimp_edges` already resolves; traversal uses networkx when
importable. Every rung is an existing optional extra with the stdlib `ast` path
as the always-available fallback (CONTRIBUTING §1), and the rung in force is
printed in the header of every answer.

- **Polyglot edges** — the v0.15.0 note deferred tree-sitter breadth "pending a
  measured win"; the win is that `ctx stats` on `native/ctx-hook-native/src/main.rs`
  returned 13 symbols and spans while `ctx callers lexical_normalize` answered
  *"no definition ... in workspace Python sources"*. It now returns both call
  sites. Rust/Go/TypeScript covered by `tests/test_callgraph_polyglot.py`;
  `CTX_CALLGRAPH_ENGINE=ast` pins the Python-only corpus.
- **New `ctx impls`** — type hierarchy, the question `ctx q 'refs Profile |
  group file'` could only approximate (30 rows mixing import lines with class
  declarations and test files). `ctx impls Profile` returns the 14 subtypes
  with coordinates, plus the inverse `extends:` direction.
- **New `ctx cycles`** — circular imports between files, or mutual recursion
  with `--calls`. Operational, not aesthetic: a circular import is why the
  module fails to load. On this repo it finds 5 import cycles, including
  `query → filesets → facts → query` (the last two lazy, inside functions, so
  no single file reads as circular). Components come from Tarjan via networkx
  when importable, else an **iterative** stdlib implementation — recursion
  depth in Tarjan is the longest path, so the textbook recursive form turns a
  5,000-file import chain from a diagnostic into a `RecursionError`. Both
  engines are asserted to return identical output.
  Call cycles use scoped edges only: an unscoped edge does not merely add a
  row to a cycle search, it fuses unrelated components into one phantom cycle.
- **Call-site lines on every caller row.** v1 printed the caller's *definition*
  range, so seeing the actual call cost another read; two calls from one
  function collapsed to one row. `digest_output` now shows both
  `digest/__init__.py:249` and `:250`.
- **First-party and test callers are grouped**, not interleaved: 26 of 37
  `callers put_blob` rows were tests, sorted in among the 11 production callers
  that were the answer.
- **Per-file caching.** The cache key was one `stat_fingerprint` over the whole
  corpus, so any edit rebuilt everything — 170 ms warm against **1,754 ms**
  after a single-file touch, on the hot path of an agent that edits constantly.
  Units are keyed per file: the same edit now costs **446 ms**, a 3.9× cut,
  while covering 259 files instead of 95.
- **`ctx refs` rejects an out-of-grammar target** instead of degrading to a
  textual scan. Given `repo:<path>:<Symbol>` (which is `ctx def`'s grammar) the
  ladder fell past SCIP and jedi to a word-boundary regex that matched the
  symbol's own name inside the argument and returned argparse string literals
  as "references". A degradation that turns a more precise question into a less
  precise answer is worse than an error.

#### Engine selection follows its own documentation again

`ctx.skeleton._TS_GRAMMAR_MODULES` documents the individual grammar wheels as
"the maintained, offline path", and the bundles (`tree_sitter_language_pack`,
`tree_sitter_languages`) as lagging the core API and fetching parsers at
runtime — a network 403 in a sandbox. Selection then tried the bundles
**first**, so a stale bundle that merely imported outranked a current wheel.
The order now matches the note; the bundles stay as the fallback for languages
no wheel is declared for. Both directions are pinned in
`tests/test_treesitter_backend.py`.

Dependency floors now track the versions CI actually exercises rather than the
oldest release that once worked: `tree-sitter>=0.25` (was `0.22`, against 0.26
current), `ast-grep-py>=0.45` (was `0.37`), `jedi>=0.20`, `grimp>=3.15`,
`networkx>=3.4`, and the grammar wheels to their current majors. The old floors
permitted resolving an install two API generations behind anything under test.

*Considered and declined, with a receipt:* `griffe` resolves class bases to
canonical paths and would have been the obvious library for `ctx impls`. A
differential run over every base in this repo found **zero disagreements** with
the tier resolver already in place, while griffe costs 0.79 s of load, a new
dependency, and Python-only coverage — the tier resolver answers for Rust, Go
and TypeScript through the same path. `PyCG` was also evaluated and is
unusable: 0.0.8 ships a `PyCG/` package directory whose own modules import
`pycg`, so it fails at import.

### Routing gains dimensions beyond price — and a provenance rule

Routing chose between models on capability tier and price alone. Both are
coarse: they cannot express that one model greps instead of dumping, or that
the cheapest model per token was the most expensive arm in a real build.

- **New `ctx/data/model-catalog.json` + `ctx.catalog`** carry specialities,
  anti-specialities, latency class, measured throughput, benchmark slots and
  this repo's own observed-behaviour receipts, overridable per repo with a
  `.ctx-catalog.json` (merged per model, so tuning one does not restate the
  table).
- **Every quantitative claim carries a `source`**, enforced by
  `lint_catalog()` and `tests/test_model_catalog.py`. Benchmarks ship *empty*
  rather than invented: public scores for these model versions are not in this
  repo's evidence base, and a fabricated number is indistinguishable from a real
  one at the point of use while silently steering every routing decision.
  `declared-heuristic` is a legitimate source value and means exactly that.
- **Absent data reads as UNKNOWN, never as bad.** An unmeasured model scores
  neutral rather than being deprioritised, and unknown latency sorts as
  `moderate` rather than optimistically as `fast`.
- Measured throughput ships for `gemini-3.6-flash` (91.3 output tok/s) and
  `gemini-3.5-flash-lite` (58.8), both n=8 from isolated single-agent runs. The
  Claude models are deliberately absent: the only wall-clock data here mixes
  model time with Playwright grading, and publishing that as throughput would be
  false precision.

**Prompt-cache impact: `PREFIX_VERSION` 6 -> 7.** `SKILL.md` gained a surface
section (skill vs CLI vs allowed MCP servers) and a progressive-disclosure index
so a reference is loaded only when the task needs it. That rewrites the injected
prefix once for every user — taken deliberately, because the index is what stops
the new `references/model-catalog.md` from being read on every task.

Breaking, taken deliberately while the user count is zero: two command names
were wrong, so they were fixed at the source rather than described around.

- **`ctx eval` is now `ctx py`.** It runs a Python script; `eval` reads as
  shell-eval and taught the wrong thing every time an agent saw it. The hook's
  teaching string, the skill, and all docs move with it.
- **`ctx investigate` is gone; use `ctx plan run`.** Its own docstring said it
  was "Same execution as `ctx plan run`, plus the epochal-control ledger" — one
  behaviour behind two names. `plan run` absorbed the ledger and the
  `--replans` / `--advise` flags; `investigate` survives where it is still the
  right word: the artifact family and the `investigate/v1` digest an
  investigation *produces*.
- **Prompt-cache impact:** both names appear in cache-keyed prefix assets, so
  `PREFIX_VERSION` goes 4 → 5 and every model's prompt prefix is rewritten once
  on first use. Cost is one cold prefix per model; taken now precisely because
  it is free today and would not be later.
- `ctx --help` no longer lists 34 commands as a wall (see the CLI front-door
  entry below); the count is now 33.

## [0.31.0] - 2026-07-24

Harness collaboration: `ctx wrap` stops knowing three hosts by name, and starts
routing work across the harnesses it finds by what their models cost.

- **M-M · Data-driven host registry** (`src/ctx/hosts.py`): one `HostSpec` per
  coding-agent CLI states how to detect it on PATH, how to resolve its model,
  which installer/wrapper wires it, and whether its output side can substitute
  (enforced) or only nudge. Adding a host is a data edit. Each detected CLI is
  joined to `ctx.pricing` so it carries a model→price tier. The three shipped
  hosts move in verbatim; extra CLIs (Gemini, Cursor, aider, opencode) are
  detected and priced but marked not-yet-harnessable rather than silently
  dropped.
- **`ctx wrap detect`** prints an installed/model/price table across every
  registered CLI; **`ctx wrap setup` is now detection-driven** — it configures
  the harnessable CLIs it finds and names the ones it skipped, while
  **`ctx wrap all`** forces every supported host (the old behaviour). The
  low-level `setup_hosts` primitive is unchanged.
- **M-M · Harness collaboration orchestrator** (`src/ctx/orchestrator.py`,
  `ctx orchestrate "<task>"`): **task coordination, not open-loop calling.** A
  cheap coordinator — the cheapest installed harness priced by its *coordinator
  model* (Antigravity on Gemini-flash-lite), guided by the routing skill —
  splits the task into a `ctx.route/v1` DAG. Each node is routed by **capability
  × price** at the *(harness, model)* level (`hosts.pick_model`) — the model that
  clears the node's `min_tier` and covers its roles: explore/verify to an economy
  model, implementation to a standard model, and the plan node to the frontier
  flagship. The DAG is validated (acyclic, bounded, budgeted) and
  **priced up front, shown, then run in a closed loop**: ready nodes run in
  parallel waves; each dependent sees only its upstreams' `ctx.checkpoint/v1`
  digests (addressed evidence, never raw bytes); a failed node escalates once to
  a stronger harness; between waves the coordinator may patch the plan with
  follow-up nodes. When no coordinator can run, a deterministic model-routed
  fallback DAG (explore→plan→implement→verify) is used, so orchestration works
  offline. Bounded by `max_waves` / `max_replans` / `budget_usd`; fail-open
  throughout; a single installed harness degrades with zero claimed saving.
- **Routing is by model, not just harness.** `HostSpec` carries a `models`
  catalog — each harness runs several models spanning tiers (Claude:
  opus-4.8/sonnet-4.6/haiku-4.5; Codex: gpt-5.6 sol/terra/luna; Antigravity:
  gemini-3.1-pro/3.6-flash/3.5-flash-lite), researched from each CLI's model
  list. `hosts.pick_model` chooses the `(harness, model)` that clears a node's
  tier and covers its roles, with a `prefer` knob: **planning takes the frontier
  flagship (Opus) via `prefer:"strong"`**, while **implementation is
  complexity-adaptive** — `standard` (Gemini 3.6 Flash) for real work, `economy`
  (Gemini 3.5 Flash-lite) for a simple edit (`[orchestrate] implement_tier`, or
  the coordinator's per-task judgment). Routes deliberately per model even within
  one harness (Claude-only: explore→Haiku, plan→Opus, implement→Sonnet). Coverage
  scores on model roles (not host strengths, which had pulled work onto
  broadly-tagged hosts). Nodes can pin `"host"`/`"model"`/`"prefer"`; escalation
  bumps to a stronger model; the catalog is in the routing skill. New
  gemini-3.6-flash / gemini-3.5-flash-lite price rows.
- **Routing skill** (`references/harness-collaboration.md`): the `ctx.route/v1`
  contract and capability×price routing rules, kept in lockstep with
  `ROUTING_CONTRACT` so the coordinator behaves the same from the skill or the
  inlined prompt.
- **`[orchestrate]` config block** (`ctx.config.OrchestratePolicy`): closed-loop
  bounds (`max_nodes`/`max_waves`/`max_replans`/`budget_usd`/`node_timeout`),
  `fallback_only`, `confirm` gate, and per-node token estimates.
- **Live cross-vendor collaboration on a real task, proven**
  (`evals/live-collab-antigravity-claude-2026-07-24.md`): Gemini (Antigravity's
  model, via the API) plans, Claude — running as-is with its own Edit/Bash tools,
  no `ANTHROPIC_API_KEY` — implements from the plan's `checkpoint:` and runs the
  test itself; a failing test goes **green**, verified outside the model. Real
  tokens billed (~$0.11), both providers exercised, through the actual
  `run_route` loop. Also fired the **failure-escalation** path on a real failure
  (`--dangerously-skip-permissions` refused under root → node re-routed).
  Surfaced and fixed a real gap: launch-time model ids differ from
  display/pricing ids — Claude wants `haiku`, the Gemini API serves
  `gemini-3.5-flash-lite`. Added `ModelChoice.cli_id` (`launch_id`), threaded
  through `run_route`; Codex corrected to `codex exec` (flag order still
  unverified — Codex absent).
- **Offline receipt** (`evals/orchestrator-cost-routing-2026-07-24.md`): the
  deterministic cost model, stated against multiple baselines honestly — routing
  is ~79% under running the whole task on Opus, but **≈break-even vs a flat
  Sonnet run** (the Opus plan node cancels the bulk savings). The mechanism is a
  quality allocator (flagship money only on planning), not a dollar-saver against
  a sane baseline. The full live billed A/B remains TO-BUILD.
- Tests: `tests/test_hosts.py` (capability tiers, `pick_model` gating + prefer,
  cheapest-coordinator), `tests/test_orchestrator.py` (route-IR validation —
  cycles/unknown-deps/budget/node-cap, topological waves, deterministic priced
  plan, coordinator JSON parse, and the closed loop — parallel handoff, failure
  escalation, dependent-skip, bounded re-plan).
- **MCP tool description now documents all 14 ops** (`mcp.py`): the `op` enum
  declared 14 operations while the prose catalogue in the tool description
  listed 9 — `callers`, `callees`, `impact`, `diff` and `investigate` were
  callable but undiscoverable to a model reading the tool definition. Each now
  carries a gloss alongside the existing nine, and
  `test_tool_description_documents_every_enum_op` asserts every enum member is
  described, so the catalogue cannot drift from the enum again.
  **Cache impact:** the tool description is a prefix-resident asset, so
  `PREFIX_VERSION` moves 5 → 6 and every user pays one cold prompt-cache write
  per model on first use after upgrading.

## [0.30.0] - 2026-07-21

Building the toolchains that were "not available" — tree-sitter and SCIP.

- **M-K4 · SCIP ingestion, shipped** (`scip_ingest.py`, `_vendor/scip_pb2`):
  an opportunistic `index.scip` reader adds **precise, compiler-backed
  references** at the top of the refs engine ladder (**SCIP (exact) →
  jedi → ast**), disclosed per node (`ctx refs` / `code.refs` show `engine
  scip (exact)`). `find_index` reads `index.scip` at the workspace root or
  `$CTX_SCIP_INDEX`; the index is only read, never generated. The protobuf
  runtime is the `[scip]` extra; the SCIP bindings are vendored
  (`src/ctx/_vendor/scip_pb2.py` generated from the committed `scip.proto`);
  either absent → the ingester degrades to None and the ladder falls
  through — absence costs nothing. `resolve_refs` is now the single ladder
  used by `ctx refs`, `ctx q refs`, and the `code.refs` op.
  - **Precision receipt** (`evals/scip_precision.py` + `.md`): on an
    ambiguity fixture (a name also in a comment, a string, and a shadowing
    local), SCIP scores 100% precision / 0 false positives vs the textual
    rung's 50% / 4 false positives. Tested with a committed real
    `index.scip` (`tests/fixtures/scip_sample.scip`, from `scip-python`),
    so CI needs only protobuf, not the indexer.
- **Tree-sitter grammar-wheel backend** (`skeleton.py`): the skeleton
  tier's tree-sitter extractor gains a third, offline-safe path —
  individual `tree_sitter_<lang>` grammar wheels via the modern core API
  (the bundle `tree-sitter-language-pack` fetches parsers at runtime, a
  sandbox 403). It carries a JS/TS skeleton that stdlib `ast` cannot parse
  and ctags need not. The `[code]` extra now pins the grammar wheels
  (`tree-sitter-python/javascript/typescript`) instead of the unreliable
  language-pack.
- CI `full` job installs `.[dev,map,fast,code,scip]` so both new backends
  are exercised, not just skipped. Suite: 994 passed (venv with all
  extras); tests skip-if-absent so the minimal job stays green.

## [0.29.0] - 2026-07-20

Finishing the designed-not-built bucket (M-K/M-L), with receipts.

- **`ctx ask` intent family completed** (`ask.py`, `plan_ops.py`, `cli.py`):
  four new intents join locate/impact/diagnose. `trace` (structural call
  path — refs → callers → callees → transitive reach) and `compare`
  (behavioral run-diff via the new `evidence.diff` plan op) are observe-
  class. `verify` (changes → related tests → run the suite) and `review`
  (changes → symbols → tests → run → root-cause join + counterevidence)
  are **execute-class**: CLI runs them, the bounded MCP tier rejects
  `test.run` (`execute_on_observe_tier`), and each intent discloses its
  class. New `--against`/`--command` flags; compare/verify slots teach when
  missing. All seven compile deterministically to `ctx.plan/v1`.
- **M-K3 `records_opportunity` ledger** (`hook.py`): a jq / `sort|uniq -c`
  / awk-projection pipeline is detected, taught the `ctx q records`
  collapse, and recorded to `.ctx-session-reads/records-adoption.jsonl` —
  the demand denominator. (The jq physical compile target stays deferred:
  pure speed, no capability gain.)
- **M-K5 comby decline-corpus gate** (`plan_ops.py`): `ast.rewrite.preview`
  now records `comby_candidate` entries (engine absent, or no structural
  match) to `.ctx-session-reads/rewrite-declines.jsonl`. Instrumentation
  ONLY — the comby rung stays unbuilt until this corpus shows real demand.
- **M-K4 SCIP ingestion: deferred, with reason** — no SCIP toolchain or
  protobuf in this environment to produce a real `.scip` test fixture, so
  building an untested ingester is the speculative code the project
  refuses. Recorded in docs/SUBSTRATE.md.
- **Evals**: M-K2 scoped-scan receipt (`evals/corpus_scoped_scan.py` +
  receipt) — corpus reduces the eligible set 178→9 files (94.9%), a 13.1×
  ast-grep wall speedup even on the fast engine (the slow Semgrep arm is
  declared, not run — Semgrep absent here). Plus a Sonnet addendum to the
  3-arm diagnosis receipt: a stronger model adopts `ctx ask` once the card
  is in context (as haiku did), but on a no-flood task adoption still
  costs turns — the A/B/C payoff referee needs a flood-bearing task.
- Skill/AGENTS teach all seven intents (skill BODY change — invocation-
  loaded, no prefix-cache cost; manifest regenerated at PREFIX_VERSION 4).

## [0.28.0] - 2026-07-20

The skill catches up to the engines, plus a measured three-arm receipt.

- **Skill vocabulary refresh** (`plugins/antigravity/skills/ctx-harness/`,
  Codex `AGENTS.md` block): `SKILL.md` and `references/verbs.md` stopped at
  the pre-M-J `run/search/get/stats` vocabulary. They now teach `ctx ask`
  (intents locate/impact/diagnose), `ctx q` (the composition algebra incl.
  `corpus`/`records`/`distinct`/`histogram`), and `ctx plan run`/`plan`.
  **PREFIX_VERSION 3 → 4**: the skill body/frontmatter are prefix-resident,
  so this is a one-time full-prefix cache rewrite per user (the injected-
  prefix stability contract; `prefixassets.py` manifest regenerated).
- **Claude Code teaching surface** (`installer.py`): `install_claude` now
  upserts a compact ctx verb card into the workspace `CLAUDE.md` (marker-
  delimited, idempotent, mirroring the Codex `AGENTS.md` block). Measured
  gap — the shipped verbs had no teaching surface on Claude Code, so agents
  never invoked them (see the receipt below); with the card in context,
  they do.
- **Three-arm diagnosis receipt** (`evals/ask_diagnose_3arm.py`,
  `evals/ask-diagnose-3arm-2026-07-20.md`): real coding agents (Haiku),
  naive vs Headroom vs straitjacket vs straitjacket+card, on a seeded
  single-bug diagnosis with a model-free grader. Findings: on a no-flood
  task all arms solve it and containment is bounded overhead (the expected
  low-complexity regime); and the vocabulary is adopted only when it
  reaches the agent (0 `ctx ask`/`ctx q` bare; both invoked once the card
  is in `CLAUDE.md`). Reusable 3/4-arm harness with a transcript-derived
  adoption counter.

## [0.27.0] - 2026-07-20

The `ctx ask` wave (ROADMAP M-L, docs/ASK.md): a repository question
compiles into a typed intent preset — a frozen `ctx.plan/v1` template
with typed slots — executed on the shipped plan tier. Collapses the
*decision cost* of exploration (which verbs, in what order) the way M-J
collapsed its *turn cost*. The adopted core of an external retrieval
proposal, audited: the natural-language parser, `reveal`/`audit` verbs,
the whole-surface rebrand, and the entity/relation ontology were cut;
what shipped is the elegant, testable spine.

- **Phase 0 · thin observe ops** (`plan_ops.py`):
  - `evidence.failures` — failure census from CAPTURED facts, never a
    rerun. Freshness against the current generation is computed and
    DECLARED: stale facts carry `fresh: false` + a note proposing (never
    running) a refresh — the observe invariant made legible, using the
    same `generation_hash` semantics as the rest of the system.
  - `code.symbols` — structured symbol rows (identity · kind · range ·
    span) from skeleton-derived facts; census before detail, no outline
    text. An input warms facts for exactly those files (content-keyed).
  - `code.context` — terminal bounded materialization (sites get
    line±context, symbols their clamped range); emits `text`, the
    refinement boundary at the plan tier.
- **Phase 1 · intents + `ctx ask`** (`ask.py`, `cli.py`): `locate`,
  `impact`, `diagnose` as deterministic slot→`ctx.plan/v1` presets
  (`json.dumps(sort_keys=True)` ⇒ stable plan id ⇒ stable node-cache
  keys). **No natural-language parser**: `--intent` is a flag; the
  subject is `--symbol` or the question's sole identifier-shaped token
  (dotted/snake/CamelCase — capitalized English is skipped), inferred
  only when unambiguous and always disclosed. A missing/ambiguous slot
  is a teaching error that SUGGESTS an intent and never guesses-and-runs.
  The interpretation (`intent:`/`subject:`) rides above the digest, never
  behind `--trace`. `ctx ask "q" --intent <i> [--symbol X] [--run r]
  [--depth N] [--plan]`.
- Every intent is observe-class end to end (diagnose reads captured
  failures, never reruns); counterevidence is a structural join node
  (rendered even when empty); the only text-emitting node is
  `code.context` (bytes materialize once, terminally — the closure law).
- Verified end to end: on a seeded regression (`raise` in a changed
  function, its failing run captured), `ctx ask --intent diagnose` names
  the culprit symbol with plane attribution in one digest, no rerun.
- Tests: `test_ask.py` (compiler determinism, teaching-not-guessing,
  no-rerun invariant at compile time and end to end, freshness
  declaration, terminal materialization). Suite 968 passed / 0 failed.

## [0.26.0] - 2026-07-20

The substrate wave (ROADMAP M-K, docs/SUBSTRATE.md): the operator classes
beneath the semantic layers, from the audited external "evidence algebra"
proposal. Phases K1–K3 + K5.3 shipped; K4 (SCIP) and K5 (comby, gated on a
decline corpus) remain designed; K6 (watch warming) waits for the broker.

- **M-K1 · span-precise sites** (`rg_engine.py`, `search.py`, `query.py`):
  search results carry 1-based half-open `[col_a, col_b)` character
  columns — captured from the rg `--json` submatches already on the wire,
  and from `finditer` spans in the Python engine (leftmost match per line,
  parity by construction; pattern-index recovery is span-anchored, the
  whole-line re-match demoted to labeled fallback). Every `ctx search`
  emission now mints a `ctx.search/v1` result blob (`result: blob:<id>`)
  so a search is citable as one handle — engine parity extends to
  byte-identical blobs.
- **M-K2 · the file-set algebra** (`filesets.py`, new): the missing
  `file_select` operator class. `ctx q 'corpus [--ext E]… [--glob G]…
  [--exclude G]… [--changed] [--max N]'` and the `repo.files` plan op
  emit a bounded eligible file set with a coverage receipt (`considered ·
  selected · engine [· gen]`) that survives combinators and rides the
  minted payload. Engine ladder git ls-files → **fd** (opportunistic, run
  `--no-ignore` so `ws.is_ignored` stays the single ignore authority —
  listings byte-identical across engines by construction;
  `CTX_FILES_ENGINE` kill-switch) → os.walk. `--changed` binds to the
  generation snapshot, never mtime (SUBSTRATE §2.4). Scoping
  `semantic.*` to a `repo.files` result confines the engine to the
  selected set — *select files before scanning*.
- **M-K3 · the records algebra** (`query.py`): `records <run:|blob:>
  [--jsonl] [--pointer /p]` opens stored JSON/JSONL artifacts (compiler
  output, test JSON, SARIF, lockfiles) as the `records` kind, where the
  shipped combinators plus new total stages `distinct <field>` and
  `histogram <field> [--buckets N]` (numeric buckets or categorical
  census, capped with declared omission) absorb the jq class without
  importing the jq language. All four new stages carry derived closure
  classes; the digest-closure pins extend to them.
- **M-K5.3 · text-tool steering** (`hook.py`): `sed`/`awk`-family
  commands leave the unknown-command limbo. Read-only invocations steer
  into bounded `ctx run` capture like grep/find; **in-place** invocations
  (`sed -i`, `gawk -i inplace` — detected in plain argv and inside
  compound expressions, which is where every `{…}` awk program lands)
  force_ask with a preview-first remediation and are never auto-rewritten
  into a capture that would still mutate files.
- Tests: `test_filesets.py` (engine parity incl. fd skip-if-absent,
  generation-bound `--changed`, receipts), `test_substrate.py` (span
  blobs, records/distinct/histogram, totality), closure pins, rg/python
  column-parity extension, sed/awk steering cases.
- **Word-anchored pytest detection** (`pytestprof.py`, `facts.py`): the
  profile claim and the facts-tier family detection matched `"pytest"`
  as a raw substring of the joined argv, so a command whose INTERPRETER
  lives under a pytest-named directory (uv tool shims:
  `…/tools/pytest/bin/python -c …`) or whose args carry pytest-named
  paths (`/tmp/pytest-of-root/…`) was misclaimed as a test run — the
  replay doctrine's "a file containing test markers is not a test run",
  violated at birth. Detection is now word-anchored (program basename or
  `-m` module target; never an interior path component), shared via
  `argv_invokes_pytest`, and regression-pinned.
- **Environment-robust fixtures**: three fixtures invoked a bare
  `python3 -m pytest` (the one interpreter NOT guaranteed to carry
  pytest) — `test_plan_exec`'s diagnosis plan, `evals/plan_collapse.py`'s
  plan arm (its other two arms already used `sys.executable`), and
  `test_reflex`'s ground-truth run — all now `sys.executable`. The
  scaffold-slim overhead budget in `test_lint_and_gain` is now relative
  to the rendered command line (a venv-deep interpreter path must not
  fail a fixed byte budget). Full suite green under both a clean venv
  and a uv-tool pytest shim.

## [0.25.0] - 2026-07-19

The compiled-evidence-plans wave (ROADMAP M-J, docs/EVIDENCE-PLANS.md):
repository exploration moves from an LLM-mediated control loop toward one
model round per hypothesis epoch — the model compiles a typed, total,
bounded DAG of evidence operations; the harness validates, prices, and
executes it locally; one causally organized digest returns.

- **`ctx.plan/v1` IR** (`plan_ir.py`): model-authored JSON DAG, statically
  validated (cycle-free by construction — edges reference earlier steps
  only; ≤24 nodes; mandatory foreach caps ≤64; `when` guard micro-grammar;
  closed rejection vocabulary) and priced before execution
  (`ctx plan validate|price`, the PRICED-CONTEXT idiom).
- **22 logical operators** (`plan_ops.py`) over shipped machinery: the q
  stage registry (`code.search/refs/callers/callees/impact`, combinators,
  `q.pipe`), facts Angle-lite joins (`evidence.join` — the root-cause join
  `failing_in_changed`, counterevidence via `untouched_failures`),
  skeleton outlines, `repo.changed` (now deriving decl facts for changed
  files, upgrading the join to symbol precision), `test.run` (birth-gate
  capture + failing census + `run:` handle). Ops declare capability class
  (observe|execute), cost class, and engine requirements.
- **Executor + `investigate/v1` digest** (`plan_exec.py`): plan-order
  execution (deterministic bytes by construction), per-node
  `ctx.plan-node/v1` blobs, typed skip declarations (guards, engine
  absences, error cascades, wall-budget exhaustion — the digest always
  renders), `ctx.investigation/v1` manifests, ranked conclusion candidates
  with plane attribution (dynamic/temporal/static/semantic), REQUIRED
  counterevidence (empty form declared), coverage attestation with
  per-node engine disclosure, contract-checked at the selection seam
  (`contracts/investigate.toml`). Expensive external-engine scans are
  node-cached on a content-sensitive workspace fingerprint.
- **ast-grep tier** (`astgrep.py`, opportunistic binary): structural
  `ast.search` with span-shaped sorted matches; degraded tier is a
  metavariable-anchored regex honestly labeled `textual`. Probe rejects
  shadow-utils `sg`. `ast.rewrite.preview` mints the full patch as an
  addressable blob; `apply` is transactional (`git apply`) and refuses on
  generation drift. No lossy fallback for rewrites, by design.
- **Semgrep tier** (`semgrep_engine.py`, `[sem]` extra): hermetic by
  construction (local rules confined to the workspace, `--metrics=off`,
  no version check, no registry fetch); findings normalized/sorted into
  typed rows with dataflow-trace frames; absence is a declared skip.
- **EvidenceGraph v2 relations** (additive): typed `(from, relation, to)`
  triples from a closed vocabulary; a graph without relations serializes
  byte-identically to v1, so every pinned golden and cache key holds.
- **CLI + MCP**: `ctx plan validate|price|run|ops`, `ctx plan run`
  (epochal control: replans beyond the `[plan]` allowance get a declared
  banner + reflex-plane ledger event, never a block). MCP op
  `investigate` accepts observe-class plans only; execute-class ops are
  typed rejections at tier=mcp (SPEC §10.4 preserved; tool description
  bytes unchanged — no prefix-version bump).
- Declared debt e319eef641: physical operator selection is
  availability-based (the shipped `_select_engine` idiom); the
  telemetry-compiled `[plan_engines]` cost-table epoch (EVIDENCE-PLANS
  P4) lands once plan-node telemetry accumulates.
- 43 new acceptance tests (IR totality, end-to-end diagnosis, byte
  determinism, addressability, tier enforcement, fake-binary engine
  contracts, generation-guarded apply); full suite 757 passed on both the
  full and minimal (no-binaries) matrices.

Second batch, same wave:

- **ast-grep-py library rung**: `ast.search` now degrades through three
  disclosed tiers — ast-grep binary (structural) → `ast-grep-py` library
  (structural, in-process, added to the `[code]` extra) → labeled
  metavariable-anchored regex. `engine_id()` precedence feeds node cache
  keys; rewrites stay binary-only by design.
- **Measured evidence** (`evals/plan-collapse-2026-07-19.md`, runnable
  `evals/plan_collapse.py`, CI-guarded): on a seeded auth-regression
  diagnosis, boundary crossings collapse 6 (naive) → 4 (harnessed) → 1
  (plan); append-only resend cost 1,704 → 1,336 → **189 tok** (9.0× under
  naive, 7.1× under harnessed-interactive); the plan digest body is
  byte-identical across re-runs (cache-aligned) where naive pytest output
  carries a volatile wall-clock token. Headroom comparison cited from
  prior measurements and explicitly labeled derived, not head-to-head.
- **Skill progressive disclosure**: plan authoring ships as
  `references/evidence-plans.md` (loaded on demand only); the SKILL.md
  body gains a one-line pointer; frontmatter untouched, prefix manifest
  regenerated without a PREFIX_VERSION bump — zero always-in-prompt
  footprint growth.
- **Fix**: repo search no longer scans the `.ctx-session-reads/` ledger
  (both rg and python engines) — the ledger is bookkeeping, never
  evidence, and it grows as the harness runs, so scanning it made
  identical searches non-byte-identical (found by the plan-collapse
  cache-stability probe).

## [0.24.0] - 2026-07-19

The coverage-corpus wave: rtk's breadth question answered the house way —
real corpora measured before any profile was built, hypotheses killed on
the record (evals/coverage-corpus-2026-07-19.md).

- **`evals/coverage_corpus.py`** — the rtk-corpus method made re-runnable:
  every corpus (live toolchain capture or labeled fixture replay) goes
  through a stub binary carrying the real tool's name, so `ctx run`
  exercises true argv-anchored detection, shape dispatch, slim inline, and
  budgets; emits the raw/digest/ratio/profile table per corpus.
- **`cargotest/v1`** (SPEC §9 Cargo row): exact suite-aggregated census,
  one line per failing test with coordinates, first panic location+message
  inlined; detection anchored on the libtest `test result:` shape so
  compile-error runs fall through to lint/build. Measured: 150-test crate
  with 6 failures went from "names one failure" (text/v1, 117 tok) to the
  full failing census (203 tok).
- **`table/v1`** (SPEC §9 tabular row): shape-detected caps-header aligned
  tables (docker/podman ps, kubectl/oc get, MCP-delivered tables); exact
  row×column count, low-cardinality column value censuses, minority rows
  cited verbatim with coordinates. Measured: 180-pod `kubectl get pods`
  under text/v1 hid 13 of 14 broken pods in the omitted middle; table/v1
  names the exact state distribution at equal budget — tabular needle-drop
  100% → 0%.
- **Killed by measurement** (reasons in the eval): mvn/gradle profile
  (logtemplate/v1 already surfaces every failure via rarity), AWS parsers
  (json/v1 shape census, 150.9×), pip/gh listing profiles (slim inline
  correct at ~1.0×), ps aux (no census worth its tokens).
- **straitjacket-bench charter** (evals/BENCHMARK.md): the paired-corpus
  benchmark design adopted from external review — retrieval quality
  (SWE-Explore, pending dataset verification), downstream correctness
  (SWE-bench Verified subset), hostile-output stress (Terminal-Bench
  slice), and SJ-EvidenceBench invariant adversaries; metrics (evidence
  density, retrieval regret, evidence preservation as the load-bearing
  gate), pathology-stratified sampling, and four evaluation tiers mapped
  to existing infrastructure. Inventory verified: 8 of 10 EvidenceBench
  scenarios already existed as tests; the two gaps shipped
  (tests/test_evidencebench.py, `sj_canary` marker): machine-format
  negotiation baselines (JSON/JSONL/SARIF claimed structurally, JUnit XML
  bounded+deterministic fallthrough) and stdout/stderr descriptor-graph
  classification — whose first probe caught and fixed a real defect:
  `cmd 2>&1 > file` was classified proven-small although POSIX sends
  stderr to the console (hook `_REDIR_ALL_RE` now order-aware).
- **`ctx replay`** (ROADMAP M-F, session-history learning loop): replay
  recorded Claude Code transcripts through the real steering + digest
  code, open-loop and workspace-free — interception verdicts, wire
  residency recorded-vs-simulated, evidence sufficiency (downstream-used
  facts scored inline vs one-hop), and `--gaps` (the empirical coverage
  priority list mined from real sessions). Read-only by construction;
  read results counted under the read path, never shape-digested.
  Measured: the naive dev session replays at 46% residency saved; spec3
  harnessed archives replay at zero delta with 71/71 and 21/21
  downstream-used facts inline (figures regenerated after review fixes:
  already-harnessed digests are fact-scored — they ARE the regression
  surface — and read-path results are excluded). Pathway mining receipts:
  evals/pathways-spec3-2026-07-19.md (70% of commands are pytest; 15
  starvations, zero retrieval-verb adoption — command-channel
  continuations filed as the fix).

## [0.22.0] - 2026-07-19

The Evidence Delivery Controller wave (docs/EDC.md, all 24 sections
specified and adversarially reviewed before build — seven defects died on
paper). Built by seven parallel engineers in two increments; 612 tests.

- **Evidence core**: typed EvidenceGraph/Item/Ref with volatile quarantine
  and coverage attestation (ctx.evidence); TOML Evidence Contracts with
  loss severities and floor<=ceiling load validation (ctx.contracts);
  selection-seam validation — coverage computed over typed facts, never
  re-parsed text.
- **pytest/v2 extract/render split** (the layering law made real):
  extraction emits attested graphs (failure class + one-line summary per
  census row now DEFAULT — hierarchy levels 3-4); rendering through
  contracts: FAIL_CENSUS, DENSE (grouped under extracted keys only),
  FLOOD (histograms + first-N census + complete census minted as a
  derived blob: artifact); degradation cascade never truncates identities
  outside declared FLOOD; pass path byte-identical pytest/v1.
- **Delivery Policy Resolver** (ctx.resolver): the single choke point
  replacing seven hand-rolled budget sites; DeliveryPlan with plan_id and
  closed reason vocabulary; floor applied after multipliers; reader
  capability with latching and confidence floor; plan receipts to
  telemetry. Safety invariant test: guard decisions byte-identical under
  every adaptive state.
- **Controller state, shadow-first** (EDC 5-7+6b): source generations
  with untracked-content hashing (ledger-dir excluded, capped,
  deterministic); per-family signature tables closing the scope-flag
  defect; narrowing relation + positives; v2 intervention/outcome ledger
  with deterministic ids, hypothesis windows, censored expiry; shadow
  circuit machine (episode semantics + hysteresis); graduated-steering
  shadow ledger. Replay gates vs archived transcripts ALL PASS: the r1
  8x slicer loop collapses to one episode/one transition; edit cadence
  scores as verification; 7 narrowing positives.
- **Seeded referee + scorecard v2**: spec3 --repeats/--gates with median
  aggregation and frozen-constants checksum; per-family behavioral
  blocks, coverage tables, episode narratives, formula-labeled
  counterfactuals; censored events excluded from denominators.
- **Perf with receipts** (rejected optimizations documented): resolve_id
  ~500x (index-seekable range scan), line-index repeat access ~3600x
  (in-process cache; the mmap "win" was this confound), gc 3.7x
  (batched); retrieval.py modularized into ctx/_retrieval behind a
  byte-compatible facade; MCP schema drift fixed (call-graph ops
  declared, diff wired) + bounded workspace cache.

## [0.21.0] - 2026-07-18

The reflex wave: closed-loop conditionality (docs/REFLEX.md), built
against the spec3 receipt where every conditional fired to spec on the
flood axis while the failure lived on the uninstrumented information
axis. Every intervention is now a hypothesis about the model's next
action; the system scores the hypothesis per event and adapts on the axis
the evidence names.

- **`pytest/v1` failing-test census** (debt 74db82e027): one line per
  failing test — node id, output coordinates, traceback span — rendered
  above and outliving the inline first-failure detail under budget
  pressure; overflow declared with a continuation span. Dense mode adds
  one evidence line per test. Bare `-q` summaries, `--tb=line/no`, and
  pipe-truncated output all parse (the spec3 "summary line not found"
  breakage fixed); all-pass runs byte-identical to before.
- **Reflex arc v1** (`ctx.reflex`, hook + cli wiring): slicer-normalized
  command signatures (`pytest -v`, `… | head -100`, `… --tb=short | tail`
  → one signature); starvation detector — a signature re-issued after its
  digest-with-omissions appends an outcome event and latches densify for
  the session; landing detector on `ctx get`/`search` of known handles.
  Reflexes act through rendering only (`densified: re-run detected` header
  on the printed digest; dense flag never in digest meta — content
  identity stays a pure function of bytes). All state fail-open,
  replay-deterministic from the command sequence. Outcome ledger:
  `.ctx-session-reads/reflex-outcomes.jsonl` (frozen schema).
- **Behavioral-anomalies scorecard**: `ctx stats --session` renders
  starvation/landing/densify counts per signature when present — the
  single-session instrument that would have caught spec3 without a
  benchmark. Summary line flags `⚠ N starvation/M landings`.
- **Slow-loop epoch schema**: `ctx policy compile` aggregates reflex
  outcomes into `[digest_density]` — signatures with ≥2 starvations and
  landings < starvations start dense in future epochs; address-following
  readers keep lean digests. Additive to ctx.policy/v1 (hook parser
  verified tolerant); consumption deliberately deferred.

## [0.20.0] - 2026-07-18

The measurement-driven wave: three mechanisms built in parallel by
independent engineers against the receipts of the eval-collapse
measurements (evals/eval-collapse-2026-07-18.md) and the conditionality
audit (docs/LADDERS.md), then assembled with the audit's consistency fixes.

- **Head/tail evidence windows** (`digest/text.py`): large text/v1 digests
  now show the first `digest_head_lines` AND last `digest_tail_lines`
  lines (both configurable via `[budgets]` in ctx.toml, default 5/5), each
  with real coordinates; the omitted middle carries a deterministic region
  span plus a `ctx get --lines` continuation. Motivated by a measured
  failure: CLIs put conclusions at the END of output, and the S-C flood
  scenario's own SUMMARY line was being omitted. Budget fitting shrinks
  tail first, then head; small-output and error-signal paths byte-identical
  to before.
- **Long-runner backgrounding** (`jobs.py`, `run --bg`/`--bg-after T`,
  `job`, `jobs`): every `--bg*` run starts under a detached supervisor
  spooling to the store; finish within T → the normal digest, byte-for-byte
  identical to a foreground run including the same `run:` id. Outlive T →
  the transcript gets `job:<id>` immediately; `ctx job <id>` shows a
  bounded live tail (never a flood), `--wait` blocks then digests,
  `--kill` finalizes what spooled. Finalized jobs are ordinary `run:`
  artifacts — search/get address them identically; job ids, pids, and
  timestamps never enter content identity. Six launch/kill/finalize races
  identified and closed (single-writer meta, idempotent finalization,
  orphan adoption).
- **Adoption steering** (hook + skill, shipped mid-wave as its own commit):
  eval-opportunity detection (python heredoc/-c) appends the collapse
  teaching to remediations at every friction point and ledgers each
  opportunity fail-open (`.ctx-session-reads/eval-adoption.jsonl`) — the
  adoption ratio's denominator. Doctrine scoping fix: terseness governs
  scripts and narration, never the final deliverable.
- **Conditionality audit applied** (docs/LADDERS.md): seq emissions now
  respect the engagement filter like run/eval (edge 1); timeouts and
  signal deaths get the failure budget in `run` (edge 4, parity with
  eval); seq marks signal-death steps as failures (S6 finding). Remaining
  audit items (pressure-aware budgets via a single resolve_budget choke
  point, hint follow-through telemetry, MCP schema drift) are the next
  wave's candidates, ranked in the doc.
- Skill: verb index + rule 15 (never idle on a long runner) + long-runners
  reference section. Prefix manifest regenerated; PREFIX_VERSION unchanged
  (invocation-tier assets only — no cache impact).

## [0.19.0] - 2026-07-18

Programmable capture: the Maki absorption. Maki (maki.sh) demonstrated the
strongest form of tool-chain collapse — the model writes one script that
chains N operations, and intermediates never enter the transcript (their
demo: 1300× context reduction). `ctx seq` already performed this collapse
for *declared* trees; this wave generalizes it to *computed* control flow
(branch on a result, loop over files, aggregate before emitting) while
keeping what a raw interpreter sandbox drops: provenance. Maki's script and
its intermediates vanish into the chat log with no address; here every
piece keeps one.

- **`ctx py`** (`ctx.pyeval`): a Python script runs under birth-gate
  capture and only its bounded digest returns. The script is stored first
  as a content-addressed blob, cited in the digest header
  (`script blob:<id>`) and in the final manifest (`eval.script`) —
  reproduce with `ctx get blob:<id> | python3 -I -`. Streams are the usual
  span-addressable blobs; the existing profile registry digests the output
  (flood → bounded digest with continuation coordinates; small result →
  complete inline). Failure asymmetry applies: a failing script's
  traceback rides on the failure budget, and frames are deterministic and
  path-free (`File "<stdin>"` — the script feeds stdin, never a temp
  file). `python -I` isolated mode blocks cwd/PYTHONPATH injection.
  Sub-steps that deserve their own handles call `ctx run` from inside the
  script. Trust envelope identical to `ctx run` (bounded capture, not OS
  isolation — that remains the broker's job, Phase 3). Deterministic:
  identical script + identical worktree → byte-identical digest.
- **Capture runner**: `run_capture` gains `stdin_bytes` (spooled to disk
  and fed as the child's stdin — never a pipe, so no deadlock and no size
  limit) and `record_argv` (normalized model-visible argv, so the
  host-specific interpreter path never appears in manifests or digests).
- **Telemetry attribution**: `render_run_digest` takes an `op` name so
  `ctx gain` reports eval under its own by-verb row; `op` never
  participates in digest bytes or content identity.
- Skill body rule 14 + verb index teach the seq/eval split (declared →
  `seq`, computed → `eval`); prefix manifest regenerated — the skill body
  is invocation-tier, so PREFIX_VERSION stays 3 and there is **no cache
  impact**.
- **Eval set + first measurements** (`evals/evalset_collapse.py`,
  `evals/ab_eval_live.py`, results in `evals/eval-collapse-2026-07-18.md`,
  smoke-guarded by `tests/test_evalset_collapse.py`): mechanical arms on
  real fixtures (fan-out aggregate 146 tok vs 96k naive with the
  best-play baseline provably unable to finish; bash-pipeline control
  showing `run --shell` already covers stream-shaped chains; flood/needle
  provenance net; 299-tok wrong-script recovery vs 192k re-pay) plus a
  live mechanism-isolated A/B (haiku, n=2) and a wrapped condition. Live
  findings recorded honestly: the one-script discipline wins (−15–63%
  cost, fewer turns, −79% cache churn at best) but the verb itself went
  unadopted (0/3 sessions) and the terse doctrine leaked into final
  deliverables — both filed in the debt ledger with coordinates.

## [0.18.0] - 2026-07-18

The universal emission gate: one output-side gate for every faucet. Prior
waves plugged faucets one tool at a time (Bash wrapped, Read/Grep/Glob
input-bounded) — a per-tool if-ladder that never terminates. This wave
replaces it with a single PostToolUse gate that dispatches on output *shape*,
not tool name: a new tool needs no new code. Motivated by measurement — a
routine `mcp__github__list_commits(perPage=100)` returns ~79 KB / ~19.8k
tokens and is re-sent every turn; its `json/v1` digest is ~0.4–1.4 KB
(≈57–190×), and the full payload stays retrievable.

- **Universal PostToolUse gate** (`ctx.hook._emission_gate`, claude-code):
  any tool result over `budgets.max_tool_output_bytes` (default 16384) is
  replaced — via the documented `hookSpecificOutput.updatedToolOutput` — with
  a bounded deterministic digest carrying a working `ctx get run:<short>`
  ref. Under budget → byte-identical no-op. The raw bytes are persisted
  losslessly first (lossy-in-window, lossless-on-disk); nothing the model
  needed is ever destroyed, only relocated to an addressable artifact.
- **Shape-dispatched, name-agnostic**: the gate synthesizes `argv=[tool_name]`
  and reuses the existing digest registry (`digest.digest_output`), so MCP
  JSON lands on `json/v1`, grep-shaped output on `search/v1`, prose on
  `text/v1` — no per-tool branches. Idempotent (never re-digests its own
  output or `ctx`'s), fail-open (any error → pass-through), deterministic
  (content-addressed id is a pure function of bytes + tool name).
- **`json/v1` head-N record inlining**: a shape line alone forced a re-fetch;
  the digest now inlines the first records' scalar fields + a json-pointer
  span to the rest (mirrors `search/v1`'s top-matches+span). Byte-stable.
- **`search/v1`** now recognizes a synthesized `argv=[tool_name]` (native
  `Grep`, mcp `*search_code` / `*grep*`) so those faucets reach it through
  the gate; narrow suffix/exact match preserves the log-line theft guard.
- **Matchers broadened** to every emitting faucet — Claude Code PostToolUse
  `Bash|Read|Grep|Glob|WebFetch|WebSearch|Task|mcp__.*` (Edit/Write/Todo
  excluded as tiny), Antigravity nudge-path likewise. Antigravity stays
  nudge-only (output-replacement contract unverified upstream). Matcher
  strings are host settings, not prefix assets → no `PREFIX_VERSION` bump.
- Removed the now-unwired `_post_hook_exe` native-shim selector: the gate
  needs the Store/digest layer, so PostToolUse runs in Python. A shim that
  measures bytes and re-execs only over budget is a possible follow-up.

## [0.17.0] - 2026-07-18

The native-search wave: close the model-ignoring gap. Measurement showed
the model navigates with the *native* `Grep`/`Glob` tools — not shell
`grep` — so our `Bash|Read` matcher never saw the flood, and the
navigation governor never fired. This wave intercepts the tools the model
actually reaches for.

- Matcher extended to `Bash|Read|Grep|Glob` (Claude Code) and
  `…|grep_search|glob_search|codebase_search` (Antigravity). The tools the
  model uses to navigate are now in scope, not just shell commands.
- Native content-mode `Grep` with no `head_limit` gets one injected
  transparently via `updatedInput` (`head_limit: 60`) — the tool still
  runs, the model adopts nothing, and an unbounded flood becomes a bounded
  slice with a pointer to the structured digest. `files_with_matches` /
  `count` / already-bounded greps pass through raw. Under strict
  `steering = "deny"` the same case is redirected to `ctx run -- grep`
  instead (never silently rewritten).
- `search/v1` digest profile: a wrapped `grep`/`rg` (via `ctx run`) is now
  rendered as *search results* — exact match count, per-file histogram,
  top hits with coordinates, and a span to the full set — instead of the
  generic text profile's byte counts. Sibling of `lint/v1`; the two share
  the `file:line:content` shape, so `search/v1` is argv-anchored to actual
  `grep`/`rg`/`ack`/`ag` invocations (a content-ratio trigger was tried and
  dropped — it stole log and lint lines) and ordered *after* `lint/v1` so
  diagnostics claim their own output first.
- No prefix asset changed (matcher strings are host-settings, not
  resident prompts), so no `PREFIX_VERSION` bump: zero cold-cache cost.

## [0.16.0] - 2026-07-18

The call-graph wave: edges, done in-doctrine. We had nodes (`def`/`refs`);
this adds the edges that turn a recursive grep-and-read trace into one
query — the one capability that makes tokensave enviable, built the
straitjacket way (pure stdlib `ast`, zero new deps, deterministic,
worktree-hash cached, no daemon, span-backed, addressable).

- `ctx callers <Symbol>` — direct callers, each with file:line.
- `ctx callees <Symbol>` — in-repo functions it calls.
- `ctx impact <Symbol> [--depth N]` — transitive callers (blast radius),
  grouped by hop distance; bounded recursion (≤6). "What breaks if I change
  this?" in one call. On our own repo, `ctx impact register_span` returns
  the full 179-node reachable set in ~0.8s (cached thereafter).
- Name-resolved edges (a call to `foo` binds to any in-repo `def foo`):
  approximate but disclosed like the ctags map engine; ambiguous names
  report every candidate, never hidden (SPEC §8). Python-only for now;
  tree-sitter breadth deferred to an optional `[polyglot]` extra pending a
  measured win.
- Ships CLI-first + skill-taught (bump-free). The MCP `op` enum is a prefix
  asset, so exposing the verbs there is a deliberate future PREFIX_VERSION
  decision, not paid on spec (same discipline as the v0.9.0 priced outline).

## [0.15.0] - 2026-07-18

The cross-validation wave: two dual-use benchmark cells (S5 library-hunt,
S6 bug-bash) whose output is repo work — held-out by construction, novel
regimes, findings adversarially re-verified by hand before harvest
(evals/cross-validation-2026-07-18.md).

- **6 real defects found and fixed** (of 15 S6 claims; verification
  refuted 1 and deferred 8 to `ctx debt`). All regression-tested in
  tests/test_bugbash_s6.py:
  - compound-command bypass: `allow_commands=["echo"]` let
    `echo hi && rm -rf x` through — prefix allows now gated on `not
    has_meta`.
  - `tail -n +N` / `head -n -N` (whole-file reads) were classified bounded
    — sign-prefixed counts now route to the unbounded path.
  - mid-path directory-symlink escape survived `confine` when the full
    path already existed — now checks each symlink's immediate (one-hop,
    lexical) target.
  - `window.json` was clobbered to `window_pct:0` by any usage-less
    response, silently disengaging the window-pressure throttle — the
    write is now skipped when a response carries no usage.
  - `create_checkpoint` crashed (`IndexError`) on a blank evidence line.
  - a string `patterns` typo in ctx.toml silently disabled ALL secret
    redaction (chars iterated as patterns) — now isinstance-guarded to
    the full default set. (Two of these — redaction, window throttle —
    are security/safety bugs that survived 14 versions + a hand audit.)
- **Library adoptions** from the doctrine-faithful S5 audit: `_mask_token`'s
  hand-rolled bounded dict → `functools.lru_cache`; the containment check →
  `Path.is_relative_to`. Three larger candidates deferred to `ctx debt`.
- **Metrology fix**: cache-read invalidations are judged within
  reconstructed transcript threads, not a single global max — parallel
  tool-call models no longer produce false invalidations (declared
  metrology debt resolved).
- **Emission governor validated in the wild**: a 208k-output bug-hunt
  session crossed all 10 pressure tiers, one nudge each, correct dedup —
  the first real-load exercise of the mechanism.

## [0.14.0] - 2026-07-18

The cleanup wave: audit with receipts, debt paid down, and Rust exactly
where measurement says it makes sense.

- **Audit results:** lint debt was 4 findings (fixed, ruff clean); type
  debt 43 mypy findings → 24 (real fixes in proxy/hook/codeverbs; the
  runtime-safe residual is declared in `ctx debt` with coordinates).
  Hand-rolled-vs-library review: the stdlib-first doctrine holds — every
  remaining hand-rolled piece is deliberate, documented, and has an
  opportunistic accelerator path (rg, ctags, orjson, jedi, grimp).
- **Real bug found by the audit:** the no-`--settings` fallback path
  merged only PreToolUse hooks, silently dropping the emission governor —
  fixed to merge every stage.
- **Rust where it makes sense (`native/ctx-hook-native`):** CPython's
  startup floor is a measured ~29 ms and PostToolUse fires on every
  Bash/Read/Edit/Write (~80 spawns/session ≈ 2.7 s). The Rust shim does
  identical work in ~3 ms (12×), is selected opportunistically
  (CTX_NATIVE_HOOK / PATH), and is parity-tested byte-for-byte against
  the canonical Python — including shared flock'd tier state and both
  host dialects. A full Rust rewrite remains declined by measurement:
  hook time is ~1% of session wall-clock.
- Price tables deduplicated (matrix_report now imports ctx.scorecard's).
- **README overhauled:** quickstart, the four-gate model, current verb
  table (seq/gain/debt/outlines), the five-system stack comparison with
  receipts, and the regime scoreboard.

## [0.13.0] - 2026-07-18

The Tura wave: round economy. Wire replay over five real sessions showed
32% of tool-bearing rounds were mechanical bash-after-bash chains (70% on
lint-fix, 65% on creation) — each ~1.5-2s ttfb plus a suffix cache write.

- `ctx seq`: declared command trees — N steps, one round, `&&` semantics,
  every step a full birth-gate capture addressable as `run:<id>`; failing
  step's digest rides in full, green trees stay terse. The runtime-owner
  advantage (Tura's macro execution) taken at harness level, losslessly.
- Scorecard: `rounds` is now the headline metric; `rescue_recovery`
  (first rescued round, rounds after, blocks elided) adopted from Tura's
  best measurement.
- **Backward planning adopted into the discipline prompt after a held-out
  A/B win on every axis (haiku, fresh task): -17% cost, -16% turns, -14%
  time, -18% output, 9 tests vs 7. PREFIX_VERSION 3 — one cold cache
  write per model, disclosed.** Skill rule 14 teaches the same plus seq.
- Benchmark manifest (`evals/bench-manifest.json` + test): task
  definitions frozen behind hashes; held-out rule recorded — a mechanism
  tuned against a task records its win only on an unseen variant.
- Declared in `ctx debt`: state-projection context (needs a runtime
  channel hosts do not expose) and an invalidation-metric investigation
  (first nonzero readings look like parallel-request interleaving, not
  real prefix regressions).

## [0.12.0] - 2026-07-18

The open-threads wave: both remaining designed-but-unbuilt items, each
gated by an isolated live experiment (both on haiku, one variable per test).

- **Solution ladder adopted into the wrap discipline prompt** after a
  measured A/B win on a creation task: -28% turns, -33% time, -17% cost,
  -28% output tokens, 9% less product code with MORE test code (effort
  floor held), quality green. **This is a prefix-resident change:
  PREFIX_VERSION 2 — every user pays one cold cache write per model on
  first post-upgrade session.** The same ladder is skill rule 13, paired
  with debt declaration.
- **Emission governor validated live** for the first time: fired exactly
  once at the 20k tier on a verbose doc-gen session, correct dedup, zero
  quality damage (non-inferior on every axis; efficiency effect size needs
  longer sessions and stays under scorecard watch).
- **`ctx debt`**: declared-omission ledger for engineering decisions
  (append-only committed JSONL, content-derived idempotent ids,
  add/list/resolve) — SPEC §8's no-silent-omission rule applied to scope.
- **Deliverable-level scorecard metrics**: LOC delta, files touched, and
  untracked-file line counts from git, in the summary line and history —
  over-engineering and effort-thinning are now measured regressions.
- **Skill shipped for real progressive disclosure**: body now advertises
  its reference tier (`references/verbs.md` — full verb/flag detail — plus
  routing-policy and repository-addressing pointers), carries a compact
  verb index covering everything since v0.2, and the prefix manifest
  splits the skill into frontmatter (prefix-resident, cache-relevant) vs
  body (invocation-loaded, tracked but bump-free) so future body
  improvements are not mispriced as cache invalidations.

## [0.11.0] - 2026-07-18

The rtk-inspired wave, hypotheses revised by real-corpus measurement before
building (evals/rtk-corpus-2026-07-18.md — two reversals: diagnostics
needed structure not compression; small outputs were being inflated by our
own scaffold).

- lint/v1 digest profile: eslint/ruff(rustc-style)/tsc/cargo/go/mypy
  diagnostics rendered as exact censuses (by severity, rule, file) with a
  span-backed first-diagnostic region — decision-grade structure at ~2x
  the blind text digest's budget.
- Scaffold-slim inline emission: small complete outputs emit command +
  exit + unindented content (~20 token overhead, was 100-400; pip digests
  were literally 2x the size of the output they contained).
- Failure-asymmetric budgets: `[budgets] failure_budget_factor` (default
  2.0) — failing runs get twice the emission budget; success is
  boilerplate, failure is evidence.
- `ctx gain`: cumulative containment savings by verb from telemetry, with
  token and dollar framing.

## [0.10.0] - 2026-07-18

Lossless mid-session rescue (docs/LOSSLESS-RESCUE.md) — the rewriting
proxy's last structural edge, taken without its costs. Opt-in Tier-1:
`ctx wrap claude --rescue-pct 70` (or `ctx proxy --rescue-pct`); the
default proxy remains the byte-exact Tier-0 observer.

- Epoch-latched elision: at a window-pressure crossing, ONE deterministic
  set freezes (tool_results older than the 6 most recent, >1 KiB); every
  subsequent request rewrites to a byte-identical prefix, so the cache is
  re-bought once at the smaller size and stays stable. Simulated with
  measured prices and real S4 wire shapes: ~18× less cache overhead than
  per-request rewriting, 18 turns of lossless runway per 27k elided.
- Nothing destroyed: elided bytes persist verbatim to
  `<state>/elided/<sha256>.txt` before the stub exists; stubs carry hash,
  size, and retrieval path; `rescued: N` disclosed on every wire record;
  startup banner marks the mode non-byte-exact. Fail-open on any parse
  problem. Property-tested: determinism, grown-transcript prefix
  stability, epoch latching across restarts.

## [0.9.0] - 2026-07-18

The priced-context wave (thesis: docs/PRICED-CONTEXT.md — metadata as
economic signposting; every mechanism survived a measured cheap test, and
the rejects are recorded there too).

- **Price tags in guard steering (M1).** Oversized-read deny/rewrite
  reasons now carry the cost in the agent's native currency —
  "~30k tok ≈ 15% of window" — computed from the stat the hook already
  performs and the proxy's window ground truth when present (measured
  cost: 0.003 ms). Coarse buckets by design: precision only needs to
  cross decision thresholds (`textutil.fmt_tokens_coarse`).
- **Priced symbol outlines (M2).** `ctx stats repo:<file>.py` returns the
  menu instead of an aggregate: every top-level symbol and method with
  line range, ~token price, and a resolvable span handle (snapshot-backed,
  deterministic). Measured 12.8–54.5× cheaper than the file it describes
  across src/ctx. The guard's oversized-read remediation names this verb —
  degrading a read is now structured-lossy, not truncated-lossy.
- **Priced map survivors (M3).** `ctx map` entries carry "~⟨tok⟩ tok · ⟨n⟩d"
  for ranked survivors only (flat inventories were measured and rejected:
  5× waste that scales with repo size). Map cache format bumped to
  ctx.map/v3.
- Deliberately NOT changed: the MCP tool description — advertising the new
  verb there would cold-invalidate every user's prompt cache; the prefix
  manifest holds at version 1 and the outline is discoverable through
  mid-stream steering instead. (The prefix-stability contract shaping its
  first real decision.)
- Benchmark harness: fixture agents can no longer hijack the host's
  editable install (`PIP_REQUIRE_VIRTUALENV=1` in matrix runner env — an
  S4 overhaul agent actually did this).

## [0.8.0] - 2026-07-18

The measurement-loop wave: six mechanisms that convert benchmark
postmortems into runtime feedback, each grounded in a measured failure
from evals/matrix-2026-07-18.md.

- **Prefix-stability contract (A).** Every injected prefix byte (wrap
  discipline prompt, explorer agent, MCP tool description, skill) is
  locked behind `src/ctx/prefix-manifest.json` + `PREFIX_VERSION`; the
  golden-hash test fails on unacknowledged change, because a 9-token edit
  measurably cost one full cold cache rewrite per model (~56k tokens).
- **Session scorecard (D) + effort mix (F).** `wire.jsonl` now records the
  request model and a tool_use census (names only); `ctx.scorecard`
  computes token classes, cold-prefix vs true invalidations vs suffix
  growth, ttfb/generation split, per-model usage, and edit-share.
  `ctx wrap` prints a one-line scorecard at session end and appends
  history to `.ctx-session-reads/scorecards.jsonl`; `ctx stats --session`
  renders the full card.
- **Graduated engagement (C).** Sessions start passive under
  `[engagement] mode = "auto"`: digests carry no "next:" affordances until
  a measured signal graduates the session (hook call count, window
  pressure, or a digest that actually truncated). Lean models (haiku by
  default) keep a single suggestion even when active — measured: haiku
  over-executes affordances as work items. Filtering happens at the
  emission boundary only; stored digests remain byte-identical pure
  functions (SPEC §8).
- **Emission governor (B).** New `ctx hook <host> post-tool-use` stage —
  the symmetric partner of the read-budget governor. When proxy-measured
  cumulative output crosses a 20k-token tier AND the per-request average
  is verbose, it injects one terse-narration nudge (Claude Code
  `additionalContext`; Antigravity decision dialect), exactly once per
  tier. Registered by `ctx wrap` and the plugin hooks template.
- **Anticipatory inlining (E).** The pytest digest inlines the first
  failure region (budget-gated, separator-bounded, deterministic) so the
  most common follow-up costs zero retrieval hops — each avoided hop is
  ~2s of ttfb plus a suffix cache write.

No injected prefix text changed in this release: the prefix manifest holds
at version 1, so v0.8.0 causes no cache cold-write.

## [0.7.1] - 2026-07-18

Benchmark-diagnosis fixes, all three grounded in measured evidence rather
than suspicion. The proxy now passes `Accept-Encoding` through untouched and
decompresses only the observer's private copy (`_Decoder`, zlib
auto-detect; unknown encodings fail open to no-usage) — the earlier
forced-identity workaround is gone. The proxy keeps a small pool of warm
upstream connections (TLS handshake amortization for remote upstreams;
stale pooled connections retry once on a fresh socket) and stamps every
`wire.jsonl` record with `ms: {connect, ttfb, total}` and `reused_conn`, so
per-exchange latency attribution is now ground truth instead of guesswork.
`ctx wrap claude` injects an emission-discipline system prompt in print
mode (the v0.7 rematch showed the entire wall-clock gap was output-token
volume: 69k vs 42k tokens ≈ the whole duration delta at ~80 tok/s); opt out
with `CTX_WRAP_NO_DISCIPLINE=1` or by supplying your own
`--append-system-prompt`. The profiled digest hot path
(`logprof._mask_token`: 180k per-character digit scans over 20k lines) now
uses a compiled digit regex plus a bounded token-mask memo — same masks,
~6× faster (0.82s → 0.14s on the 20k-line profile fixture).

## [0.7.0] - 2026-07-18

Tier-0 wire observer shipped: `ctx proxy` is a localhost-only pass-through
proxy for Anthropic-API traffic (byte-exact relay, SSE unbuffered) with a
fail-open observation tap writing `window.json` (provider-reported
input/cache/output usage, window fullness) and `wire.jsonl` (per-exchange
block census and tool_result sizes — no bodies, no auth headers);
`ctx wrap claude --proxy` supervises it per-session and injects
`ANTHROPIC_BASE_URL` into the child env only, failing open to an unproxied
session. Validated against the live production API. In progress: adaptive
guard, symbol-addressed code verbs (`ctx def`/`refs`/`diag`, jedi-backed
`[code]` extra with ast fallback), and learned policy epochs
(telemetry → committed policy).

## [0.6.0] - 2026-07-17

The roadmap's mechanism wave (M-A, M-C, M-D, Gate 3): the `ctx-explorer`
quarantine agent gives sub-agent exploration provenance — evidence via ctx
verbs, cite-don't-quote, mandatory checkpoint-shaped reports where a claim
without a handle is labeled a hypothesis; the cumulative session read-budget
governor closes the death-by-a-thousand-small-reads hole (graduated pressure
past `session_read_budget_bytes`, byte-identical behavior below it);
`ctx map` produces a deterministic budget-fitted codebase map
(reference-graph ranking, evidence weighting from recent captured runs,
worktree-hash caching, `engine grimp+networkx` when the optional `[map]`
extra imports, builtin otherwise); `ctx diff run:A run:B` emits run-to-run
regression digests (exit/stream/failure-set/template deltas with minted
spans). Library swaps landed with the fallback doctrine intact: flock'd
read ledger, opportunistic orjson (`[fast]` extra), drain3 evaluated and
declined. Measured (evals/overhaul-3arm-2026-07-17.md, v0.6 rematch): on
the full repo-overhaul benchmark the harnessed arm was **40% cheaper than
naive ($2.21 vs $3.70) and faster (6.1 vs 7.2 min) at quality parity**,
reversing round 1's cost sign — the ungoverned-fork externality is gone.
168 tests.

## [0.5.0] - 2026-07-17

Deterministic zoom spans (SPEC 6.4): digests attach content-derived span
tokens (`sha256(blob|kind|params)[:10]`) exactly at every omission point;
resolving a span is structurally bounded — small regions return exact
lines, large regions return a zoom sub-digest minting further sub-spans —
so retrieval can never re-flood the transcript. PR #1 review hardening:
`ws:<alias>` routing via committed `[aliases]`, lease-aware gc with
time-bounded retention, single-file `repo:<file>` selectors. The honest
measurement pass recorded the N=5 matched-warm-cache A/B (**cost parity
within noise, ~13% overhead, 5/5 correct both arms, zero denials**) and the
Headroom 0.32.0 needle-drop head-to-head: on a quiet structural needle
(no error keywords in 20,001 lines) **Headroom silently dropped it
(347,595 → 68 tokens, no trace); logtemplate/v1 preserved it verbatim with
its coordinate** — 100% vs 0% needle-drop rate. Roadmap and the four-gate
unified architecture were written down; the three-arm overhaul benchmark
(naive vs straitjacket vs Headroom) recorded no quality degradation from
context mediation in any arm. 131 tests.

## [0.4.0] - 2026-07-17

The transparent-steering wave: complete substitution steering rewrites
flooding commands instead of denying them, in both host dialects (Claude
Code `updatedInput`, Antigravity allow+updatedInput) — zero denial
round-trips, `steering = "deny"` reproduces the v0.3 contract
byte-identically. Claude Code support landed end-to-end: the PreToolUse
hook adapter (`ctx hook claude-code pre-tool-use`) and `ctx wrap` for
one-command harnessed sessions (ephemeral `--settings` injection, zero
residue). `logtemplate/v1` added deterministic Drain-style log template
mining (5,000-line log → 0.27% of raw bytes with the single ERROR needle
preserved at its exact coordinate), and the zero-hop inline threshold
widened to the result budget. Measured (evals/ab-claude-code-2026-07-17.md):
the full evidence workflow showed **456 model-visible tokens vs ~222,000
raw — a 487× reduction on first exposure**; the v0.4 rematch beat naive
6 turns/$0.072 vs 9/$0.186 on matched warm caches (later corrected by the
N=5 batch to cost parity within variance). 114+ tests.

## [0.3.0] - 2026-07-17

Library-grade engines, tiered so the hook hot path stays stdlib-only:
`repo:` searches use ripgrep (`rg --json`) when installed — SIMD prefilter,
parallel walk, deterministic ordering enforced, ~3x on the work portion —
with a transparent builtin fallback (`CTX_SEARCH_ENGINE=python` forces it);
`.ctxignore` matching moved to pathspec for true gitignore semantics;
secret redaction expanded from 3 to 16 vendored gitleaks-grade patterns;
manifests validated against the vendored invocation-v1 JSON Schema in tests
and `ctx doctor`; doctor discloses the active search engine and ignore
matcher. 78 tests.

## [0.2.0] - 2026-07-17

Performance and capability wave: search core rewritten to whole-text
matching (**13x on sparse patterns over 500k lines**, end-to-end CLI
271→149 ms), on-disk line-offset indexes so `ctx get --lines` touches only
the requested byte range, zero-subprocess git identity, MCP connection
caching. New capability: zero-hop digests (small complete outputs inline
verbatim), four new deterministic profiles (gotest/v1, jest/v1, build/v1,
gitdiff/v1), hook v2 (wrapper unwrapping, `bash -c` classification,
redirection allowance, repo-configured allow/deny prefixes),
`ctx checkpoint` (pinned content-addressed task epochs), `ctx get --symbol`
via stdlib ast, and the telemetry ledger (raw vs emitted bytes per op,
surfaced in doctor, never in digests). 70 tests.

## [0.1.0] - 2026-07-17

Initial implementation of the CTX harness specification (Phases 1–2):
pure-stdlib runtime with workspace resolution, a content-addressed artifact
store (SQLite WAL catalog outside the repo), birth-time capture runner
emitting `ctx.invocation/v1` manifests, and the four model-facing verbs
(run/search/get/stats) with deterministic ordering, token budgets,
continuation coordinates, and snapshot-on-read evidence. Deterministic
digest profiles (text, json, jsonl, pytest) with ANSI stripping and secret
redaction; the stdlib-only PreToolUse context guard (~40 ms, fail-open,
exactly one JSON decision); a bounded single-tool MCP stdio server; the
Antigravity plugin package with installer, `ctx init`, `ctx doctor`, and
lease-aware gc; vendored normative spec, acceptance suite, ADRs, and wire
schemas under `spec/`. 51 tests.
