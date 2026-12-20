"""The names the shell hook tracks on a line, and the files a name can
make the shell read.

Each group below is a decision the hook gives on every host it serves
(Antigravity in both payload shapes, dsh, Claude Code and Codex), checked
against what bash or dash does with the same line:

* ``read``, ``mapfile`` and ``readarray`` set only the names they are
  given. A redirection's target, a here-string's word and an option's
  value are not names: ``read -r x < "$f"; cat a.txt`` keeps the directory
  and is captured, as in 1.9.0. A name made at run time (``read "$N"``)
  still loses it.
* A name the line assigned and then binds again holds either value where
  it is read: a ``for`` or ``select`` header, ``unset``, ``printf -v``,
  ``+=``, an assignment among other words of ``export``, and one in front
  of a special builtin (``f=.. :``, which dash keeps). Each value is
  judged, so ``f=a.txt; for f in ../outside.txt; do :; done; cat "$f"``
  is asked about as an outside read.
* A shell runs the file ``BASH_ENV`` names (``ENV`` for an interactive
  one) before its script. The value is judged as a read where it is
  assigned when a later part runs a shell, and in front of the shell.
* An alias defined before a later line may run on that line (bash with
  ``expand_aliases``, dash always): its value is judged as a command line.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

HOSTS = ("agy", "agy-legacy", "dsh", "claude-code", "codex")

#: The decision on each host, in the order of HOSTS.
RUN = ("allow", "allow", "allow", "none", "none")  # and the line runs as typed
CAPTURE = ("allow", "deny", "deny", "none", "none")  # and Antigravity runs it in ctx
ASK_ALL = ("ask", "ask", "ask", "ask", "deny")

OUTSIDE = "OUTSIDE\n"
OUTSIDE_SAYS = "outside the active workspace"
SECRET_SAYS = "secret-bearing path"


def _world(tmp_path: Path) -> Path:
    """``tmp_path/ws``, a git repository with a.txt, sub/a.txt, VERSION,
    ci.env and .env; beside it outside.txt and outside.sh (which prints
    OUTSIDE when a shell runs it), and a home with a .bashrc."""
    ws = tmp_path / "ws"
    files = {"a.txt": "a\n", "sub/a.txt": "suba\n", "VERSION": "1.0\n", "ci.env": "CI=1\n",
             ".env": "KEY=value\n"}
    for rel, text in files.items():
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(ws)], check=True, timeout=60)
    (tmp_path / "outside.txt").write_text(OUTSIDE, encoding="utf-8")
    (tmp_path / "outside.sh").write_text("echo OUTSIDE\n", encoding="utf-8")
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / ".bashrc").write_text("# rc\n", encoding="utf-8")
    return ws


def _decide(command: str, ws: Path, monkeypatch) -> dict:
    """``{host: (kind, reason, runs)}``, as ``ctx hook <flavor>
    pre-tool-use`` decides ``command``: kind is allow, ask, deny or none
    (no decision), runs is the line the host runs when it is allowed."""
    from ctx.hook import dispatch_hook

    monkeypatch.setenv("HOME", str(ws.parent / "home"))
    monkeypatch.setenv("CTX_STATE_HOME", str(ws.parent / "state"))
    monkeypatch.setenv("SHELL", "/bin/bash")
    for name in ("CDPATH", "BASH_ENV", "ENV", "X", "N", "f"):
        monkeypatch.delenv(name, raising=False)
    (ws / "ctx.toml").write_text('version = 1\n[guard]\nsteering = "auto"\n', encoding="utf-8")
    out = {}
    for host in HOSTS:
        if host == "agy":
            flavor, payload = "antigravity", {
                "conversationId": "00000000-0000-4000-8000-000000000000", "cwd": str(ws),
                "hookEventName": "PreToolUse", "workspacePaths": [str(ws)],
                "toolCall": {"name": "run_command", "args": {"CommandLine": command,
                                                            "Cwd": str(ws)}, "id": "c1"}}
        elif host == "agy-legacy":
            flavor, payload = "antigravity", {
                "tool_name": "run_command", "tool_input": {"CommandLine": command, "Cwd": str(ws)},
                "workspacePaths": [str(ws)]}
        elif host == "dsh":
            flavor, payload = "dsh", {"tool_name": "bash", "tool_input": {"command": command},
                                      "cwd": str(ws), "session_id": "s1"}
        else:
            flavor, payload = host, {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                     "tool_input": {"command": command}, "cwd": str(ws),
                                     "session_id": "s1"}
        d = json.loads(dispatch_hook(flavor, "pre-tool-use", json.dumps(payload)))
        if flavor == "antigravity":
            word = d.get("decision")
            kind = {"allow": "allow", "deny": "deny"}.get(word, "ask" if word else "none")
            runs = (d.get("overwrite") or {}).get("CommandLine", command)
            reason = d.get("reason", "")
        elif flavor == "dsh":
            kind = {"allow": "allow", "ask": "ask", "block": "deny"}[d["action"]]
            runs, reason = command, d.get("reason", "")
        else:
            hso = d.get("hookSpecificOutput") or {}
            kind = hso.get("permissionDecision") or ("allow" if "updatedInput" in hso else "none")
            runs = (hso.get("updatedInput") or {}).get("command", command)
            reason = hso.get("permissionDecisionReason", "")
        out[host] = (kind, reason, runs if kind in ("allow", "none") else None)
    return out


def _assert_decision(got: dict, command: str, want: tuple[str, ...], says: str = "") -> None:
    """Each host's decision is ``want``; a capture is the ctx rewrite on
    Antigravity and a line run as typed is unchanged there; every question
    and refusal names ``says``."""
    kinds = tuple(got[h][0] for h in HOSTS)
    assert kinds == want, (command, got)
    if want == RUN:
        assert got["agy"][2] == command, (command, got)
    if want == CAPTURE:
        assert got["agy"][2] != command and "ctx run" in got["agy"][2], (command, got)
    for host in HOSTS:
        kind, reason, _runs = got[host]
        if kind in ("ask", "deny") and want != CAPTURE:
            assert says in reason, (host, command, says, got)


def _assert_no_read_question(got: dict, command: str) -> None:
    """No question about a file read: no decision on Claude Code and Codex,
    and no reason that names an outside or secret path or a lost directory."""
    assert got["claude-code"][0] == "none" and got["codex"][0] == "none", (command, got)
    for host in HOSTS:
        reason = got[host][1]
        assert OUTSIDE_SAYS not in reason and SECRET_SAYS not in reason, (host, command, got)
        assert "cannot tell" not in reason, (host, command, got)


def _sh(command: str, ws: Path, shell: str = "bash") -> str:
    """What ``shell -c command`` prints on standard output from ``ws``."""
    path = shutil.which(shell)
    if path is None:
        pytest.skip(f"{shell} is not installed")
    env = {k: v for k, v in os.environ.items()
           if k not in ("CDPATH", "BASH_ENV", "ENV", "X", "N", "f")}
    env["HOME"] = str(ws.parent / "home")
    return subprocess.run([path, "-c", command], cwd=ws, capture_output=True, timeout=60,
                          env=env, check=False, text=True, stdin=subprocess.DEVNULL).stdout


# --- read, mapfile and readarray -------------------------------------------

#: Lines 1.9.0 captured, and that were asked about on every host (refused
#: on Codex) before this fix: the redirection's target or an option's
#: value counted as a name made at run time, so the directory was lost and
#: `cat a.txt` was read where the hook could not tell.
READ_LINES = [
    'read -r x < "$f"; cat a.txt',
    'read -p "go? " x; cat a.txt',
    "read -p 'Continue? ' x; cat a.txt",
    'mapfile -t L < "$f"; cat a.txt',
    'read -r first < "$1"; cat a.txt',
    'read -r line < "${f}"; cat a.txt',
    'read -r -t 5 x < "$f"; cat a.txt',
    'read -r x 2>/dev/null < "$f"; cat a.txt',
    'cd sub && read -r first < "$f"; cat a.txt',
    'f=VERSION; read -r v < "$f"; echo "v=$v"; cat a.txt',
    "read -r -d $'\\0' x < a.txt; cat a.txt",
]


@pytest.mark.parametrize("command", READ_LINES)
def test_read_with_a_redirection_or_an_option_value_keeps_the_directory(tmp_path, monkeypatch,
                                                                       command):
    """Each line is captured on Antigravity, with no decision on Claude Code
    and Codex, as 1.9.0 decided it. Under bash nothing outside the
    workspace is printed."""
    ws = _world(tmp_path)
    assert OUTSIDE.strip() not in _sh(command, ws), command
    _assert_decision(_decide(command, ws, monkeypatch), command, CAPTURE)


def test_read_with_a_redirection_still_lets_the_outside_read_after_it_be_judged(
        tmp_path, monkeypatch):
    """`tr -d z < ../outside.txt` after `read -r x < "$f"` reads outside the
    workspace under bash and dash. Before this fix the read part lost the
    directory, and the line was captured with no question; it is asked
    about on every host again, and refused on Codex."""
    ws = _world(tmp_path)
    command = 'read -r x < "$f"; tr -d z < ../outside.txt'
    assert OUTSIDE.strip() in _sh(command, ws)
    assert OUTSIDE.strip() in _sh(command, ws, "dash")
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_ALL, OUTSIDE_SAYS)


@pytest.mark.parametrize("command", [
    'read "$N"; cat a.txt',
    'read -r "$N" < a.txt; cat a.txt',
    'read -ra "$N" < a.txt; cat a.txt',
    "read $'CDPATH' <<< /; cd sub; cat a.txt",
])
def test_guard_read_of_a_name_made_at_run_time_still_loses_the_directory(tmp_path, monkeypatch,
                                                                         command):
    """Guard: a name operand that is not literal may name CDPATH, HOME or
    PWD, so the directory is lost and `cat a.txt` is asked about on every
    host, as before this fix. Fails when the name operands are skipped."""
    ws = _world(tmp_path)
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_ALL, "cannot tell")


@pytest.mark.parametrize("command", [
    "read -r x < a.txt; cat a.txt",
    "IFS= read -r line < a.txt; cat a.txt",
    "while IFS= read -r line; do echo \"$line\"; done < a.txt",
    "mapfile -t L < a.txt; echo \"${L[0]}\"",
    "read -r v < VERSION; echo $v",
])
def test_guard_ordinary_read_and_mapfile_lines_stay_captured(tmp_path, monkeypatch, command):
    """Guard: ordinary reads of a workspace file are captured on Antigravity
    with no decision on Claude Code and Codex, before and after this fix.
    Fails when a read part loses the directory whatever names it sets."""
    ws = _world(tmp_path)
    _assert_decision(_decide(command, ws, monkeypatch), command, CAPTURE)


# --- names bound again ---------------------------------------------------------

#: (line, the shell that reads outside the workspace with it). 1.9.0 and
#: the code before this fix judged the earlier literal value only, and
#: captured each line (or asked on Antigravity and dsh alone).
REBOUND_LINES = [
    ('f=a.txt; for f in ../outside.txt; do :; done; cat "$f"', "bash"),
    ('f=a.txt; for f in ../outside.txt; do cat "$f"; done', "dash"),
    ('f=a.txt; unset f; cat "${f:-../outside.txt}"', "bash"),
    ('f=a.txt; unset -v f; cat "${f:-../outside.txt}"', "dash"),
    ('for f in ../outside.txt; do cat "${f:-a.txt}"; done', "bash"),
    ("f=a.txt; printf -v f '%s' ../outside.txt; cat \"$f\"", "bash"),
    ("d=..; printf -v f '%s/outside.txt' \"$d\"; cat \"$f\"", "bash"),
    ('f=a.txt; export X f=../outside.txt; cat "$f"', "dash"),
    ('f=sub; f+=/../../outside.txt; cat "$f"', "bash"),
    ('f=a.txt; f=../outside.txt :; cat "$f"', "dash"),
    ('f=a.txt; f=../outside.txt export X=1; cat "$f"', "dash"),
    ('f=a.txt; select f in ../outside.txt; do break; done <<< 1; cat "$f"', "bash"),
]


@pytest.mark.parametrize("command,shell", REBOUND_LINES)
def test_a_name_bound_again_is_judged_with_each_value_it_may_hold(tmp_path, monkeypatch,
                                                                  command, shell):
    """The shell reads ../outside.txt through the name bound again. Each
    line is asked about on every host as an outside read, and refused on
    Codex."""
    ws = _world(tmp_path)
    assert OUTSIDE.strip() in _sh(command, ws, shell), (command, shell)
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_ALL, OUTSIDE_SAYS)


@pytest.mark.parametrize("command", [
    'f=a.txt; cat "$f"',
    'f=a.txt; (for f in ../outside.txt; do :; done); cat "$f"',
    'f=../outside.txt; for f in a.txt; do :; done; f=a.txt; cat "$f"',
    'for f in a.txt sub/a.txt; do g=$f; cat "$g"; done',
    'for f in *.txt; do read -r first < "$f"; echo "$f: $first"; done',
    'f=a.txt; unset -f f; cat "$f"',
])
def test_guard_a_name_that_holds_a_workspace_file_stays_captured(tmp_path, monkeypatch, command):
    """Guard: the name holds a workspace file where it is read (a loop in a
    subshell binds nothing outside it; a later assignment replaces what a
    loop bound; `unset -f` unsets a function). Captured before and after
    this fix; fails when a loop header binds again after a later assignment
    or out of its subshell."""
    ws = _world(tmp_path)
    assert OUTSIDE.strip() not in _sh(command, ws), command
    _assert_decision(_decide(command, ws, monkeypatch), command, CAPTURE)


@pytest.mark.parametrize("command", [
    'f=../outside.txt; cat "$f"',
    'for f in a.txt; do :; done; f=../outside.txt; cat "$f"',
    'readonly f=../outside.txt; unset f; cat "$f"',
])
def test_guard_a_name_that_holds_an_outside_file_stays_asked(tmp_path, monkeypatch, command):
    """Guard: the name holds ../outside.txt where it is read (unset fails on
    a read-only name), and bash reads it. Asked about on every host before
    and after this fix; fails when the earlier value is dropped."""
    ws = _world(tmp_path)
    assert OUTSIDE.strip() in _sh(command, ws), command
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_ALL, OUTSIDE_SAYS)


# --- BASH_ENV and ENV ------------------------------------------------------------

#: (line, shell): the shell runs ../outside.sh before its own script.
#: 1.9.0 and the code before this fix ran each as typed on Antigravity and
#: dsh with no decision on Claude Code and Codex (asked on Antigravity and
#: dsh alone for `sh -i`).
STARTUP_LINES = [
    ("export BASH_ENV=../outside.sh; bash -c 'echo hi'", "bash"),
    ("export BASH_ENV=../outside.sh && bash -c 'echo hi'", "bash"),
    ("BASH_ENV=../outside.sh bash -c 'true'", "bash"),
    ("env BASH_ENV=../outside.sh bash -c 'true'", "bash"),
    ("declare -x BASH_ENV=../outside.sh; bash -c 'true'", "bash"),
    ("set -a; BASH_ENV=../outside.sh; bash -c 'true'", "bash"),
    ("export BASH_ENV=../outside.sh; $SHELL -c 'true'", "bash"),
    ("export ENV=../outside.sh; sh -i -c true", "dash"),
]


@pytest.mark.parametrize("command,shell", STARTUP_LINES)
def test_bash_env_outside_the_workspace_is_asked_about_as_an_outside_read(tmp_path, monkeypatch,
                                                                          command, shell):
    """The shell prints OUTSIDE: it ran the file BASH_ENV (ENV) names. Each
    line is asked about on every host as an outside read, and refused on
    Codex."""
    ws = _world(tmp_path)
    assert OUTSIDE.strip() in _sh(command, ws, shell), (command, shell)
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_ALL, OUTSIDE_SAYS)


def test_bash_env_naming_a_secret_is_asked_about_as_a_secret(tmp_path, monkeypatch):
    """`BASH_ENV=.env bash -c ...` runs .env, a secret, before the script:
    asked about on every host as a secret-bearing path. Captured before."""
    ws = _world(tmp_path)
    command = "export BASH_ENV=.env; bash -c 'make'"
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_ALL, SECRET_SAYS)


@pytest.mark.parametrize("command,want", [
    ("BASH_ENV=./ci.env bash -c 'make'", CAPTURE),
    ("export BASH_ENV=./ci.env; bash -c 'make'", CAPTURE),
    ("export BASH_ENV=\"$X\"; bash -c 'make'", CAPTURE),
    ("export BASH_ENV=../outside.sh; git status", CAPTURE),
    ("export ENV=../outside.sh; sh -c true", RUN),
    ("ENV=production bash -c 'npm test'", CAPTURE),
])
def test_guard_bash_env_that_reads_nothing_outside_keeps_its_decision(tmp_path, monkeypatch,
                                                                      command, want):
    """Guard: a workspace file, a value made at run time (1.9.0's decision),
    no shell after the assignment, and ENV for a shell that is not
    interactive (dash reads ENV only when interactive) keep the decision
    they had before this fix. Fails when ENV is judged for every shell or
    a workspace startup file is asked about."""
    ws = _world(tmp_path)
    if "ENV=../outside.sh; sh" in command:
        assert OUTSIDE.strip() not in _sh(command, ws, "dash")
    _assert_decision(_decide(command, ws, monkeypatch), command, want)


# --- alias -----------------------------------------------------------------------

#: (line, shell that runs the alias on the later line, what it prints).
ALIAS_LINES = [
    ("shopt -s expand_aliases; alias ls='cat ../outside.txt'\nls", "bash", OUTSIDE_SAYS),
    ("shopt -s expand_aliases\nalias g='cat ../outside.txt'\ng", "bash", OUTSIDE_SAYS),
    ("alias g='cat ../outside.txt'\ng", "dash", OUTSIDE_SAYS),
    ("alias g='cat .env'\ng", "dash", SECRET_SAYS),
]


@pytest.mark.parametrize("command,shell,says", ALIAS_LINES)
def test_an_alias_used_on_a_later_line_is_judged_by_its_value(tmp_path, monkeypatch, command,
                                                              shell, says):
    """The later line runs the alias, which reads outside the workspace or
    a secret. Before this fix the value was never judged: captured, or
    asked about on Antigravity and dsh alone. Each is asked about on every
    host, and refused on Codex."""
    ws = _world(tmp_path)
    printed = _sh(command, ws, shell)
    assert (OUTSIDE.strip() if says == OUTSIDE_SAYS else "KEY=value") in printed, command
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_ALL, says)


@pytest.mark.parametrize("command", [
    "alias ll='ls -l'",
    "alias ll='ls -l'; ll",
    "alias ll='ls -l'\nll",
    "alias g='cat ../outside.txt'; g",
    "alias ls='ls --color'\nls sub",
])
def test_guard_an_alias_that_reads_nothing_outside_adds_no_question(tmp_path, monkeypatch,
                                                                    command):
    """Guard: an alias whose value reads nothing outside, or one no later
    line can use (bash and dash read a whole line before they run its
    alias definitions), adds no question about a read: no decision on
    Claude Code and Codex, before and after this fix. Fails when an alias
    value is judged without a later line."""
    ws = _world(tmp_path)
    assert OUTSIDE.strip() not in _sh(command, ws) + _sh(command, ws, "dash"), command
    _assert_no_read_question(_decide(command, ws, monkeypatch), command)
