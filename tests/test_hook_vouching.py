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


#: (line, a rewrite that gets no question): a part ctx does not vouch for
#: joined to one it would capture, or a shell-state part that prints.
STILL_ASKED = [
    ("git add -A && git status", "ctx run --shell 'git add -A && git status'"),
    ("git pull && npm install", "git pull && ctx run -- npm install"),
    ("mkdir -p out; cat big.log", "mkdir -p out && ctx run -- cat big.log"),
    ("git add .; echo exit=$?", "ctx run --shell 'git add .; echo exit=$?'"),
    ("git add . | grep -v '^$'", "ctx run --shell \"git add . | grep -v '^$'\""),
    ("git fetch && git log --oneline origin/main -5",
     "git fetch && ctx run -- git log --oneline origin/main -5"),
    ("git checkout -b feat && git status", "git checkout -b feat && ctx run -- git status"),
    ('git commit -m "$(cat VERSION)" && git log -1',
     'git commit -m "$(cat VERSION)"; ctx run -- git log -1'),
    ("set -e; git push; git status", "set -e; git push; ctx run -- git status"),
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


@pytest.mark.parametrize("command,rewrite", STILL_ASKED)
def test_a_write_joined_to_a_captured_part_is_still_asked_about(tmp_path, monkeypatch,
                                                                 command, rewrite):
    """The rule stays for a part that prints: each line is asked about on
    Antigravity and dsh with no decision on Claude Code and Codex, where
    1.9.0 ran it as typed, and the rewrite gets no question."""
    ws = _world(tmp_path)
    _assert_decision(_decide(command, ws, monkeypatch), command, ASK_AGY_DSH,
                     "cannot vouch for")
    got = _decide(rewrite, ws, monkeypatch)
    assert got["agy"][0] == "allow" and got["claude-code"][0] in ("none", "allow"), (rewrite, got)
    assert got["codex"][0] in ("none", "allow"), (rewrite, got)


#: A shell with `-c`, or with a script file, given a here-document: the
#: body is the command's input, not the shell's script. 1.9.0 captured
#: each; before this fix the body was judged as a script.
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
    """The body of `bash -c 'cat > out.txt' <<EOF` lands in out.txt as text."""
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
    """What the two lines above and below do under bash."""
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
    ("bash <<EOF\nx\nEOF", True),
    ("bash -s <<EOF\nx\nEOF", True),
    ("bash - <<EOF\nx\nEOF", True),
    ("bash -o pipefail <<EOF\nx\nEOF", True),
    ("bash --norc <<EOF\nx\nEOF", True),
    ("rbash <<EOF\nx\nEOF", True),
    ("bash -c \"$X\" <<EOF\nx\nEOF", True),
    ("bash -c 'cat > x; sh x' <<EOF\nx\nEOF", True),
    ("bash -c 'eval \"$(cat)\"' <<EOF\nx\nEOF", True),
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
    """``split_spans`` marks the command whose here-document is a script."""
    from ctx.shsplit import split_spans

    body: list[bool] = []
    fed: list[bool] = []
    assert split_spans(command, body, fed=fed) is not None
    assert any(f for f, b in zip(fed, body) if not b) is reads, (command, fed)
