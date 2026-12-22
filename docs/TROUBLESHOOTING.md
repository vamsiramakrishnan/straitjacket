<sub><a href="README.md">« straitjacket / docs</a></sub>

# Troubleshooting & FAQ

What to do when something doesn't work. Each entry is **symptom → cause → fix**.
If you're not sure where to start, run `ctx doctor` (add `--antigravity` if you
use that host) — it prints one `✓`/`✗` per check and its failures map onto the
sections below.

## Start here: read `ctx doctor`

```bash
ctx doctor                 # core checks: PATH, store, policy, hook classifier, engines
ctx doctor --antigravity   # also checks the Antigravity plugin files
```

The header reads `OK` or `PROBLEMS FOUND`, and each line is a named check. The
checks and what a `✗` means:

| Check | A `✗` means |
|---|---|
| `ctx on PATH` | `ctx` isn't on `PATH`. The hook uses an absolute path so capture still works, but type-`ctx` commands won't. |
| `store writable` | The artifact store can't be created or written — a permissions, disk, or path problem (see [Store errors](#the-store-wont-write)). |
| `hook classifier` | The guard's self-test failed: a known flood (`pytest -q`) didn't classify as expected. The classifier is misconfigured. |
| `manifest schema` | The latest run manifest failed schema validation — usually schema drift after an upgrade. |
| `search engine` / `ignore matching` | Informational: shows whether `ripgrep` / `pathspec` are present or the pure-Python fallback is in use. Never a hard failure. |
| `plugin …` (with `--antigravity`) | An Antigravity plugin file is missing or invalid — re-run `ctx antigravity install`. |
| `no duplicate installation` | Both the plugin and the standalone skill are installed; remove one. |

## Setup problems

### `ctx: <host> template not found; reinstall ctx-harness`

**Cause:** the packaged host templates (the plugin/hook files `ctx wrap` copies
in) can't be found next to your install. Usually a broken or partial install.
**Fix:** reinstall the package — `pip install -e .` from a clone, or reinstall
the wheel.

### `standalone skill already installed …; remove it first`

**Cause:** you have an older standalone skill at `.agents/skills/ctx-harness`
and are now installing the Antigravity **plugin**, which already contains the
skill. The two must not coexist.
**Fix:** remove `.agents/skills/ctx-harness`, then re-run setup. (`ctx doctor
--antigravity` reports this as the `no duplicate installation` check.)

### Codex or OpenCode: setup stopped with a configuration diff

Setup previews changes before editing existing user configuration. Review the
exact diff, then run `ctx setup --host codex --apply` or
`ctx setup --host opencode --apply` for safe additions. The same plan powers
`ctx setup --host <name> --preview`, repair and removal.

If setup names a conflict, `--apply` still refuses. Reconcile that exact entry
using the proposed diff: for example, decide whether to enable an explicitly
disabled hook or replace a different `ctx-harness` server. Comments and other
integrations are preserved. Invalid syntax and duplicate keys require repair
at the reported location before a structural diff can be generated.

### `ctx doctor`: "ctx launch form"

```text
  ✗ ctx launch form — `python -m ctx` without -P imports a `ctx` package from the workspace: .claude/settings.json (hooks.PreToolUse[0].hooks[0]): `ctx setup --host claude` rewrites it to the -P form
  ✗ ctx launch form — `python -m ctx` without -P imports a `ctx` package from the workspace: .mcp.json (mcpServers.mine): ctx does not manage this entry; set "command": "python3", "args": ["-P", "-m", "ctx", "mcp"]
```

**Cause:** an installed hook, status-line or MCP command starts ctx as
`python -m ctx` without `-P`. Python puts the current directory first on the import
path, so a repository with a top-level `ctx/` package or `ctx.py` would run its own
code as the guard on every tool call. Releases before the fix wrote that form into
host configuration whenever `ctx` was not on `PATH`, and used it for background jobs.
Doctor reads every file a ctx installer writes, plus the hosts' own user-scope
settings, and prints one row per finding. A passing row reads "no installed command
imports ctx from the working directory".

**Fix:** the row says which of two cases it is.

- **"`ctx setup --host <host>` rewrites it to the -P form"**: the command is one ctx
  wrote, in a file ctx manages. Run that setup command. It upgrades ctx-owned commands
  in place and prints the file it changed, for example "updated 1 ctx command(s) in
  .claude/settings.json from the unsafe `python -m ctx` form to `python -P -m ctx`".
  Run `ctx doctor` again.
- **"ctx does not manage this entry; …"** (or setup will not rewrite it, with the
  reason, such as a symlink or a read-only file): setup will not touch it. Apply the
  exact replacement the row prints by hand.

Existing installs should run `ctx setup` once and then `ctx doctor`. Setup refuses to
write through a symlink and names the file.

### Codex: `MCP client for ctx-harness failed to start: No such file or directory`

An older generated fallback put the whole `python -m ctx` invocation in MCP
`command`. Codex launches that field directly, without a shell. Preview the
repair with `ctx setup --host codex --preview`. The corrected entry separates
`command = "/path/to/python"` from `args = ["-P", "-m", "ctx", "mcp", "--bounded-only"]`
(`-P` keeps a `ctx` package in the repository from being imported).
Owned entries are repairable when they still match the recorded value. Legacy
entries without an ownership record need the shown correction reviewed and
integrated before setup proceeds; the old banner does not authorize overwrites.
Restart Codex afterward.

### Codex: `PreToolUse hook returned unsupported permissionDecision:allow`

**Cause:** an older hook emitted an explicit `allow` for ordinary pass-through
calls. Codex reserves that decision for input rewrites that also contain
`updatedInput`. **Fix:** upgrade `ctx-harness` and restart Codex. The current
hook emits `{}` for pass-through and for shell commands (rewrites are withheld on
Codex), and `deny` for blocked calls.

### `--workspace is not a directory: <path>` (exit 2)

