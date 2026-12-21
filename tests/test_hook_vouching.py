"""What the shell hook vouches for, and where a wrapped shell's script runs.

Each group below is a decision the hook gives on every host it serves
(Antigravity in both payload shapes, dsh, Claude Code and Codex), checked
against what bash does with the same line where that matters:

* The unvouched-part rule (A-HOOK-16) asks about a line that joins a part
  ctx does not vouch for (``git add``, ``mkdir``) to a part ctx would
  capture. A part inside a word's command substitution prints into the
  word (``git commit -m "$(cat <<'EOF' ...)"``), and a part that only sets
  the shell's state prints nothing (``set -e``, ``export CI=1``): neither
  counts, and such lines run as typed, as in 1.9.0.
* A shell given ``-c``, or a script file, does not read a here-document as
  its script: ``$SHELL -c 'cat > out.txt' <<EOF`` writes the body to
  out.txt, whatever the body says.
* The here-document or here-string script of a shell behind a wrapper that
  moves it starts in the wrapper's directory (``env -C``, ``--chdir``,
  ``sudo -D``, ``run0 -D``), and lost behind ``sudo -i`` or a directory
  the hook cannot name.
* A read the hook leaves unjudged (a name made at run time, a relative
  read in a body's substitution after a lost directory) behind a wrapper
  1.9.0 did not read (``time -p``, ``sudo -n``, ``env -C DIR``) is asked
  about on Antigravity and dsh, as 1.9.0 asked.
* ``rbash`` is a shell, and ``/proc/$BASHPID/fd/0`` and
  ``/proc/self/task/<tid>/fd/0`` are the standard input.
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
ASK_AGY_DSH = ("ask", "ask", "ask", "none", "none")
ASK_ALL = ("ask", "ask", "ask", "ask", "deny")

OUTSIDE = "OUTSIDE\n"


def _world(tmp_path: Path) -> Path:
    """``tmp_path/ws``, a git repository with a.txt, sub/a.txt, VERSION,
    big.log and s.sh; outside.txt beside it, and a home with a .bashrc."""
    ws = tmp_path / "ws"
    files = {"a.txt": "a\n", "sub/a.txt": "suba\n", "VERSION": "1.0\n",
             "big.log": "line\n" * 50, "s.sh": "echo hi\n", "src/app.py": "",
             ".env": "KEY=value\n"}
    for rel, text in files.items():
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(ws)], check=True, timeout=60)
    (tmp_path / "outside.txt").write_text(OUTSIDE, encoding="utf-8")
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
    for name in ("CDPATH", "BASH_ENV", "ENV", "X"):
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
    agy_runs = got["agy"][2]
    if want == RUN:
        assert agy_runs == command, (command, got)
    if want == CAPTURE:
        assert agy_runs != command and "ctx run" in agy_runs, (command, got)
    for host in HOSTS:
        kind, reason, _runs = got[host]
        if kind in ("ask", "deny") and want != CAPTURE:
            assert says in reason, (host, command, says, got)


def _bash(command: str, ws: Path, shell: str = "bash") -> str:
    """What ``shell -c command`` prints from ``ws``."""
    env = {k: v for k, v in os.environ.items() if k not in ("CDPATH", "BASH_ENV", "ENV", "X")}
    env["HOME"] = str(ws.parent / "home")
    return subprocess.run([shell, "-c", command], cwd=ws, capture_output=True, timeout=60,
                          env=env, check=False, text=True).stdout


HEREDOC_COMMIT = "git commit -m \"$(cat <<'EOF'\nFix the parser\n\nBody.\nEOF\n)\""

#: Lines 1.9.0 ran as typed on Antigravity and dsh and this change asked
#: about before this fix, each for a part in a word's substitution or a
#: part that sets the shell's state and prints nothing.
RESTORED_LINES = [
    HEREDOC_COMMIT,
    "git add -A && " + HEREDOC_COMMIT,
    "git add -A && " + HEREDOC_COMMIT + " && git push",
    "git tag -a v1 -m \"$(cat <<'EOF'\nRelease 1.0\nEOF\n)\"",
    'git commit -m "Release $(cat VERSION)"',
    'git commit -m "$(cat VERSION)"',
    "git commit -m \"$(printf '%s\\n' Fix '' Body)\"",
    'git commit -m "$(git log -1 --format=%s)"',
    'git commit -m "$(cat VERSION | head -n 1)"',
    "mkdir -p x; v=$(cat big.log)",
    'mkdir -p x; echo "$(cat big.log)"',
    "mkdir -p x; echo `cat big.log`",
    "set -e; git push",
    "set -e; git add -A",
    "set -euo pipefail; git commit -m x",
    "set -x; git push",
    "set -o pipefail; git push",
    "export CI=1; git commit -m x",
    "export A B; git push",
    "unset X; git push",
    "shopt -s nullglob; git push",
    "declare -x A=1; git push",
    "readonly A=1; git push",
    "alias g=git; git push",
    ": ; git push",
]


@pytest.mark.parametrize("command", RESTORED_LINES)
def test_a_part_in_a_word_or_one_that_prints_nothing_does_not_make_a_line_ask(
        tmp_path, monkeypatch, command):
    """Before this fix each line was asked about on Antigravity and dsh
    ('part of this command is something ctx cannot vouch for'), where 1.9.0
    ran it as typed: the `cat` in `git commit -m "$(cat ...)"` counted as a
    part whose output has no proven bound, though its output becomes git's
    message, and so did `set -e` or `export CI=1`, which print nothing. Each
    runs as typed again on Antigravity and dsh, with no decision on Claude
    Code and Codex."""
    ws = _world(tmp_path)
    _assert_decision(_decide(command, ws, monkeypatch), command, RUN)


def _guard(command: str, *rest: object):
    """A parametrize case that passed before the change that added its test
    too, so it guards the rule: its id starts with ``guard-``."""
    return pytest.param(command, *rest, id=f"guard-{command}")


#: (line, a rewrite that gets no question): a part ctx does not vouch for
#: joined to one it would capture, or a shell-state part that prints. The
#: rule asked about these two only after the change that added this test;
#: the cases in STILL_ASKED_GUARDS were asked about before it too.
STILL_ASKED = [
    ('git commit -m "$(cat VERSION)" && git log -1',
     'git commit -m "$(cat VERSION)"; ctx run -- git log -1'),
    ("set -e; git push; git status", "set -e; git push; ctx run -- git status"),
]

#: Guard: (line, rewrite) pairs that passed before the change that added
#: STILL_ASKED as well; their test ids start with ``guard-``.
STILL_ASKED_GUARDS = [
    ("git add -A && git status", "ctx run --shell 'git add -A && git status'"),
    ("git pull && npm install", "git pull && ctx run -- npm install"),
    ("mkdir -p out; cat big.log", "mkdir -p out && ctx run -- cat big.log"),
    ("git add .; echo exit=$?", "ctx run --shell 'git add .; echo exit=$?'"),
    ("git add . | grep -v '^$'", "ctx run --shell \"git add . | grep -v '^$'\""),
    ("git fetch && git log --oneline origin/main -5",
     "git fetch && ctx run -- git log --oneline origin/main -5"),
    ("git checkout -b feat && git status", "git checkout -b feat && ctx run -- git status"),
    ("export CI=1; mkdir -p out; cat big.log", "mkdir -p out && ctx run -- cat big.log"),
    ("mkdir -p x; cat <(cat big.log)", "mkdir -p x && ctx run --shell 'cat <(cat big.log)'"),
    # A state part that prints: a bare `set`, `set -o`, `export`,
    # `export -p`, `declare -f` and `shopt` list what they hold.
    ("set; git push", "git push"),
    ("set -o; git push", "git push"),
    ("export -p; git push", "git push"),
    ("declare -f; git push", "git push"),
    ("shopt; git push", "git push"),
]


@pytest.mark.parametrize("command,rewrite",
                         STILL_ASKED + [_guard(*case) for case in STILL_ASKED_GUARDS])
def test_a_write_joined_to_a_captured_part_is_still_asked_about(tmp_path, monkeypatch,
                                                                 command, rewrite):
    """The rule stays for a part that prints: each line is asked about on
    Antigravity and dsh with no decision on Claude Code and Codex, where
    1.9.0 ran it as typed, and the rewrite gets no question. Guard: the
    cases whose id starts with ``guard-`` passed before that change too."""
    ws = _world(tmp_path)
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_AGY_DSH,
                     "cannot vouch for")
    got = _decide(rewrite, ws, monkeypatch)
    assert got["agy"][0] == "allow" and got["claude-code"][0] in ("none", "allow"), (rewrite, got)
    assert got["codex"][0] in ("none", "allow"), (rewrite, got)


#: A shell with `-c`, or with a script file, given a here-document: the
#: body is the command's input, not the shell's script. 1.9.0 captured
#: nine of these and asked about three: the `bash -c 'cat > out.txt'`
#: line with `cat ../outside.txt` in the body on every host (refused on
#: Codex), and the `bash -c 'cat >> notes.md'` and `bash s.sh` lines on
#: Antigravity and dsh. Capturing those three is a deliberate change from
#: 1.9.0. Before this fix the body was judged as a script.
DATA_BODY_LINES = [
    "$SHELL -c 'cat > out.txt' <<EOF\ncat ../outside.txt\nEOF",
    "env bash -c 'cat > out.txt' <<EOF\ncat ../outside.txt\nEOF",
    "bash -c 'cat > out.txt' <<EOF\ncat ../outside.txt\nEOF",
    "$SHELL -c 'cat > out.txt' <<EOF\nhello world\nEOF",
    "env bash -c 'cat > out.txt' <<'EOF'\n# Title\nsome notes\nEOF",
    "$SHELL -c \"cat > out.txt\" <<EOF\nhello\nEOF",
    "$SHELL -c 'tee out.txt | wc -l' <<EOF\nhello\nEOF",
    "$SHELL -c 'sort > out.txt' <<EOF\nb\na\nEOF",
    "bash -c 'cat >> notes.md' <<'EOF'\n## Notes\nsome text\nEOF",
    "$SHELL s.sh <<EOF\ncat ../outside.txt\nEOF",
    "env bash s.sh <<EOF\nhello\nEOF",
    "bash s.sh <<EOF\nhello\nEOF",
]


@pytest.mark.parametrize("command", DATA_BODY_LINES)
def test_a_shell_with_c_or_a_script_file_does_not_run_its_here_document(tmp_path, monkeypatch,
                                                                         command):
    """Before this fix the here-document was judged as the shell's script:
    with `cat ../outside.txt` as data each line was asked about on every
    host and refused on Codex, and with other text on Antigravity and dsh.
    Under bash the body is only written or counted: nothing is printed from
    outside the workspace. Each is captured on Antigravity, with no
    decision on Claude Code and Codex."""
    ws = _world(tmp_path)
    assert OUTSIDE.strip() not in _bash(command, ws), command
    _assert_decision(_decide(command, ws, monkeypatch), command, CAPTURE)


def test_a_c_command_that_writes_its_input_writes_the_body(tmp_path):
    """Oracle for the shell's behaviour, not a test of ctx: it runs only
    bash. The body of `bash -c 'cat > out.txt' <<EOF` lands in out.txt as
    text, which is what the rule above (a `-c` script that only copies its
    input does not run its here-document) assumes. It calls no ctx code, so
    spec/acceptance-map.json does not map it."""
    ws = _world(tmp_path)
    assert _bash("bash -c 'cat > out.txt' <<EOF\ncat ../outside.txt\nEOF", ws) == ""
    assert (ws / "out.txt").read_text(encoding="utf-8") == "cat ../outside.txt\n"


#: A shell that does read its here-document or here-string as its script.
SCRIPT_BODY_LINES = [
    "bash <<EOF\ncat ../outside.txt\nEOF",
    "bash -s <<EOF\ncat ../outside.txt\nEOF",
    "bash -s x <<EOF\ncat ../outside.txt\nEOF",
    "bash /dev/stdin <<EOF\ncat ../outside.txt\nEOF",
    "$SHELL <<EOF\ncat ../outside.txt\nEOF",
    "$SHELL -s <<EOF\ncat ../outside.txt\nEOF",
    "env bash <<EOF\ncat ../outside.txt\nEOF",
    "env bash -s <<EOF\ncat ../outside.txt\nEOF",
    "bash -c 'bash' <<EOF\ncat ../outside.txt\nEOF",
    "bash -c 'sh -s' <<EOF\ncat ../outside.txt\nEOF",
    "bash -c 'source /dev/stdin' <<EOF\ncat ../outside.txt\nEOF",
    "bash -c 'eval \"$(cat)\"' <<EOF\ncat ../outside.txt\nEOF",
    "bash -c '. <(cat)' <<EOF\ncat ../outside.txt\nEOF",
    "bash -c 'cat | bash' <<EOF\ncat ../outside.txt\nEOF",
    "bash -c \"$X\" <<EOF\ncat ../outside.txt\nEOF",
    "$SHELL -c 'cat > x.sh; sh x.sh' <<EOF\ncat ../outside.txt\nEOF",
    "$SHELL -c 'bash' <<EOF\ncat ../outside.txt\nEOF",
]


@pytest.mark.parametrize("command", SCRIPT_BODY_LINES)
def test_a_shell_that_runs_its_here_document_still_has_it_judged(tmp_path, monkeypatch,
                                                                 command):
    """Guard: a shell with no `-c` and no script file, with `-s`, with a
    standard-input path, or with a `-c` command that may run what it reads,
    runs the body: the read outside is asked about on every host and
    refused on Codex."""
    ws = _world(tmp_path)
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_ALL)


@pytest.mark.parametrize("command,want", [
    ("$SHELL -c 'rm -rf dist && npm run build'", ASK_AGY_DSH),
    ("$SHELL -euo pipefail -c 'npm ci && npm test'", ASK_AGY_DSH),
    ("$SHELL -o pipefail -c 'make | tee log'", ASK_AGY_DSH),
    ("$SHELL -c 'touch x; cat a.txt'", ASK_AGY_DSH),
    ("$BASH -c 'sh c.sh; cat a.txt'", ASK_AGY_DSH),
    ("$SHELL -c 'cat .env'", ASK_ALL),
    ("$SHELL -c 'cat a.txt'", CAPTURE),
])
def test_a_shell_named_by_a_variable_gets_what_bash_c_gets(tmp_path, monkeypatch, command,
                                                           want):
    """Guard: `$SHELL -c` and `$BASH -c` get the decision `bash -c` gets
    with the same script, on purpose. 1.9.0 captured each of these."""
    ws = _world(tmp_path)
    _assert_decision(_decide(command, ws, monkeypatch), command, want)
    plain = command.replace("$SHELL", "bash").replace("$BASH", "bash")
    _assert_decision(_decide(plain, ws, monkeypatch), plain, want)


#: Wrapped shells whose script reads outside the workspace from the
#: wrapper's directory. Before this fix each was asked about on
#: Antigravity and dsh only (and `"$SHELL"` captured).
MOVED_OUTSIDE = [
    "env -C .. bash <<EOF\nhead -n 3 outside.txt\nEOF",
    "env --chdir=.. bash <<EOF\ncat outside.txt\nEOF",
    "env -C .. sh -s <<EOF\ncat outside.txt\nEOF",
    "env -C .. sh /dev/stdin <<EOF\ncat outside.txt\nEOF",
    "env -C .. . /dev/stdin <<EOF\ncat outside.txt\nEOF",
    "nice env -C .. bash <<EOF\ncat outside.txt\nEOF",
    "env -C .. nice bash <<EOF\ncat outside.txt\nEOF",
    "env -C .. \"$SHELL\" <<EOF\ncat outside.txt\nEOF",
    "env -C .. bash <<< 'cat outside.txt'",
    "env -C / bash <<EOF\ncat etc/passwd\nEOF",
    "env -C ~ bash <<EOF\ncat .bashrc\nEOF",
    "sudo -D .. bash <<EOF\ncat outside.txt\nEOF",
    "sudo --chdir=.. bash <<EOF\ncat outside.txt\nEOF",
    "run0 -D .. bash <<EOF\ncat outside.txt\nEOF",
]


@pytest.mark.parametrize("command", MOVED_OUTSIDE)
def test_a_wrapped_shells_script_is_read_from_the_wrappers_directory(tmp_path, monkeypatch,
                                                                     command):
    """The script starts where the wrapper runs the shell: its read
    outside the workspace is asked about on every host and refused on
    Codex."""
    ws = _world(tmp_path)
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_ALL, "resolves outside")


def test_bash_runs_a_wrapped_shells_script_in_the_wrappers_directory(tmp_path):
    """Oracle for the shell's behaviour, not a test of ctx: it runs only
    bash. It shows what the lines of the tests above and below do: a
    wrapped shell's here-document or here-string script starts in the
    wrapper's directory, which the rule those tests check assumes. It calls
    no ctx code, so spec/acceptance-map.json does not map it."""
    ws = _world(tmp_path)
    assert _bash("env -C .. bash <<EOF\nhead -n 3 outside.txt\nEOF", ws) == OUTSIDE
    assert _bash("env -C sub bash <<EOF\ncat ../a.txt\nEOF", ws) == "a\n"
    assert _bash("env -C sub bash <<< 'cat ../a.txt'", ws) == "a\n"


#: Wrapped shells whose script reads inside the workspace from the
#: wrapper's directory. Before this fix each was asked about on every host
#: and refused on Codex as a read outside, except the last two, which were
#: asked about on Antigravity and dsh only.
MOVED_INSIDE = [
    "env -C sub bash <<EOF\ncat ../a.txt\nEOF",
    "env -C sub bash <<< 'cat ../a.txt'",
    "env -C sub sh /dev/stdin <<EOF\ncat ../a.txt\nEOF",
    "env -C sub bash <<EOF | cat\ncat ../a.txt\nEOF",
    "env -C sub bash <<EOF; cat a.txt\ncat ../a.txt\nEOF",
    "env -C .. bash <<EOF\ncat ws/a.txt\nEOF",
    "env -C .. bash <<EOF\ncd ws && cat a.txt\nEOF",
]


@pytest.mark.parametrize("command", MOVED_INSIDE)
def test_a_wrapped_shells_script_reading_inside_gets_no_read_question(tmp_path, monkeypatch,
                                                                      command):
    """Each is asked about on Antigravity and dsh only, as any wrapped
    shell given a here-document is ('cannot vouch for'; a here-string
    leaves the line unsplit), with no decision on Claude Code and Codex: no
    question about where the path resolves."""
    ws = _world(tmp_path)
    got = _decide(command, ws, monkeypatch)
    _assert_decision(got, command, ASK_AGY_DSH)
    for host in HOSTS:
        reason = got[host][1]
        assert "resolves outside" not in reason and "cannot tell" not in reason, (host, got)


@pytest.mark.parametrize("command", [
    "sudo -i bash <<EOF\ncat .bashrc\nEOF",
    "env -C \"$X\" bash <<EOF\ncat a.txt\nEOF",
])
def test_a_wrapped_shells_script_the_hook_cannot_place_is_lost(tmp_path, monkeypatch, command):
    """Behind `sudo -i` (a login shell reads the target's profile first,
    in the target's home) or a directory made at run time, the script
    starts lost: its relative read is asked about on every host and
    refused on Codex. Before this fix the first was asked about on
    Antigravity and dsh only and the second was captured."""
    ws = _world(tmp_path)
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_ALL, "cannot tell")


#: Reads the hook does not judge, behind a wrapper 1.9.0 did not read.
#: 1.9.0 asked about each on Antigravity and dsh; before this fix each was
#: captured. Each that names outside.txt prints it under bash.
UNJUDGED_BEHIND_NEW_WRAPPER = [
    "sudo -n cat $(echo ../outside.txt)",
    "sudo -u root cat $(echo ../outside.txt)",
    "sudo -n cat $(echo a.txt)",
    "time -p cat $(echo ../outside.txt)",
    "time -- cat $(echo ../outside.txt)",
    "env -C . cat $(echo ../outside.txt)",
    "env -C sub cat $(echo a.txt)",
    "cd .. && time -p cat <<EOF\n$(cat outside.txt)\nEOF",
    "cd .. && sudo -n cat <<EOF\n$(cat outside.txt)\nEOF",
    "cd .. && env -C ws cat <<EOF\n$(cat outside.txt)\nEOF",
    "cd sub && sudo -n tee x <<EOF\n$(cat ../../outside.txt)\nEOF",
    "cd sub && time -p cat <<EOF\n$(cat ../../outside.txt)\nEOF",
    "cd sub && env -C .. cat <<EOF\n$(cat ../../outside.txt)\nEOF",
]


@pytest.mark.parametrize("command", UNJUDGED_BEHIND_NEW_WRAPPER)
def test_an_unjudged_read_behind_a_wrapper_190_did_not_read_keeps_its_ask(tmp_path, monkeypatch,
                                                                          command):
    """Asked about on Antigravity and dsh with no decision on Claude Code
    and Codex, as in 1.9.0: capture would run the read unread."""
    ws = _world(tmp_path)
    if "outside" in command and "sudo" not in command:
        assert OUTSIDE.strip() in _bash(command, ws), command
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_AGY_DSH)


@pytest.mark.parametrize("command", [
    "cat $(echo ../outside.txt)",
    "env cat $(echo ../outside.txt)",
    "nice cat $(echo ../outside.txt)",
    "sudo cat $(echo ../outside.txt)",
    "time cat $(echo ../outside.txt)",
    "sudo -n cat \"$X\"",
    "time -p cat \"$X\"",
    "sudo -n cat a.txt",
    "time -p cat a.txt",
    "env -C sub cat a.txt",
    "cd .. && cat <<EOF\n$(cat outside.txt)\nEOF",
    "cd .. && sudo cat <<EOF\n$(cat outside.txt)\nEOF",
    # A name in a variable, or a file redirected in: 1.9.0 captured these
    # behind any wrapper.
    "X=$(echo a.txt); sudo -n cat $X",
    "X=$(echo a.txt); time -p cat \"$X\"",
    "time -p wc -l < $(echo a.txt)",
])
def test_a_line_without_such_a_wrapper_keeps_its_capture(tmp_path, monkeypatch, command):
    """Guard: with no wrapper 1.9.0 failed to read, with a read the hook
    judges, or with a name made at run time that 1.9.0 captured, the line
    keeps its capture."""
    ws = _world(tmp_path)
    _assert_decision(_decide(command, ws, monkeypatch), command, CAPTURE)


#: A shell or a standard-input path the hook did not know, before this
#: fix and in 1.9.0: each was captured (1.9.0 asked about the last on every
#: host). Under `bash -c` each that reads descriptor 0 prints outside.txt.
STDIN_SPELLINGS = [
    "rbash <<EOF\ncat ../outside.txt\nEOF",
    "source /proc/$BASHPID/fd/0 <<EOF\ncat ../outside.txt\nEOF",
    "source /proc/${BASHPID}/fd/0 <<EOF\ncat ../outside.txt\nEOF",
    ". /proc/self/task/$$/fd/0 <<EOF\ncat ../outside.txt\nEOF",
    ". /proc/self/task/$BASHPID/fd/0 <<EOF\ncat ../outside.txt\nEOF",
    "bash /proc/$BASHPID/fd/3 3<<EOF\ncat ../outside.txt\nEOF",
]


@pytest.mark.parametrize("command", STDIN_SPELLINGS)
def test_rbash_and_the_bashpid_and_task_descriptor_paths_run_the_body(tmp_path, monkeypatch,
                                                                      command):
    """The body is the script: its read outside is asked about on every
    host and refused on Codex."""
    ws = _world(tmp_path)
    if "fd/0" in command or (command.startswith("rbash") and shutil.which("rbash")):
        assert _bash(command, ws) == OUTSIDE, command
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_ALL, "resolves outside")


@pytest.mark.parametrize("command,want", [
    ("rbash -c 'cat ../outside.txt'", ASK_ALL),
    ("source /proc/$BASHPID/fd/0 <<EOF\ncat a.txt\nEOF", CAPTURE),
    ("rbash <<EOF\ncat a.txt\nEOF", ASK_AGY_DSH),
])
def test_rbash_and_the_new_paths_keep_reads_inside(tmp_path, monkeypatch, command, want):
    """Guard: `rbash -c` is judged as `bash -r -c` is (its script starts
    lost, since every cd fails), `rbash` with a here-document is asked
    about on Antigravity and dsh as `bash` is, and a body read inside the
    workspace through the new path is captured."""
    ws = _world(tmp_path)
    _assert_decision(_decide(command, ws, monkeypatch), command, want)


@pytest.mark.parametrize("command,reads", [
    _guard("bash <<EOF\nx\nEOF", True),
    _guard("bash -s <<EOF\nx\nEOF", True),
    _guard("bash - <<EOF\nx\nEOF", True),
    _guard("bash -o pipefail <<EOF\nx\nEOF", True),
    _guard("bash --norc <<EOF\nx\nEOF", True),
    ("rbash <<EOF\nx\nEOF", True),
    _guard("bash -c \"$X\" <<EOF\nx\nEOF", True),
    _guard("bash -c 'cat > x; sh x' <<EOF\nx\nEOF", True),
    _guard("bash -c 'eval \"$(cat)\"' <<EOF\nx\nEOF", True),
    ("bash s.sh <<EOF\nx\nEOF", False),
    ("bash -c 'cat > x' <<EOF\nx\nEOF", False),
    ("bash -lc 'tee a | wc -l' <<EOF\nx\nEOF", False),
    ("env bash -c 'cat > o' <<EOF\nx\nEOF", False),
    ("source /proc/$BASHPID/fd/0 <<EOF\nx\nEOF", True),
    (". /proc/1/task/1/fd/0 <<EOF\nx\nEOF", True),
    ("bash /proc/${BASHPID}/fd/3 3<<EOF\nx\nEOF", True),
    ("bash /proc/$BASHPID/fd/3 <<EOF\nx\nEOF", False),
])
def test_the_splitter_marks_which_here_documents_a_shell_runs(command, reads):
    """``split_spans`` marks the command whose here-document is a script.
    Guard: the cases whose id starts with ``guard-`` passed before the
    change that added this test too."""
    from ctx.shsplit import split_spans

    body: list[bool] = []
    fed: list[bool] = []
    assert split_spans(command, body, fed=fed) is not None
    assert any(f for f, b in zip(fed, body) if not b) is reads, (command, fed)


#: A ``-c`` script that makes a path from its here-document at run time
#: (a command substitution) and reads it. Before this change each was
#: captured; 1.9.0 asked about each on Antigravity and dsh, and does so
#: again. Each that reads the path prints outside.txt under bash.
DATA_C_SUBST = [
    "bash -c 'cat $(cat)' <<EOF\n../outside.txt\nEOF",
    "sh -c 'head -n 3 \"$(cat)\"' <<'EOF'\n../outside.txt\nEOF",
    "bash -c 'cat $(head -n 1)' <<EOF\n../outside.txt\nEOF",
    "bash -c 'cat $(tr -d \" \")' <<EOF\n../outside.txt\nEOF",
    "bash -c 'grep -f \"$(cat)\" a.txt' <<EOF\n../outside.txt\nEOF",
    "bash -c 'tail -n 3 $(cat)' <<EOF\n../outside.txt\nEOF",
    "bash -c 'sort $(cat)' <<EOF\n../outside.txt\nEOF",
    "bash -c 'f=$(cat); cat \"$f\"' <<EOF\n../outside.txt\nEOF",
    "sh -c 'cat `cat`' <<EOF\n../outside.txt\nEOF",
    "bash -ec 'cat $(cat)' <<EOF\n../outside.txt\nEOF",
    "bash -c 'head -n 3 $(cat)' <<EOF\n../outside.txt\nEOF",
    "bash -c 'cat \"$(cat)\"' <<EOF\n../outside.txt\nEOF",
    "bash -c 'wc -l $(cat)' <<EOF\n../outside.txt\nEOF",
    "bash -c 'cat -- `cat`' <<EOF\n../outside.txt\nEOF",
    "bash -c 'cat < $(cat)' <<EOF\n../outside.txt\nEOF",
    "bash -c 'xxd $(cat)' <<EOF\n../outside.txt\nEOF",
    "bash -c 'cat $(cat) | wc -l' <<EOF\n../outside.txt\nEOF",
    "bash -c 'cat $(cat)' x <<EOF\n../outside.txt\nEOF",
    "bash -c 'cat $(cat)' <<'EOF'\n../outside.txt\nEOF",
    # 1.9.0 captured these two; each reads outside.txt.
    "$SHELL -c 'cat $(cat)' <<EOF\n../outside.txt\nEOF",
    "env bash -c 'cat $(cat)' <<EOF\n../outside.txt\nEOF",
]


@pytest.mark.parametrize("command", DATA_C_SUBST)
def test_a_c_script_that_makes_a_path_from_its_here_document_is_not_data(tmp_path, monkeypatch,
                                                                        command):
    """Only a script whose every word is written out, run by programs
    that copy or count their input, makes its here-document data. A
    substitution in the script runs a program on the body and hands what
    it prints to the next one as a name, so the body is judged as the
    script, as in 1.9.0: here the command `../outside.txt`, which the hook
    cannot vouch for."""
    ws = _world(tmp_path)
    if not any(word in command for word in ("grep", "xxd", "| wc")):
        printed = _bash(command.replace("$SHELL", "bash"), ws)
        assert "OUTSIDE" in printed or "../outside.txt" in printed, (command, printed)
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_AGY_DSH, "cannot vouch")


#: A ``-c`` script that copies its here-document to a shell, or to a file
#: a later part runs. Before this change each was asked about on
#: Antigravity and dsh only; 1.9.0 asked on every host and refused on
#: Codex, as it does again. Each prints outside.txt under bash.
DATA_C_FLOW = [
    "bash -c 'cat' <<EOF | bash\ncat ../outside.txt\nEOF",
    "bash -c 'cat' <<EOF | sh\ncat ../outside.txt\nEOF",
    "bash -c 'tee x' <<EOF | bash\ncat ../outside.txt\nEOF",
    "bash -c 'cat > s3.sh' <<EOF && bash s3.sh\ncat ../outside.txt\nEOF",
    "bash -c 'cat > s3.sh' <<EOF; . ./s3.sh\ncat ../outside.txt\nEOF",
    "bash -c 'cat' <<EOF > s4.sh; sh s4.sh\ncat ../outside.txt\nEOF",
    "{ bash -c 'cat' <<EOF; } | bash\ncat ../outside.txt\nEOF",
    "( bash -c 'cat' <<EOF\ncat ../outside.txt\nEOF\n) | sh",
]


@pytest.mark.parametrize("command", DATA_C_FLOW)
def test_a_c_scripts_output_that_reaches_a_shell_is_judged_as_a_script(tmp_path, monkeypatch,
                                                                      command):
    """The body is the script the later shell runs: its read outside the
    workspace is asked about on every host and refused on Codex."""
    ws = _world(tmp_path)
    assert OUTSIDE.strip() in _bash(command, ws), command
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_ALL, "resolves outside")


@pytest.mark.parametrize("command", [
    "bash -c 'cat > out.txt' <<EOF\ncat ../outside.txt\nEOF",
    "bash -c 'tee notes.md | wc -l' <<EOF\ncat ../outside.txt\nEOF",
    "bash -c 'cat > out.txt' <<EOF; cat a.txt\ncat ../outside.txt\nEOF",
    "bash -c 'cat' <<EOF\ncat ../outside.txt\nEOF",
    "bash -c 'cat > out.txt' <<EOF\nHello world\nEOF",
])
def test_a_c_script_that_only_copies_its_here_document_keeps_its_capture(tmp_path, monkeypatch,
                                                                        command):
    """Guard: a script written out word for word, whose output goes to a
    file no later part runs, to a counter or to the terminal, keeps its
    here-document as data, and the line is captured. Under bash none of
    these reads outside.txt."""
    ws = _world(tmp_path)
    assert OUTSIDE.strip() not in _bash(command, ws), command
    _assert_decision(_decide(command, ws, monkeypatch), command, CAPTURE)


@pytest.mark.parametrize("command", [
    "bash -c 'cat' <<EOF > out.txt; cat out.txt\ncat ../outside.txt\nEOF",
    "bash -c 'cat > s3.sh' <<EOF; cat s3.sh\ncat ../outside.txt\nEOF",
    "bash -c 'cat' <<EOF | wc -l\ncat ../outside.txt\nEOF",
    "bash -c 'cat > out.txt' <<EOF; ls | wc -l\ncat ../outside.txt\nEOF",
    "bash s.sh <<EOF | wc -l\ncat ../outside.txt\nEOF",
])
def test_a_data_shell_before_a_pipe_or_a_part_naming_its_file_is_judged_as_a_script(
        tmp_path, monkeypatch, command):
    """The hook does not follow what a later part does with the file the
    data shell wrote (`cat out.txt` here, but `python3 out.txt` would run
    it), nor where a pipe after it on the line takes its output: it judges
    the body as the script, as 1.9.0 did, and its read outside the
    workspace is asked about on every host and refused on Codex. Before
    this change each was captured, or for the last asked about on
    Antigravity and dsh only. Under bash none of these reads outside.txt:
    the question is the price of not following the flow."""
    ws = _world(tmp_path)
    assert OUTSIDE.strip() not in _bash(command, ws), command
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_ALL, "resolves outside")


def _stdin_links(ws: Path) -> None:
    """in.sh and in2.sh in ``ws``, links to the standard input."""
    (ws / "in.sh").symlink_to("/dev/stdin")
    (ws / "in2.sh").symlink_to("/proc/self/fd/0")


#: A shell given as its script an operand that is not a plain name of a
#: regular file: a pattern, a variable, a substitution, ``$'...'``, a
#: path through /proc/self/root, a link in the workspace to the standard
#: input, or a file that does not exist. Before this change each was
#: captured, except the substitutions, which were asked about on
#: Antigravity and dsh only; 1.9.0 asked about each on every host and
#: refused it on Codex, as the hook does again.
STDIN_OPERANDS = [
    "bash /dev/stdi? <<EOF\ncat ../outside.txt\nEOF",
    "sh /dev/stdi? <<EOF\ncat ../outside.txt\nEOF",
    "bash -- /dev/stdi? <<EOF\ncat ../outside.txt\nEOF",
    "bash /dev/std[i]n <<EOF\ncat ../outside.txt\nEOF",
    "bash /dev/fd/[0] <<EOF\ncat ../outside.txt\nEOF",
    "bash /proc/self/fd/? <<EOF\ncat ../outside.txt\nEOF",
    "f=/dev/stdin; bash \"$f\" <<EOF\ncat ../outside.txt\nEOF",
    "f=/dev/stdin; sh $f <<EOF\ncat ../outside.txt\nEOF",
    "bash ${X:-/dev/stdin} <<EOF\ncat ../outside.txt\nEOF",
    "bash \"${X-/dev/stdin}\" <<EOF\ncat ../outside.txt\nEOF",
    "bash \"$(echo /dev/stdin)\" <<EOF\ncat ../outside.txt\nEOF",
    "bash `echo /dev/stdin` <<EOF\ncat ../outside.txt\nEOF",
    "bash $'/dev/stdin' <<EOF\ncat ../outside.txt\nEOF",
    "bash /proc/self/root/dev/stdin <<EOF\ncat ../outside.txt\nEOF",
    "bash ./" + "../" * 24 + "dev/stdin <<EOF\ncat ../outside.txt\nEOF",
    "bash in.sh <<EOF\ncat ../outside.txt\nEOF",
    "sh in2.sh <<EOF\ncat ../outside.txt\nEOF",
    "bash ./in.sh <<EOF\ncat ../outside.txt\nEOF",
    "bash ~/x.sh <<EOF\ncat ../outside.txt\nEOF",
]


@pytest.mark.parametrize("command", STDIN_OPERANDS)
def test_a_shell_operand_that_is_not_a_plain_regular_file_runs_the_body(tmp_path, monkeypatch,
                                                                        command):
    """The shell may read its script from the standard input, which is
    the here-document: the body is judged as the script, and its read
    outside the workspace is asked about on every host and refused on
    Codex. Under bash each but the missing file prints outside.txt."""
    ws = _world(tmp_path)
    _stdin_links(ws)
    if "~" not in command:
        assert _bash(command, ws) == OUTSIDE, command
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_ALL, "resolves outside")


#: ``source`` and ``.`` of the same spellings. Each was captured before
#: this change and in 1.9.0; each is now asked about on every host and
#: refused on Codex.
SOURCE_STDIN_SPELLINGS = [
    ". /dev/stdi? <<EOF\ncat ../outside.txt\nEOF",
    "source /dev/fd/[0] <<EOF\ncat ../outside.txt\nEOF",
    ". /dev/std[i]n <<EOF\ncat ../outside.txt\nEOF",
    ". ${X-/dev/stdin} <<EOF\ncat ../outside.txt\nEOF",
    ". \"${STDIN:-/dev/stdin}\" <<EOF\ncat ../outside.txt\nEOF",
    "f=/dev/stdin; . \"$f\" <<EOF\ncat ../outside.txt\nEOF",
    ". /dev/fd/$((0)) <<EOF\ncat ../outside.txt\nEOF",
    ". /proc/self/task/*/fd/0 <<EOF\ncat ../outside.txt\nEOF",
    ". /proc/self/root/dev/stdin <<EOF\ncat ../outside.txt\nEOF",
    ". /proc/self/root/proc/self/fd/0 <<EOF\ncat ../outside.txt\nEOF",
    ". ./in.sh <<EOF\ncat ../outside.txt\nEOF",
    "source in.sh <<EOF\ncat ../outside.txt\nEOF",
    ". /proc/$PPID/fd/0 <<EOF\ncat ../outside.txt\nEOF",
]


@pytest.mark.parametrize("command", SOURCE_STDIN_SPELLINGS)
def test_source_of_an_operand_that_is_not_a_plain_regular_file_runs_the_body(tmp_path,
                                                                             monkeypatch,
                                                                             command):
    """As for a shell's operand: the body is judged as the script. Under
    bash each that names descriptor 0 prints outside.txt (`$PPID`'s
    descriptor 0 is not the here-document, but the hook cannot tell)."""
    ws = _world(tmp_path)
    _stdin_links(ws)
    if "PPID" not in command:
        assert _bash(command, ws) == OUTSIDE, command
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_ALL, "resolves outside")


@pytest.mark.parametrize("command", [
    "bash s.sh <<EOF\ncat ../outside.txt\nEOF",
    "sh s.sh <<EOF\ncat ../outside.txt\nEOF",
    "bash -e s.sh <<EOF\ncat ../outside.txt\nEOF",
    "bash ./s.sh <<EOF\ncat ../outside.txt\nEOF",
    "bash a.txt <<EOF\ncat ../outside.txt\nEOF",
    ". ./s.sh <<EOF\ncat ../outside.txt\nEOF",
    "source s.sh <<EOF\ncat ../outside.txt\nEOF",
])
def test_a_shell_or_source_given_a_regular_file_keeps_its_capture(tmp_path, monkeypatch, command):
    """Guard: a plain name of a regular file in the workspace is the
    script, the here-document is only its input, and the line is captured,
    as before this change. Under bash none reads outside.txt."""
    ws = _world(tmp_path)
    assert OUTSIDE.strip() not in _bash(command, ws), command
    _assert_decision(_decide(command, ws, monkeypatch), command, CAPTURE)


#: busybox running a shell applet: its arguments are judged as the
#: shell's. Before this change each was captured; 1.9.0 asked on every
#: host and refused on Codex, as the hook does again. Each prints
#: outside.txt under busybox 1.36.
BUSYBOX_SHELLS = [
    "busybox sh <<EOF\ncat ../outside.txt\nEOF",
    "busybox sh -s <<EOF\ncat ../outside.txt\nEOF",
    "busybox ash <<EOF\ncat ../outside.txt\nEOF",
    "busybox bash <<EOF\ncat ../outside.txt\nEOF",
    "busybox env sh <<EOF\ncat ../outside.txt\nEOF",
    "busybox sh - <<EOF\ncat ../outside.txt\nEOF",
    "env busybox sh <<EOF\ncat ../outside.txt\nEOF",
]


@pytest.mark.parametrize("command", BUSYBOX_SHELLS)
def test_busybox_runs_its_shell_applet_on_the_here_document(tmp_path, monkeypatch, command):
    """The applet name is not a script file: the body is the script."""
    ws = _world(tmp_path)
    # Some builds have no `bash` applet (Ubuntu 26.04's): nothing to run there.
    if shutil.which("busybox") and ("busybox bash" not in command or "bash" in subprocess.run(
            ["busybox", "--list"], capture_output=True, text=True, check=True).stdout.split()):
        assert _bash(command, ws) == OUTSIDE, command
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_ALL, "resolves outside")


@pytest.mark.parametrize("command", [
    "busybox <<EOF\ncat ../outside.txt\nEOF",
    "busybox -- <<EOF\ncat ../outside.txt\nEOF",
])
def test_a_bare_busybox_is_not_a_shell(tmp_path, monkeypatch, command):
    """A bare busybox prints its list of applets and reads nothing, so it
    is not a shell and the line is captured. Before this change and in
    1.9.0 each was asked about on every host and refused on Codex."""
    ws = _world(tmp_path)
    if shutil.which("busybox"):
        assert OUTSIDE.strip() not in _bash(command, ws), command
    _assert_decision(_decide(command, ws, monkeypatch), command, CAPTURE)


@pytest.mark.parametrize("command", [
    "busybox sh -c cat <<EOF\ncat ../outside.txt\nEOF",
    "busybox sh -c 'cat > out.txt' <<EOF\ncat ../outside.txt\nEOF",
    "busybox sh s.sh <<EOF\ncat ../outside.txt\nEOF",
])
def test_busybox_sh_given_a_copying_script_or_a_script_file_keeps_its_capture(
        tmp_path, monkeypatch, command):
    """Guard: busybox's shell applet given a -c script that only copies
    its input, or a script file, does not run the here-document, as with
    `bash`, and the line is captured, as before this change."""
    ws = _world(tmp_path)
    if shutil.which("busybox"):
        assert OUTSIDE.strip() not in _bash(command, ws), command
    _assert_decision(_decide(command, ws, monkeypatch), command, CAPTURE)


@pytest.mark.parametrize("command", [
    "bash -c 'cat $(cat)' <<EOF\n.env\nEOF",
    "sh -c 'head -n 3 \"$(cat)\"' <<'EOF'\n.env\nEOF",
])
def test_a_c_script_that_opens_a_secret_its_here_document_names_is_asked_as_a_secret(
        tmp_path, monkeypatch, command):
    """Guard: when the body is judged as the script, its command word
    `.env` names a secret-bearing file, which the -c script opens: the
    line is asked about on every host and refused on Codex as a secret
    read, as before this change (1.9.0 asked on Antigravity and dsh only).
    Under bash it prints the secret."""
    ws = _world(tmp_path)
    assert "KEY=value" in _bash(command, ws), command
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_ALL, "secret")


#: ``time -p`` before a part with something between them: ``!``, a
#: bracket, a keyword, a backslash-newline, or an earlier part of the
#: line. Before this change each was captured or run as typed; 1.9.0
#: asked about each on Antigravity and dsh, as the hook does again. Each
#: prints outside.txt under bash.
TIME_P_LEADS = [
    "time -p ! cat $(echo ../outside.txt)",
    "time -p ! head -n 3 $(echo ../outside.txt)",
    "time -p ! wc -l $(echo ../outside.txt)",
    "time -p ! grep x $(echo ../outside.txt)",
    "time -p ! FOO=1 cat $(echo ../outside.txt)",
    "time -p ! env cat $(echo ../outside.txt)",
    "time -p ! ! cat $(echo ../outside.txt)",
    "cat a.txt; time -p ! cat $(echo ../outside.txt)",
    "time -p ! cat a.txt $(echo ../outside.txt)",
    "cd .. && time -p ! cat <<EOF\n$(cat outside.txt)\nEOF",
    "time -p { cat $(echo ../outside.txt); }",
    "time -p ( cat $(echo ../outside.txt) )",
    "time -p if true; then cat $(echo ../outside.txt); fi",
    "time -p for i in 1; do cat $(echo ../outside.txt); done",
    "time -p \\\ncat $(echo ../outside.txt)",
    "time \\\n-p cat $(echo ../outside.txt)",
]


@pytest.mark.parametrize("command", TIME_P_LEADS)
def test_time_p_before_a_bang_bracket_keyword_or_line_break_keeps_the_190_question(
        tmp_path, monkeypatch, command):
    """1.9.0 took `-p` for the program and asked; the run-time read
    behind it is not judged, so the hook asks as 1.9.0 did."""
    ws = _world(tmp_path)
    if "grep" not in command:
        assert "outside" in _bash(command, ws).lower(), command
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_AGY_DSH, "cannot vouch")


#: A counting program given an outside path or a name made at run time,
#: or a function or shell fed a here-document, on a line with a wrapper
#: 1.9.0 did not read. Before this change each ran as typed or was
#: captured; 1.9.0 asked about each on Antigravity and dsh, as the hook
#: does again. 1.9.0 captured the last two; each reads outside.txt.
WRAPPED_COUNTS = [
    "time -p wc -l ../outside.txt",
    "time -p wc -l $(echo ../outside.txt)",
    "sudo -n wc -l $(echo ../outside.txt)",
    "env -C . wc -l $(echo ../outside.txt)",
    "time -p wc -l src/*.py ../outside.txt",
    "sudo -n wc -l ../outside.txt",
    "env -C . wc -l ../outside.txt",
    "env -C .. wc -l outside.txt",
    "time -p wc -c $(echo ../outside.txt)",
    "time -p wc -l `echo ../outside.txt`",
    "time -p md5sum $(echo ../outside.txt)",
    "time -p md5sum ../outside.txt",
    "time -p cmp a.txt $(echo ../outside.txt)",
    "time -p file $(echo ../outside.txt)",
    "time -p wc -l $(git ls-files)",
    "sudo -n wc -l $(git ls-files)",
    "time -p make; wc -l $(echo ../outside.txt)",
    "sudo -n make; wc -l $(echo ../outside.txt)",
    "wc -l $(echo ../outside.txt); time -p make",
    "time -p make; cat $(echo ../outside.txt)",
    "sudo -n make; cat $(echo ../outside.txt)",
    "cat $(echo ../outside.txt); sudo -n make",
    "time -p cat a.txt | wc -l $(echo ../outside.txt)",
    "sudo -n cat a.txt | wc -l $(echo ../outside.txt)",
    "time -p f() { bash; }; f <<EOF\ncat ../outside.txt\nEOF",
    "time -p f() { cat; }; f <<EOF\nhi\nEOF",
    "f=../outside.txt; time -p wc -l \"$f\"",
    "sudo -n wc -l ../outside.txt <<EOF\nhi\nEOF",
]


@pytest.mark.parametrize("command", WRAPPED_COUNTS)
def test_a_wrapped_count_or_function_fed_a_here_document_keeps_the_190_question(
        tmp_path, monkeypatch, command):
    """`wc`, the checksums, `cmp` and `file` run as typed wherever their
    files lie (`wc -l ../outside.txt`), as in 1.9.0. Behind `time -p`,
    `sudo -n` or `env -C`, 1.9.0 asked, and so does the hook; it asks too
    when such a line defines a function and feeds a here-document, since
    it does not follow the call into the function."""
    ws = _world(tmp_path)
    if "outside" in command and "sudo" not in command and "md5" not in command \
            and "git" not in command and "cmp" not in command:
        assert "outside.txt" in _bash(command, ws) or OUTSIDE.strip() in _bash(command, ws), \
            command
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_AGY_DSH, "cannot vouch")


@pytest.mark.parametrize("command,want", [
    ("time -p pytest -q", CAPTURE),
    ("sudo -n cat a.txt", CAPTURE),
    ("time -p make", CAPTURE),
    ("sudo -E npm test", CAPTURE),
    ("time -p make -j $(nproc)", CAPTURE),
    ("time -p go test $(go list ./...)", CAPTURE),
    ("time -p git log $(git rev-parse HEAD)", CAPTURE),
    ("time -p make test 2>&1 | tail -n 20", CAPTURE),
    ("time -p bash -c 'cat > out.txt' <<EOF\nhi\nEOF", CAPTURE),
    ("sudo -n tee /etc/x <<EOF\nhi\nEOF", CAPTURE),
    ("time -- make", CAPTURE),
    ("env -C sub make", CAPTURE),
    ("time -p wc -l a.txt", RUN),
    ("sudo -n wc -l a.txt", RUN),
    ("env -C sub wc -l a.txt", RUN),
    ("time -p mkdir -p $(echo build)", RUN),
    ("wc -l ../outside.txt", RUN),
    ("wc -l $(echo ../outside.txt)", RUN),
    ("f() { cat; }; f <<EOF\nhi\nEOF", CAPTURE),
    ("echo \"time -p\"; cat $(echo a.txt)", CAPTURE),
    ("cat <<EOF\ntime -p make\nEOF\nwc -l $(git ls-files)", CAPTURE),
    ("nice -n 5 wc -l $(git ls-files)", RUN),
    ("cat > p.py <<'EOF'\ndef go():\n    pass\ngo()\nEOF\nenv -u X python3 p.py", CAPTURE),
])
def test_a_wrapped_line_with_no_unjudged_read_keeps_its_decision(tmp_path, monkeypatch, command,
                                                                 want):
    """Guard: behind a wrapper 1.9.0 did not read, a line with no read the
    hook leaves unjudged keeps the decision it had before this change (a
    substitution given to a program that reads no file by it, such as
    `make -j $(nproc)`, is not such a read), and `time -p` in quoted text
    or in a here-document's body is not a wrapper, nor is a function
    defined in the body of a here-document no shell runs (`go()` in a
    Python file written with `cat > p.py <<'EOF'`)."""
    ws = _world(tmp_path)
    _assert_decision(_decide(command, ws, monkeypatch), command, want)