**Cause:** the `--workspace` you passed doesn't point at a directory.
**Fix:** pass an existing directory, or omit `--workspace` and let straitjacket
resolve the root (see [Configuration](CONFIGURATION.md#where-configuration-lives)).

## The harness isn't doing anything

This is the most common report, and it almost always has a mundane cause.

### The guard is a complete no-op

**Cause:** `[guard] mode = "advisory"` turns the guard off — PreToolUse allows
everything unconditionally and the PostToolUse output gate replaces nothing.
**Fix:** set `mode = "guarded"` (the default) in `ctx.toml`. `"strict"` is accepted
but behaves exactly as `guarded`; `ctx coverage` says so when a workspace sets it.

Related: a **syntax error in `ctx.toml`** silently reverts settings to their
defaults rather than erroring, so an intended `mode = "advisory"` sitting under a
malformed line behaves as the default. Confirm the file parses. The one setting
that fails the other way is `[intake] mode`: an unreadable `ctx.toml` turns the
prompt gate off.

### A specific command isn't being captured

**Cause:** the guard matches tool names by substring on the lowercased name
(edit / write / command / read / grep / glob / list …). A tool whose name
matches none of these is passed through untouched.
**Fix:** for shell commands this is rarely the issue; if you've renamed or wrap
tools unusually, route the work through `ctx run -- <command>` explicitly.

### Native `Grep`/`Glob` results still flood

**Cause:** a host's built-in `Grep`/`Glob` tools bypass the shell path, so while
the guard can classify them, their *output* isn't captured or digested. **Fix:**
this is exactly why `ctx wrap` removes the native `Grep`/`Glob` tools under the
default `[guard] collapse` setting (which now governs only this) — make sure you set the host up with `ctx wrap` (not a
hand-rolled hook), and prefer `ctx search` / `ctx q` for repository search.

### A large-file Read shows fewer than 240 lines

**Not a bug.** The guard bounds a Read of a file over `max_inline_bytes` to
`max_inline_lines` lines; when those lines are themselves over
`max_tool_output_bytes` (long log lines), the output gate keeps the leading whole
lines that fit and adds a note with the range shown and the `offset` to continue
from. Earlier releases replaced such a Read with a JSON shape digest holding no
line of the file.

### The guard isn't confining paths

**Cause:** path confinement is only enforced once a workspace root resolves. If
the host passes several unrelated workspace paths and none matches, the root is
`None` and confinement is skipped. **Fix:** pass `--workspace <dir>` explicitly,
or run from inside the repo so the root resolves.

## Permission prompts you didn't expect

### "ctx used to run my commands without asking and now Claude Code prompts"

**Cause:** an earlier ctx answered `allow` together with its rewrite of a shell
command, and for commands it passed through. On Claude Code an `allow` together with a
rewritten command overrides your deny and ask rules, and a plain `allow` skips the
default prompt, so installing ctx approved shell commands (and MCP calls) you were
never asked about. ctx no longer does that. By
default (`[guard] steering = "auto"`) a shell command reaches Claude Code exactly as
written and the host asks as it would without ctx; ctx approves only its own commands that read
its store or the workspace (the follow-ups a digest prints), never `ctx run` or a
rewritten command. **Fix, two legitimate remedies:** add your own allow rules on the original
commands (for example `Bash(pytest:*)`) in your Claude Code settings; or set `steering
= "rewrite"` to capture at birth, accepting the caveats: the host's prompts and rules
then concern the `ctx run` wrapper, and a rule from a source ctx cannot read (managed
policy) does not see the original command. A third option, `ctx run -- <command>`
yourself, goes through the same prompts. `ctx doctor` prints a "claude code approval"
row stating the current behaviour.

### "secret-bearing path … requires an explicit permission step"

**Not a bug.** Reading a path that looks secret-bearing (`.env`, `.aws`, `.ssh`,
`*.pem`, `*.key`, `id_rsa`, `credentials`, `secrets`, and credential files by name:
`.netrc`/`_netrc`, `.npmrc`, `.pypirc`, `.git-credentials`, `.docker/config.json`,
`.kube/config`, `.config/gh/hosts.yml`, `.cargo/credentials`, `.gem/credentials`,
`.terraformrc`/`terraform.rc`, `*.tfvars`, in any letter case and with a backup suffix, in
your home or in a project, but not a template copy such as `.npmrc.example`) always
force-asks and is
excluded from automatic capture — even under permissive steering. **Fix:**
confirm the prompt if you really intend it; there's no way to silence this by
config, by design.

### "container escape surface … requires an explicit user-visible permission step"

**Not a bug.** A `docker`/`podman`/`nerdctl` invocation that reaches past the
workspace confinement — `--privileged`, a host namespace (`--pid=host`,
`--network host`, `--ipc/--uts/--userns/--cgroupns=host`), `--device`,
`--cap-add SYS_ADMIN`/`SYS_PTRACE`/`ALL`, the engine socket, or a bind mount
from outside the workspace — always force-asks, through every door
(`> file 2>&1`, chain segments, `ctx run --`). Mounting the workspace itself
(`-v $PWD:/app`, `-v ./data:/data`) or a named volume does not trigger it.
**Fix:** confirm the prompt if you intend it; a mount from a shell variable
other than `$PWD` asks because the guard cannot resolve it — spell the path.

### "path resolves outside the active workspace"

**Cause:** the read resolves to somewhere outside the workspace root. Paths are
resolved as the kernel opens them: the name is joined to the directory it is read from
and every link in it is followed before a `..` climbs, so `link/../f.js`, with `link`
pointing outside, is the `f.js` beside where `link` points, not the workspace's own
`f.js`. **Fix:** confirm the prompt, pass `--workspace` to widen the root, or set
`[workspace] allow_outside_root = true` if this is routine for your setup.

**One rule for every read.** This is a guard for paths that can be seen in the command
text, not a sandbox: it judges what a command visibly names, and a command can still
open files it does not name. The Read tool and the shell readers get the same decision
for the same file. A shell reader is one of `cat`, `tac`, `head`, `tail`, `less`, `more`,
`grep`/`egrep`/`fgrep`/`rg`/`ag`/`ack`, `awk`/`gawk`/`mawk`/`nawk`, `sed`, `strings`,
`xxd`, `od`, `hexdump`, `diff`, `jq`, `yq`, `zcat`, `bzcat`, `xzcat`, `gzip -dc`, `bat`,
`nl`, `fold`, `fmt`, `column`, `paste`, `comm`, `seq`, `sort`, `cut`, `uniq`, `base64`,
`rev`, `expand` and `unexpand`; also `find … -exec`/`-execdir` running one of them
(its starting points are judged as the places read) and `bash`/`sh`/`zsh -c '…'` (the
script is judged part by part). For each path judged, in order: a secret-bearing path
asks, also over every allow rule and in any part of a pipeline or chain (only a secret
beats an allow rule); anything that is not a regular file or a directory (`/dev/zero`,
`/dev/stdin`, a FIFO, a device) asks, except `/dev/null`, unless your rules allow the
command (the capture cap then bounds what it prints); a file inside the workspace once links and `..` are resolved,
named relatively or absolutely, keeps the reader's usual decision (captured, or run as
typed); so does a file in a directory the host handed this session (Claude Code's own
tool-results directory for this session, and the scratchpad the hook payload names when
it is at least three levels deep and neither the workspace, the home directory nor
above either); anything else (`/etc/hosts`, `~/notes.txt`, `/tmp/x.log`, a link that
points out) is asked about on Claude Code and Antigravity and denied on Codex, which
has no ask, unless your own rules allow the whole command: `[guard] allow_commands`, a
Claude Code `Bash(...)` allow rule in `~/.claude/settings.json`,
`.claude/settings.json` or `.claude/settings.local.json`, or an Antigravity allow rule
in the forms Antigravity's rewrite check already honours (the whole line, `*`, a
`regex:` rule, or a prefix of plain words such as `command(cat)`; `command(cat *)` is
not one of them, so it does not withdraw the ask).
It is never captured. A compound command gets the strictest answer over all its parts.

The paths judged: each operand of the reader (its pattern or program operand and option
values skipped); a `-f`/`--file` script or pattern file, grep's `--exclude-from` list
(grep's options read as grep reads them: abbreviations such as `--exclude-f=F`, clusters
such as `-cfF`) and rg's `--ignore-file`; diff's `--exclude-from`/`-X` list and its
`--from-file`/`--to-file`, in every spelling diff takes (`--exclude-f=F`, `-XF`, `--fr F`,
`--to F`; `--context` and `--unified` take a value only as `=NUM`, so the word after
them is a file diff compares); an input redirect (`< f`), whatever the program, since the
shell opens the file: into a reader, or into a group (`{ cat; } < f`), as the reader's
operand; into any other program where ctx can place it, so that a file outside the
workspace or a secret is asked about (`tr -d z < ../outside.txt`, `read x <
../outside.txt` and `while read l; do …; done < ../outside.txt`, which 1.9.0 captured on
Antigravity), while a relative file where the directory is lost (`cd sub && while read
l; do …; done < a.txt`) and a device (`tr -dc a-z < /dev/urandom`) are left unjudged, as
in 1.9.0; and
`$(< f)` anywhere, also in quotes and here-strings; the reader's own literal operands in
`find … -exec <reader> <operands> {} +`; each brace alternative; a glob's matches (a
glob whose literal directory is outside the workspace is outside, whatever it matches;
in the workspace up to 5,000 directory entries are checked, links resolved; past that
bound the rest is not judged, but a secret name, a link out or a device seen before the
bound still counts); literal variables and `for` lists assigned earlier in the same
command (a `for` list may use such variables; a name bound again, by a later `for` or
`select` list, `unset`, `printf -v` with a literal `%s` format, `+=`, or an assignment
among the words of `export`, `declare` and the like or in front of a special builtin,
is judged with each value it may hold, so `f=a.txt; unset f; cat "${f:-../outside.txt}"`
is asked about), the file `BASH_ENV` names (`ENV` for an interactive `sh`) when it
stands in front of a shell or is assigned before a later part runs one (`export
BASH_ENV=../outside.txt; bash -c true`), the reads in the value of an alias used on a
later line,
`${v:-d}`, `${v:=d}`, `${v:+d}` with the
shell's own rules when `v` is literal, and otherwise every literal path inside the
expansion, nested ones too (`${a:-${b:-/etc/x}}`), `$HOME`/`${HOME}`/`~` (the account's home from the system, never a changed
`$HOME`) and `$PWD` (`~+`); relative paths from the directory the shell is in at that
point. Each is joined to the directory it is read from and resolved as the kernel opens
it, links first: `head -n 3 link/../f.js` and `cd link && head -n 3 ~+/../f.js`, with
`link` pointing outside the workspace, read the `f.js` beside where `link` points and are
asked about as outside (before, `link/..` was dropped as text and the workspace's own
`f.js` was judged). A path ctx cannot resolve that way is asked about as outside (as a
secret when its name is one): one that holds a NUL or a lone surrogate (Node passes
U+FFFD in its place, another name), and one that reaches `/proc`, as written or through
a link (`/proc/self/cwd/x`, `/dev/fd/0`, a workspace link to `/proc/self/cwd`), whose
links name the directories of the program that opens them, not ctx's: `env -C .. head
-n 3 /proc/self/cwd/outside.txt` and even `head -n 3 /proc/self/cwd/a.txt` are asked
about (write `head -n 3 a.txt`). A directory in that state, as a `cd` target or a
wrapper's, loses where the program runs.

**Where the shell is.** The hook follows a `cd` to one literal directory that exists,
also behind `NAME=VALUE`, `command` or `--` (`command cd .. && head -n 3 outside.txt`
reads the parent's `outside.txt` and is asked about), with `-P` or `-L`, and as `cd
"$PWD/sub"`. It follows it through `;`, `&&`, `||`, `|` and newlines, and into
subshells, groups, `$(…)`, backticks, process substitutions and the bodies of loops and
`if`. A part after `&&` runs only where that `cd` succeeded. A subshell or a
substitution keeps its `cd` to itself, so `(cd /tmp && ls); cat a.txt` reads the
workspace's `a.txt`, and `(cd .. && cat outside.txt)` is asked about. Quoted text is
text, not shell structure: `cd sub && grep -n "for" a.txt`, `cd sub && awk '{print $1}'
a.txt` and `echo "a & b"; cat a.txt` are followed. `cd -P` goes where the kernel
resolves the name, links first; `cd -L` takes `..` from the name as written when every
name before the `..` is a directory (where one is not, bash goes the kernel's way).
Every other change of directory loses it, until a `cd` to an absolute directory:

- `cd -`, `cd` alone, `cd ~`, `builtin cd`, `pushd`, `popd`, and `chdir` (dash's and
  zsh's other name for `cd`) as the word a part runs (as an argument, `grep -c chdir
  f.js`, it moves nothing);
- a `cd` with another option, to a name made at run time, or with a redirection that may
  fail (`cd sub >&5`);
- a plain `cd` whose `..` comes after a link (`cd sub/lnk/..`): bash goes the kernel's
  way under `set -P` or an inherited `SHELLOPTS`, dash the logical one, so write `cd -L`
  or `cd -P`;
- a `cd` behind `!`, `time` or `||`, in a pipeline, behind an assignment to `CDPATH`,
  `OLDPWD`, `HOME` or `PWD`, or to a name an inherited `CDPATH` may redirect; and, after
  a `cd` that follows `&&`, the end of that `&&` list;
- a part that names `PWD`, `OLDPWD`, `CDPATH`, `HOME` or `BASH_ENV` other than as
  `$NAME` or `${NAME}`, outside quotes or as an argument of a builtin that sets names
  (`unset CDPATH`, `unset "CDPATH"`, `HOME=/tmp npm test`, even `grep -n HOME
  README.md`), for the parts after it (`CDPATH= cd sub`, with nothing after the `=`, is
  followed);
- a group whose `cd` moves the shell, for what comes after the group (`{ cd sub; }; cat
  a.txt`); a loop or `if` that holds a `cd` or one of those names, for the whole line;
- on a line that names `cd`, `chdir`, `pushd`, `popd`, `OLDPWD`, `CDPATH`, `HOME`, `PWD`
  or `BASH_ENV` outside quotes, anything whose structure the hook does not read:
  `$((…))`, `((…))`, a function definition, a background `&`, a `&>` or `&>>`
  redirection, a `{fd}` redirection, a comment, a here-document, `exec`, `set -r`, or
  whitespace the shell does not split on, such as a carriage return; this loses it for
  the whole line (`case` leaves the line unsplit instead, see below). On a line with a
  here-document, a `cd` in quotes counts too (`echo "cd .."; cat a.txt` after a
  here-document is asked about);
- a part whose program is a word made at run time, anywhere on the line;
- `eval`, `source`, `.`, `alias`, `trap`, `enable` and `declare -n`, `mapfile` or
  `readarray` with a `-C` callback (which runs text ctx does not see), and a builtin
  that sets a name ctx cannot read, for the parts after them: `read`, `mapfile` or
  `readarray` whose name is made at run time (`read "$N"`, `read -r x$i`, `read -$o
  x`, `mapfile -t "$N"`), and `export`, `declare`, `printf -v` and the like with a name
  that is not literal (`export C${X}DPATH=/x`, `printf -v "$N" x`). The other words of
  `read` and `mapfile` are not names: a redirection's target, a here-string's word and
  an option's value. So `read -r x < "$f"; cat a.txt` and `read -p "go? " x; cat a.txt`
  are captured, as in 1.9.0, and `read -r "$n" < a.txt; cat a.txt` is asked about
  (write the read last: `cat a.txt; read -r "$n" < a.txt`).

The shell opens a part's own redirections first, so `mapfile -t L < a.txt; echo
"${L[0]}"` reads the workspace's `a.txt` and is captured on Antigravity, as in 1.9.0,
and `source` or `.` of its own here-document (`. /dev/stdin <<EOF`) runs the body, which
ctx judges as the parts after it. The word is found behind redirections in any spelling
the shell takes, on a line the splitter can split, in front of the word or written onto
it (`>/dev/null eval "$X"`, `<& 0 source s.sh`, `{fd}<f . ./s.sh`, `source<f s.sh`, `<
<(echo x) source s.sh`; before, the hook took `0`, `{fd}<f` or `source<f` for the word,
and such a line was captured on Antigravity), and behind `time -p` (`time -p source
s.sh`, which 1.9.0 asked about only on Antigravity and dsh). A here-document delimiter
written as `$'…'` or in backquotes leaves the line unsplit (bash and dash read
`<<$'EOF'` differently): it is asked about on Antigravity and dsh, with no decision on
Claude Code and Codex, as in 1.9.0. A `bash -c` or `sh -c` script that starts behind a
wrapper option or `BASH_ENV` (the script bash runs first), in a restricted shell (`bash
-r`, `rbash`) or in a lost directory starts lost.

Where the directory is lost, every relative path, and one named through `$PWD`, is asked
about (refused on Codex) with the reason that ctx cannot tell whether it is outside the
workspace, even one that would be inside (see the next section for what to write
instead), except the reads listed under "Not judged" below; so is a path named through
`$OLDPWD`, `~-` or an expansion of `PWD` the hook does not compute (`${PWD%/*}`, and any
operator: `${PWD:-..}`), and through `$PWD` in a `bash -c` script once it, or a wrapper
in front of it, has moved. `$PWD` and `~+` are the directory the hook follows only in a
flat list of simple commands where nothing may change `PWD`. Every `$PWD` and `~+` gets
the same question on a line that names `PWD` other than as a plain `$PWD` or `${PWD}`
(`PWD=..`, `export PWD`, even `echo PWD`); that is not a flat list (any `${…}` other
than a plain `${NAME}`, `$((…))`, `[[…]]`, a subshell, a group or a loop: write `head -n
3 a.txt` rather than `for f in a.txt; do head -n 3 "$PWD/$f"; done` or `(cd sub && head
-n 3 "$PWD/a.txt")`); that holds arithmetic (`$[…]`, an array subscript `a[…]`, `let`),
which can assign any name; or that has a part holding `unset`, `export`, `declare`,
`typeset`, `readonly`, `local`, `read`, `printf`, `mapfile`, `readarray`, `getopts` or
`wait` as any word, wherever it stands (`>/dev/null export …`, `command -- export …`,
`time -p export …`), and an option or an argument that is not a literal word (`X=P;
Y=WD; unset "$X$Y"`, `printf -v "$N" ..`, `wait -p "$N"`, `declare -n r`, after which
`r=..` writes the name `r` refers to). `if false; then cd sub; fi; head -n 3
../outside.txt`, ``echo `cd sub`; head -n 3 ../outside.txt``, `cd sub >&5; head -n 3
../outside.txt` (descriptor 5 is not open, so the `cd` fails) and `head -n 3
~+/../outside.txt` read the file beside the workspace and are asked about; before, these
lines were allowed or captured. Such whitespace at either end of the line is read both
ways, because a host may trim it before its shell runs the line: `\vcat ../outside.txt`
is asked about although bash runs `\vcat` (not found).

**Shells ctx cannot read.** A shell's script is judged only where ctx finds it among the
shell's options and can split it into its commands. One behind options it does not read
(`bash -o pipefail -c`, `bash --norc -c`; the reason says the script runs behind shell
options ctx does not read: put the options inside the script, `bash -c 'set -o pipefail;
…'`) or one it cannot split (`bash -ec 'case x in x) cat ../outside.txt;; esac'`;
"cannot be split") puts the whole line to you as written on Antigravity and dsh, with or
without a redirection on it (`2>/dev/null bash -o pipefail -c …`), and leaves it to
Claude Code and Codex. The same goes for such a shell alone in `( )`, `{ }`, a `for`
loop or a here-document body's substitution (`for i in 1; do bash -o pipefail -c …;
done`, `cat <<EOF` with `$(bash -o pipefail -c …)` in the body); its script is not
judged against the safety rules there either. Not yet behind `ctx run --` (still run as
typed), where the shell behind options keeps its earlier decision. 1.9.0 asked about a
shell behind options on Antigravity and dsh, as an unknown output bound, only when it
stood alone with no pipe or redirection (`bash -o pipefail -c 'cat a.txt'`); it
captured it with a pipe (`bash -o pipefail -c 'make | tee log'`) or a redirection
(`bash -o pipefail -c 'pytest -q' 2>&1`), and alone in `( )`, `{ }`, a `for` loop or a
body's substitution. It captured a script it could not split (`bash -ec 'case
…'`). A shell named `$SHELL`, `${SHELL…}`, `$BASH` or `$0` gets what `bash` gets with
the same `-c` script or here-document (`$SHELL -c 'cat .env'` is asked about as a
secret; `$SHELL -c 'rm -rf dist && npm run build'` is asked about on Antigravity and
dsh, where 1.9.0 captured it).

**Redirections and here-documents.** Redirections are taken off before the program is
looked for, wherever they stand and however they are spelled (`<& 0 cat ../outside.txt`,
`{fd}<f cat ../outside.txt`, `cat<f ../outside.txt`, `2>/dev/null bash -c 'cat
../outside.txt'`, and a here-document behind them, `<<EOF bash`, is read as that shell's
script); a quoted `'>'` or `\>` is a word, not a redirect (`head -n 3 '>'
../outside.txt` reads `../outside.txt`). Before, each of these was captured on
Antigravity and got no decision on Claude Code and Codex. A here-document is the script
of a shell that runs it, and the hook finds that shell past assignments, whatever their
values hold (`X=$(echo a b) bash <<EOF`, `X='a b' bash <<EOF`), past redirections and
the wrappers it unwraps (`env bash`, `env -S bash`, `command`, `exec`, `nice -n 5`,
`nohup`, `timeout 5`, `time -p`, `sudo -u root`; a long option that may be an
abbreviation, such as `nice --adj 5`, is read both ways), under quotes (`"bash"`,
`b\ash`), as `rbash`, and as a variable that names a shell (`$SHELL`, `"$SHELL"`,
`${SHELL}`, `${SHELL:-bash}`, `$BASH`, `$0`), and as the shells of `busybox` (`busybox
sh`, `ash`, `bash`, `hush`; a bare `busybox <<EOF` is not a shell: it prints its help).
Two kinds of shell take the body as input and do not run it: a shell given a script
file, when the word is one the shell takes as written and names a regular file, found
from where the command runs without passing through `/dev` or `/proc`; and a `-c`
script of plain words (no `$`, backquote, glob, brace or `~`) that sets no variable and
whose programs only copy, sort or count their input (`cat`, `tee`, `sort`, `wc`, …; not
`jq` or a checksum program). So `bash -c 'cat > out.txt' <<EOF` and `bash s.sh <<EOF`,
with `cat ../outside.txt` as text in the body, are captured (1.9.0 asked about them
everywhere), while a `$(…)` in such a body is still judged. Either has its body judged
as the script after all when a pipe follows it on the line, or when another part of
the line runs a shell, `source`, `.`, `eval`, a wrapper, a runner or a program named by
a path, sets a variable, or names a file the shell writes (`bash -c 'cat' <<EOF | bash`,
`bash -c 'cat > s.sh' <<EOF && bash s.sh`: asked about on every host, as in 1.9.0). Any
other shell has its body judged as 1.9.0 judged it: a `-c` script that runs its input
(`bash -c 'python3 -'`, `bash -c 'sh'`) or makes a path from it (`bash -c 'cat
$(cat)'`), and a script operand that is a glob, a variable, `$'…'` or a link to the
standard input (`bash /dev/stdi? <<EOF`, `bash "$f" <<EOF`). A line 1.9.0 asked about
only because of such a body now gets the decision of its other parts (see "Not judged"
below). `source` or `.` of the
standard input reads the here-document as a script too: `/dev/stdin`, `/dev/fd/0`,
`/proc/self/fd/0`, `/proc/thread-self/fd/0`, `/proc/$$/fd/0`, `/proc/$BASHPID/fd/0`,
`/proc/PID/fd/0` or `/proc/PID/task/TID/fd/0`, also with `//`, `/./` or `fd/../fd` in
the path, and any operand that is not a plain word naming a regular file outside `/dev`
and `/proc` (`. /dev/std[i]n <<EOF`, which 1.9.0 captured); and a shell or `source` given `/dev/fd/N` or `/proc/self/fd/N` reads the
here-document or here-string on descriptor N (`. /dev/fd/3 3<<EOF`, `bash /dev/fd/3 3<<<
'…'`). Its delimiter is the word after quote removal (`<<\EOF`, `<<E"O"F`, `<<'E O F'`,
`<<E\ O` end at `EOF`, `EOF`, `E O F` and `E O`), on a line the splitter can split (a
`$'…'` or backquoted delimiter leaves it unsplit, as above). A here-string whose word is
literal is read the same way when a shell reads it (`bash <<< 'cat ../outside.txt'`),
starting where the shell runs and following its own `cd`, as a `-c` script does (`cd ..
&& bash <<< 'cat outside.txt'` is asked about on every host; `cd sub && bash <<< 'cat
a.txt'` is asked about on Antigravity and dsh only, as a line ctx cannot split, as in
1.9.0), and the command substitutions in a here-string's word fed to any other program
are judged as a body's are (`cat <<< "$(cat ../outside.txt)"` is asked about on every
host; 1.9.0 asked about it on Antigravity and dsh only).

In a body under an unquoted delimiter, each `$(…)` and backtick runs before the program
reads the body, so ctx judges what it reads and checks it against the safety rules (`cat
<<EOF` with `$(cat ../outside.txt)` or `$(cat .env)` in it is asked about, and so is a
device a reader opens there, `$(head -c 5 /dev/zero)`, which 1.9.0 captured on
Antigravity). Each runs in a subshell that starts where the command the body belongs to
runs and follows its own `cd` (`$(cd .. && cat outside.txt)` reads beside the workspace
and is asked about). Two exceptions: a relative read there where the directory is lost
is not judged (see "Not judged" below), and a shell in it behind options ctx does not
read, or with a script ctx cannot split, is put to you as written instead (see above).
Under any quoted delimiter the body is data and nothing in it is judged, and a `cd` in a
body no shell runs moves nothing (`cat > build.sh <<'EOF'` with `cd sub && make` in it,
then `cat a.txt`, is captured). The script of a shell named any other way than plainly
(behind a wrapper, in quotes or as a variable) gets the decision of its own parts: a
read outside the workspace or a secret is asked about on every host; a part ctx asks
about alone (`apt-get update`, `rm -rf build`) puts the line to you on Antigravity and
dsh; a script with neither is captured on Antigravity as a variable or with a backslash
(`$SHELL <<EOF` with `python3 train.py`, as in 1.9.0), and put to you on Antigravity and
dsh behind a wrapper or in double quotes ("part of this command is something ctx cannot
vouch for" below). Behind a wrapper that moves it (`env -C`, `--chdir`, `sudo -D`, `run0
-D`) the script starts in the wrapper's directory: `env -C .. bash <<EOF` with `head -n
3 outside.txt` is asked about on every host, where 1.9.0 captured it on Antigravity.
Behind `sudo -i`, or a directory ctx cannot name, it starts lost. A relative read after
a `cd` in such a script, or before it on the line, is not judged (see "Not judged").
What a body's substitution prints does not change the line's decision: `cat > notes.md
<<EOF` with `$(date)` in the body, or `git commit -F - <<EOF` with `$(git log -1)`, is
captured on Antigravity as before. 1.9.0 asked about `X=$(echo a b) bash <<EOF` on every
host, but captured the other lines above that read `../outside.txt` on Antigravity, with
no decision on Claude Code and Codex (a here-string, and a delimiter written with a
backslash or quotes: asked about on Antigravity and dsh only); each is now asked about
on every host and refused on Codex.

**Wrappers.** The target of an output redirect (`> f`, `2> f`, `&> f`, `>& f`) is never
a read. `sudo`, `doas`, `run0`, `exec`, `builtin`, `!`, `nice`, `ionice`, `env`, `time`,
`timeout`, `stdbuf` and `ctx run` (with or without `--` before the command: ctx run
hands the command every word from the first one that is not its own option) are looked
through to the program, with their options and the values those take, short or long,
attached or as the next word, and in the abbreviations getopt takes (`sudo --user root`,
`timeout --signal KILL 5`, `nice --adjustment 5`, `ionice --class 2`, `stdbuf --output
0`, BSD env's `-P ALTPATH`: the value is not taken for the program). Under `sudo`/`doas`
a path the caller cannot even inspect counts as outside. Their options do not change the
decision, except those that run the program in another directory, which move it as a
literal `cd` does: env's `-C DIR` in every spelling env takes (`-CDIR`, `-iC DIR`,
`--chdir DIR`, `--chdir=DIR`, `--ch DIR`), `sudo -D DIR` and `run0 -D DIR` (or
`--chdir`), `sudo -i` (`--login`), which runs it from the target user's home (root's, or
that of `-u USER`; `/` when the account database does not name it), and `ctx run --cwd
DIR`, which is resolved from the workspace root ctx finds where it starts rather than
from the shell's directory (after `cd ..`, `ctx run --cwd .` runs in the directory above
the workspace). The hook finds that root as ctx does: the nearest directory, from there
up to `/`, that holds a `ctx.toml` file, a `.git` directory, or a `.git` file whose text
starts with `gitdir: ` (a `.git` file that is empty, not UTF-8 or says anything else is
passed over, at any depth). ctx's own `--workspace W` names the root instead. Where no
such directory exists, ctx asks git, whose answer a git directory's `core.worktree`
setting can move, so the directory is lost; it is lost too on a line that names
`ctx.toml`, `.git` or `gitdir`, which may make or change a marker before ctx runs, and
on a line that may change files before ctx starts without naming one: a part other than
a `cd`, `test`, `[`, `true`, `false`, `:`, `pwd` or `echo` beside the `ctx run` (`cd sub
&& rm ctx.tom? && ctx run --cwd . -- ...`, `git init -q sub && cd sub && ...`, and even
`git status && ctx run --cwd sub -- head -n 3 a.txt`: write the `ctx run` on its own
line), or a `>` (a redirect may write), `<(`, `$(` or backtick anywhere on the line. A
`ctx run` inside another runs from where the outer one runs (`ctx run --cwd sub -- ctx
run --cwd . -- cat ../outside.txt` reads beside the workspace), and so does one behind
`find -exec`, whose directory is lost when it has its own `--cwd` or `--workspace`. Each
of these directories is a change of directory the kernel makes, so it is resolved
through its links like a path (`env -C link/.. head -n 3 outside.txt`, with `link`
pointing outside, runs beside where `link` points; in 1.9.0 the spellings `env
--chdir=link/..` and `ctx run --cwd link/..` dropped `link/..` as text and ran as typed,
and `env -C link/..` was asked about on Antigravity and dsh only, for an unknown output
bound, and got no decision on Claude Code or Codex). The program's relative operands are
resolved there, so `env -C .. head -n 3 outside.txt` reads `../outside.txt` and is asked
about like `cat ../outside.txt`, and `sudo -i head -n 3 .bash_history` reads root's
history and is asked about as outside; an input redirect is still the shell's, from its
own directory. Before, the operands were resolved against the shell's directory, and a
bounded reader of a file outside the workspace was allowed with no question. A directory
ctx cannot follow (`env -C "$X"`, `env -C "$(pwd)"`, `env -C ~-`, `env -C "${PWD%/*}"`,
`sudo -D "$X"`, and `env -C ~+/..` on a line that may set `PWD`) leaves the directory
the program runs in unknown, alone or behind another wrapper (`env -C "$X" env -C ..
head -n 3 outside.txt`), and a relative path it reads is asked about as lost (ctx cannot
tell whether it is outside; refused on Codex), `env -C "$X" head -n 3 a.txt` too.
Before, a single such directory left the operands resolved against the shell's
directory, so `env -C "$X" cat f.js` with `X` outside the workspace was captured on
Antigravity and read the outside file; two moves were allowed. `sudo -R DIR` (a chroot)
is not followed: the operands are judged as if it were not there. Outside this rule, an
option that picks the program keeps the line from being read as that program at all (see
"unknown output bound" below). On a line with a wrapper 1.9.0 did not read through
(`time -p`, `sudo -n`, `env -C DIR`, `env -u NAME`), wherever it stands (after `!`, `{`,
`(`, a keyword, another part or a backslash-newline), three things ctx does not judge
keep 1.9.0's question on Antigravity and dsh: a path made at run time (`sudo -n cat
$(echo ../outside.txt)`, `ls; time -p cat $(echo ../outside.txt)`), a count of a file
outside the workspace or of such a path (`time -p wc -l $(echo ../outside.txt)`, `env -u
X wc -l ../outside.txt`), and a function fed a here-document (`time -p f() { bash; }; f
<<EOF`). The exceptions are under "Not judged" below.

Not judged, so the decision is the one ctx gave before this rule:

- a path produced at run time (`$(…)`, backticks, a variable set from a command or by
  `read`, any other environment variable such as `$TMPDIR`), positional parameters and
  `set --` (`cat $1`, `cat "$@"`, `bash -c 'cat "$1"' x ../outside.txt`). On Antigravity
  and dsh a bounded reader of a command substitution (`head -n 3 $(echo
  ../outside.txt)`, quoted or in backticks) runs as typed, and `cat $X`, `head -n 3
  "$X"` and `cat "$1"` are captured, as in 1.9.0. Behind a wrapper 1.9.0 did not read
  through, three kinds of line are looser than 1.9.0, which asked about them on
  Antigravity and dsh: `du`, `stat` and `ls` of such a path or of `..` (`time -p du -sh
  $(echo ..)` and `time -p stat $(echo ../outside.txt)` are captured, `time -p ls
  $(echo ..)` and `time -p ls ..` run as typed), a count in a `-c` script (`time -p bash
  -c 'wc -l ../outside.txt'` runs as typed), and a count in a here-document body's
  substitution (`time -p cat a.txt; grep a <<EOF` with `$(wc -l ../outside.txt)` in the
  body is captured). A `cd` to such a path is different: it loses the directory,
  so a relative read after it is asked about ("ctx cannot tell whether this path
  resolves outside the active workspace" below);
- shell functions (their arguments, and a `cd` before the call), `xargs <reader>` (its
  file names arrive on standard input; `find -files0-from LIST -exec <reader>` is asked
  about), `env -S`/`--split-string` (env splits one string into the program and its
  arguments), files opened by interpreters and scripts (`python`, `node`, a shell script
  file, a file `source` reads: `source ../outside.txt` is asked about on Antigravity and
  dsh only, and `. ~/.bashrc 2>/dev/null` and `source "$HOME/.bashrc"` are captured; a
  shell given a script file does not run its here-document, so `bash c.sh <<EOF` and
  `busybox sh c.sh <<EOF`, where `c.sh` reads `../outside.txt` itself or runs its
  standard input, are captured, where 1.9.0 asked about them because it judged the
  body), the files `find -exec` hands its program (`find . -name '\.env*' -exec cat {}
  +` runs as typed, as in 1.9.0), a file `git config --file` reads, a string `eval` runs (`eval 'cat
  ../outside.txt'` is asked about on Antigravity and dsh only; with a redirection in the
  string, `eval 'cat link/outside.txt 2>/dev/null'`, it is captured), and the entries of
  a glob past the first 5,000;
- a script a shell reads on its standard input when the shell is not the program of the
  command that holds the redirection: a group or subshell that takes the here-document
  (`{ bash; } <<EOF`, `( bash ) <<EOF`), `eval` of a string that holds one or of words
  (`eval bash <<EOF`, `eval '. /dev/stdin' <<EOF`), a function (`f() { bash; }; f
  <<EOF`; behind `time -p` it is asked about on Antigravity and dsh, as in 1.9.0), and a
  shell behind a wrapper ctx does not unwrap (`sudo -s`, `su`, `su -s /bin/bash`, `flock
  F bash`, `unshare bash`, `setpriv bash`, `prlimit bash`, `script -qc bash /dev/null`):
  all captured on Antigravity, refused with a capture on dsh, no decision on Claude Code
  and Codex;
- a here-document an `exec` redirection gives the rest of the script (`exec <<EOF … EOF`
  then `bash`), a shell named by a substitution (`$(echo bash) <<EOF`) or reading a pipe
  (`cat <<EOF | bash`, `echo 'cat ../outside.txt' | bash`), and a wrapped shell whose
  body holds `$(cat ../outside.txt)` (`env bash <<EOF`): asked about on Antigravity and
  dsh as a part ctx cannot vouch for, no decision on Claude Code and Codex;
- a shell named by a variable other than `$SHELL`, `$BASH` and `$0` (`X=bash; $X <<EOF`,
  `X=bash; $X -c 'cat .env'`: captured on Antigravity, refused with a capture on dsh, no
  decision on Claude Code and Codex, even for a secret; every program named by a
  variable is not made one ctx cannot vouch for, since that would ask about `$PYTHON -c
  'print(1)'` and `"$CC" -c x.c`, which 1.9.0 captured);
- a here-string whose word is not literal (`bash <<< "$X"`, `bash <<< "$(…)"`, `bash <<<
  $'…'`), stands in a substitution (`echo $(bash <<< '…')`) or shares its line with a
  here-document, which leaves the line unsplit (asked about on Antigravity and dsh, no
  decision on Claude Code and Codex). A here-string fed to anything else is taken out
  and the rest of the line judged, its command substitutions as a body's are (`<<< x cat
  ../outside.txt` is asked about);
- a here-document body that a program other than a shell reads (`python3 - <<EOF`); what
  a body's substitution runs, beyond what it reads and the safety rules (`cat <<EOF`
  with `$(sh c.sh)` in the body is captured on Antigravity, though `sh c.sh` alone is
  asked about there); and a substitution inside arithmetic, in a body or anywhere (`echo
  $(( $(wc -c < ../outside.txt) ))` and `echo $((cat ../outside.txt) )` are captured on
  Antigravity, no decision on Claude Code and Codex);
- where the directory is lost (after anything in the list under "Where the shell is":
  `cd -`, a `cd` to a directory it cannot name, a `cd` in a pipeline or a loop, `pushd`,
  `source`, a `mapfile -C` callback, a part that names `CDPATH` or `HOME`, a quoted `cd`
  on a line with a here-document), these reads, which give
  the line the decision of its other parts: a
  relative file redirected into a program that is not a reader (`cd "$HOME" && wc -l <
  .bashrc`, `cd - && wc -l < ../outside.txt`, `cd -P .. | wc -l < ../outside.txt` and
  `while read l; do cd -P ..; done < ../outside.txt` are captured on Antigravity and
  refused with a capture on dsh; `pushd sub && wc -l < ../../outside.txt` is asked about
  on Antigravity and dsh, as a line with `pushd` is); one through `$PWD` into `read`,
  `mapfile`, a `while` loop or `source` (`read -r x < "$PWD/../outside.txt"; echo "$x"`,
  `source "$PWD/../outside.txt"`: captured); a relative read in a body's substitution
  (`cd sub && cat <<EOF` with `$(cat ../../outside.txt)` in the body, or `$(cd "$D" &&
  cat ../outside.txt)`, or `$(cat "$PWD/../outside.txt")`: captured); a relative read in
  a here-string word's substitution (`cd .. && cat <<< "$(cat outside.txt)"`: the line
  is unsplit and asked about on Antigravity and dsh); a relative read after a `cd` in
  the script of a shell not named plainly (`env bash <<EOF` with `cd sub` and `cat
  ../../outside.txt`: asked about on Antigravity and dsh only; captured on Antigravity
  as `$SHELL <<EOF` or `b\ash <<EOF`, and so is `$SHELL <<EOF` with `sort
  "$PWD/../outside.txt"`); and a device redirected into a program that is not a reader
  (`tr -dc a-z < /dev/urandom | head -c 8`: captured on Antigravity, refused with a
  capture on dsh). None of these gets a decision on Claude Code and Codex;
- `BASH_ENV` assigned a value ctx cannot read where it is assigned (`export BASH_ENV;
  BASH_ENV=../outside.txt bash -c true`, and `export BASH_ENV=a.txt; cd ..; bash -c true`,
  where the value is judged before the `cd`: both run as typed, as in 1.9.0), the file it
  names, a shell a program other than a shell starts, and `bash --rcfile FILE` or
  `--init-file FILE` (`bash --init-file ../outside.txt -i` is asked about on Antigravity
  and dsh, as in 1.9.0).

The Read tool asks about a FIFO or device inside the workspace (it used to read it, and
a FIFO may never end). The one other exception is the Read tool's own carve-out for
Antigravity's MCP schema files.

### "ctx cannot tell whether this path resolves outside the active workspace"

**Cause:** a part before the read changes the shell's directory, or may, in a way ctx
does not follow ("Where the shell is" above says which), or a wrapper runs the
reader in a directory ctx cannot name (`env -C "$X"`, `env -C ~-`), or `find -exec`
hands a reader the files under a start point ctx cannot expand (`find "$X" -exec cat {}
+`, `` find `pwd`/.. -exec head -n 1 {} \; ``, or a list read with `-files0-from`), or
`ctx run --cwd` is resolved from a root ctx cannot name or runs behind `find -exec` (see
`ctx run --cwd` above), so ctx does not know which directory a relative path, `$PWD`
or `~+` is read from. The file may well be inside the workspace; ctx cannot tell, so it
asks (refused on Codex, which has no ask). The same reason is given for a path named
through `$OLDPWD` or `~-`, an expansion of `PWD` ctx does not compute (`${PWD%/*}`,
`${PWD:-..}`), and `$PWD` or `~+` on a line that may set `PWD` itself. **Fix:** name the
file by its path from where the shell is, or run the command in its directory with
`env -C DIR` instead of a `cd` in front of it; or confirm the prompt.

Each line below reads only inside the workspace. 1.9.0 captured it on Antigravity (or
ran it as typed, where marked) with no decision on Claude Code and Codex; it is now asked
about on every host and refused on Codex. What to write instead gets no question.

| Line | What ctx does not follow | Write instead |
|---|---|---|
| `cd .. && cd - && cat a.txt` | `cd -` | `cat a.txt` |
| `cd "$(git rev-parse --show-toplevel)" && head -n 5 a.txt` (ran as typed) | a directory made at run time | `head -n 5 a.txt` from the top of the workspace, or `head -n 5 sub/a.txt` from where you are |
| `cd sub && cat a.txt &>/dev/null` | `&>` on a line with a `cd` | `cd sub && cat a.txt >/dev/null 2>&1` |
| `cd sub && cat a.txt &>>log` (ran as typed) | `&>>` on a line with a `cd` | `cd sub && cat a.txt >>log 2>&1` |
| `cd sub && cat a.txt # show it` | a comment on a line with a `cd` | `cat sub/a.txt # show it` |
| `cd sub && cat a.txt & wait` | a background `&` on a line with a `cd` | `cd sub && cat a.txt` |
| `cd sub && {fd}<a.txt cat a.txt` | a `{fd}` redirection on a line with a `cd` | `cd sub && 3<a.txt cat a.txt` |
| `cd sub && exec 3<a.txt; cat a.txt` | `exec` on a line with a `cd` | `exec 3<sub/a.txt; cat sub/a.txt` |
| `cd sub && echo $((1+2)); cat a.txt` | `$((…))` on a line with a `cd` | `echo $((1+2)); cat sub/a.txt` |
| `cd sub && f() { cat a.txt; }; f` | a function on a line with a `cd` | `f() { cat sub/a.txt; }; f` |
| `cd sub && cat <<EOF` … `EOF`, then `cat a.txt` | a here-document on a line with a `cd` | the same with `cat sub/a.txt` and no `cd` |
| `cat > out.txt <<EOF` … `EOF`, then `echo "cd .."; cat a.txt` | on a line with a here-document, a `cd` in quotes counts | the here-document as its own command, then `echo "cd .."; cat a.txt` |
| `for i in 1; do cd sub; cat a.txt; done` | a `cd` in a loop | `for i in 1; do cat sub/a.txt; done` |
| `if cd sub; then cat a.txt; fi` | a `cd` in an `if` | `cat sub/a.txt` |
| `{ cd sub; }; cat a.txt` | a `cd` in a group, read after the group | `cd sub; cat a.txt` |
| `cd sub/lnk/.. && cat a.txt` | a plain `cd` with `..` after a link | `cd -L sub/lnk/.. && cat a.txt` |
| `make && cd sub; cat a.txt` | a `cd` after `&&`, which may not have run | `make && env -C sub cat a.txt` |
| `for f in a.txt; do head -n 3 "$PWD/$f"; done` | `$PWD` on a line that is not a flat list | `for f in a.txt; do head -n 3 "$f"; done` |
| `(cd sub && head -n 3 "$PWD/a.txt")` | `$PWD` on a line that is not a flat list | `(cd sub && head -n 3 a.txt)` |
| `export PATH="$PWD/bin:$PATH"; head -n 3 "$PWD/a.txt"` | `export` with a word that is not literal may set `PWD` | `export PATH="$PWD/bin:$PATH"; head -n 3 a.txt` |
| `env -C "$X" head -n 3 a.txt` | a directory named by a variable | `env -C sub head -n 3 a.txt` |
| `env -C "$X" bash <<EOF` with `cat a.txt` in the body | the same, for a wrapped shell's script | `env -C sub cat a.txt` |
| `find "$DIR" -name '*.txt' -exec head -n 1 {} \;` (ran as typed) | a start point named by a variable | `find sub -name '*.txt' -exec head -n 1 {} \;` |
| `read -r "$n" < a.txt; cat a.txt` | `read` with a name made at run time | `cat a.txt; read -r "$n" < a.txt` |
| `export C${X}DPATH=/x; cat a.txt` | `export` with a name that is not literal | `cat a.txt; export C${X}DPATH=/x` |
| `alias ll='ls -l'; cat a.txt` | `alias` | `cat a.txt` as its own command |
| `declare -n r=f; cat a.txt` | `declare -n` | `cat a.txt; declare -n r=f` |
| `mapfile -C cb -c 1 L < a.txt; cat a.txt` | a `mapfile -C` callback | `cat a.txt; mapfile -C cb -c 1 L < a.txt` |
| `BASH_ENV=sub/a.txt bash -c 'cat a.txt'` | a `-c` script behind `BASH_ENV` starts lost | `bash -c 'cat a.txt'` |
| `unset CDPATH; cd sub && cat a.txt` | a part that names `CDPATH`, `HOME`, `OLDPWD`, `PWD` or `BASH_ENV` outside quotes | `cd sub && cat a.txt` |
| `HOME=/tmp npm test; cat a.txt` | the same | `cat a.txt; HOME=/tmp npm test` |
| `grep -n HOME README.md; cat a.txt` | the same | `grep -n "HOME" README.md; cat a.txt` |
| `git status && ctx run --cwd sub -- head -n 3 a.txt` (ran as typed) | a part that may change ctx's root marker | `ctx run --cwd sub -- head -n 3 a.txt` on its own, or `git status && head -n 3 sub/a.txt` |
| `ctx run --cwd sub -- cat a.txt && cat big.log` (ran as typed) | the same, after the `ctx run` | `cat sub/a.txt && cat big.log` |

These were asked about on Antigravity and dsh in 1.9.0, with no decision on Claude Code
and Codex, and are now asked about on every host and refused on Codex:

| Line | What ctx does not follow | Write instead |
|---|---|---|
| `pushd sub && cat a.txt` | `pushd` | `cd sub && cat a.txt` |
| `source .venv/bin/activate && cat a.txt` | `source` runs a script ctx does not read (also `.`, `eval`, `trap`) | `cat a.txt` as its own command; `.venv/bin/python …` for the virtualenv's Python |
| `cd sub && bash <<EOF` with `cat a.txt` in the body | a here-document on a line with a `cd` | `cd sub && bash -c 'cat a.txt'` |
| `bash <<EOF` with `cd sub` and `cat a.txt` in the body | a `cd` in a here-document script | `bash -c 'cd sub && cat a.txt'` |
| `cd sub && (( x = 1 )); cat a.txt` | `((…))` on a line with a `cd` | `cd sub && x=1; cat a.txt` |
| `while true; do cd sub; break; done; cat a.txt` | a `cd` in a loop | `cat sub/a.txt` |
| `rbash -c 'cat a.txt'`, `bash -r -c 'cat a.txt'` | a restricted shell, whose script starts lost | `bash -c 'cat a.txt'` |
| `env -C sub sh -c 'head -n 3 a.txt'` | a script that starts behind a wrapper option | `env -C sub head -n 3 a.txt` |

### "part of this command is something ctx cannot vouch for"

**Cause:** on Antigravity and dsh, ctx captures a line's output only when it can vouch
for every part of the line. A part it cannot vouch for joined to a part whose output it
would capture (`git status`, `git log`, `cat`, `npm install`, `pytest`) puts the whole
line to you as written. Such parts are a part ctx asks about alone (`rm`, `cp`, `mv`,
`sh c.sh`); a git subcommand that changes something or reaches the network (`add`,
`commit`, `checkout`, `switch`, `fetch`, `pull`, `push`, `stash` other than `list` and
`show`, and `branch`, `tag`, `remote` or `config` that make, delete or set); `mkdir`;
`touch`; a `sh -c` script; a `find` that deletes, writes or runs a program that is not a
reader (`-delete`, `-ok`, `-fprint`, `-exec rm`); and ctx's own commands other than those
below (`ctx run -- git push`, `ctx job ID --kill`, `ctx plan`). The reason names the part
and gives a `ctx run --shell -- '…'` line that runs all of it with bounded output.
Claude Code and Codex get no decision from the hook, since their output gate bounds
what a command prints. Three kinds of part do not count:

- a part inside a word's `$(…)` or backticks, whose output becomes the word (`git commit
  -m "$(cat <<'EOF' … EOF)"` alone runs as typed);
- a part that prints nothing and only sets shell state (`:`, `set -euo pipefail`,
  `export CI=1`, `unset`, `unalias`, `shopt -s`, `alias N=V`);
- a part that capture does not take in but that needs no question: a read-only git query
  (`git branch -a`, `git branch --show-current`, `git stash list`, `git stash show`,
  `git tag -l`, `git remote -v`, `git remote get-url origin`, `git config --get
  user.name`, `git worktree list`, `git merge-base`, `git check-ignore`, `git submodule
  status`, `git clean -n`), `ctx view`, `ctx map`, `ctx job` without `--kill`,
  `--announce` or `--until`, a `ctx run -- X` whose X alone needs no question (`ctx run
  -- npm test`), a `find … -exec` of a reader (`wc`, `cat`, `head`, `grep`, `md5sum`,
  `stat`, …) that meets no secret, link out or file that is not regular, and a runner
  or workspace script whose output goes to a workspace file (`npm test > test.log 2>&1`,
  `./scripts/test.sh > out/t.log 2>&1`). Such a part must run in the workspace, behind no
  wrapper that moves or elevates it, and send its output only to another stream,
  `/dev/null` or a workspace file that is not a secret, `ctx.toml` or under `.git`. It
  counts again when another part of the line names a place outside the workspace or a
  secret, or spells an expansion. Otherwise these lines get 1.9.0's decision: `npm test
  > test.log 2>&1; grep -n FAIL test.log`, `git branch -a; echo exit=$?` and `ctx view
  src/app.py && git status` run as typed, and `git tag -l 2>&1 | tee tags.txt` is
  captured.

**Fix:** run the parts as two commands, wrap the part to capture in `ctx run --`, or
run the whole line with the `ctx run --shell` line the reason names; or confirm the
prompt.

Each line below reads only inside the workspace. 1.9.0 captured it on Antigravity, or ran
it as typed where marked; it is now asked about on Antigravity and dsh, with no decision
on Claude Code and Codex. What to write instead gets no question.

| Line | Write instead |
|---|---|
| `git add -A && git status` (ran as typed) | `git add -A && ctx run -- git status`, or `git add -A` and then `git status` |
| `git pull && npm install` (ran as typed) | `git pull && ctx run -- npm install`, or `ctx run --shell -- 'git pull && npm install'` |
| `mkdir -p out; cat big.log` (ran as typed) | `mkdir -p out && ctx run -- cat big.log` |
| `git commit -m "$(cat <<'EOF'` … `EOF` `)" && git log --oneline -1` (ran as typed) | the commit alone, then `git log --oneline -1`; or `…; ctx run -- git log --oneline -1` |
| `mkdir -p src/utils && cat > src/utils/__init__.py <<'EOF'` … (ran as typed) | `mkdir -p src/utils`, then the `cat > …` line |
| `find . -name '*.pyc' -delete && pytest -q` (ran as typed) | `find . -name '*.pyc' -delete && ctx run -- pytest -q` |
| `sudo git branch -a && git status` (ran as typed) | `sudo git branch -a && ctx run -- git status` |
| `ctx run -- git push && git status` (ran as typed) | `git push && ctx run -- git status` |
| `git branch -a && echo "$HOME"` (ran as typed) | `git branch -a; ctx run -- echo "$HOME"` |
| `git stash 2>/dev/null; cat a.txt` | `git stash 2>/dev/null; ctx run -- cat a.txt` |
| `mkdir -p out 2>/dev/null; cat a.txt` | `mkdir -p out 2>/dev/null && ctx run -- cat a.txt` |
| `git add -u 2>&1 \| tee build.log` | `ctx run --shell -- 'git add -u 2>&1 \| tee build.log'` |
| `rm -rf build > x.log 2>&1; cat x.log` (ran as typed) | `rm -rf build > x.log 2>&1; ctx run -- cat x.log` |
| `cd sub && git status && sh -c 'wc -l a.txt'` (ran as typed) | `cd sub && git status && wc -l a.txt` |
| `bash -o pipefail -c 'npm test' 2>/dev/null; echo done` | `bash -c 'set -o pipefail; npm test' 2>/dev/null; echo done` |
| `sudo bash <<'EOF'` with `apt-get update` in the body | `ctx run -- sudo apt-get update` |
| `env CI=1 bash <<'EOF'` with `npm ci` and `npm test` | `env CI=1 bash -c 'npm ci && npm test'` |
| `timeout 60 bash <<'EOF'` with `npm test` | `timeout 60 bash -c 'npm test'` |
| `env busybox sh <<EOF` with `ls` in the body | `ls` |
| `$SHELL -c 'rm -rf dist && npm run build'` | `ctx run --shell -- 'rm -rf dist && npm run build'` |
| `$SHELL <<EOF` with `apt-get update` in the body | `ctx run -- apt-get update`, or the `ctx run --shell` line the reason names |
| `$SHELL -c 'cat $(cat)' <<EOF` with `a.txt` in the body | `cat a.txt` |
| `source /dev/stdin <<EOF` with `X=1` in the body | `X=1` |
| `. /dev/fd/3 3<<EOF` with `cat a.txt` in the body | `cat a.txt` |
| `. /dev/std[i]n <<EOF` with `ls` in the body | `ls` |
| `rbash <<EOF` with `cat a.txt` in the body | `bash -c 'cat a.txt'` |

The same question comes with its own reason for a shell script ctx cannot read: behind
shell options ("runs a script behind shell options ctx does not read") or not splittable
("cannot be split"). Each was captured on Antigravity in 1.9.0:

| Line | Write instead |
|---|---|
| `bash -o pipefail -c 'make \| tee log'` | `bash -c 'set -o pipefail; make \| tee log'` |
| `bash -o pipefail -c 'pytest -q' 2>&1` | `bash -c 'set -o pipefail; pytest -q' 2>&1` |
| `(bash -o pipefail -c 'cat a.txt')`, or in `{ }`, a `for` loop or a body's `$(…)` | `(bash -c 'set -o pipefail; cat a.txt')` |
| `$SHELL -euo pipefail -c 'npm ci && npm test'` | `$SHELL -c 'set -euo pipefail; npm ci && npm test'` |
| `bash -ec 'case x in x) cat a.txt;; esac'` | `ctx run -- bash -ec 'case x in x) cat a.txt;; esac'` |

### "unknown output bound for '`<prog>`'"

**Cause:** under `guarded` mode, a command the classifier doesn't recognize is
force-asked in case its output is large or it mutates state. This prompt comes from
Antigravity's guard; on Claude Code and Codex ctx no longer asks about an unknown
output bound, and the host decides about the command. **Fix:** confirm a genuinely
safe unknown command, or use `ctx run -- …` when it can flood. The program is the word
after any `sudo`, `doas`, `env`, `time` or `timeout` in front and their options (`sudo
-n cat f` names `cat`, not `-n`), and the `ctx run --` line the prompt names keeps `env`,
`sudo` or `doas` in front when they carry an option, which can change what the program
reads. Only the options that change who runs the program, where, what it is given or
how sudo asks for a password are looked through: sudo's `-n`, `-E`, `-H`, `-P`, `-S`, `-B`,
`-N`, `-u`, `-g`, `-p`, `-C`, `-T`, `-D`, `-r`, `-t`, `-c` and their long forms, doas's
`-n` and `-u`, and time's `-f`, `-p`, `-q`, `-v` and their long forms. Any
other option keeps the wrapper as the program, and so the line is asked about as
written: sudo's `-s`/`--shell` and `-i`/`--login` (a root shell; with a command, `-i`
runs it from the target user's home), `-e` (an editor), `-A`/`--askpass` (sudo runs the
program `SUDO_ASKPASS` names to read the password), `-R`/`--chroot DIR` (the program
found inside DIR), `-b`, `-l`, `-v`, `-k`, `-K`, `-h`, `-V`, `-U`, `-a` and `--host`;
doas's `-s`, `-a`, `-C` and `-L`; time's `-o FILE`/`--output` and `-a`/`--append`, in
every spelling (`-oFILE`, `-ao FILE`, `--output=FILE`, `--o FILE`), which write the
timing to a file no rule here judges as written (`time -o .env true` overwrites `.env`).
Such a line gets the unknown-command decision: asked about on Antigravity and dsh, and
no decision from the hook on Claude Code and Codex, whose own permission rules apply. A
secret path given as its own word (`time -o .env true`, `time -ao ~/.ssh/authorized_keys
true`) gets the secret decision instead (asked about; refused on Codex); an attached
one (`time -o.env true`, `time --output=.env true`) is not judged as a path and keeps
the unknown-command decision; time's `-V` and
`--help`; and BSD env's `-P ALTPATH` (env looks for the program in ALTPATH, so `env -P
./bin head` runs `./bin/head`), as `env -S` already was. So are options with no program
after them (`sudo -n`, `sudo -n env`, `time -p`, `time -o x`). sudo's `-h`/`--help` and
`-V`/`--version` and time's `-V`/`--version` and `--help` on their own, with nothing
after them, are allowed: they print help or a version and run nothing. Followed by a
command (`sudo -V x`, `time --help cat f`), they keep the wrapper as the program and
the line is asked about. You can change `[guard]
unknown_command` (`allow` / `deny` / `ask` / `force_ask`), but a blanket `allow`
removes the review boundary for both unclassified reads and unclassified mutations.
Common read-only text tools (`nl`, `sort`, `cut`, `base64`, …) run on their own are
captured like `cat` when they read workspace files. They still reach this prompt when
they write a file or run a program (`sort -o`/`--out`, `uniq IN OUT`, `sort
--compress-program`, `sort -T`), take operands from a file, are not the real tool
(`./sort`, an environment prefix), or name an input ctx cannot see before it runs (a
glob or `~user`). A read outside the workspace or of a device gets the Read tool's
answer instead (see "path resolves outside the active workspace" above). Otherwise a
command with shell metacharacters (`<`, `$`, braces, pipes) keeps the verdict it had
before these tools were named. `seq` without options is sized by its arguments: up to 400 lines it runs as
is, up to a million it is captured, otherwise it asks.
See [Configuration](CONFIGURATION.md#steering-what-happens-to-a-shell-command).

### "in-place sed/awk" or "deeply nested shell" prompts

**Cause:** in-place edits (`sed -i`) and deeply nested shell invocations are
force-asked so you preview them first. **Fix:** confirm, or restructure — use
`ctx run --shell` for a genuine pipeline.

## The store won't write

**Symptom:** `ctx doctor`'s `store writable` check fails, or a command exits
with `ctx: <error>` mentioning the store.
**Cause:** the store directory can't be created or written. The store lives at
`$CTX_STATE_HOME`, else `$XDG_STATE_HOME/ctx`, else `~/.local/state/ctx`. A
wrong or unwritable override of those env vars is the usual culprit, followed by
a full disk or a permissions problem.
**Fix:** check the env vars point somewhere writable (or unset them to use the
default), verify free disk, and confirm directory permissions. Writes are atomic
(temp + fsync + rename), so a crash never leaves a partial artifact.

### Retrieval errors from the store

| Message | Meaning / fix |
|---|---|
| `id prefix too short … (need ≥6 hex chars)` | Use at least 6 hex characters of the handle. |
| `ambiguous short id '<x>'; candidates: …` | Two artifacts share that prefix — use a longer one. |
| `no object matches id prefix '<x>' in this workspace` | Wrong id, or you're in a different workspace than where it was captured. |
| `unknown span '<x>' …` | Span tokens come from a specific digest — re-run the digest, or retrieve with `--lines` coordinates instead. |

## The observer proxy

### "observer proxy failed to start; continuing without it"

**Not fatal — fail-open.** If the proxy doesn't bind within 5 seconds, the
session simply runs unproxied; nothing is broken, you just get no wire
measurements for it. **Fix:** re-run; if it persists, another process may hold
the port.

### `ctx stats --session` says "no wire observations"

**Cause:** the session wasn't run under the proxy. **Fix:** launch with
`ctx wrap claude --proxy …`. Wire-cost stats only exist when the observer was
attached.

### HTTP 502 `ctx proxy: upstream unreachable`

**Cause:** the proxy couldn't reach the upstream API after a retry. **Fix:** a
transient network/upstream problem — retry. The proxy binds loopback only and
never logs request bodies or auth headers.

### `ctx wrap claude` returns 127 / "claude not found on PATH"

**Cause:** the `claude` CLI isn't installed or isn't on `PATH`. **Fix:** install
it and re-run. If your `claude` build lacks `--settings`, straitjacket
transparently falls back to merging settings temporarily and restoring them on
exit (you'll see a one-line notice).

## FAQ

**Does straitjacket send my code or output anywhere?**
Capture and storage are local — an on-disk SQLite + blob store outside the repo.
Anything shown in the agent conversation, including digests and retrieved
excerpts, still reaches the configured model provider through the host's normal
request path. The optional observer proxy relays that existing traffic
byte-exact on loopback and records only usage/window metadata, never request
bodies or auth headers.

**Will it ever delete or rewrite my transcript history?**
It does not rewrite transcript history. Omitted content keeps a coordinate while
its artifact is retained. Artifacts are plaintext and remain until an explicit
`ctx gc`; once collected, their omitted bytes are no longer retrievable.

**Does it change task outcomes?**
Measured outcomes are mixed. Some suites reached parity with less resident
output; the small canary cost more and took longer, and one N=1 dogfood run
reproduced fewer failing test nodes in the wrapped arm. When output is small,
native execution can be better. See [Why straitjacket](WHY-STRAITJACKET.md) and
[`evals/`](../evals/).

**Do I need ripgrep / ctags / other binaries?**
No. They accelerate or enrich analysis, but every path has a pure-Python
fallback with the same output contract. `ctx doctor` shows which engine is
active.

**How do I set up just one host?**
For Hermes, OMP, OpenCode, and DSH, see
[Agent integrations](AGENT-INTEGRATIONS.md) for configuration conflicts,
profile selection, DSH's required launch patch, and removal. These integrations
do not intercept native tools; use `ctx run` explicitly for command capture.

`ctx wrap antigravity`, `ctx wrap claude`, `ctx wrap codex`, or
`ctx wrap antigravity-sdk` each set up exactly one. `ctx setup` detects
which agent CLIs you have and configures those, then verifies the result and
tells you what to run next; hosts it would have to *build* rather than detect
(`antigravity-sdk`) are offered, never configured implicitly.

**How do I preview what setup will write without touching anything?**
`ctx wrap <host> --print-config`.

**How do I run a one-off session without persistent host configuration?**
`ctx wrap claude -- -p "…"` injects host settings for that process only and
removes those settings on exit. Captured artifacts, the local ledger, and
telemetry may remain under the normal retention policy.

## How do I turn the harness off, or uninstall it?
For a single break-glass command, confirm the force-ask prompt. To disable
steering everywhere, set `[guard] mode = "advisory"` — that makes both the
PreToolUse guard and the PostToolUse digest gate allow everything, but the hooks
and the `ctx` MCP tool stay registered. The prompt gate has its own switch,
`[intake] mode = "off"`. To fully remove the host integration, delete the files
`ctx wrap` added (this is exactly what each host's setup output tells you):

For Codex and OpenCode installs created by the configuration planner, use
`ctx setup --host codex --host opencode --remove` to preview owned removal;
add `--apply` to execute it. Other integrations and unowned entries remain.
The following manual steps also cover older installs without ownership records.

- **Antigravity** — remove the `.agents/plugins/ctx-harness/` directory. In
  `~/.gemini/antigravity-cli/settings.json`, remove `statusLine` only when its
  command is the ctx status-line command; preserve a user-defined status line.
- **Claude Code** — remove the `ctx` hook entries from
  `.claude/settings.json`. Remove `statusLine` only when its command is the ctx
  status-line command. Remove `.claude/agents/ctx-explorer.md` only when setup
  reported that it created the file; a pre-existing file was left untouched.
  Remove the marker-delimited `ctx-harness` block from `CLAUDE.md`.
- **Codex** — remove the `ctx-harness` MCP table from `.codex/config.toml`, the
  `ctx` hook entries from `.codex/hooks.json`, and the marker-delimited
  `ctx-harness` block from `AGENTS.md`. Delete a whole config file only when
  setup created a fully managed file and it contains no unrelated settings.

`ctx.toml` and `.ctxignore` are workspace policy, not host registration. Remove
them separately only if the workspace no longer uses direct `ctx` commands.
Removing host configuration does not delete captured artifacts. Use `ctx gc`
with an explicit retention horizon when you intend to collect them.
The content-free `.ctx-session-reads/setup.json` readiness receipt may be
removed separately; do not remove other workspace-local store files as part of
host uninstall.

Ephemeral `ctx wrap <host> -- …` sessions restore their injected host settings
on exit. Captured artifacts, the local ledger, and telemetry may remain under
the normal retention policy.

**How do I reclaim disk?**
`ctx gc` mark-and-sweeps expired artifacts (retention is `[store] retention_days`,
default 30); `ctx pin` protects an artifact from collection.

**Why does doctor say `workspace-local fallback`?**
The configured user-state directory rejected a real write (common in managed
sandboxes), so ctx selected `.ctx-session-reads/store`. The choice is sticky to
keep every emitted `run:`/`blob:` handle retrievable across later commands.
This is healthy, not a degraded capture mode. Delete
`.ctx-session-reads/store-backend.json` only when the user-state directory is
writable again and you intentionally accept starting a separate store lineage.

**A background job says `lost` and "may have partly run".**
`ctx` (the job supervisor) stopped while the command was running — a crash,
OOM kill or reboot — so its exit status is unknown. This is not a timeout and
not a finished run: whatever was spooled stays retrievable, but side effects
may be partial. Check them before running the command again. `ctx job <id>
--wait` finalizes the lost job like any other.

**A job status says `quiet Ns: no new output`.**
Nothing was written to its output for N seconds (shown after 60). It may be a
quiet compile or an idle server, or it may be hung; ctx never kills it for
you. Check the process or use `ctx job <id> --kill` rather than rerunning it.
When the capture is capped, the status also warns that the output is
incomplete and a blind rerun may repeat side effects.

**Where do I change budgets, scopes, or redaction?**
All in `ctx.toml` — see the [Configuration reference](CONFIGURATION.md).

---

[Getting started](GETTING-STARTED.md) · [Configuration](CONFIGURATION.md) · [CLI guide](CLI.md) · [Concepts](CONCEPTS.md)
