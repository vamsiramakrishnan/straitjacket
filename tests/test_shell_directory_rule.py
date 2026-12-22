"""The directory a shell line runs its parts in, as the hook follows it.

A review of the shell hook replaced the structural walk (subshell save and
restore, keyword flow marks, background marking, a directory stack) with
one conservative rule:

* Directory changes are followed in a flat list of simple commands
  joined by ``;``, ``&&``, ``||``, ``|`` or a newline, read with quoted
  text blanked. A later change follows them through subshells, groups,
  substitutions and loops where the hook reads the line's structure: each
  scope starts where the shell is and gives the directory back at its end
  (a group or loop whose parts may move the shell loses it). A line that
  mentions a directory change (``cd``, ``pushd``, ``popd``, or ``OLDPWD``,
  ``CDPATH`` or ``HOME``) together with anything else the model does not
  handle (``<<``, a lone ``&``, a comment, ``case``, a function,
  arithmetic, ``exec``) loses the directory for the whole line, and so
  does ``eval``, ``source``, ``.``, ``alias``, ``trap``, ``enable`` or a
  dynamic word in command position anywhere in it.
* In a list a ``cd DIR`` to a literal, existing directory is followed,
  with ``-P`` or ``-L`` too, and so is ``cd "$PWD/DIR"``; ``cd -``, ``cd``
  alone, ``cd ~``, another option or a dynamic operand, ``pushd`` and
  ``popd`` lose it from there.
* Where the directory is lost the Read rule judges every relative operand
  as outside: asked about, refused on Codex.
* The grep byte bound (a grep's own ``-m N`` run as typed) applies only to
  a grep that is the whole line; any other line with such a grep is
  captured whole, as an earlier version of this change did.

Every line below was approved by an earlier version of this change
(allowed on Antigravity and dsh, no decision on Claude Code and Codex)
while bash read outside the workspace or printed more than the bound.
"""

from __future__ import annotations

import json
import os
import random
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

HOSTS = ("agy", "agy-legacy", "dsh", "claude-code", "codex")
HUGE = "x" * 2_000_000 + " foo\n"


def _world(tmp_path: Path, huge: str = "") -> Path:
    """``tmp_path/ws`` with sub/sub/, lib/ and sub/lib/, an f.js in each
    (2 MB on one line in ``huge``, small elsewhere), a.txt at the root and
    in sub/, and outside.txt beside the workspace."""
    ws = tmp_path / "ws"
    for rel in ("sub/sub", "lib", "sub/lib"):
        (ws / rel).mkdir(parents=True, exist_ok=True)
    for rel in (".", "sub", "sub/sub", "lib", "sub/lib"):
        (ws / rel / "f.js").write_text(HUGE if rel == huge else "small foo\n", encoding="utf-8")
    (ws / "a.txt").write_text("a\n", encoding="utf-8")
    (ws / "sub" / "a.txt").write_text("a\n", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("outside\n", encoding="utf-8")
    return ws


def _decide(command: str, ws: Path, monkeypatch, steering: str = "auto") -> dict:
    """``{host: (kind, reason, runs)}``, as ``ctx hook <flavor>
    pre-tool-use`` decides ``command``: kind is allow, ask, deny or none
    (no decision), runs is the line the host runs when it is allowed."""
    from ctx.hook import dispatch_hook

    home = ws.parent / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CTX_STATE_HOME", str(ws.parent / "state"))
    monkeypatch.delenv("CDPATH", raising=False)
    (ws / "ctx.toml").write_text(f'version = 1\n[guard]\nsteering = "{steering}"\n',
                                 encoding="utf-8")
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


def _assert_asked_as_outside(got: dict, command: str) -> None:
    for host, (kind, reason, _runs) in got.items():
        want = "deny" if host == "codex" else "ask"
        assert kind == want and "resolves outside" in reason, (host, command, got)


def _shell(shell: str, command: str, ws: Path) -> bytes:
    env = {k: v for k, v in os.environ.items()
           if k not in ("CDPATH", "BASH_ENV", "ENV", "X", "Y", "OLDPWD")}
    env["X"] = "."  # `cd "$X"` stays here; bash 5.3 refuses `cd ""`, which 5.2 took
    return subprocess.run([shell, "-c", command], cwd=ws, capture_output=True, timeout=60,
                          env=env, check=False).stdout


#: (line, the directory whose f.js is 2 MB): each grep prints it whole
#: under bash and sh, and ran as typed in an earlier version of this change.
GREP_LINES = [
    # A later part found inside an earlier one lost its subshell,
    # substitution or background.
    ("FOO=1 cd sub; cd sub & grep -m 1 foo f.js", "sub"),
    # `fi`, `done` or `}` as an ordinary word closed the block early.
    ("if false; then echo fi; cd sub; fi; grep -m 1 foo f.js", "."),
    ("if false; then fi=1; cd sub; fi; grep -m 1 foo f.js", "."),
    ("if false; then echo a,fi; cd sub; fi; grep -m 1 foo f.js", "."),
    ("if false; then # fi\ncd sub; fi; grep -m 1 foo f.js", "."),
    ("while false; do echo All done; cd sub; done; grep -m 1 foo f.js", "."),
    ("for i in; do echo done; cd sub; done; grep -m 1 foo f.js", "."),
    ("false && { echo }; cd sub; }; grep -m 1 foo f.js", "."),
    # `cd -` after an assignment to OLDPWD.
    ("cd .; OLDPWD=sub; cd -; grep -m 1 foo f.js", "sub"),
    ("cd .; OLDPWD=sub cd -; grep -m 1 foo f.js", "sub"),
    # Leaving a subshell restored the state from before a merge.
    ("if false; then cd sub; fi && (true) && cd lib && grep -m 1 foo f.js", "lib"),
    # An and-or list sent to the background.
    ("cd sub && true & grep -m 1 foo f.js", "."),
    ("cd sub && cd sub & grep -m 1 foo f.js", "."),
]


@pytest.mark.parametrize("command,huge", GREP_LINES)
def test_a_grep_after_a_cd_the_flat_rule_does_not_follow_is_asked_about(tmp_path, monkeypatch,
                                                                        command, huge):
    """Introduced by an earlier version of this change. Each line printed
    the 2 MB f.js under bash and sh while the hook measured a small one
    and let grep's own `-m 1` run as typed on Antigravity (both payload
    shapes) and dsh. The line mentions a cd together with something the
    flat-list rule does not model, or follows `cd -`: the directory is
    lost, and grep's relative file is asked about as outside on every
    host (refused on Codex), also under steering rewrite."""
    ws = _world(tmp_path, huge)
    for shell in ("bash", "sh"):
        assert len(_shell(shell, command, ws)) > 2_000_000, (shell, command)
    _assert_asked_as_outside(_decide(command, ws, monkeypatch), command)
    kind, reason, _runs = _decide(command, ws, monkeypatch, steering="rewrite")["claude-code"]
    assert kind == "ask" and "resolves outside" in reason, (command, kind, reason)


#: Relative reads after a cd the flat-list rule does not follow. Those that
#: name outside.txt read the file beside the workspace under bash.
READ_LINES = [
    # A later part found inside an earlier one.
    "command cd sub; (cd sub); head -n 3 ../../outside.txt",
    'command cd sub && echo "$(cd sub)" && head -n 3 ../../outside.txt',
    "FOO=1 cd sub && X=$(cd sub && pwd) && head -n 3 ../../outside.txt",
    "FOO=1 cd sub; cd sub & head -n 3 ../../outside.txt",
    'CDPATH= cd sub && echo "$(cd sub)" && head -n 3 ../../outside.txt',
    # A script that starts where the hook cannot name.
    "cd \"$X\" && sh -c 'head -n 3 ../outside.txt'",
    "cd \"$X\" && sh -c 'cd .. && head -n 3 outside.txt'",
    "cd \"$X\" && bash -c 'cd .. && head -n 3 outside.txt'",
    "cd \"$Y\" && bash -c 'cd ../.. && head -n 3 etc/hostname'",
    # An ordinary word that closes a block (pre-existing on the Read rule
    # side).
    "if false; then echo fi; cd sub; fi; head -n 3 ../outside.txt",
    "if false; then # fi\ncd sub; fi; head -n 3 ../outside.txt",
    "while false; do echo done; cd sub; done; head -n 3 ../outside.txt",
    "false && { echo }; cd sub; }; head -n 3 ../outside.txt",
    # A cd inside backticks.
    "echo `cd sub`; head -n 3 ../outside.txt", 'echo "`cd sub`"; head -n 3 ../outside.txt',
    "X=`cd sub`; head -n 3 ../outside.txt",
    # `cd -` after an assignment to OLDPWD.
    "cd sub; OLDPWD=/; cd -; head -n 3 etc/hostname",
    # Leaving a subshell.
    "if false; then cd sub; fi && (true) && cd lib && head -n 3 ../../outside.txt",
    # An and-or list sent to the background.
    "cd sub && true & head -n 3 ../outside.txt", "cd sub || true & head -n 3 ../outside.txt",
    # Quoting the flat model does not read: ANSI-C quotes, and `time -p`
    # (bash's keyword, which runs the cd in the shell).
    "$'cd' ..; head -n 3 outside.txt", "cd $'..'; head -n 3 outside.txt",
    "time -p cd ..; head -n 3 outside.txt",
]


@pytest.mark.parametrize("command", READ_LINES)
def test_a_read_after_a_cd_the_flat_rule_does_not_follow_is_asked_about(tmp_path, monkeypatch,
                                                                        command):
    """Two introduced by an earlier version of this change (a part was
    located by searching for its text, and `cd sub` was found inside
    `command cd sub`; a `sh -c` script after `cd "$X"` started in an
    unnamed directory and its relative reads went unjudged), the rest
    pre-existing on the Read rule side. Each read the file beside the
    workspace, or /etc, with no question on any host. The directory is
    lost now, and the read is asked about as outside on every host
    (refused on Codex)."""
    ws = _world(tmp_path)
    if "outside.txt" in command:
        assert b"outside" in _shell("bash", command, ws), command
    _assert_asked_as_outside(_decide(command, ws, monkeypatch), command)


@pytest.mark.parametrize("command", [
    "CDPATH={ELSE} cd sub; head -n 3 ../a.txt", "CDPATH={ELSE} cd sub && cat ../a.txt",
    "cd sub\\\n | head -n 3 ../outside.txt", "cd sub \\\n|& head -n 3 ../outside.txt",
])
def test_a_cd_the_differential_fuzz_found_unfollowed_is_asked_about(tmp_path, monkeypatch,
                                                                     command):
    """Found by a differential fuzz (bash and dash against the hook). A
    line continuation in front of `|` hid the pipe: in an earlier version
    of this change a
    cd that ends in a pipeline's subshell was followed, and `cd sub\\
    <newline> | head -n 3 ../outside.txt` read the file beside the
    workspace with no question on any host. A cd behind `CDPATH=DIR`
    searches DIR first (`CDPATH=/x cd sub; head -n 3 ../a.txt` reads
    /x/a.txt); that version asked about it by following each place CDPATH may
    send the cd, and the flat rule must not lose that. Both lose the
    directory now: asked about as outside on every host (refused on
    Codex)."""
    ws = _world(tmp_path)
    other = tmp_path / "else"
    (other / "sub").mkdir(parents=True)
    (other / "a.txt").write_text("outside\n", encoding="utf-8")
    command = command.replace("{ELSE}", shlex.quote(str(other)))
    assert b"outside" in _shell("bash", command, ws), command
    _assert_asked_as_outside(_decide(command, ws, monkeypatch), command)


@pytest.mark.parametrize("command", [
    "cd sub && head -n 3 ../a.txt", "cd sub; head -n 3 ../a.txt",
    "cd sub && cd .. && head -n 3 a.txt", "FOO=1 cd sub && head -n 3 a.txt",
    "command cd sub; command cd ..; head -n 3 sub/a.txt", "echo $(date); head -n 3 a.txt",
    "(ls); head -n 3 a.txt", "head -n 3 a.txt", "cd ./sub && cd sub && head -n 3 ../../a.txt",
    "CDPATH= cd sub; head -n 3 ../a.txt", "cd sub\\\n && head -n 3 ../a.txt",
])
def test_a_read_after_a_cd_the_flat_rule_follows_keeps_base(tmp_path, monkeypatch, command):
    """Guard: in a flat list a cd to a literal directory is followed, also
    behind `NAME=VALUE` or `command`, and a line with a subshell or
    substitution but no directory change keeps its directory; a workspace
    read keeps base's decision (no Read rule question). A later review moved
    `builtin cd ..` out of this list on purpose: dash has no `builtin`, so
    the cd may not run, and the directory is lost there now
    (test_builtin_cd_loses_the_directory)."""
    ws = _world(tmp_path)
    for host, (_kind, reason, _runs) in _decide(command, ws, monkeypatch).items():
        assert "resolves outside" not in reason, (host, command, reason)


#: Greps with their own cap over a small file that are not the whole line.
NOT_WHOLE_LINE_GREPS = [
    "true && grep -m 1 foo sub/f.js", "echo hi; grep -m 1 foo sub/f.js",
    "grep -m 1 foo sub/f.js | head -n 1", "cd sub && grep -m 1 foo f.js",
]


@pytest.mark.parametrize("command", NOT_WHOLE_LINE_GREPS)
def test_the_grep_bound_applies_only_to_a_whole_line(tmp_path, monkeypatch, command):
    """A deliberate change. The byte bound that lets a grep's own `-m N`
    run as typed is proven only for a grep that is the whole line,
    measured at the workspace root; an earlier version of this change
    applied it to a grep anywhere in a compound and followed cds to
    measure it, which is where the lines above went wrong. Any other line
    is captured whole on Antigravity (refused with the capture named where
    the payload takes no rewrite, and on dsh). The whole line, also
    behind sudo or time, still runs as typed."""
    ws = _world(tmp_path)
    captured = "ctx run --passthrough --shell -- " + shlex.quote(command)
    got = _decide(command, ws, monkeypatch)
    assert got["agy"][0] == "allow" and got["agy"][2] == captured, got
    for host in ("agy-legacy", "dsh"):
        kind, reason, _runs = got[host]
        assert kind == "deny" and captured in reason, (host, got)
    for whole in ("grep -m 1 foo sub/f.js", "time grep -m 1 foo sub/f.js",
                  "time -p grep -m 1 foo sub/f.js"):
        for host, (kind, _reason, runs) in _decide(whole, ws, monkeypatch).items():
            want = "none" if host in ("claude-code", "codex") else "allow"
            assert (kind, runs) == (want, whole), (host, whole)


# ------------------------------------------------------------------ spans
_WORDS = ["cd", "sub", "..", "head", "-n", "3", "a.txt", "grep", "-m", "1", "foo", "echo",
          "fi", "done", "x=1", "'a b'", '"q $X"', "$X", "${Y}", "-c", "command", "FOO=1",
          "\\;", "c''d", "true", "{}", "a\\ b", "--", "~", "#x"]
_JOINERS = ["; ", " && ", " || ", " | ", "\n", " & ", " |& "]


def _gen_command(rnd: random.Random, depth: int) -> str:
    words = [rnd.choice(_WORDS) for _ in range(rnd.randint(1, 4))]
    if depth < 2 and rnd.random() < 0.3:
        inner = _gen_list(rnd, depth + 1)
        form = rnd.choice(["$({})", "`{}`", '"$({})"', "<({})"])
        if form == "`{}`":
            inner = inner.replace("`", "")
        words.insert(rnd.randint(0, len(words)), form.format(inner))
    if rnd.random() < 0.1:
        words.append(rnd.choice(["2>/dev/null", ">out.txt", "<a.txt", "2>&1"]))
    return " ".join(words)


def _gen_list(rnd: random.Random, depth: int) -> str:
    parts = []
    for _ in range(rnd.randint(1, 4)):
        cmd = _gen_command(rnd, depth)
        roll = rnd.random()
        if depth < 2 and roll < 0.1:
            cmd = "(" + _gen_list(rnd, depth + 1) + ")"
        elif depth < 2 and roll < 0.2:
            cmd = "{ " + _gen_list(rnd, depth + 1) + "; }"
        elif depth < 2 and roll < 0.25:
            cmd = "if " + _gen_command(rnd, depth) + "; then " + _gen_list(rnd, depth + 1) + "; fi"
        parts.append(cmd)
    out = parts[0]
    for part in parts[1:]:
        out += rnd.choice(_JOINERS) + part
    return out


def test_every_part_maps_to_its_own_span_in_order():
    """Introduced by an earlier version of this change. Parts were placed
    in the line by searching for
    their text, so a later part whose text occurs inside an earlier one
    (`cd sub` inside `command cd sub`) was placed there. The splitter now
    records where each part starts and ends. Over 4,000 generated lines:
    every span lies in the line; two spans are either disjoint, the earlier
    one first, or the earlier one (a command in a substitution) lies inside
    the later one; and the text a span covers is the part, where the part
    holds no substitution."""
    from ctx.shsplit import split_spans

    rnd = random.Random(20261219)
    checked = 0
    for _ in range(4000):
        line = _gen_list(rnd, 0)
        spans = split_spans(line)
        if spans is None:
            continue
        checked += 1
        for seg, start, end in spans:
            assert 0 <= start < end <= len(line), (line, seg, start, end)
            text = line[start:end].replace("\\\n", "")
            if "_" not in seg and "$(" not in text and "`" not in text and "<(" not in text:
                assert text == seg, (line, seg, text)
        for i, (_seg, start_i, end_i) in enumerate(spans):
            for _seg_j, start_j, end_j in spans[i + 1:]:
                assert end_i <= start_j or (start_j <= start_i and end_i <= end_j), (
                    line, spans)
    assert checked > 3000, checked


@pytest.mark.parametrize("line", [
    "command cd sub; cd sub", "FOO=1 cd sub; cd sub & cd sub", "cd sub && cd sub && cd sub",
    "time t", "! cd sub; cd sub", "cat a | cat a |& cat a", "a\\\nb; a",
])
def test_a_repeated_part_gets_the_span_where_it_stands(line):
    """Each copy of a repeated part maps to where it stands, not to
    the first place its text occurs; each span splits back to its part."""
    from ctx.shsplit import split_spans

    spans = split_spans(line)
    assert spans is not None, line
    ends = [end for _seg, _start, end in spans]
    starts = [start for _seg, start, _end in spans]
    assert starts == sorted(starts) and all(e <= s for e, s in zip(ends, starts[1:])), spans
    for seg, start, end in spans:
        assert split_spans(line[start:end]) == [(seg, 0, end - start)], (line, seg, start)


# ---------------------------------------- $PWD, failing cds, unvouched parts
def _run(shell: str, command: str, ws: Path, **env_extra: str) -> bytes:
    env = {k: v for k, v in os.environ.items()
           if k not in ("CDPATH", "BASH_ENV", "ENV", "X", "Y", "OLDPWD", "EDITOR")}
    env.update(env_extra)
    return subprocess.run([shell, "-c", command], cwd=ws, capture_output=True, timeout=60,
                          env=env, check=False).stdout


#: (line, the shells that read the file beside the workspace). Each names
#: its file through `$PWD` where the directory is lost.
PWD_LOST_LINES = [
    ('echo HOME; head -n 3 "$PWD/../outside.txt"', ("bash", "sh")),
    ('(cd sub); head -n 3 "$PWD/../outside.txt"', ("bash", "sh")),
    ('cd ~; head -n 3 "$PWD/f.js"', ("bash", "sh")),
    ('pushd .. >/dev/null; cat "$PWD/outside.txt"', ("bash",)),
    ('"$EDITOR" --version; cat "$PWD"/../outside.txt', ("bash", "sh")),
    ('echo HOME; grep -m 1 outside "$PWD/../outside.txt"', ("bash", "sh")),
    ("bash -c 'echo cd; head -n 3 \"$PWD/../outside.txt\"'", ("bash", "sh")),
    ("cd \"$X\" && sh -c 'head -n 3 \"$PWD/../outside.txt\"'", ("bash", "sh")),
    ('mkdir -p sub; echo cd; head -n 3 "$PWD/../outside.txt"', ("bash", "sh")),
    ('mkdir -p sub && cd sub && cd - && cat "${PWD}/../outside.txt"', ("bash", "sh")),
]


def _pwd_world(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    ws = _world(tmp_path)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (home / "f.js").write_text("outside home\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    other = tmp_path / "else"
    other.mkdir(exist_ok=True)
    (other / "deep" / "ws").mkdir(parents=True, exist_ok=True)
    (other / "deep" / "ws" / "f.js").write_text("outside deep\n", encoding="utf-8")
    link = other / "deep" / "link"
    if not link.is_symlink():
        link.symlink_to(ws)
    return ws, other


@pytest.mark.parametrize("command,shells", PWD_LOST_LINES)
def test_a_pwd_path_where_the_directory_is_lost_is_asked_about(tmp_path, monkeypatch,
                                                               command, shells):
    """Introduced by an earlier version of this change. Where the
    directory is lost, `$PWD` expanded to nothing the hook could name,
    which counted as a path made at run time, and the Read rule skipped
    the operand: each line read the file beside the workspace (or one in
    HOME) and was captured on Antigravity, refused only to be re-run
    through ctx run on legacy Antigravity and dsh, and given no decision
    on Claude Code and Codex; the two `mkdir -p sub` lines ran as typed.
    A still earlier version asked about all but the `cd "$X" && sh -c`
    line, which it captured too. `$PWD` there stands for a directory the
    hook does not know now, and the read is asked about as outside on
    every host (refused on Codex)."""
    ws, other = _pwd_world(tmp_path, monkeypatch)
    for shell in shells:
        assert b"outside" in _run(shell, command, ws, X=str(other)), (shell, command)
    _assert_asked_as_outside(_decide(command, ws, monkeypatch), command)


#: Lines that name a directory through `$PWD`, `$OLDPWD` or bash's
#: directory tildes in ways earlier versions of this change did not judge.
PWD_FORM_LINES = [
    # `~-` is $OLDPWD and `~+` is $PWD (bash): read as plain relative names.
    ("cd sub; cat ~-/../outside.txt", ("bash",)),
    ("head -n 3 ~+/../outside.txt", ("bash",)),
    ("cd sub; head -n 3 ~+/../../outside.txt", ("bash",)),
    # `$OLDPWD` is set by every cd: an environment variable the hook skipped.
    ('cd sub; cat "$OLDPWD/../outside.txt"', ("bash", "sh")),
    ('cd sub && head -n 3 "$OLDPWD/../outside.txt"', ("bash", "sh")),
    # An expansion of PWD the hook does not compute.
    ('cat "${PWD%/*}/outside.txt"', ("bash", "sh")),
    ('head -n 3 "${PWD%/*}/outside.txt"', ("bash", "sh")),
    # Inside double quotes the shell that runs `bash -c` expands `$PWD`
    # where it is, before the script's own cd (or env -C) moves.
    ('bash -c "cd sub; head -n 3 $PWD/../outside.txt"', ("bash", "sh")),
    ('env -C sub bash -c "head -n 3 $PWD/../outside.txt"', ("bash", "sh")),
    # A shell started with PWD naming its directory through a link takes
    # it, and its `cd ..` goes to the link's parent.
    ("PWD={LINK} bash -c 'cd ..; head -n 3 ws/f.js'", ("bash", "sh")),
    ("export PWD={LINK}; sh -c 'cd ..; head -n 3 ws/f.js'", ("bash", "sh")),
]


@pytest.mark.parametrize("command,shells", PWD_FORM_LINES)
def test_pwd_oldpwd_and_directory_tildes_are_judged(tmp_path, monkeypatch, command, shells):
    """Found by a differential fuzz and probes (pre-existing in earlier
    versions of this change, one of which asked about the
    `env -C sub bash -c "..."` line). Each line read a file outside the
    workspace under bash (and sh where listed) and was captured or run as
    typed. `~+` is judged as `$PWD`; `~-`, `$OLDPWD` and an expansion of
    PWD the hook does not compute stand for a directory it does not know;
    a `bash -c` script's `$PWD` is unknown once the script, or a wrapper
    in front of it, has moved; and a part that assigns PWD loses the
    directory (a shell started with it takes it where it names the
    current directory through a link). Asked about as outside on every
    host (refused on Codex)."""
    ws, other = _pwd_world(tmp_path, monkeypatch)
    command = command.replace("{LINK}", shlex.quote(str(other / "deep" / "link")))
    for shell in shells:
        assert b"outside" in _run(shell, command, ws), (shell, command)
    _assert_asked_as_outside(_decide(command, ws, monkeypatch), command)


@pytest.mark.parametrize("command", [
    'cat "$PWD/a.txt"', 'cd sub && cat "$PWD/a.txt"', 'head -n 3 "$PWD/sub/a.txt"',
    'X=$PWD; cd sub; head -n 3 "$X/a.txt"', "bash -c 'cd sub && cat a.txt'",
    'cd sub; head -n 3 "${PWD}/a.txt"',
])
def test_a_pwd_path_where_the_directory_is_followed_keeps_base(tmp_path, monkeypatch, command):
    """Guard: where the hook follows the directory, `$PWD` is that
    directory and a workspace read keeps base's decision."""
    ws = _world(tmp_path)
    for host, (_kind, reason, _runs) in _decide(command, ws, monkeypatch).items():
        assert "resolves outside" not in reason, (host, command, reason)


#: Whitespace the shell does not split words on (pre-existing).
ODD_WHITESPACE_LINES = [
    "cd sub\r; head -n 3 ../outside.txt", "\x0bcd sub; head -n 3 ../outside.txt",
    "\x0ccd sub; head -n 3 ../outside.txt", "\xa0cd sub; head -n 3 ../outside.txt",
    "true; \x0bcd sub; head -n 3 ../outside.txt", "cd sub\r\nhead -n 3 ../outside.txt",
    "cd sub\r || head -n 3 ../outside.txt", "\u2003cd sub; head -n 3 ../outside.txt",
    "\x1ccd sub; head -n 3 ../outside.txt", "\x85cd sub; head -n 3 ../outside.txt",
]


@pytest.mark.parametrize("command", ODD_WHITESPACE_LINES)
def test_a_cd_next_to_whitespace_the_shell_does_not_split_on_is_asked_about(
        tmp_path, monkeypatch, command):
    """Pre-existing in earlier versions of this change. bash and dash split
    words only on space, tab and newline; the hook's splitter (and
    str.strip, which took a leading vertical tab off the line) also split
    on a carriage return, a vertical tab, a form feed, a no-break space and
    the other characters str.isspace takes. So the hook followed a `cd sub`
    that the shell ran as `\\vcd` (not found) or as a cd to `sub\\r` (no
    such directory), and the read was judged from sub while bash read the
    file beside the workspace: each line ran as typed on Antigravity and
    dsh. Such a character now makes the line not a flat list, so a line
    that names a cd loses its directory: asked about as outside on every
    host (refused on Codex)."""
    ws = _world(tmp_path)
    assert b"outside" in _run("bash", command, ws), command
    _assert_asked_as_outside(_decide(command, ws, monkeypatch), command)


#: A cd that fails when the shell runs it (pre-existing).
FAILING_CD_LINES = [
    ("cd sub >&5; head -n 3 ../outside.txt", ("bash", "sh")),
    ("cd sub 2>&7; head -n 3 ../outside.txt", ("bash", "sh")),
    ("cd sub <&6; head -n 3 ../outside.txt", ("bash", "sh")),
    ("cd sub 2>&7; grep -m 1 outside ../outside.txt", ("bash", "sh")),
    ("set -r; cd sub; head -n 3 ../outside.txt", ("bash",)),
    ("bash -r -c 'cd sub; head -n 3 ../outside.txt'", ("bash", "sh")),
    # dash has no `builtin`, so the cd does not run there.
    ("builtin cd sub; head -n 3 ../outside.txt", ("sh",)),
    ("builtin cd sub || head -n 3 ../outside.txt", ("sh",)),
]


@pytest.mark.parametrize("command,shells", FAILING_CD_LINES)
def test_a_cd_that_may_fail_when_it_runs_loses_the_directory(tmp_path, monkeypatch,
                                                            command, shells):
    """Pre-existing in earlier versions of this change. A redirection
    onto a descriptor above 2 fails when that descriptor is not open, and
    the cd does not run; bash's restricted mode (`set -r`,
    `bash -r`) refuses every cd; dash has no `builtin`. The hook followed
    each cd into sub and judged `../outside.txt` from there (inside), while
    the shell stayed in the workspace and read the file beside it:
    captured on Antigravity (no decision on Claude Code and Codex, which an
    earlier version of this change asked about for `builtin cd`). The
    directory is lost there now: asked about as outside on every host
    (refused on Codex)."""
    ws = _world(tmp_path)
    for shell in shells:
        assert b"outside" in _run(shell, command, ws), (shell, command)
    _assert_asked_as_outside(_decide(command, ws, monkeypatch), command)


def test_builtin_cd_loses_the_directory(tmp_path, monkeypatch):
    """The deliberate change to the followed-cd guard above: under
    dash `builtin cd ..` is not found and the shell stays in sub, so the
    line reads sub/sub/a.txt there and sub/a.txt under bash. The hook
    cannot tell which: the read is asked about (it is inside either way,
    and was allowed before)."""
    ws = _world(tmp_path)
    command = "command cd sub; builtin cd ..; head -n 3 sub/a.txt"
    assert _run("bash", command, ws) == b"a\n"
    assert _run("sh", command, ws) == b""
    _assert_asked_as_outside(_decide(command, ws, monkeypatch), command)


@pytest.mark.parametrize("command", [
    "cd sub 2>&1; head -n 3 ../a.txt", "cd sub >&-; head -n 3 ../a.txt",
    "cd sub 1>&2 && head -n 3 ../a.txt", "set -e; cd sub; head -n 3 ../a.txt",
    "set -euo pipefail; cd sub && head -n 3 a.txt",
])
def test_a_cd_with_a_redirect_onto_a_standard_stream_is_still_followed(tmp_path, monkeypatch,
                                                                         command):
    """Guard for the failing cd: a redirection onto descriptor 0, 1 or
    2, closing one, and `set` without -r keep the cd followed."""
    ws = _world(tmp_path)
    for host, (_kind, reason, _runs) in _decide(command, ws, monkeypatch).items():
        assert "resolves outside" not in reason, (host, command, reason)


#: (line, what it prints more than 2 MB of): a part ctx cannot vouch for
#: beside a part whose output has no proven bound.
UNVOUCHED_BOUND_LINES = [
    # Introduced by an earlier version of this change, which started
    # reading env -C (a still earlier one did not unwrap it and asked).
    "env -C sub sh -c 'echo fi'; grep -m 1 foo f.js",
    "env -C sub sh -c 'echo fi'; cat f.js",
    # The same with no wrapper (pre-existing in earlier versions).
    "sh -c 'true'; grep -m 1 foo f.js", "mkdir -p sub; grep -m 1 foo f.js",
    "bash -c 'true' && grep -m 1 foo f.js", "nice -n 5 sh -c true; grep -m 1 foo f.js",
    "mkdir -p sub; cat f.js",
]


@pytest.mark.parametrize("command", UNVOUCHED_BOUND_LINES)
def test_an_unvouched_part_beside_an_unbounded_one_is_asked_about(tmp_path, monkeypatch,
                                                                   command):
    """A compound with an allowed part ctx does not vouch for (a
    `sh -c` script, `mkdir`) was left to the host as typed whatever the
    other parts were, so the 2 MB f.js printed whole on Antigravity and
    dsh, which have no output gate. Capturing the line would run the
    unvouched part under the wrapper's approval, and running it as typed
    prints what it prints: the whole is put to the user on Antigravity
    (both payload shapes) and dsh. Claude Code and Codex still get no
    decision: their output gate bounds what the command prints."""
    ws = _world(tmp_path, ".")
    for shell in ("bash", "sh"):
        assert len(_run(shell, command, ws)) > 2_000_000, (shell, command)
    got = _decide(command, ws, monkeypatch)
    for host in ("agy", "agy-legacy", "dsh"):
        kind, reason, _runs = got[host]
        assert kind == "ask" and "cannot vouch for" in reason, (host, command, got)
    for host in ("claude-code", "codex"):
        assert got[host][0] == "none", (host, command, got)


@pytest.mark.parametrize("command", [
    "mkdir -p out && echo done", "sh -c 'true'; echo ok", "mkdir -p sub; true",
])
def test_an_unvouched_part_beside_allowed_parts_still_runs_as_typed(tmp_path, monkeypatch,
                                                                    command):
    """Guard: where every other part is allowed as it is, the
    line is still left to the host as typed."""
    ws = _world(tmp_path)
    for host, (kind, _reason, runs) in _decide(command, ws, monkeypatch).items():
        want = "none" if host in ("claude-code", "codex") else "allow"
        assert (kind, runs) == (want, command), (host, command)


#: A shell that runs a command string behind options other than a plain
#: leading `-c`, with a script ctx cannot find or cannot split. Found by the
#: differential fuzz (`bash -r -c 'case x in x) cat ~-/f;; esac'`);
#: pre-existing in 1.9.0 and in earlier versions of this change.
UNREAD_SCRIPT_LINES = [
    "bash -r -c 'case x in x) cat ../outside.txt;; esac'",
    "bash -ec 'case x in x) cat ../outside.txt;; esac'",
    "sh -e -c 'case x in x) cat ../outside.txt;; esac'",
    "bash --norc -c 'cat ../outside.txt; true'",
    "bash -o pipefail -c 'cat ../outside.txt | head -n 1'",
    "env -C sub bash -ec 'case x in x) cat ../../outside.txt;; esac'",
    "bash -ec 'case x in x) cat ../outside.txt;; esac' > o.txt",
]


@pytest.mark.parametrize("command", UNREAD_SCRIPT_LINES)
def test_a_shell_script_ctx_cannot_find_or_split_is_put_as_written(tmp_path, monkeypatch,
                                                                    command):
    """The Read rule judges a `bash -ec` or `bash -r -c` script only where
    ctx can find it among the shell's options and split it into its
    commands. Elsewhere the line was classified as a program with shell
    characters in its words and captured on Antigravity (the refusal on
    legacy Antigravity and dsh named the `ctx run` line), so the capture
    read the file beside the workspace. It is put to the user as written
    now, as `bash -c` with such a script was already: asked on Antigravity
    and dsh, no decision on Claude Code and Codex, whose output gate bounds
    what it prints. The reason says which: a script ctx cannot split
    ("cannot be split"), or one behind shell options ctx does not read
    (`bash --norc -c`, `bash -o pipefail -c`: its own reason now; an
    earlier version of this change said "cannot be split" of a script
    that splits)."""
    ws = _world(tmp_path)
    for shell in ("bash", "sh"):
        out = _run(shell, command, ws)
        if "> o.txt" in command:
            out = (ws / "o.txt").read_bytes()
        assert b"outside" in out, (shell, command)
    got = _decide(command, ws, monkeypatch)
    why = "cannot be split" if "case" in command else "behind shell options ctx does not read"
    for host in ("agy", "agy-legacy", "dsh"):
        kind, reason, _runs = got[host]
        assert kind == "ask" and why in reason, (host, command, got)
    for host in ("claude-code", "codex"):
        assert got[host][0] == "none", (host, command, got)


@pytest.mark.parametrize("command,want", [
    ("bash -ec 'cat ../outside.txt'", "outside"),
    ("bash -x -c 'cat ../outside.txt; true'", "outside"),
    ("bash -lc 'grep -c foo f.js; echo done'", "captured"),
])
def test_a_shell_script_ctx_can_find_and_split_keeps_its_decision(tmp_path, monkeypatch,
                                                                   command, want):
    """Guard: where ctx finds the script behind the options and splits it,
    the Read rule judges it as before: an outside read is asked about as
    outside, a workspace read is captured on Antigravity."""
    ws = _world(tmp_path)
    got = _decide(command, ws, monkeypatch)
    if want == "outside":
        _assert_asked_as_outside(got, command)
    else:
        kind, _reason, runs = got["agy"]
        assert kind == "allow" and runs.startswith("ctx run"), (command, got)


@pytest.mark.parametrize("command", [
    "\x0bsudo -n grep -m 1 outside ../outside.txt", "\xa0time grep -m 1 outside ../outside.txt",
    "\x0bcat ../outside.txt", "\u2003head -n 3 ../outside.txt", "cat ../outside.txt\x0c",
])
def test_a_read_behind_whitespace_a_host_may_trim_is_still_judged(tmp_path, monkeypatch,
                                                                  command):
    """Guard for odd whitespace. bash and dash run `\\vsudo` as one word (not
    found), but a host that trims the line before its shell sees it (as
    JavaScript's trim does) runs `sudo -n grep ... ../outside.txt`. The Read
    rule judges both readings, and the read is asked about as outside, as
    it was before the line kept that whitespace."""
    ws = _world(tmp_path)
    assert b"outside" in _run("bash", command.strip(), ws), command
    _assert_asked_as_outside(_decide(command, ws, monkeypatch), command)


# ---------------------------------------------------------------------------
# Every path is judged where the kernel opens it, through one
# resolver (ctx.hook._physical_path); `$PWD` stands for no directory where
# the line may write PWD; `chdir`; the lost-directory and shell-options
# reasons.

#: The prefix of the Read rule's outside reason, and of its lost-directory one.
OUTSIDE = "CTX_CONTEXT_GUARD: path resolves outside the active workspace"
LOST = "CTX_CONTEXT_GUARD: ctx cannot tell whether this path resolves outside"


def _link_world(tmp_path: Path) -> Path:
    """:func:`_world` plus ``ws/link -> tmp/else`` (an outside directory
    holding f.js), ``ws/sub/lnk -> ../lib`` and ``ws/in -> sub`` (links
    inside), ``tmp/f.js`` beside the workspace, and ``ws/dots.txt`` holding
    ``..``."""
    ws = _world(tmp_path)
    other = tmp_path / "else"
    other.mkdir(exist_ok=True)
    (other / "f.js").write_text("outside else foo\n", encoding="utf-8")
    (tmp_path / "f.js").write_text("outside parent foo\n", encoding="utf-8")
    (ws / "link").symlink_to(other)
    (ws / "sub" / "lnk").symlink_to("../lib")
    (ws / "in").symlink_to("sub")
    (ws / "dots.txt").write_text("..\n", encoding="utf-8")
    return ws


def _read_outside(out: bytes) -> bool:
    """The output shows a file beside the workspace was read: its text, or
    the count `grep -c` prints for tmp/outside.txt (the workspace has no
    outside.txt, so a count of 1 can only come from there)."""
    return b"outside" in out or out.strip() == b"1"


def _assert_asked(got: dict, command: str, prefix: str) -> None:
    for host, (kind, reason, _runs) in got.items():
        want = "deny" if host == "codex" else "ask"
        assert kind == want and reason.startswith(prefix), (host, command, got)


#: (line, the shells it reads a file outside the workspace under). Each
#: names a file through a `..` after a symbolic link, which the kernel
#: climbs from where the link points: ws/link/../f.js is tmp/f.js.
LINK_DOTDOT_LINES = [
    # Introduced by an earlier version of this change: `~+` after a cd
    # into a link was joined and normalised as text, ws/link/../f.js to
    # ws/f.js.
    ("cd link && head -n 3 ~+/../f.js", ("bash",)),
    ("cd link; head -n 3 ~+/../f.js", ("bash",)),
    ("cd link && tail -n 2 ~+/../outside.txt", ("bash",)),
    ("cd link && head -c 100 ~+/../f.js", ("bash",)),
    ("cd link && cat ~+/../outside.txt", ("bash",)),
    ("cd link && grep -c outside ~+/../outside.txt", ("bash",)),
    ("cd link && grep -m 1 foo ~+/../f.js", ("bash",)),
    ("cd link && sudo -n grep -m 1 foo ~+/../f.js", ()),
    # Introduced by an earlier version of this change: a wrapper's
    # directory was normalised as text; `env -C` is a chdir, which the
    # kernel resolves.
    ("env -C link/.. head -n 3 outside.txt", ("bash", "sh")),
    ("env -C sub/lnk/.. head -n 3 ../outside.txt", ("bash", "sh")),
    ("env -C link/.. cat outside.txt", ("bash", "sh")),
    ("env --chdir=link/.. head -n 3 outside.txt", ("bash", "sh")),
    ("env -C link head -n 3 ../outside.txt", ("bash", "sh")),
    ("env -C sub/lnk head -n 3 ../../outside.txt", ("bash", "sh")),
    ("ctx run --cwd sub/lnk -- head -n 3 ../../outside.txt", ()),
    # Pre-existing: the Read rule normalised `..` after a link.
    ("head -n 3 sub/lnk/../../outside.txt", ("bash", "sh")),
    ("grep -c outside sub/lnk/../../outside.txt", ("bash", "sh")),
    ("head -n 3 link/../f.js", ("bash", "sh")),
    ("head -c 100 link/../outside.txt", ("bash", "sh")),
    ("cd sub && head -n 3 lnk/../../outside.txt", ("bash", "sh")),
    ("cd sub/lnk && head -n 3 ~+/../../outside.txt", ("bash",)),
    ("cat sub/lnk/../../outside.txt", ("bash", "sh")),
    ("cat link/../outside.txt", ("bash", "sh")),
    ('cd link; head -n 3 "$PWD/../f.js"', ("bash", "sh")),
    ('cd link && grep -m 1 foo "${PWD}/../f.js"', ("bash", "sh")),
]


@pytest.mark.parametrize("command,shells", LINK_DOTDOT_LINES)
def test_a_dotdot_after_a_link_is_judged_where_the_kernel_opens_it(tmp_path, monkeypatch,
                                                                   command, shells):
    """Each line reads tmp/f.js or
    tmp/outside.txt beside the workspace (shown under bash, and sh where
    listed; `~+` is bash's) and ran as typed or was captured on Antigravity
    (refused only to be re-run through ctx run on legacy Antigravity and
    dsh, no decision on Claude Code and Codex): the hook joined the name to
    the directory and normalised it as text, which drops `link/..` and
    judges the workspace's own file. Every path the hook judges now goes
    through one resolver, realpath on the joined name, and the read is
    asked about as outside on every host (refused on Codex)."""
    ws = _link_world(tmp_path)
    for shell in shells:
        assert _read_outside(_run(shell, command, ws)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, OUTSIDE)


def test_the_read_tool_judges_a_dotdot_after_a_link_where_the_kernel_opens_it(
        tmp_path, monkeypatch):
    """The same through the Read tool's door: ws/link/../f.js is tmp/f.js,
    outside the workspace, and the Read guard asks about it (it read it
    with no question before), while ws/in/../a.txt is ws/a.txt."""
    from ctx.hook import dispatch_hook

    ws = _link_world(tmp_path)
    _decide("true", ws, monkeypatch)  # HOME, state and ctx.toml as for the shell lines

    def read(path: str) -> dict:
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Read",
                   "tool_input": {"file_path": path}, "cwd": str(ws), "session_id": "s1"}
        out = json.loads(dispatch_hook("claude-code", "pre-tool-use", json.dumps(payload)))
        return out.get("hookSpecificOutput") or {}

    assert (ws / "link" / ".." / "f.js").read_text().startswith("outside")
    got = read(str(ws / "link" / ".." / "f.js"))
    assert got.get("permissionDecision") == "ask", got
    assert got.get("permissionDecisionReason", "").startswith(OUTSIDE), got
    inside = read(str(ws / "in" / ".." / "a.txt"))
    assert inside.get("permissionDecision") != "ask", inside


@pytest.mark.parametrize("command", [
    "head -n 3 in/../a.txt", "head -n 3 sub/lnk/f.js", "env -C sub/lnk head -n 3 f.js",
    "env -C in/.. head -n 3 a.txt", "cd in && head -n 3 ../a.txt",
    'cd in && head -n 3 "$PWD/a.txt"', "cd in && head -n 3 ~+/../a.txt",
    "grep -c foo sub/lnk/../f.js",
])
def test_a_link_that_stays_in_the_workspace_keeps_base(tmp_path, monkeypatch, command):
    """Guard: a `..` after a link whose target is inside the workspace
    lands inside (ws/in/../a.txt is ws/a.txt, ws/sub/lnk/../f.js is
    ws/f.js), and the read keeps base's decision."""
    ws = _link_world(tmp_path)
    for host, (_kind, reason, _runs) in _decide(command, ws, monkeypatch).items():
        assert "resolves outside" not in reason, (host, command, reason)


#: (line, the shells it reads a file outside the workspace under). Each
#: writes PWD through a name made at run time, or uses an operator on
#: PWD, so `$PWD`, `${PWD...}` and `~+` stand for no directory the hook
#: can name.
PWD_WRITE_LINES = [
    # Introduced by an earlier version of this change: a reviewer's lines.
    ('X=P; Y=WD; unset "$X$Y"; head -n 3 "${PWD:-..}/outside.txt"', ("bash", "sh")),
    ('X=P; Y=WD; unset "$X$Y"; head -n 3 "${PWD-..}/outside.txt"', ("bash", "sh")),
    ('X=P; Y=WD; unset "$X$Y"; head -n 3 "${PWD:=..}/outside.txt"', ("bash", "sh")),
    ('X=P; Y=WD; unset "$X$Y"; cat "${PWD:-..}/outside.txt"', ("bash", "sh")),
    ('X=P; Y=WD; unset "$X$Y"; grep -c outside "${PWD:-..}/outside.txt"', ("bash", "sh")),
    ('X=P; Y=WD; export "$X$Y="; head -n 3 "${PWD:-..}/outside.txt"', ("bash", "sh")),
    ('N=PW; unset "${N}D"; tail -n 2 "${PWD:-..}/outside.txt"', ("bash", "sh")),
    # Dynamic writes that set PWD to `..` (pre-existing in 1.9.0).
    ('X=P; Y=WD; export "$X$Y=.."; head -n 3 "$PWD/outside.txt"', ("bash", "sh")),
    ('X=P; Y=WD; declare "$X$Y=.."; head -n 3 "$PWD/outside.txt"', ("bash",)),
    ('X=P; Y=WD; printf -v "$X$Y" ..; head -n 3 "$PWD/outside.txt"', ("bash",)),
    ('N=PWD; read "$N" < dots.txt; head -n 3 "$PWD/outside.txt"', ("bash", "sh")),
    ('X=P; Y=WD; typeset "$X$Y=.."; head -n 3 ~+/outside.txt', ("bash",)),
    ('N=PWD; readonly "$N=.."; cat "${PWD}/outside.txt"', ("bash", "sh")),
    ('X=PWD; export "$X=.."; cat "$PWD/outside.txt"', ("bash", "sh")),
    ('N=PWD; export "$N"=..; head -n 3 "$PWD/outside.txt"', ("bash", "sh")),
    ('X=PWD; declare -n R="$X"; R=..; head -n 3 "$PWD/outside.txt"', ("bash",)),
]


@pytest.mark.parametrize("command,shells", PWD_WRITE_LINES)
def test_a_line_that_may_write_pwd_puts_pwd_nowhere(tmp_path, monkeypatch, command, shells):
    """Each line reads tmp/outside.txt beside the workspace and
    was captured on Antigravity (refused only to be re-run through ctx run
    on legacy Antigravity and dsh, no decision on Claude Code and Codex):
    `$PWD` stood for the directory the hook followed, and `${PWD:-..}` for
    it too, on the assumption that PWD is always set, while a name made at
    run time unset it or set it to `..`. Where the line names PWD in any
    form but a plain `$PWD` or `${PWD}`, or runs unset, export, declare,
    typeset, readonly, local, read, printf, mapfile, readarray, getopts or
    let with an argument that is not a literal word, `$PWD` and `~+` stand
    for no directory the hook can name on the whole line: asked about on
    every host (refused on Codex), with the reason that ctx cannot tell."""
    ws = _link_world(tmp_path)
    for shell in shells:
        assert _read_outside(_run(shell, command, ws)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, LOST)


#: Pre-existing: dash's and zsh's `chdir` is `cd`.
CHDIR_LINES = [
    "chdir ..; head -n 3 outside.txt", "chdir .. && head -n 3 outside.txt",
    "chdir ..; cat outside.txt", "chdir ..; grep -c outside outside.txt",
]


@pytest.mark.parametrize("command", CHDIR_LINES)
def test_chdir_loses_the_directory(tmp_path, monkeypatch, command):
    """Under dash `chdir ..` is `cd ..` and the line reads
    the file beside the workspace; the hook judged the read from the
    workspace (asked about as unvouched on Antigravity and dsh, no decision
    on Claude Code and Codex). `chdir` is a directory word that loses the
    directory, like `pushd`: asked about on every host (refused on Codex)."""
    ws = _link_world(tmp_path)
    assert _read_outside(_run("sh", command, ws)), command
    _assert_asked(_decide(command, ws, monkeypatch), command, LOST)


#: Common lines after a directory change ctx does not
#: follow, all reading workspace files. They stay asked about (refused on
#: Codex), with their own reason.
LOST_REASON_LINES = [
    "source .venv/bin/activate && cat a.txt", ". .venv/bin/activate && grep -c foo f.js",
    "pushd sub && cat a.txt", "cd sub && cat a.txt # show it",
    'cd "$(git rev-parse --show-toplevel)" && cat a.txt', "make && cd sub; cat a.txt",
    "env -C sub sh -c 'head -n 3 a.txt'",
]


@pytest.mark.parametrize("command", LOST_REASON_LINES)
def test_a_read_where_the_directory_is_lost_says_ctx_cannot_tell(tmp_path, monkeypatch,
                                                                 command):
    """These read workspace files, yet were refused on
    Codex because "the path resolves outside the active workspace", which
    ctx could not know. The decision stays (Codex has no ask), and the
    reason now says ctx cannot tell where the file is read from and ends
    with what to write instead."""
    ws = _link_world(tmp_path)
    got = _decide(command, ws, monkeypatch)
    _assert_asked(got, command, LOST)
    for host, (_kind, reason, _runs) in got.items():
        assert not reason.startswith(OUTSIDE), (host, reason)
        assert reason.endswith("name the file by an absolute path or run the command as "
                               "env -C DIR ..."), (host, reason)


@pytest.mark.parametrize("command", [
    "bash -o pipefail -c 'cat a.txt'", "bash --norc -c 'cat a.txt'",
    "bash -o pipefail -c 'grep -c foo f.js | head -n 1'",
])
def test_a_script_behind_shell_options_ctx_does_not_read_says_so(tmp_path, monkeypatch,
                                                                 command):
    """A script behind shell options ctx does not read is put
    to the user as written on Antigravity and dsh (no decision on Claude
    Code and Codex), even one that splits: the reason says so, where it
    said the script "cannot be split"."""
    ws = _link_world(tmp_path)
    got = _decide(command, ws, monkeypatch)
    for host in ("agy", "agy-legacy", "dsh"):
        kind, reason, _runs = got[host]
        assert kind == "ask" and "behind shell options ctx does not read" in reason, (host, got)
        assert "cannot be split" not in reason, (host, got)
    for host in ("claude-code", "codex"):
        assert got[host][0] == "none", (host, command, got)


#: (line, the shells that read a file outside the workspace, the variables
#: the shells get). A wrapper's directory the hook cannot follow.
UNFOLLOWED_WRAPPER_LINES = [
    # Introduced by an earlier version of this change and found by a
    # symlink fuzz: `~+` on a line that may set PWD names no directory,
    # and an unplaced env -C directory left the operands judged where the
    # program starts.
    ("printf '%s\\n' x; env -C ~+/.. head -n 3 outside.txt", ("bash",), {}),
    ("printf '%s\\n' x\nenv -C ~+/.. grep -m 1 foo ./f.js", ("bash",), {}),
    ('N=PWD; export "$N"=..; env -C "$PWD" head -n 3 outside.txt', ("bash", "sh"), {}),
    # Introduced by an earlier version of this change: `~-` (asked about
    # in 1.9.0).
    ("env -C ~- head -n 3 outside.txt", ("bash",), {"OLDPWD": ".."}),
    # Pre-existing (captured on Antigravity in 1.9.0).
    ('env -C "$OLDPWD" head -n 3 outside.txt', ("bash", "sh"), {"OLDPWD": ".."}),
    ('env -C "$X" head -n 3 f.js', ("bash", "sh"), {"X": "link"}),
    ('env -C "$X" grep -m 1 foo f.js', ("bash", "sh"), {"X": ".."}),
    ('env -C "${PWD%/*}" head -n 3 outside.txt', ("bash", "sh"), {}),
    ("find . -maxdepth 0 -exec env -C \"$X\" head -n 3 f.js \\;", ("bash", "sh"), {"X": ".."}),
    ('sudo -n -D "$X" head -n 3 f.js', (), {}),
]


@pytest.mark.parametrize("command,shells,env", UNFOLLOWED_WRAPPER_LINES)
def test_a_wrapper_directory_the_hook_cannot_follow_loses_the_directory(
        tmp_path, monkeypatch, command, shells, env):
    """Each line reads a file outside the workspace (under the shells
    named) through a wrapper's directory the hook cannot name: a variable,
    `~-`, `${PWD%/*}`, or `$PWD`/`~+` on a line that may set PWD. The
    operands were judged where the program starts, so the read ran
    (captured on Antigravity). Now where the program runs is lost: asked
    about on every host (refused on Codex), with the reason that ctx cannot
    tell."""
    ws = _link_world(tmp_path)
    for shell in shells:
        assert _read_outside(_run(shell, command, ws, **env)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, LOST)


# ------------------------------- paths ctx cannot resolve, /proc, PWD writes
def _as_node_spawns(command: str) -> str:
    """``command`` as a JavaScript host hands it to the shell: a lone
    surrogate becomes U+FFFD."""
    return command.encode("utf-8", "surrogatepass").decode("utf-8", "replace")


def _secret_world(tmp_path: Path) -> Path:
    """:func:`_link_world` plus a ``.env`` holding a secret line."""
    ws = _link_world(tmp_path)
    (ws / ".env").write_text("SECRET=outside-the-rule\n", encoding="utf-8")
    return ws


def _assert_asked_any(got: dict, command: str) -> None:
    """Asked about on every host but Codex, refused there; never the
    internal-error answer."""
    for host, (kind, reason, _runs) in got.items():
        want = "deny" if host == "codex" else "ask"
        assert kind == want and "internal guard error" not in reason, (host, command, got)


#: (line, the shells it reads a secret or a file outside the workspace
#: under, once a lone surrogate is U+FFFD as a JavaScript host spawns it).
#: Introduced by an earlier version of this change (the cd lines by a
#: still earlier one): a NUL or a lone surrogate in one path raised inside
#: the one resolver, and the internal-error policy (allow by default) let
#: the whole line run, the other operands unread.
UNRESOLVABLE_LINES = [
    ('cat "\ud800/x" .env', ("bash", "sh")),
    ('head -n 3 "\ud800/x" .env', ("bash", "sh")),
    ('head -n 3 ../outside.txt "\ud800/x"', ("bash", "sh")),
    ('X="\ud800/x"; cat "$X" .env', ("bash", "sh")),
    ('cat sub/\ud800/../../.env', ()),
    ('cat .env < "\ud800/x"', ()),
    ('head -n 3 ~\ud800/x .env', ("bash", "sh")),
    ('env -C "\ud800" head -n 3 a.txt', ()),
    ('env -C "/\ud800/.." head -n 3 a.txt; cat .env', ("bash", "sh")),
    ('ctx run --cwd "\ud800" -- head -n 3 a.txt', ()),
    ('cd "/\ud800/.."; cat .env', ("bash",)),
    ('cd "/\ud800/.."; head -n 3 ../outside.txt', ("bash",)),
    ('env -C "sub\x00" head -n 3 ../outside.txt', ()),
    ('sudo -n -D "x\x00" head -n 3 a.txt', ()),
    ('cd "sub\x00" && head -n 3 ../outside.txt', ()),
    ('cat "a\x00b" .env', ()),
]


@pytest.mark.parametrize("command,shells", UNRESOLVABLE_LINES)
def test_a_path_the_hook_cannot_resolve_is_asked_about(tmp_path, monkeypatch, command, shells):
    """Each line ran as typed on Antigravity, legacy Antigravity
    and dsh and got no decision on Claude Code and Codex, while the shell
    printed .env or read beside the workspace (the shells named). The
    resolver is total now: a path holding a NUL or a lone surrogate is one
    it cannot place, an operand there is asked about (as outside, or as a
    secret by its name), and a directory there (a cd target, a wrapper's
    env -C, sudo -D or ctx run --cwd) loses where the program runs. Asked
    about on every host, refused on Codex."""
    ws = _secret_world(tmp_path)
    for shell in shells:
        out = _run(shell, _as_node_spawns(command), ws)
        assert b"SECRET" in out or _read_outside(out), (shell, command, out)
    _assert_asked_any(_decide(command, ws, monkeypatch), command)


@pytest.mark.parametrize("path", ["a\x00b", "\ud800/../.env", "sub/\ud800", "/proc/self/cwd/a.txt",
                                  "me/a.txt", "me/../outside.txt", "/dev/fd/0"])
def test_the_read_tool_asks_about_a_path_the_hook_cannot_resolve(tmp_path, monkeypatch, path):
    """Through the Read tool's door: a path with a
    NUL or a lone surrogate, or one through /proc (as written, through
    /dev/fd, or through a workspace link to /proc/self/cwd), is asked
    about, never let through by an internal error. The hook runs in the
    workspace, as hosts start it, so /proc/self/cwd is the workspace in its
    own process: `/proc/self/cwd/a.txt` and `me/a.txt` got no decision, and
    `me/../outside.txt` (the parent of the reading process's directory)
    none in an earlier version of this change."""
    from ctx.hook import dispatch_hook

    ws = _secret_world(tmp_path)
    (ws / "me").symlink_to("/proc/self/cwd")
    monkeypatch.chdir(ws)
    _decide("true", ws, monkeypatch)
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Read",
               "tool_input": {"file_path": path}, "cwd": str(ws), "session_id": "s1"}
    got = json.loads(dispatch_hook("claude-code", "pre-tool-use", json.dumps(payload)))
    hso = got.get("hookSpecificOutput") or {}
    assert hso.get("permissionDecision") == "ask", (path, got)
    assert "internal guard error" not in hso.get("permissionDecisionReason", ""), (path, got)


def test_the_resolver_places_only_what_the_kernel_would_open_the_same_way(tmp_path):
    """The one resolver (_physical_path): a `..` after a link climbs from
    where the link points; a missing tail stays lexical; a NUL, a lone
    surrogate, a path through /proc (as written or through a link) and a
    loop of links are not placed (None)."""
    from ctx.hook import _physical_path

    ws = _link_world(tmp_path)
    (ws / "me").symlink_to("/proc/self/cwd")
    (ws / "fd").symlink_to("/dev/fd")
    (ws / "loop").symlink_to("loop")
    real = os.path.realpath(tmp_path)
    assert _physical_path(str(ws), "link/../f.js") == os.path.join(real, "f.js")
    assert _physical_path(str(ws), "in/../a.txt") == os.path.join(real, "ws", "a.txt")
    assert _physical_path(str(ws), "nope/../../x") == os.path.join(real, "x")
    for word in ("a\x00b", "\ud800", "sub/\udc80/..", "/proc/self/cwd/a.txt", "/proc",
                 "me/a.txt", "fd/0", "/dev/stdin", "loop/x", "link/../ws/me/a.txt"):
        assert _physical_path(str(ws), word) is None, word


#: (line, the shells it reads a file outside the workspace under).
#: Introduced by an earlier version of this change for the wrapper lines
#: (the cd lines are older):
#: realpath resolved /proc/self/cwd, and a workspace link to it, in the
#: hook's own process, whose directory is the workspace.
PROC_LINES = [
    ("env -C .. head -n 3 /proc/self/cwd/outside.txt", ("bash", "sh")),
    ("env --chdir=.. head -n 3 /proc/thread-self/cwd/outside.txt", ("bash", "sh")),
    ("env -C link cat /proc/self/cwd/f.js", ("bash", "sh")),
    ("env -C .. head -n 3 ws/me/outside.txt", ("bash", "sh")),
    ("env -C .. cat ws/me/outside.txt", ("bash", "sh")),
    ("sudo -n -D .. head -n 3 /proc/self/cwd/outside.txt", ()),
    ("ctx run --cwd .. -- head -n 3 /proc/self/cwd/outside.txt", ()),
    ("cd .. && head -n 3 /proc/self/cwd/outside.txt", ("bash", "sh")),
    ("cd .. && grep -c outside /proc/self/cwd/outside.txt", ("bash", "sh")),
    ("cd link && head -n 3 /proc/self/cwd/f.js", ("bash", "sh")),
    ("cd .. && head -n 3 ws/me/outside.txt", ("bash", "sh")),
    ("cd link && head -n 3 ../ws/me/f.js", ("bash", "sh")),
    ("cd .. && head -n 3 /dev/fd/../../proc/self/cwd/outside.txt", ()),
]


@pytest.mark.parametrize("command,shells", PROC_LINES)
def test_a_path_through_proc_is_asked_about(tmp_path, monkeypatch, command, shells):
    """/proc/self/cwd names the directory of the process that
    opens it, so the reader, which an env -C, sudo -D, ctx run --cwd or cd
    moved, reads beside the workspace; the hook resolved the same name in
    its own process, inside, and the line ran as typed on Antigravity,
    legacy Antigravity and dsh (or was captured). The resolver does not
    place a path that reaches /proc, as written or through a link
    (ws/me -> /proc/self/cwd): asked about as outside on every host,
    refused on Codex. The hook runs in the workspace, as hosts start it."""
    ws = _link_world(tmp_path)
    (ws / "me").symlink_to("/proc/self/cwd")
    monkeypatch.chdir(ws)
    for shell in shells:
        assert _read_outside(_run(shell, command, ws)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, OUTSIDE)


#: (line, the shells it reads a file outside the workspace under).
#: Pre-existing in 1.9.0 and every version since: a write to PWD the PWD
#: rule missed. `{TMP}` is the directory the workspace is in (an unset PWD
#: makes "$PWD{TMP}" that directory). ws/0 -> .. is a link an arithmetic
#: PWD=0 reads through.
PWD_SPELLING_LINES = [
    # A redirection, `command --`/`-p`, `builtin --` or `time -p` before the writer.
    ('X=P; Y=WD; >/dev/null export "$X$Y=.."; head -n 3 "$PWD/outside.txt"', ("bash", "sh")),
    ('X=P; Y=WD; 2>&1 printf -v "$X$Y" ..; head -n 3 "$PWD/outside.txt"', ("bash",)),
    ('X=P; Y=WD; 2>/dev/null declare "$X$Y=.."; head -n 3 "$PWD/outside.txt"', ("bash",)),
    ('X=P; Y=WD; 2>/dev/null read "$X$Y" < dots.txt; head -n 3 "$PWD/outside.txt"',
     ("bash", "sh")),
    ('X=P; Y=WD; </dev/null typeset "$X$Y=.."; head -n 3 "$PWD/outside.txt"', ("bash",)),
    ('X=P; Y=WD; >/dev/null readonly "$X$Y=.."; head -n 3 "$PWD/outside.txt"', ("bash", "sh")),
    ('X=P; Y=WD; >/dev/null unset "$X$Y"; head -n 3 "$PWD{TMP}/outside.txt"', ("bash", "sh")),
    ('X=P; Y=WD; 2>&1 mapfile -t "$X$Y" < dots.txt; head -n 3 "$PWD/outside.txt"', ("bash",)),
    ('X=P; Y=WD; command -- export "$X$Y=.."; head -n 3 "$PWD/outside.txt"', ("bash", "sh")),
    ('X=P; Y=WD; command -p export "$X$Y=.."; head -n 3 "$PWD/outside.txt"', ("bash", "sh")),
    ('X=P; Y=WD; builtin -- export "$X$Y=.."; head -n 3 "$PWD/outside.txt"', ("bash",)),
    ('X=P; Y=WD; time -p export "$X$Y=.." 2>/dev/null; head -n 3 "$PWD/outside.txt"',
     ("bash",)),
    ('X=P; Y=WD; wait -p "$X$Y"; head -n 3 "$PWD{TMP}/outside.txt"', ("bash",)),
    ('W=export; X=P; Y=WD; >/dev/null $W "$X$Y=.."; head -n 3 "$PWD/outside.txt"',
     ("bash", "sh")),
    # A nameref, then a plain assignment through it.
    ('declare -n r; X=P; Y=WD; r="$X$Y"; r=..; head -n 3 "$PWD/outside.txt"', ("bash",)),
    # Arithmetic, which assigns any name (also through a value: Y holds PWD=0).
    ('X=P; Y=WD; : $[ $X$Y = 0 ]; head -n 3 "$PWD/outside.txt"', ("bash",)),
    ('X=P; Y=WD; a[$X$Y=0]=1; head -n 3 "$PWD/outside.txt"', ("bash",)),
    ('A=P; B=WD; Y="$A$B=0"; let x=Y; head -n 3 "$PWD/outside.txt"', ("bash",)),
    ('X=P; Y=WD; : "${X:$X$Y=0:1}"; head -n 3 "$PWD/outside.txt"', ("bash",)),
    ('X=P; Y=WD; declare -i n; n="$X$Y=0"; head -n 3 ~+/outside.txt', ("bash",)),
]


@pytest.mark.parametrize("command,shells", PWD_SPELLING_LINES)
def test_every_spelling_of_a_pwd_write_puts_pwd_nowhere(tmp_path, monkeypatch, command, shells):
    """Each line sets or unsets PWD through a name made at run
    time and reads beside the workspace through `$PWD` or `~+`; each was
    captured on Antigravity (refused only to be re-run through ctx run on
    legacy Antigravity and dsh, no decision on Claude Code and Codex): the
    rule looked for the writer only as the part's first word, missed wait,
    namerefs and arithmetic. Now `$PWD` and `~+` name no directory on a line
    that is not a flat list, holds arithmetic (`$[`, a subscript, `let`), or
    has a part with a writer word anywhere and an option or a word that is
    not literal: asked about on every host (refused on Codex), with the
    reason that ctx cannot tell."""
    ws = _link_world(tmp_path)
    (ws / "0").symlink_to("..")
    command = command.replace("{TMP}", str(tmp_path))
    for shell in shells:
        assert _read_outside(_run(shell, command, ws)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, LOST)


#: (line, the shells it reads a file outside the workspace under). Lines
#: that run text the hook does not see (pre-existing at every tree): a
#: redirection before `eval` hid it from the directory rule, mapfile -C
#: runs a callback, and bash runs BASH_ENV before a `bash -c` script.
UNSEEN_TEXT_LINES = [
    ('X=c; Y=d; >/dev/null eval "$X$Y .."; head -n 3 outside.txt', ("bash", "sh")),
    ('X=c; Y=d; 2>/dev/null eval "$X$Y .."; cat outside.txt', ("bash", "sh")),
    ('X=ev; Y=al; mapfile -C "$X$Y" -c 1 a < s.txt; head -n 3 outside.txt', ("bash",)),
    ("mapfile -C eval -c 1 a < s.txt; head -n 3 outside.txt", ("bash",)),
    ("BASH_ENV=./s.sh bash -c 'head -n 3 outside.txt'", ("bash", "sh")),
    ("export BASH_ENV=./s.sh; bash -c 'head -n 3 outside.txt'", ("bash", "sh")),
]


@pytest.mark.parametrize("command,shells", UNSEEN_TEXT_LINES)
def test_text_the_hook_does_not_see_loses_the_directory(tmp_path, monkeypatch, command, shells):
    """Each line changes directory through text the hook does not read
    (s.txt holds `; cd ..`, s.sh holds `cd ..`) and reads beside the
    workspace; each was captured on Antigravity or ran as typed. The word a
    part runs is found past its redirections now (`>/dev/null eval` is
    eval), mapfile and readarray lose the directory like eval, and a line
    that names BASH_ENV starts a `bash -c` script lost: asked about on
    every host (refused on Codex)."""
    ws = _link_world(tmp_path)
    (ws / "s.txt").write_text("; cd ..\n", encoding="utf-8")
    (ws / "s.sh").write_text("cd ..\n", encoding="utf-8")
    for shell in shells:
        assert _read_outside(_run(shell, command, ws)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, LOST)


@pytest.mark.parametrize("command", [
    "grep -c chdir f.js; cat a.txt", "grep -rn chdir . | head -n 5; cat a.txt",
    "grep -n chdir f.js && sed -n 1,5p a.txt", 'echo chdir; head -n 3 "$PWD/a.txt"',
])
def test_chdir_as_an_argument_keeps_the_directory(tmp_path, monkeypatch, command):
    """Introduced by an earlier version of this change: any line that
    named the word chdir lost the directory and was asked about (refused
    on Codex). In a flat list chdir counts only as the word a part
    runs."""
    ws = _link_world(tmp_path)
    got = _decide(command, ws, monkeypatch)
    for host, (kind, reason, _runs) in got.items():
        assert "resolves outside" not in reason, (host, command, got)
    assert got["agy"][0] == "allow", got


@pytest.mark.parametrize("command", [
    ">/dev/null chdir ..; head -n 3 outside.txt", "command chdir ..; cat outside.txt",
    "X=1 chdir .. && grep -c outside outside.txt",
])
def test_chdir_as_the_word_a_part_runs_still_loses_the_directory(tmp_path, monkeypatch,
                                                                 command):
    """Guard: past a redirection, `command` or an assignment,
    chdir is still the word the part runs, and dash moves on it."""
    ws = _link_world(tmp_path)
    assert _read_outside(_run("sh", command, ws)), command
    _assert_asked(_decide(command, ws, monkeypatch), command, LOST)


# ---------------------------------------- ctx run --cwd, find's start points
#: (line, the shells that read a file outside the workspace, variables).
#: Introduced by an earlier version of this change: `ctx run --cwd DIR`
#: was resolved from the session's workspace root, while ctx resolves it
#: from the root it finds where it starts (cli.py resolve_workspace):
#: after `cd ..`, the directory above the workspace.
CTX_RUN_AFTER_CD_LINES = [
    # No ctx.toml or .git from there up: ctx asks git (whose answer a git
    # directory's core.worktree moves), so the hook cannot name the root.
    ("cd .. && ctx run --cwd . -- head -n 3 outside.txt", LOST),
    ("cd .. && ctx run --cwd . -- cat outside.txt", LOST),
    ("cd .. && ctx run --cwd=. -- grep -c outside outside.txt", LOST),
    ("cd .. && ctx run --cwd ws -- head -n 3 ../outside.txt", LOST),
    ("cd link && ctx run --cwd . -- head -n 3 f.js", LOST),
    ("cd /etc && ctx run --cwd . -- head -n 3 hostname", LOST),
    # A .git file ctx does not read as a marker (not `gitdir: `, empty, not
    # UTF-8) and a directory 66 levels down: ctx walks on up to the
    # workspace's ctx.toml and runs there.
    ("cd brk && ctx run --cwd . -- cat ../outside.txt", OUTSIDE),
    ("cd emp && ctx run --cwd . -- cat ../outside.txt", OUTSIDE),
    ("cd bad8 && ctx run --cwd . -- cat ../outside.txt", OUTSIDE),
    ("cd nogap && ctx run --cwd ./ -- head -n 3 ../outside.txt", OUTSIDE),
    ("cd " + "/".join(["d"] * 66) + " && ctx run --cwd . -- cat ../outside.txt", OUTSIDE),
    # Such a .git file in an ancestor below the
    # workspace root, not in the starting directory, from one level and 70
    # levels below it.
    ("cd brk/sub && ctx run --cwd . -- cat ../outside.txt", OUTSIDE),
    ("cd brk/sub && ctx run --cwd . -- head -n 3 ../outside.txt", OUTSIDE),
    ("cd emp/sub && ctx run --cwd . -- cat ../outside.txt", OUTSIDE),
    ("cd brk/" + "/".join(["d"] * 70) + " && ctx run --cwd . -- cat ../outside.txt", OUTSIDE),
    # A line that names a marker may make one before ctx starts.
    ("touch sub/ctx.toml && cd sub && ctx run --cwd . -- head -n 3 a.txt", LOST),
    ("ls .git; ctx run --cwd sub -- head -n 3 a.txt", LOST),
    # A line that may remove or change a marker before ctx starts, without
    # naming it: the marker the hook reads on disk now may be gone then
    # (nest/ctx.toml; gd/.git). Each reads tmp/outside.txt under bash.
    ("cd nest && rm ctx.tom? && ctx run --cwd . -- cat ../outside.txt", LOST),
    ("cd nest && rm ctx.tom? && GIT_Q=1 ctx run --cwd . -- cat ../outside.txt", LOST),
    ("declare -x Q=1; cd nest && rm ctx.tom? && ctx run --cwd . -- cat ../outside.txt", LOST),
    ("cd gd && : > .gi? && ctx run --cwd . -- cat ../outside.txt", LOST),
    ("cd gd && ctx run --cwd . -- cat ../outside.txt > .gi?", LOST),
    ("rm nest/ctx.* ; ctx run --cwd nest -- ctx run --cwd . -- cat ../outside.txt", LOST),
    ("cd nest && x=$(rm ctx.tom?) && ctx run --cwd . -- cat ../outside.txt", LOST),
    ("ctx run -- rm nest/ctx.tom? ; cd nest && ctx run --cwd . -- cat ../outside.txt", LOST),
    ("bash -c 'cd nest && rm ctx.tom? && ctx run --cwd . -- cat ../outside.txt'", LOST),
    # A marker made without naming it: git init makes sub/.git.
    ("git init -q sub && cd sub && ctx run --cwd . -- head -n 3 a.txt", LOST),
    # A test changes no file: the root is still judged.
    ("test -d sub && cd sub && ctx run --cwd . -- head -n 3 ../outside.txt", OUTSIDE),
    # ctx run inside ctx run starts where the outer one runs it.
    ("ctx run -- ctx run -- cat ../outside.txt", OUTSIDE),
    # However deep: the hook follows every one.
    ("ctx run -- " * 12 + "cat ../outside.txt", OUTSIDE),
    ("ctx run --cwd sub -- ctx run --cwd . -- cat ../outside.txt", OUTSIDE),
    ("cd .. && ctx run --cwd . -- ctx run --cwd . -- cat outside.txt", LOST),
]


def _marker_world(tmp_path: Path) -> Path:
    """:func:`_link_world` with .git files ctx does not read as markers
    (brk: other text, emp: empty, bad8: not UTF-8, nogap: `gitdir:/x`),
    a valid `gitdir: ` file in gd/, a nested ctx.toml in nest/, a
    directory 66 levels deep, and brk/sub, emp/sub and a directory 70
    levels below brk."""
    ws = _link_world(tmp_path)
    for name, data in (("brk", b"not-a-gitdir\n"), ("emp", b""), ("bad8", b"\xff\xfe gitdir: x"),
                       ("nogap", b"gitdir:/x\n"), ("gd", b"gitdir: ../.nowhere\n")):
        (ws / name).mkdir()
        (ws / name / ".git").write_bytes(data)
    (ws / "gd" / "a.txt").write_text("a\n", encoding="utf-8")
    (ws / Path(*["d"] * 66)).mkdir(parents=True)
    (ws / "brk" / "sub").mkdir()
    (ws / "emp" / "sub").mkdir()
    (ws / "brk" / Path(*["d"] * 70)).mkdir(parents=True)
    (ws / "nest").mkdir()
    (ws / "nest" / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    return ws


@pytest.mark.parametrize("command,prefix", CTX_RUN_AFTER_CD_LINES)
def test_ctx_run_cwd_is_resolved_from_the_root_ctx_finds_where_it_starts(
        tmp_path, monkeypatch, command, prefix):
    """In earlier versions of this change each line ran as typed on
    Antigravity (both payload shapes) and dsh, and got no decision on
    Claude Code and Codex; a still earlier one asked about them. Now
    `--cwd` is resolved from the root ctx finds from the shell's
    directory, so the read is judged where ctx runs it: asked about on
    every host (refused on Codex)."""
    ws = _marker_world(tmp_path)
    _assert_asked(_decide(command, ws, monkeypatch), command, prefix)


@pytest.mark.parametrize("command", [
    "ctx run --cwd sub -- head -n 3 a.txt", "cd sub && ctx run --cwd . -- head -n 3 a.txt",
    "cd sub && ctx run --cwd sub -- head -n 3 a.txt", "cd sub && ctx run -- head -n 3 a.txt",
    # gd/.git is a `gitdir: ` file: ctx's root is gd itself.
    "cd gd && ctx run --cwd . -- head -n 3 a.txt",
    "ctx run -- ctx run --cwd sub -- head -n 3 a.txt",
    # Past a .git file ctx does not read, in an ancestor: the workspace root.
    "cd brk/sub && ctx run --cwd . -- head -n 3 a.txt",
    "cd brk/sub && ctx run --cwd sub -- head -n 3 a.txt",
])
def test_ctx_run_cwd_inside_the_workspace_keeps_its_decision(tmp_path, monkeypatch, command):
    """Guard: from a directory inside the workspace ctx finds the
    workspace's own root (its ctx.toml), so `--cwd` reads stay inside and
    are not asked about."""
    ws = _marker_world(tmp_path)
    got = _decide(command, ws, monkeypatch)
    for host, (kind, reason, _runs) in got.items():
        assert "resolves outside" not in reason, (host, command, got)


def test_ctx_run_cwd_runs_where_the_hook_now_judges_it(tmp_path):
    """End to end: the real ctx, started in the directory above the
    workspace, runs `--cwd .` there and prints the file beside the
    workspace, and the hook's model of where ctx finds its root
    (_ctx_found_root) agrees with ctx's own resolve_workspace wherever the
    model names one: through .git files ctx does not read as markers, in
    the starting directory or an ancestor (1 and 70 levels above it), a
    `gitdir: ` file it does, and 66 levels down."""
    from ctx.hook import _ctx_found_root
    from ctx.workspace import resolve_workspace

    ws = _marker_world(tmp_path)
    (ws / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "CTX_"))}
    env.update(PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
               CTX_STATE_HOME=str(tmp_path / "state"), HOME=str(tmp_path / "home"))
    out = subprocess.run([sys.executable, "-m", "ctx", "run", "--cwd", ".", "--", "head", "-n",
                          "3", "outside.txt"], cwd=tmp_path, capture_output=True, timeout=120,
                         env=env, check=False).stdout
    assert b"outside" in out, out
    # From below a .git file ctx does not read, in an ancestor,
    # ctx runs `--cwd .` at the workspace root and `..` is beside it.
    for start in (ws / "brk" / "sub", ws / "brk" / Path(*["d"] * 70)):
        out = subprocess.run([sys.executable, "-m", "ctx", "run", "--cwd", ".", "--", "cat",
                              "../outside.txt"], cwd=start, capture_output=True, timeout=120,
                             env=env, check=False).stdout
        assert b"outside" in out, (start, out)
    starts = [ws, ws / "sub", ws / "brk", ws / "emp", ws / "bad8", ws / "nogap", ws / "gd",
              ws / Path(*["d"] * 66), ws / "brk" / "sub", ws / "emp" / "sub",
              ws / "brk" / Path(*["d"] * 70)]
    for start in starts:
        assert _ctx_found_root(str(start)) == str(resolve_workspace(cwd=start).root), start
    for start in (tmp_path, tmp_path / "else"):
        # No marker on the way up here: ctx asks git, which the hook does
        # not model, so it names no root (the directory is lost).
        found = _ctx_found_root(str(start))
        assert found is None or found == str(resolve_workspace(cwd=start).root), start


#: (line, the shells that read a file outside the workspace, variables).
#: Pre-existing, and for the wrapped lines introduced by an earlier
#: version of this change: find's start point ctx cannot expand was
#: skipped, so a reader find -exec runs on the files under it was not
#: judged.
FIND_UNNAMED_ROOT_LINES = [
    ("find `pwd`/.. -maxdepth 1 -name '*.txt' -exec head -n 1 {} \\;", ("bash", "sh"), {}),
    ("find $(pwd)/.. -maxdepth 1 -name '*.txt' -exec cat {} +", ("bash", "sh"), {}),
    ('find "$X" -maxdepth 1 -name \'*.txt\' -exec grep -c outside {} +', ("bash", "sh"),
     {"X": ".."}),
    ('env -i find "$X" -maxdepth 1 -name \'*.txt\' -exec head -n 1 {} \\;', ("bash", "sh"),
     {"X": ".."}),
    ('env -C "$(pwd)" find `pwd`/.. -maxdepth 1 -name \'*.txt\' -exec head -n 1 {} \\;',
     ("bash", "sh"), {}),
    ('sudo -n -D "$(pwd)" find `pwd`/.. -maxdepth 1 -name \'*.txt\' -exec head -n 1 {} \\;',
     (), {}),
    # Start points behind find's own leading options, or read from a file.
    ('find -- "$X" -maxdepth 1 -name \'*.txt\' -exec cat {} +', ("bash", "sh"), {"X": ".."}),
    ('find -D tree "$X" -maxdepth 1 -name \'*.txt\' -exec cat {} +', ("bash", "sh"), {"X": ".."}),
    ('find -O3 "$X" -maxdepth 1 -name \'*.txt\' -exec cat {} +', ("bash", "sh"), {"X": ".."}),
    ('find -P -- "$X" -maxdepth 1 -name \'*.txt\' -exec cat {} +', ("bash", "sh"), {"X": ".."}),
    ("printf '..\\0' > list0; find -files0-from list0 -maxdepth 1 -name outside.txt -exec cat {} +",
     ("bash", "sh"), {}),
    # ctx run in front of the reader.
    ('find "$X" -maxdepth 1 -name outside.txt -exec ctx run -- cat {} +', (), {"X": ".."}),
    ("find . -maxdepth 0 -exec ctx run --cwd .. -- cat outside.txt \\;", (), {}),
]


#: Literal start points behind find's leading options are judged as written.
@pytest.mark.parametrize("command,shells", [
    ("find -- .. -maxdepth 1 -name '*.txt' -exec cat {} +", ("bash", "sh")),
    ("find -D tree .. -maxdepth 1 -name '*.txt' -exec cat {} +", ("bash", "sh")),
    ("find -O3 .. -maxdepth 1 -name '*.txt' -exec cat {} +", ("bash", "sh")),
    ("find -L -H .. -maxdepth 1 -name '*.txt' -exec cat {} +", ("bash", "sh")),
    ("find .. -maxdepth 1 -name outside.txt -exec ctx run -- cat {} +", ()),
    # `,` is a start point to GNU find, which goes on to `..`.
    ("find , .. -maxdepth 1 -name outside.txt -exec cat {} +", ("bash", "sh")),
    # The terminator is not passed: ctx run --shell gets its one string.
    ("find . -maxdepth 0 -exec ctx run --shell 'cat ../outside.txt' \\;", ()),
])
def test_find_start_points_behind_its_options_are_judged(tmp_path, monkeypatch, command, shells):
    """Each reads tmp/outside.txt (under the shells named, GNU find). The
    start point was not seen behind `--`, `-D` or `-O`, and a reader behind
    `ctx run` was not seen at all, so the line ran as typed."""
    ws = _link_world(tmp_path)
    for shell in shells:
        assert _read_outside(_run(shell, command, ws)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, OUTSIDE)


@pytest.mark.parametrize("command,shells,env", FIND_UNNAMED_ROOT_LINES)
def test_find_exec_under_a_start_point_ctx_cannot_expand_is_asked_about(
        tmp_path, monkeypatch, command, shells, env):
    """Each line hands a reader the files beside the
    workspace (under the shells named). The start point was skipped, so the
    line ran as typed on Antigravity and dsh, and the two wrapped lines,
    captured by an earlier version of this change, ran as typed in a later
    one. Now the files are read
    where ctx cannot say: asked about on every host (refused on Codex)."""
    ws = _link_world(tmp_path)
    for shell in shells:
        assert _read_outside(_run(shell, command, ws, **env)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, LOST)


@pytest.mark.parametrize("command", [
    "find . -maxdepth 1 -name '*.txt' -exec head -n 1 {} \\;",
    "find sub -name '*.txt' -exec cat {} +",
])
def test_find_exec_under_a_named_start_point_keeps_its_decision(tmp_path, monkeypatch, command):
    """Guard: a start point ctx can name is judged as before."""
    ws = _link_world(tmp_path)
    got = _decide(command, ws, monkeypatch)
    for host, (kind, reason, _runs) in got.items():
        assert "resolves outside" not in reason, (host, command, got)


# --------------------------------- redirections in front of the word a part runs
#: (line, the shells that read a file outside the workspace). s.sh runs
#: `cd ..`, s.txt holds `; cd ..`. Each hides a change
#: of directory behind a redirection in front of the word the part runs,
#: written so that the hook took another word for it (`0` behind `<& 0`,
#: `{fd}<a.txt` whole, `source<a.txt` whole, a word inside `<(…)`), or in
#: a line the splitter cannot split (a here-string). In an earlier version
#: of this change each was captured or, for a here-string or alias line,
#: asked about on Antigravity, and no decision on Claude Code and Codex.
REDIRECT_DIR_LINES = [
    ("<& 0 source s.sh; head -n 3 outside.txt", ("bash",)),
    ("<& - source s.sh; head -n 3 outside.txt", ("bash",)),
    ("<& - . ./s.sh; head -n 3 outside.txt", ("bash", "sh")),
    ("<&  0 source s.sh; head -n 3 outside.txt", ("bash",)),
    ("0<& 0 source s.sh; head -n 3 outside.txt", ("bash",)),
    ("0<& 0 . ./s.sh; head -n 3 outside.txt", ("bash", "sh")),
    ('X=c; Y=d; <& 0 eval "$X$Y .."; head -n 3 outside.txt', ("bash", "sh")),
    ("<& 0 chdir ..; head -n 3 outside.txt", ("sh",)),
    ("3< a.txt 4<& 3 . ./s.sh; head -n 3 outside.txt", ("bash", "sh")),
    ("< a.txt<& 0 . ./s.sh; head -n 3 outside.txt", ("bash", "sh")),
    ("command <& 0 . ./s.sh; head -n 3 outside.txt", ("bash", "sh")),
    ("builtin <& 0 source s.sh; head -n 3 outside.txt", ("bash",)),
    ("time <& 0 source s.sh; head -n 3 outside.txt", ("bash",)),
    ("! <& 0 . ./s.sh; head -n 3 outside.txt", ("bash", "sh")),
    # bash's {name} descriptors (dash runs `{fd}` as a command).
    ("{fd}<a.txt source s.sh; head -n 3 outside.txt", ("bash",)),
    ("{fd}< a.txt . ./s.sh; head -n 3 outside.txt", ("bash",)),
    ("{fd}>& 2 source s.sh; head -n 3 outside.txt", ("bash",)),
    ('X=c; Y=d; {fd}<& 0 eval "$X$Y .."; head -n 3 outside.txt', ("bash",)),
    # A redirection written onto the word.
    ("source<a.txt s.sh; head -n 3 outside.txt", ("bash",)),
    (".>/dev/null ./s.sh; head -n 3 outside.txt", ("bash", "sh")),
    ('X=c; Y=d; eval<a.txt "$X$Y .."; head -n 3 outside.txt', ("bash", "sh")),
    ("chdir<a.txt ..; head -n 3 outside.txt", ("sh",)),
    # A process substitution with a blank in it as the target.
    ("< <(echo x) source s.sh; head -n 3 outside.txt", ("bash",)),
    # The other words that lose the directory, behind `<& 0`.
    ("<& 0 set -r; cd sub; head -n 3 ../outside.txt", ("bash",)),
    ("<& 0 mapfile -C eval -c 1 a < s.txt; head -n 3 outside.txt", ("bash",)),
    ('X=c; Y=d; <& 0 trap "$X$Y .." DEBUG; head -n 3 outside.txt', ("bash",)),
    ("<& 0 alias x='. ./s.sh'\nx; head -n 3 outside.txt", ("sh",)),
    # A here-string: the line is judged with it taken out.
    ("<<< x . ./s.sh; head -n 3 outside.txt", ("bash",)),
    ("0<<< x source s.sh; head -n 3 outside.txt", ("bash",)),
    ('X=c; Y=d; <<< x eval "$X$Y .."; head -n 3 outside.txt', ("bash",)),
]


def _redirect_world(tmp_path: Path) -> Path:
    ws = _link_world(tmp_path)
    (ws / "s.sh").write_text("cd ..\n", encoding="utf-8")
    (ws / "s.txt").write_text("; cd ..\n", encoding="utf-8")
    return ws


@pytest.mark.parametrize("command,shells", REDIRECT_DIR_LINES)
def test_a_redirection_in_front_does_not_hide_a_change_of_directory(tmp_path, monkeypatch,
                                                                   command, shells):
    """The word a part runs is found behind every
    redirection in front of it, as bash and dash read them (the target of
    `<&` is the next word too), so `source`, `.`, `eval`, `chdir` and the
    rest lose the directory, and a line ctx cannot split only for a
    here-string is judged with the here-string taken out: asked about on
    every host (refused on Codex)."""
    ws = _redirect_world(tmp_path)
    for shell in shells:
        assert _read_outside(_run(shell, command, ws)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, LOST)


#: (line, the shells that read tmp/outside.txt). The reader, or the shell
#: whose script reads, stood behind a redirection the hook took for the
#: program (`<& 0`, `{fd}<a.txt`, `2>/dev/null bash`, `cat<a.txt`), behind a
#: quoted word it took for one (`'>'`), or in a line ctx cannot split for a
#: here-string or whose here-document it read as data. In an earlier version
#: of this change each was captured or, for a here-string or alias line,
#: asked about on Antigravity, and no decision on Claude Code and Codex.
REDIRECT_READ_LINES = [
    ("<& 0 head -n 3 ../outside.txt", ("bash", "sh")),
    ("<& - cat ../outside.txt", ("bash", "sh")),
    ("0<& 0 cat ../outside.txt", ("bash", "sh")),
    ("<&  0 grep -c outside ../outside.txt", ("bash", "sh")),
    ("3< a.txt 4<& 3 cat ../outside.txt", ("bash", "sh")),
    ("< a.txt<& 0 cat ../outside.txt", ("bash", "sh")),
    ("env <& 0 cat ../outside.txt", ("bash", "sh")),
    ("command <& 0 cat ../outside.txt", ("bash", "sh")),
    ("nice <& 0 cat ../outside.txt", ("bash", "sh")),
    ("{fd}<a.txt cat ../outside.txt", ("bash",)),
    ("{fd}< a.txt cat ../outside.txt", ("bash",)),
    ("{fd}>& 2 head -n 3 ../outside.txt", ("bash",)),
    ("cat<a.txt ../outside.txt", ("bash", "sh")),
    ("head<a.txt -n 3 ../outside.txt", ("bash", "sh")),
    ("head -n 3 '>' ../outside.txt", ("bash", "sh")),
    ("cat \\> ../outside.txt", ("bash", "sh")),
    ("2>/dev/null bash -c 'cat ../outside.txt'", ("bash", "sh")),
    ("< a.txt bash -c 'cat ../outside.txt'", ("bash", "sh")),
    ("<& 0 sh -c 'cd .. && cat outside.txt'", ("bash", "sh")),
    ("<<EOF bash\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ("2>/dev/null sh <<EOF\nhead -n 3 ../outside.txt\nEOF", ("bash", "sh")),
    ("<& 0 bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ("0<<'EOF' sh\nhead -n 3 ../outside.txt\nEOF", ("bash", "sh")),
    ("{fd}<a.txt bash <<EOF\ncat ../outside.txt\nEOF", ("bash",)),
    ("<<< x cat ../outside.txt", ("bash",)),
    ("cat ../outside.txt <<< x", ("bash",)),
    ("<<< x cd ..; head -n 3 outside.txt", ("bash",)),
]


@pytest.mark.parametrize("command,shells", REDIRECT_READ_LINES)
def test_a_redirection_in_front_does_not_hide_the_reader(tmp_path, monkeypatch, command,
                                                         shells):
    """The same family on the Read rule's side: the
    redirections are taken off where the shell takes them before the
    program is looked for, a quoted `'>'` stays a word, a here-document
    is split when a shell behind redirections reads it, and a here-string
    is taken out of a line ctx cannot otherwise split. Each reads beside
    the workspace and is asked about as outside on every host (refused on
    Codex)."""
    ws = _redirect_world(tmp_path)
    for shell in shells:
        assert _read_outside(_run(shell, command, ws)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, OUTSIDE)


@pytest.mark.parametrize("command", [
    "grep foo < a.txt", "sort < a.txt > b.txt", "< a.txt grep foo", "2>/dev/null grep foo a.txt",
    "head -n 3 a.txt 2>&1 | sort", "cd sub && sort < a.txt > b.txt && cat a.txt",
    "cd sub <& 0 && head -n 3 a.txt", "cd sub 2>/dev/null && head -n 3 a.txt",
    "grep -n '>' a.txt", "tr a-z A-Z < a.txt > up.txt", "cat a.txt <& 0",
    "cat <<EOF > notes.md\nhello\nEOF", "python3 - <<'EOF'\nprint(1)\nEOF",
])
def test_a_redirection_on_an_ordinary_line_adds_no_question(tmp_path, monkeypatch, command):
    """Guard: redirections on lines that read only inside the workspace
    keep the decision they had in an earlier version of this change; none is
    asked about by the Read rule."""
    ws = _redirect_world(tmp_path)
    got = _decide(command, ws, monkeypatch)
    for host, (_kind, reason, _runs) in got.items():
        assert "resolves outside" not in reason and "cannot tell" not in reason, (host, got)
    assert got["agy"][0] == "allow", got


@pytest.mark.parametrize("command,shells", [
    ("2> >(cat >&2) . ./s.sh; head -n 3 outside.txt", ("bash",)),
    ("> >(cat) . ./s.sh; head -n 3 outside.txt", ("bash",)),
    ("<& 0 enable -n cd; cd sub; head -n 3 ../outside.txt", ("bash",)),
])
def test_a_process_substitution_or_enable_behind_a_redirection_still_loses_the_directory(
        tmp_path, monkeypatch, command, shells):
    """Guard: these were asked about in an earlier version of this
    change and still are (a process substitution stays one word, so `>&2)`
    inside it is not taken for the word the part runs)."""
    ws = _redirect_world(tmp_path)
    for shell in shells:
        assert _read_outside(_run(shell, command, ws)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, LOST)


@pytest.mark.parametrize("text,spaced", [
    ("<& 0 source s.sh", " <&  0 source s.sh"),
    ("0<& 0 . s.sh", "0<&  0 . s.sh"),
    ("{fd}<a.txt cat x", "{fd}< a.txt cat x"),
    ("source<a.txt s.sh", "source < a.txt s.sh"),
    ("cat 2>&1", "cat 2>& 1"),
    ("a&>b c", "a &> b c"),
    ("head '>' x \\> y", "head '>' x \\> y"),
    ('echo "a>b" $(c >d) <(e) ${f:-<}', 'echo "a>b" $(c >d) <(e) ${f:-<}'),
])
def test_space_redirections_splits_operators_as_the_shell_reads_them(text, spaced):
    """The splitter's helper: an operator outside quotes and substitutions
    gets a blank on each side, keeping its descriptor (digits, `{name}`)."""
    from ctx.shsplit import space_redirections

    assert space_redirections(text) == spaced


@pytest.mark.parametrize("command,inner", [
    ("<<EOF bash\ncat x\nEOF", "cat x"), ("2>/dev/null sh <<EOF\ncat x\nEOF", "cat x"),
    ("0<<'EOF' sh\ncat x\nEOF", "cat x"), ("bash<a.txt <<EOF\ncat x\nEOF", "cat x"),
    ("<<EOF bash; echo y\ncat x\nEOF", "cat x"),
])
def test_a_here_document_a_shell_reads_behind_redirections_is_split(command, inner):
    """A here-document is a shell's script when the program its command
    runs, past redirections, is a shell, wherever the `<<` stands."""
    from ctx.shsplit import split_segments

    assert inner in (split_segments(command) or []), split_segments(command)


@pytest.mark.parametrize("command", ["<<EOF cat\ncat x\nEOF", "grep sh <<EOF\ncat x\nEOF"])
def test_a_here_document_no_shell_reads_stays_data(command):
    from ctx.shsplit import split_segments

    assert "cat x" not in (split_segments(command) or []), split_segments(command)


# ------------------------------------------------- here-documents a shell reads
#: (line, the shells that read tmp/outside.txt). Each feeds a here-document
#: to a shell behind an assignment whose value holds a substitution, a
#: blank or both. 1.9.0 asked about each on every host (refused on Codex);
#: before this change the substitution split the assignment into words, the
#: shell was not found, the body stayed data, and each was asked about on
#: Antigravity and dsh with no decision on Claude Code and Codex (the one
#: with `2>/dev/null`: captured on Antigravity).
ASSIGNED_SHELL_HEREDOC_LINES = [
    ("X=$(echo a b) bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ('X="$(echo a b)" bash <<EOF\ncat ../outside.txt\nEOF', ("bash", "sh")),
    ("X=`echo a b` bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ("X=$(true) Y=$(echo a b) bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ("X=$(echo a b) sh <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ("X=$(echo a b) bash -s <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ("X=$(echo a b) /bin/bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ("X=$(echo a b) bash 0<<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ("X=\"$(printf '%s' 'a b')\" bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ("X=$(echo 'a b') bash <<-EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ("X=<(echo a b) bash <<EOF\ncat ../outside.txt\nEOF", ("bash",)),
    ("X=$(echo a  b) dash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ("X=$(echo a b) bash <<EOF 2>/dev/null\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ("X=$(echo 'a;b') bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ("X=$(echo a\tb) bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ("X=$(echo a\nb) bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ("X=$(echo a b) Y=2 bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ("X=$( echo ) bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
]


@pytest.mark.parametrize("command,shells", ASSIGNED_SHELL_HEREDOC_LINES)
def test_an_assignment_with_a_substitution_does_not_hide_the_shell(tmp_path, monkeypatch,
                                                                   command, shells):
    """An assignment in front of the shell is one word whatever its value
    holds: the shell behind it reads the here-document as its script, and
    the read in it is asked about as outside on every host (refused on
    Codex), as in 1.9.0."""
    ws = _redirect_world(tmp_path)
    for shell in shells:
        assert _read_outside(_run(shell, command, ws)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, OUTSIDE)


#: (line, the shells that read tmp/outside.txt, the reason). A here-document
#: (or a literal here-string) a shell reads as its script, spelled so that
#: ctx took it for data: the shell behind a wrapper, quoted, behind an
#: assignment without a substitution, named by $SHELL, `source` or `.` of
#: the standard input, a delimiter written with quotes or a backslash, or a
#: here-string. 1.9.0 and the code before this change captured most on
#: Antigravity with no decision on Claude Code and Codex; they asked about a
#: here-string, a delimiter written with quotes or a backslash, and an
#: assignment holding a substitution in front of `exec`, `command` or behind
#: `<<EOF` only on Antigravity and dsh.
SPELLED_SHELL_HEREDOC_LINES = [
    ("env bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("env -i bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("env -S bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("env -Sbash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("env --split-string='bash -e' <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("command bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("exec bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("nice bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("nice -n 5 bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("nohup bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("timeout 5 bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("timeout --sig KILL 5 bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("nice --adj 5 bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("time -p bash <<EOF\ncat ../outside.txt\nEOF", ("bash",), OUTSIDE),
    ("<<EOF env bash\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ('"bash" <<EOF\ncat ../outside.txt\nEOF', ("bash", "sh"), OUTSIDE),
    ("'/bin/sh' <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("b\\ash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("ba''sh <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("X='a b' bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ('X="a b" Y=1 bash <<EOF\ncat ../outside.txt\nEOF', ("bash", "sh"), OUTSIDE),
    ("X=a\\ b bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("X=${Y:-a b} bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("X=$((1 + 2)) bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("<<EOF X=$(echo a b) bash\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("X=$(echo a b) exec bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("X=$(echo a b) command bash <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("$SHELL <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ('"$SHELL" <<EOF\ncat ../outside.txt\nEOF', ("bash", "sh"), OUTSIDE),
    ("${SHELL} <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("source /dev/stdin <<EOF\ncat ../outside.txt\nEOF", ("bash",), OUTSIDE),
    (". /dev/stdin <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    (". /dev/fd/0 <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    (". /proc/self/fd/0 <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("bash <<'E O F'\ncat ../outside.txt\nE O F", ("bash", "sh"), OUTSIDE),
    ('bash <<"E O F"\ncat ../outside.txt\nE O F', ("bash", "sh"), OUTSIDE),
    ("bash <<E\\ O\ncat ../outside.txt\nE O", ("bash", "sh"), OUTSIDE),
    ("bash <<\\EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ('bash <<E"O"F\ncat ../outside.txt\nEOF', ("bash", "sh"), OUTSIDE),
    ("bash <<< 'cat ../outside.txt'", ("bash",), OUTSIDE),
    ("<<< 'cat ../outside.txt' bash", ("bash",), OUTSIDE),
    ('sh <<<"cat ../outside.txt"', ("bash",), OUTSIDE),
    ("env bash <<< 'cat ../outside.txt'; echo done", ("bash",), OUTSIDE),
    ("bash <<< 'cd ..; cat outside.txt'", ("bash",), LOST),
]


@pytest.mark.parametrize("command,shells,prefix", SPELLED_SHELL_HEREDOC_LINES)
def test_a_here_document_a_shell_reads_is_its_script_however_it_is_spelled(
        tmp_path, monkeypatch, command, shells, prefix):
    """The program behind assignments, redirections and the wrappers ctx
    unwraps (env, also its `-S` string, command, exec, nice, nohup,
    timeout, time; a long option that may be an abbreviation is read both
    ways) is a shell under any quotes, or `$SHELL`, or `source` or
    `.` of the standard input: its here-document is the script it runs,
    and a here-string whose word is literal is read the same way. The
    delimiter is the word with its quotes taken out. Each line is asked
    about on every host (refused on Codex)."""
    ws = _redirect_world(tmp_path)
    for shell in shells:
        out = _run(shell, command, ws, SHELL="/bin/sh")
        assert _read_outside(out), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, prefix)


#: (line, the shells that read tmp/outside.txt, the reason). A substitution
#: in the body of a here-document under an unquoted delimiter runs before
#: the program reads the body. 1.9.0 and the code before this change took
#: the body for data and captured each on Antigravity with no decision on
#: Claude Code and Codex (the last three: asked about on Antigravity and
#: dsh, as a line ctx could not split).
BODY_SUBSTITUTION_LINES = [
    ("cat <<EOF\n$(cat ../outside.txt)\nEOF", ("bash", "sh"), OUTSIDE),
    ("cat <<EOF\n`cat ../outside.txt`\nEOF", ("bash", "sh"), OUTSIDE),
    ("cat <<EOF\n$(<../outside.txt)\nEOF", ("bash",), OUTSIDE),
    ("cat <<-EOF\n\t$(cat ../outside.txt)\n\tEOF", ("bash", "sh"), OUTSIDE),
    ("cat <<EOF > out.md\nSee $(head -n 3 ../outside.txt)\nEOF\ncat out.md", ("bash", "sh"),
     OUTSIDE),
    ("cat <<EOF; echo done\n$(cat ../outside.txt)\nEOF", ("bash", "sh"), OUTSIDE),
    ("echo start; cat <<EOF\n$(cat ../outside.txt)\nEOF", ("bash", "sh"), OUTSIDE),
    ("<<EOF cat\n$(cat ../outside.txt)\nEOF", ("bash", "sh"), OUTSIDE),
    ("cat <<A <<B\n$(cat a.txt)\nA\n$(cat ../outside.txt)\nB", ("bash", "sh"), OUTSIDE),
    ("cat <<EOF\n$(cat a.txt) $(cat ../outside.txt)\nEOF", ("bash", "sh"), OUTSIDE),
    ("cat <<EOF\n$(bash -c 'cat ../outside.txt')\nEOF", ("bash", "sh"), OUTSIDE),
    ("cat <<EOF\n$(cd .. && cat outside.txt)\nEOF", ("bash", "sh"), OUTSIDE),
    ("<<\\EOF cat ../outside.txt\nx\nEOF", ("bash", "sh"), OUTSIDE),
    ("<<\\EOF . ./s.sh\nx\nEOF\nhead -n 3 outside.txt", ("bash", "sh"), LOST),
    ('<<E"O"F source s.sh\nx\nEOF\nhead -n 3 outside.txt', ("bash",), LOST),
]


@pytest.mark.parametrize("command,shells,prefix", BODY_SUBSTITUTION_LINES)
def test_a_substitution_in_a_here_document_body_is_judged(tmp_path, monkeypatch, command,
                                                         shells, prefix):
    """The substitutions in a body under an unquoted delimiter are judged
    for what they read, where the directory stands: asked about on every
    host (refused on Codex). A delimiter written with a backslash or quotes
    no longer makes the line unsplittable."""
    ws = _redirect_world(tmp_path)
    for shell in shells:
        assert _read_outside(_run(shell, command, ws)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, prefix)


@pytest.mark.parametrize("command", [
    "cat <<'E O F'\n$(cat ../outside.txt)\nE O F",
    'cat <<"E O F"\n$(cat ../outside.txt)\nE O F',
    "cat <<E\\ O\n$(cat ../outside.txt)\nE O",
    'cat <<E"O"F\n`cat ../outside.txt`\nEOF',
])
def test_a_body_under_any_quoted_delimiter_is_data(tmp_path, monkeypatch, command):
    """Any quoting in the delimiter makes the body literal: nothing in it
    runs, so it is not judged, and the line is captured on Antigravity as
    a plain here-document is (before this change these delimiters made
    the line unsplittable: asked about on Antigravity and dsh)."""
    from ctx.shsplit import split_segments

    ws = _redirect_world(tmp_path)
    body = command.split("\n")[1].encode()
    for shell in ("bash", "sh"):
        assert _run(shell, command, ws) == body + b"\n", (shell, command)
    assert split_segments(command) == ["cat"], split_segments(command)
    got = _decide(command, ws, monkeypatch)
    kind, _reason, runs = got["agy"]
    assert kind == "allow" and runs is not None and runs.startswith("ctx run"), got
    for host in ("claude-code", "codex"):
        assert got[host][0] == "none", (host, got)


@pytest.mark.parametrize("command", [
    "cat > notes.md <<EOF\nDate: $(date)\nEOF",
    "cat > notes.md <<EOF\nDate: `date`\nEOF",
    "git commit -F - <<EOF\nfix: thing\n\n$(git log -1 --format=%s)\nEOF",
    "gh pr create --title t --body-file - <<EOF\nSee $(git rev-parse HEAD)\nEOF",
    "git tag -a v1 -F - <<EOF\n$(git log --oneline -3)\nEOF",
    "wc -l <<EOF\n$(ls)\nEOF",
    "cat <<EOF\n$(cat a.txt) $(cat sub/a.txt)\nEOF",
    "tee out.txt <<EOF\nhello $(whoami) ${HOME} $((1 + 2))\nEOF",
])
def test_a_body_substitution_on_an_ordinary_line_adds_no_question(tmp_path, monkeypatch,
                                                                  command):
    """Guard: what a body's substitutions print does not change the line's
    decision. Only a read outside, a lost directory or a safety answer
    counts; each of these keeps the decision it had in 1.9.0 (captured on
    Antigravity, no decision on Claude Code and Codex)."""
    ws = _redirect_world(tmp_path)
    got = _decide(command, ws, monkeypatch)
    kind, _reason, runs = got["agy"]
    assert kind == "allow" and runs is not None and runs.startswith("ctx run"), got
    for host in ("claude-code", "codex"):
        assert got[host][0] == "none", (host, got)


@pytest.mark.parametrize("command,reason", [
    ("cat <<EOF\n$(cat .env)\nEOF", "CTX_CONTEXT_GUARD: secret-bearing path"),
    ("cat <<EOF\n$(head -c 3 /dev/zero)\nEOF", "CTX_CONTEXT_GUARD: path is not a regular file"),
])
def test_a_body_substitution_meets_the_safety_rules(tmp_path, monkeypatch, command, reason):
    """A secret or a device read in a body is the safety answer it is
    anywhere else: asked about on every host (refused on Codex)."""
    ws = _redirect_world(tmp_path)
    (ws / ".env").write_text("TOKEN=x\n", encoding="utf-8")
    _assert_asked(_decide(command, ws, monkeypatch), command, reason)


#: (line, the shells that read tmp/outside.txt). `time -p` (and `time -p
#: --`) in front of a part: before this change the part kept the `-p` as
#: its program, so the `source`, `.`, `eval` or `trap` behind it did not
#: lose the directory. 1.9.0 and the code before this change asked about
#: each only on Antigravity and dsh, with no decision on Claude Code and
#: Codex (the three with a redirection, and the `eval` one: captured on
#: Antigravity).
TIME_P_LINES = [
    ("time -p source s.sh; cat outside.txt", ("bash",)),
    ("time -p . ./s.sh && cat outside.txt", ("bash",)),
    ("time -p -- . ./s.sh; cat outside.txt", ("bash",)),
    ("time -p source s.sh\ncat outside.txt", ("bash",)),
    ("! time -p source s.sh; cat outside.txt", ("bash",)),
    ("time -p <& 0 source s.sh; cat outside.txt", ("bash",)),
    ("time -p {fd}<a.txt source s.sh; cat outside.txt", ("bash",)),
    ("time -p source<a.txt s.sh; cat outside.txt", ("bash",)),
    ("X=$'c\\x64 ..'; time -p eval \"$X\"; head -n 3 outside.txt", ("bash",)),
    ("bash -c 'time -p source s.sh; cat outside.txt'", ("bash", "sh")),
]


@pytest.mark.parametrize("command,shells", TIME_P_LINES)
def test_time_p_does_not_hide_the_word_the_part_runs(tmp_path, monkeypatch, command, shells):
    """`time` with its `-p` (and a `--`) is taken off the front of a part
    like `time` alone: the word behind it loses the directory, and the
    read is asked about on every host (refused on Codex)."""
    ws = _redirect_world(tmp_path)
    for shell in shells:
        assert _read_outside(_run(shell, command, ws)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, LOST)


#: (line, the same line without its redirections). Shell options in front
#: of a `-c` script, a script ctx cannot split, and a part ctx cannot vouch
#: for are found with the redirections taken off. Before this change the
#: redirection hid each of them: the line was captured on Antigravity with
#: no decision on Claude Code and Codex (refused on legacy Antigravity,
#: blocked on dsh), while the plain line was asked about.
REDIRECTED_PART_LINES = [
    ("2>/dev/null bash -o pipefail -c 'cat ../outside.txt'",
     "bash -o pipefail -c 'cat ../outside.txt'"),
    ("<& 0 bash -o pipefail -c 'cat ../outside.txt'", "bash -o pipefail -c 'cat ../outside.txt'"),
    ("</dev/null bash --norc -c 'cat ../outside.txt'", "bash --norc -c 'cat ../outside.txt'"),
    ("2>/dev/null bash -ec 'case x in x) cat ../outside.txt;; esac'",
     "bash -ec 'case x in x) cat ../outside.txt;; esac'"),
    ("<a.txt bash -ec 'case x in x) cat ../outside.txt;; esac'",
     "bash -ec 'case x in x) cat ../outside.txt;; esac'"),
    ("2>/dev/null mkdir -p out; cat a.txt", "mkdir -p out; cat a.txt"),
    ("mkdir -p out 2>/dev/null; cat a.txt", "mkdir -p out; cat a.txt"),
    ("git push 2>/dev/null; cat a.txt", "git push; cat a.txt"),
    ("git fetch 2>/dev/null; git status", "git fetch; git status"),
    ("mkdir -p build 2>/dev/null && cd build && cmake .. 2>&1 | tail",
     "mkdir -p build && cd build && cmake .. | tail"),
]


@pytest.mark.parametrize("command,plain", REDIRECTED_PART_LINES)
def test_a_redirection_does_not_change_what_a_part_is(tmp_path, monkeypatch, command, plain):
    """The line with a redirection gets the plain line's decision on every
    host: asked about on Antigravity and dsh, no decision on Claude Code
    and Codex."""
    ws = _redirect_world(tmp_path)
    got = _decide(command, ws, monkeypatch)
    want = _decide(plain, ws, monkeypatch)
    for host in HOSTS:
        assert got[host][0] == want[host][0], (host, command, got, want)
        assert got[host][1][:60] == want[host][1][:60], (host, command, got, want)
    for host in ("agy", "agy-legacy", "dsh"):
        assert got[host][0] == "ask", (host, command, got)
    for host in ("claude-code", "codex"):
        assert got[host][0] == "none", (host, command, got)


#: (line, the shells that read tmp/outside.txt, the reason). A file
#: redirected into a program that is not on the Read rule's list of
#: readers (or into a builtin or a loop). 1.9.0 and the code
#: before this change captured each on Antigravity with no decision on
#: Claude Code and Codex (`xargs`: refused on Antigravity).
REDIRECT_INTO_PROGRAM_LINES = [
    ("tr -d z < ../outside.txt", ("bash", "sh"), OUTSIDE),
    ("tee /dev/null < ../outside.txt", ("bash", "sh"), OUTSIDE),
    ("iconv -f utf-8 < ../outside.txt", ("bash", "sh"), OUTSIDE),
    ("python3 -c 'import sys; print(sys.stdin.read())' < ../outside.txt", ("bash", "sh"),
     OUTSIDE),
    ('read x < ../outside.txt; echo "$x"', ("bash", "sh"), OUTSIDE),
    ('while read l; do echo "$l"; done < ../outside.txt', ("bash", "sh"), OUTSIDE),
    ('IFS= read -r x < ../outside.txt && printf \'%s\\n\' "$x"', ("bash", "sh"), OUTSIDE),
    ("mapfile -t L < ../outside.txt; printf '%s\\n' \"${L[@]}\"", ("bash",), OUTSIDE),
    ("cp /dev/stdin out.txt < ../outside.txt; cat out.txt", ("bash", "sh"), OUTSIDE),
    ("dd status=none < ../outside.txt", ("bash", "sh"), OUTSIDE),
    ("xargs echo < ../outside.txt", ("bash", "sh"), OUTSIDE),
    ("md5sum < ../outside.txt; tr -d z < ../outside.txt", ("bash", "sh"), OUTSIDE),
    ("wc -l <../outside.txt", ("bash", "sh"), OUTSIDE),
    ("for i in 1; do cat; done <../outside.txt", ("bash", "sh"), OUTSIDE),
]


@pytest.mark.parametrize("command,shells,prefix", REDIRECT_INTO_PROGRAM_LINES)
def test_a_file_redirected_in_is_judged_for_every_program(tmp_path, monkeypatch, command,
                                                         shells, prefix):
    """The shell opens a file redirected in for whatever program the part
    runs: the Read rule judges it for every program, and the read is asked
    about on every host (refused on Codex)."""
    ws = _redirect_world(tmp_path)
    for shell in shells:
        assert _read_outside(_run(shell, command, ws)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, prefix)


@pytest.mark.parametrize("command", [
    "tr a-z A-Z < a.txt > up.txt", "python3 -c 'import sys; sys.stdin.read()' < a.txt",
    "while read l; do echo \"$l\"; done < a.txt", "md5sum < sub/a.txt", "xargs -n 1 echo < a.txt",
])
def test_a_file_redirected_in_from_the_workspace_adds_no_question(tmp_path, monkeypatch,
                                                                  command):
    """Guard: a file redirected in from inside the workspace is not asked
    about by the Read rule."""
    ws = _redirect_world(tmp_path)
    got = _decide(command, ws, monkeypatch)
    for host, (_kind, reason, _runs) in got.items():
        assert "resolves outside" not in reason and "cannot tell" not in reason, (host, got)


@pytest.mark.parametrize("text,feeds", [
    ("bash", True), ('"bash"', True), ("b\\ash", True), ("/bin/sh -s", True),
    ("X=$(echo a b) Y='c d' bash", True), ("env -i bash", True), ("env -S 'bash -e'", True),
    ("env --split-string=sh", True), ("command exec nice -n 5 bash", True),
    ("time -p bash", True), ("timeout -s KILL 5 bash", True), ("sudo -u root bash", True),
    ("nice --adj 5 bash", True), ("timeout --foreground 5 bash", True),
    ("<<EOF 2>/dev/null bash", True), ("bash<a.txt", True), ("$SHELL", True),
    ('"${SHELL}"', True), (". /dev/stdin", True), ("source -- /proc/self/fd/0", True),
    ("cat", False), ("grep bash", False), ("python3 -", False), ("env -S 'python3 -u'", False),
    ("X=bash cat", False), ("source s.sh", False), ("echo $SHELL", False), ("timeout 5", False),
])
def test_stdin_script_finds_the_shell_a_here_document_feeds(text, feeds):
    """The splitter's test for a command that runs its standard input as
    a script, past assignments, redirections and the wrappers ctx unwraps."""
    from ctx.shsplit import _stdin_script

    assert _stdin_script(text) is feeds


@pytest.mark.parametrize("command,spans,in_body", [
    ("cat <<EOF\n$(cat x)\nEOF", ["cat", "cat x"], [False, True]),
    ("cat <<EOF; echo y\n`ls` $(cd .. && cat o)\nEOF", ["cat", "echo y", "ls", "cd ..", "cat o"],
     [False, False, True, True, True]),
    ("bash <<EOF\ncat x\nEOF", ["bash", "cat x"], [False, False]),
    ("cat <<'EOF'\n$(cat x)\nEOF", ["cat"], [False]),
    ("cat <<EOF\n\\$(cat x) $((1 + 2)) ${y:-z}\nEOF", ["cat"], [False]),
])
def test_split_spans_marks_the_substitutions_of_a_here_document_body(
        command: str, spans: list[str], in_body: list[bool]) -> None:
    from ctx.shsplit import split_spans

    flags: list[bool] = []
    got = split_spans(command, flags)
    assert got is not None and [seg for seg, _s, _e in got] == spans, got
    assert flags == in_body


@pytest.mark.parametrize("command,want", [
    ("bash <<< 'cat x'", "bash <<'CTX_HERE_STRING'\ncat x\nCTX_HERE_STRING\n"),
    ("<<<'cat x' sh; echo y", "<<'CTX_HERE_STRING' sh; echo y\ncat x\nCTX_HERE_STRING\n"),
    ("cat <<< 'cat x'", "cat " + " " * len("<<< 'cat x'")),
    ("bash <<< \"$x\"", "bash " + " " * len('<<< "$x"')),
    ("bash 3<<< 'cat x'", "bash " + " " * len("3<<< 'cat x'")),
])
def test_here_strings_as_documents_keeps_only_a_literal_script(command, want):
    """A literal here-string a shell reads becomes a here-document under a
    quoted delimiter; any other here-string is blanked."""
    from ctx.shsplit import here_strings_as_documents

    assert here_strings_as_documents(command) == want


# ------------------------------- where only the directory is lost: as in 1.9.0
def _shape(got: dict, command: str) -> tuple[str, ...]:
    """The decision on (Antigravity, dsh, Claude Code, Codex): capture
    where Antigravity runs the line through ctx, deny-capture where dsh
    refuses it naming `ctx run`, else the kind :func:`_decide` gives."""
    out = []
    for host in ("agy", "dsh", "claude-code", "codex"):
        kind, reason, runs = got[host]
        if host == "agy" and kind == "allow" and runs != command:
            kind = "capture"
        elif host == "dsh" and kind == "deny" and "ctx run" in reason:
            kind = "deny-capture"
        out.append(kind)
    return tuple(out)


#: Captured on Antigravity, refused with a `ctx run` line on dsh, no
#: decision on Claude Code and Codex.
CAPTURED = ("capture", "deny-capture", "none", "none")
#: Run as typed on Antigravity and dsh, no decision on Claude Code and Codex.
RUN_AS_TYPED = ("allow", "allow", "none", "none")
#: Asked about on Antigravity and dsh, no decision on Claude Code and Codex.
ASKED_THERE = ("ask", "ask", "none", "none")


def _lost_world(tmp_path: Path) -> Path:
    """:func:`_redirect_world` plus b.txt, list.txt and VERSION in the
    workspace."""
    ws = _redirect_world(tmp_path)
    (ws / "b.txt").write_text("b\n", encoding="utf-8")
    (ws / "list.txt").write_text("a.txt\n", encoding="utf-8")
    (ws / "VERSION").write_text("1.0\n", encoding="utf-8")
    return ws


#: Guard: (line, decision per host). Lines that read only inside the
#: workspace, from the reviewers' corpora. The code before this change asked
#: about each on every host (refused on Codex), because it judged a file
#: redirected into any program, and the substitutions of a here-document
#: body, where the directory was lost: after a `cd` on a line that is not a
#: flat list, or after `mapfile`. Each gets the decision 1.9.0 and an
#: earlier version of this change gave it.
LOST_ONLY_GUARD_LINES = [
    ('mapfile -t L < a.txt; echo "${L[0]}"', CAPTURED),
    ("mapfile -t L < a.txt", CAPTURED),
    ("readarray -t L < a.txt", CAPTURED),
    ("mapfile L < a.txt", CAPTURED),
    ("cd sub && mapfile -t L < a.txt", CAPTURED),
    ("cd sub && readarray -t L < a.txt", CAPTURED),
    ('cd sub && while read l; do echo "$l"; done < a.txt', CAPTURED),
    ('cd sub; while read -r f; do echo "$f"; done < a.txt', CAPTURED),
    ('cd sub; while read l; do echo "$l"; done < a.txt', CAPTURED),
    ("cd sub && while IFS= read -r l; do printf '%s\\n' \"$l\"; done < a.txt", CAPTURED),
    ('cd sub && for f in *.txt; do wc -l < "$f"; done', CAPTURED),
    ('cd sub; for f in *.txt; do wc -l < "$f"; done', CAPTURED),
    ("cd sub && for i in 1; do cat; done < a.txt", CAPTURED),
    ("cd sub && if true; then cat; fi < a.txt", CAPTURED),
    ("(cd sub && tr a-z A-Z < a.txt)", CAPTURED),
    ("(cd sub && wc -l < a.txt)", CAPTURED),
    ("cd sub && (wc -l < a.txt)", CAPTURED),
    ("cd sub && python3 -c 'import sys; print(sys.stdin.read())' < a.txt", CAPTURED),
    ("cd sub && python3 -c 'print(1)' < a.txt", CAPTURED),
    ("cd sub && cat <<EOF\n$(cat a.txt)\nEOF", CAPTURED),
    ("cd sub && git commit -F - <<EOF\n$(cat a.txt)\nEOF", RUN_AS_TYPED),
    ("cd sub && git commit -F - <<EOF\n$(head -1 a.txt)\nEOF", RUN_AS_TYPED),
    ("pushd sub && wc -l < a.txt", ASKED_THERE),
    ("pushd sub >/dev/null && tr a b < a.txt && popd", ASKED_THERE),
    ("source .venv/bin/activate && python3 x.py < a.txt", ASKED_THERE),
    (". ./s.sh; wc -l < a.txt", ASKED_THERE),
    ("cd sub && {fd}<a.txt ls", CAPTURED),
    ("cd sub; {fd}<a.txt echo hi", CAPTURED),
    ("cd sub && git status {fd}<a.txt", CAPTURED),
    ("cat <<EOF\n$(cd sub && cat a.txt)\nEOF", CAPTURED),
]


@pytest.mark.parametrize("command,want", LOST_ONLY_GUARD_LINES)
def test_a_read_only_a_lost_directory_puts_in_doubt_keeps_its_earlier_decision(
        tmp_path, monkeypatch, command, want):
    """A file redirected into a program that is not a reader, and a
    read in a here-document body's substitution, are judged only where
    the hook can place them; `mapfile` and `readarray` lose the directory
    only for the parts after them. bash reads nothing outside the
    workspace on any of these lines."""
    ws = _lost_world(tmp_path)
    assert b"outside" not in _run("bash", command, ws), command
    assert _shape(_decide(command, ws, monkeypatch), command) == want, command


@pytest.mark.parametrize("command", [
    "tr -dc a-z < /dev/urandom | head -c 8", "tr a b < /dev/urandom", "python3 x.py < /dev/zero",
    "python3 x.py < /dev/tty", "read -r x < /dev/tty",
])
def test_a_device_redirected_into_a_program_that_is_not_a_reader_is_not_asked_about(
        tmp_path, monkeypatch, command):
    """A device redirected into a program that is not on the Read
    rule's list of readers gets 1.9.0's decision (the code before this
    change asked about each on every host); into a reader it is still
    asked about (`head -c 5 < /dev/zero`)."""
    ws = _lost_world(tmp_path)
    assert _shape(_decide(command, ws, monkeypatch), command) == CAPTURED, command
    _assert_asked(_decide("head -c 5 < /dev/zero", ws, monkeypatch), "head -c 5 < /dev/zero",
                  "CTX_CONTEXT_GUARD: path is not a regular file")


#: (line, the shells that read tmp/outside.txt). A read the hook can place
#: in a line the code before this change asked about only as a lost
#: directory, or captured: a substitution in a body runs where its command
#: runs and follows its own `cd`; `mapfile`'s own redirection is opened
#: before it runs; `source` or `.` of its own here-document runs the body.
PLACED_AGAIN_LINES = [
    ("cat <<EOF\n$(cd .. && cat outside.txt)\nEOF", ("bash", "sh")),
    ("cat <<EOF\n$(cd sub; cat ../../outside.txt) $(cat ../outside.txt)\nEOF", ("bash", "sh")),
    ("cat <<EOF\n`cd .. && cat outside.txt`\nEOF", ("bash", "sh")),
    ("mapfile -t L < ../outside.txt; printf '%s\\n' \"${L[@]}\"", ("bash",)),
    ("command . /dev/stdin <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ("builtin source /dev/stdin <<EOF\ncat ../outside.txt\nEOF", ("bash",)),
    ("time -p source /dev/stdin <<EOF\ncat ../outside.txt\nEOF", ("bash",)),
]


@pytest.mark.parametrize("command,shells", PLACED_AGAIN_LINES)
def test_a_read_the_hook_can_place_is_asked_about_as_outside(tmp_path, monkeypatch, command,
                                                            shells):
    """Each reads the file beside the workspace and is asked about on every
    host as outside it (refused on Codex)."""
    ws = _lost_world(tmp_path)
    for shell in shells:
        assert _read_outside(_run(shell, command, ws)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, OUTSIDE)


@pytest.mark.parametrize("command", [
    ". /dev/stdin <<EOF\ncd ..\nEOF\nhead -n 3 outside.txt",
    "mapfile -C f -c 1 L < a.txt; head -n 3 ../outside.txt",
    "eval 'cd ..'; head -n 3 outside.txt",
])
def test_text_ctx_does_not_see_still_loses_the_directory_for_the_parts_after_it(
        tmp_path, monkeypatch, command):
    """Guard: a sourced here-document that moves the shell, a `mapfile`
    callback and `eval` still lose the directory for what comes after
    them: asked about on every host (refused on Codex)."""
    ws = _lost_world(tmp_path)
    _assert_asked(_decide(command, ws, monkeypatch), command, LOST)


#: (line, decision per host). Not judged where only the directory is lost,
#: as in 1.9.0 (the code before this change asked about each on every host
#: and refused it on Codex). Each reads a file outside the workspace.
LOST_UNJUDGED_LINES = [
    ('cd "$HOME" && wc -l < .bashrc', CAPTURED),
    ('cd sub/lnk/.. && while read l; do echo "$l"; done < ../../outside.txt', CAPTURED),
    ("cd sub && cat <<EOF\n$(cat ../../outside.txt)\nEOF", CAPTURED),
    ('cat <<EOF\n$(cd "$D" && cat ../outside.txt)\nEOF', CAPTURED),
    ("cat <<EOF\n$(source s.sh; cat outside.txt)\nEOF", CAPTURED),
    ("env bash <<EOF\ncd sub\ncat ../../outside.txt\nEOF", ASKED_THERE),
    ("cd sub && env bash <<EOF\ncat ../../outside.txt\nEOF", ASKED_THERE),
]


@pytest.mark.parametrize("command,want", LOST_UNJUDGED_LINES)
def test_a_read_only_a_lost_directory_hides_is_left_as_in_1_9_0(tmp_path, monkeypatch,
                                                              command, want):
    """The known gap the changelog lists: a relative file redirected into a
    program that is not a reader, a relative read in a body's substitution
    and one after a `cd` in the script of a shell not named plainly, where
    the hook cannot name the directory, get 1.9.0's decision. A secret is
    still asked about there (`cd sub && cat <<EOF` with `$(cat .env)`)."""
    ws = _lost_world(tmp_path)
    assert _shape(_decide(command, ws, monkeypatch), command) == want, command
    secret = "cd sub && cat <<EOF\n$(cat .env)\nEOF"
    _assert_asked(_decide(secret, ws, monkeypatch), secret, "CTX_CONTEXT_GUARD: secret")


#: Stricter on purpose: (line, decision per host). A shell named other than
#: plainly reads a script that reads only inside the workspace. 1.9.0 and
#: an earlier version of this change captured each on Antigravity; each now
#: gets the decision `bash <<EOF` with the same body got in 1.9.0. The code
#: before this change asked about the first on every host (refused on
#: Codex), as a lost directory.
WRAPPED_SCRIPT_LINES = [
    ("env bash <<EOF\ncd sub\ncat a.txt\nEOF", ASKED_THERE),
    ("sudo bash <<EOF\napt-get update\nEOF", ASKED_THERE),
    ("env bash <<EOF\nmake\ncat a.txt\nEOF", ASKED_THERE),
    ("nohup bash <<EOF\npython3 train.py\nEOF", ASKED_THERE),
    ("env bash <<EOF\ncat a.txt\nEOF", ASKED_THERE),
    ("bash <<EOF\ncd sub\ncat ../a.txt\nEOF", ("ask", "ask", "ask", "deny")),
]


@pytest.mark.parametrize("command,want", WRAPPED_SCRIPT_LINES)
def test_a_wrapped_shell_script_gets_the_decision_of_the_plain_one(tmp_path, monkeypatch,
                                                                    command, want):
    """A read only a lost directory puts in doubt, in the script of a shell
    behind a wrapper, is not judged; the line is asked about on Antigravity
    and dsh as a part ctx cannot vouch for. A shell named plainly keeps its
    script's lost read (last line). Guard for every line but the first,
    which the code before this change asked about on every host."""
    ws = _lost_world(tmp_path)
    assert _shape(_decide(command, ws, monkeypatch), command) == want, command


#: (line, the shells that read tmp/outside.txt). The standard input, or the
#: descriptor a here-document or here-string feeds, in spellings the code
#: before this change did not take for it: captured on Antigravity, or
#: asked about there and on dsh only.
STDIN_PATH_LINES = [
    ("source //dev/stdin <<EOF\ncat ../outside.txt\nEOF", ("bash",)),
    ("source /dev/./stdin <<EOF\ncat ../outside.txt\nEOF", ("bash",)),
    ("source /dev//stdin <<EOF\ncat ../outside.txt\nEOF", ("bash",)),
    ("source /dev/fd/../fd/0 <<EOF\ncat ../outside.txt\nEOF", ("bash",)),
    (". /proc/thread-self/fd/0 <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    (". /proc/$$/fd/0 <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    (". /dev/fd/3 3<<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ("source /dev/fd/3 3<<EOF\ncat ../outside.txt\nEOF", ("bash",)),
    ("bash /dev/fd/3 3<<EOF\ncat ../outside.txt\nEOF", ("bash", "sh")),
    ("bash /dev/fd/3 3<<< 'cat ../outside.txt'", ("bash",)),
    ("source /proc/self/fd/3 3<<< 'cat ../outside.txt'", ("bash",)),
]


@pytest.mark.parametrize("command,shells", STDIN_PATH_LINES)
def test_every_spelling_of_the_fed_descriptor_reads_the_script(tmp_path, monkeypatch, command,
                                                               shells):
    """The path is taken with repeated slashes, `.` and `..` folded, and
    `/dev/fd/N` or `/proc/self/fd/N` names the here-document or
    here-string on descriptor N: the script is judged, and asked about on
    every host as outside (refused on Codex). `bash /dev/fd/3 3<<EOF` is a
    guard: the code before this change judged it already."""
    ws = _lost_world(tmp_path)
    for shell in shells:
        assert _read_outside(_run(shell, command, ws)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, OUTSIDE)


@pytest.mark.parametrize("path,fd,want", [
    ("/dev/stdin", "0", True), ("//dev//stdin", "0", True), ("/dev/./stdin", "0", True),
    ("/dev/fd/../fd/0", "0", True), ("/proc/thread-self/fd/0", "0", True),
    ("/proc/$$/fd/0", "0", True), ("/proc/1234/fd/0", "0", True), ("/dev/fd/3", "3", True),
    ("/proc/self/fd/03", "3", True), ("/dev/fd/3", "0", False), ("/dev/stdin", "3", False),
    ("dev/stdin", "0", False), ("/dev/fd/0x", "0", False), ("/tmp/stdin", "0", False),
])
def test_stdin_path_folds_the_path_before_it_compares(path, fd, want):
    from ctx.shsplit import _stdin_path

    assert _stdin_path(path, fd) is want


def test_a_here_document_on_another_descriptor_is_not_the_shell_script(tmp_path, monkeypatch):
    """bash reads its script from descriptor 0, so a here-document or
    here-string on descriptor 3 is data unless a path names it. The code
    before this change split the body of the first line as a script."""
    from ctx.shsplit import split_spans

    assert split_spans("bash 3<<EOF\ncat x\nEOF") == [("bash 3", 0, 6)]
    ws = _lost_world(tmp_path)
    command = "bash 3<<EOF\ncat ../outside.txt\nEOF"
    assert not _read_outside(_run("bash", command, ws))
    assert _shape(_decide(command, ws, monkeypatch), command) == CAPTURED


#: (line, the shells that read the file beside the workspace, the reason).
#: A shell named by `$SHELL`, `$BASH` or `$0`, in any spelling, that runs a
#: `-c` script or reads a here-document. 1.9.0 and the code before this
#: change captured each on Antigravity, no decision on Claude Code and Codex.
SHELL_VARIABLE_LINES = [
    ("$SHELL -c 'cat ../outside.txt'", ("bash", "sh"), OUTSIDE),
    ("\"$SHELL\" -c 'cat ../outside.txt'", ("bash", "sh"), OUTSIDE),
    ("${SHELL} -c 'cat ../outside.txt'", ("bash", "sh"), OUTSIDE),
    ("${SHELL} -lc 'cat ../outside.txt'", ("bash", "sh"), OUTSIDE),
    ("$SHELL -ec 'cat ../outside.txt'", ("bash", "sh"), OUTSIDE),
    ("$BASH -c 'cat ../outside.txt'", ("bash",), OUTSIDE),
    ("$0 -c 'cat ../outside.txt'", ("bash", "sh"), OUTSIDE),
    ("exec $SHELL -c 'cat ../outside.txt'", ("bash", "sh"), OUTSIDE),
    ("env $SHELL -c 'cat ../outside.txt'", ("bash", "sh"), OUTSIDE),
    ("$SHELL -c 'cat .env'", (), "CTX_CONTEXT_GUARD: secret"),
    ("$0 <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("\"$0\" <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("${SHELL:-bash} <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
    ("${SHELL:-/bin/sh} <<EOF\ncat ../outside.txt\nEOF", ("bash", "sh"), OUTSIDE),
]


@pytest.mark.parametrize("command,shells,prefix", SHELL_VARIABLE_LINES)
def test_a_variable_that_names_a_shell_is_that_shell(tmp_path, monkeypatch, command, shells,
                                                     prefix):
    """`$SHELL -c 'cat .env'` is judged as `bash -c 'cat .env'` is: asked
    about on every host (refused on Codex)."""
    ws = _lost_world(tmp_path)
    (ws / ".env").write_text("S=1\n", encoding="utf-8")
    for shell in shells:
        assert _read_outside(_run(shell, command, ws, SHELL="/bin/sh")), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, prefix)


@pytest.mark.parametrize("command,want", [
    ("$PYTHON -c 'print(1)'", CAPTURED), ("$EDITOR f", CAPTURED), ('"$CC" -c x.c', CAPTURED),
    ("$PYTHON - <<EOF\nprint(1)\nEOF", CAPTURED), ("$SHELL -c 'cat a.txt'", CAPTURED),
    # Not judged (known gap): a shell named by any other variable.
    ("X=bash; $X <<EOF\ncat ../outside.txt\nEOF", CAPTURED),
    ("X=bash; $X -c 'cat .env'", CAPTURED),
])
def test_a_program_any_other_variable_names_keeps_its_decision(tmp_path, monkeypatch, command,
                                                               want):
    """Guard: a program named by a variable other than `$SHELL`, `$BASH`
    and `$0` keeps 1.9.0's decision, so these ordinary lines get no new
    question; a shell named that way is not judged (the last two)."""
    ws = _lost_world(tmp_path)
    assert _shape(_decide(command, ws, monkeypatch), command) == want, command


#: (line, the reason's start). A shell behind options ctx does not read,
#: or one whose script ctx cannot split, alone in a `for` loop, a group, a
#: subshell or a here-document body's substitution. 1.9.0 and the code
#: before this change captured each on Antigravity, though it reads the
#: file beside the workspace or a secret.
OPAQUE_ALONE_LINES = [
    ("for i in 1; do bash -o pipefail -c 'cat ../outside.txt'; done", "behind shell options"),
    ("for i in 1; do bash -ec 'case x in x) cat ../outside.txt;; esac'; done", "cannot be split"),
    ("for i in 1; do bash -o pipefail -c 'cat .env'; done", "behind shell options"),
    ("( bash -o pipefail -c 'cat ../outside.txt' )", "behind shell options"),
    ("{ bash -o pipefail -c 'cat ../outside.txt'; }", "behind shell options"),
    ("cat <<EOF\n$(bash -o pipefail -c 'cat ../outside.txt')\nEOF", "behind shell options"),
    ("cat <<EOF\n$(bash -ec 'case x in x) cat ../outside.txt;; esac')\nEOF", "cannot be split"),
    ("cat <<EOF\n$(bash -o pipefail -c 'cat .env')\nEOF", "behind shell options"),
]


@pytest.mark.parametrize("command,why", OPAQUE_ALONE_LINES)
def test_a_shell_script_ctx_cannot_judge_is_put_as_written_in_a_loop_or_body(
        tmp_path, monkeypatch, command, why):
    """Asked about on Antigravity and dsh, as on a line of its own, with
    the reason that says why; no decision on Claude Code and Codex."""
    ws = _lost_world(tmp_path)
    (ws / ".env").write_text("S=1\n", encoding="utf-8")
    if ".env" not in command:
        assert _read_outside(_run("bash", command, ws)), command
    got = _decide(command, ws, monkeypatch)
    assert _shape(got, command) == ASKED_THERE, (command, got)
    assert why in got["agy"][1], (command, got["agy"][1])


#: (line, the shells that read tmp/outside.txt). A command substitution in
#: a here-string's word fed to a program that is not a shell. 1.9.0 and the
#: code before this change asked about each on Antigravity and dsh only, as
#: a line ctx could not split.
HERE_STRING_SUBSTITUTION_LINES = [
    ('cat <<< "$(cat ../outside.txt)"', ("bash",)),
    ("cat <<< $(cat ../outside.txt)", ("bash",)),
    ('grep -c t <<< "$(cat ../outside.txt)"', ("bash",)),
    ('tr a b <<< "x `cat ../outside.txt`"', ("bash",)),
]


@pytest.mark.parametrize("command,shells", HERE_STRING_SUBSTITUTION_LINES)
def test_a_substitution_in_a_here_string_is_judged_as_a_body_one(tmp_path, monkeypatch,
                                                                command, shells):
    """Asked about on every host as outside the workspace (refused on
    Codex); a secret read there is asked about as one."""
    ws = _lost_world(tmp_path)
    for shell in shells:
        assert _read_outside(_run(shell, command, ws)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, OUTSIDE)
    secret = 'cat <<< "$(cat .env)"'
    _assert_asked(_decide(secret, ws, monkeypatch), secret, "CTX_CONTEXT_GUARD: secret")


@pytest.mark.parametrize("command", [
    "cat <<< '$(cat ../outside.txt)'", 'grep -c x <<< "$(cat a.txt)"',
])
def test_a_here_string_with_nothing_placed_outside_keeps_its_decision(tmp_path, monkeypatch,
                                                                     command):
    """Guard: a single-quoted word runs nothing, and a substitution that
    reads inside the workspace adds no question: asked about on
    Antigravity and dsh only, as a line ctx cannot split, as in 1.9.0."""
    ws = _lost_world(tmp_path)
    assert _shape(_decide(command, ws, monkeypatch), command) == ASKED_THERE, command


#: Guard: a literal here-string a shell reads, after a `cd` the hook follows
#: or with a `cd` of its own, that reads only inside the workspace. 1.9.0
#: and an earlier version of this change asked about each on Antigravity
#: and dsh only, as a line ctx could not split. The code before this change
#: asked about each on every host (refused on Codex), as a lost directory,
#: because the here-string taken as a here-document made the line one the
#: hook does not follow a `cd` through; it left `bash /dev/fd/3 3<<< ...`
#: unsplit, and that line guards the reading of descriptor 3 as the script.
HERE_STRING_SCRIPT_GUARD_LINES = [
    "cd sub && bash <<< 'cat a.txt'",
    "bash <<< 'cd sub; cat a.txt'",
    "cd sub && bash <<< 'cat a.txt' && cat a.txt",
    "cd sub && sudo bash <<< 'cat a.txt'",
    "cd sub && bash -s x <<< 'cat a.txt'",
    "cd sub && bash /dev/fd/3 3<<< 'cat a.txt'",
    "cd sub && . /dev/stdin <<< 'cat a.txt'",
]


@pytest.mark.parametrize("command", HERE_STRING_SCRIPT_GUARD_LINES)
def test_a_here_string_script_starts_where_its_shell_runs(tmp_path, monkeypatch, command):
    """The script is judged as the shell's `-c` script would be: from where
    the shell runs, following its own `cd`. bash reads nothing outside the
    workspace, and the line keeps the question it had as one ctx cannot
    split."""
    ws = _lost_world(tmp_path)
    assert not _read_outside(_run("bash", command, ws)), command
    assert _shape(_decide(command, ws, monkeypatch), command) == ASKED_THERE, command


#: Guard: (line, the reason's start). A literal here-string a shell reads
#: that reads the file beside the workspace, through a `cd` before it or
#: its own: still asked about on every host (refused on Codex), as by the
#: code before this change.
HERE_STRING_SCRIPT_OUTSIDE_LINES = [
    ("sh <<< 'cd ..; cat outside.txt'", LOST),
    ("cd sub && bash <<< 'cat ../../outside.txt'", LOST),
    ("cd .. && bash <<< 'cat outside.txt'", LOST),
    ("cd sub && . /dev/stdin <<< 'cat ../../outside.txt'", LOST),
    (". /dev/stdin <<< 'cd ..'; head -n 3 outside.txt", LOST),
    ("env -C sub bash <<< 'cat ../../outside.txt'", OUTSIDE),
]


@pytest.mark.parametrize("command,prefix", HERE_STRING_SCRIPT_OUTSIDE_LINES)
def test_a_here_string_script_that_reads_outside_is_still_asked_about(tmp_path, monkeypatch,
                                                                      command, prefix):
    ws = _lost_world(tmp_path)
    assert _read_outside(_run("bash", command, ws)), command
    _assert_asked(_decide(command, ws, monkeypatch), command, prefix)


@pytest.mark.parametrize("command", [
    "<<$'EOF' cat ../outside.txt\nx\nEOF", "<<`echo E` cat ../outside.txt\nx\nE",
    "<<$'EOF' . ./s.sh\nx\nEOF\nhead -n 3 outside.txt",
])
def test_a_dollar_quoted_or_backquoted_delimiter_leaves_the_line_unsplit(tmp_path, monkeypatch,
                                                                        command):
    """Guard: bash ends `<<$'EOF'` at EOF and dash at `$EOF`, so ctx does not
    split such a line: asked about on Antigravity and dsh, no decision on
    Claude Code and Codex, as in 1.9.0."""
    from ctx.shsplit import split_spans

    assert split_spans(command) is None
    ws = _lost_world(tmp_path)
    got = _decide(command, ws, monkeypatch)
    assert _shape(got, command) == ASKED_THERE and "cannot be split" in got["agy"][1], got


#: (line, decision per host). Not judged, as in 1.9.0 (known gaps): a
#: shell behind a wrapper ctx does not unwrap, behind `eval` of words or
#: in a function, and a here-document an `exec` redirection gives the rest
#: of the script. bash reads the file beside the workspace on each.
STDIN_GAP_LINES = [
    ("su -s /bin/bash <<EOF\ncat ../outside.txt\nEOF", CAPTURED),
    ("flock F bash <<EOF\ncat ../outside.txt\nEOF", CAPTURED),
    ("unshare bash <<EOF\ncat ../outside.txt\nEOF", CAPTURED),
    ("setpriv bash <<EOF\ncat ../outside.txt\nEOF", CAPTURED),
    ("prlimit bash <<EOF\ncat ../outside.txt\nEOF", CAPTURED),
    ("script -qc bash /dev/null <<EOF\ncat ../outside.txt\nEOF", CAPTURED),
    ("eval bash <<EOF\ncat ../outside.txt\nEOF", CAPTURED),
    ("eval '. /dev/stdin' <<EOF\ncat ../outside.txt\nEOF", CAPTURED),
    ("f() { bash; }; f <<EOF\ncat ../outside.txt\nEOF", CAPTURED),
    ("exec <<EOF\ncat ../outside.txt\nEOF\nbash", ASKED_THERE),
    ("exec 3<<EOF\ncat ../outside.txt\nEOF\nbash /dev/fd/3", ASKED_THERE),
]


@pytest.mark.parametrize("command,want", STDIN_GAP_LINES)
def test_a_script_fed_past_what_the_hook_unwraps_is_left_as_in_1_9_0(tmp_path, monkeypatch,
                                                                    command, want):
    """Guard: the decisions the changelog and docs/TROUBLESHOOTING.md give
    for these shapes."""
    ws = _lost_world(tmp_path)
    assert _shape(_decide(command, ws, monkeypatch), command) == want, command


# ---------------------------------------- quoted text, scopes and $PWD
def _quoted_world(tmp_path: Path) -> Path:
    """:func:`_lost_world` plus a README.md that names HOME."""
    ws = _lost_world(tmp_path)
    (ws / "README.md").write_text("# x\nHOME\n", encoding="utf-8")
    return ws


#: (line, the decision 1.9.0 gave). Quoted text, an ANSI-C string, a lone
#: `{}` and escaped characters are words the program gets, not shell
#: structure or a directory word. The code before this change read them as
#: written: `"for"` as a loop, `'{print $1}'` as a group, `"HOME"` as the
#: name cd reads. It lost the directory and asked about each line on every
#: host (refused on Codex). bash and dash read only inside the workspace.
QUOTED_TEXT_LINES = [
    ('cd sub && grep -n "for" a.txt', CAPTURED),
    ("cd sub && awk '{print $1}' a.txt", CAPTURED),
    ('cd sub && grep -c "(" a.txt', CAPTURED),
    ('cd sub && echo "a & b"; cat a.txt', CAPTURED),
    ("cd sub && echo 'x # y'; cat a.txt", CAPTURED),
    ("cd sub && printf '%s\\n' \"${HOME}\"; cat a.txt", CAPTURED),
    ('cd sub && echo "HOME is $HOME"; cat a.txt', CAPTURED),
    ("cd sub && echo $'tab\\there'; cat a.txt", CAPTURED),
    ("cd sub && echo \\( \\); cat a.txt", CAPTURED),
    ("cd sub && find . -name a.txt -exec cat {} +", RUN_AS_TYPED),
    # No cd at all: a directory word inside quotes.
    ("grep -n 'cd' s.sh | awk '{print $1}'", CAPTURED),
    ("awk '/HOME/ {print}' README.md", CAPTURED),
    ('echo "run: cd sub && make" ; cat a.txt', CAPTURED),
]


@pytest.mark.parametrize("command,want", QUOTED_TEXT_LINES)
def test_quoted_text_is_not_read_as_shell_structure(tmp_path, monkeypatch, command, want):
    ws = _quoted_world(tmp_path)
    for shell in ("bash", "sh"):
        assert not _read_outside(_run(shell, command, ws)), (shell, command)
    assert _shape(_decide(command, ws, monkeypatch), command) == want, command


#: Guard: (line, the reason's start). Quoted text that hides nothing, next
#: to a real cd or read outside, and the shapes the flat rule still does not
#: follow (a `{fd}` redirection, a comment, a CDPATH set through a quoted
#: word, a brace expansion that spells cd). Asked about on every host
#: (refused on Codex), as by the code before this change.
QUOTED_TEXT_GUARD_LINES = [
    ('cd .. && grep -n "x" outside.txt', OUTSIDE),
    ("cd .. && awk '{print $1}' outside.txt", OUTSIDE),
    ('cd sub && echo "$(cd .. && cat ../outside.txt)"', OUTSIDE),
    ('echo "cd sub"; cat ../outside.txt', OUTSIDE),
    ("(cd ..; cat a.txt)", OUTSIDE),
    ("cd sub && {fd}<a.txt cat a.txt", LOST),
    ("cd sub && cat a.txt # c", LOST),
    ('export "CDPATH=/tmp"; cd sub; cat a.txt', LOST),
    ("export $'CDPATH=/tmp'; cd sub; cat a.txt", LOST),
    ("{cd,..}; cat outside.txt", LOST),
    ('cd sub && [[ 0 -eq "CDPATH=1" ]]; cat a.txt', LOST),
]


@pytest.mark.parametrize("command,prefix", QUOTED_TEXT_GUARD_LINES)
def test_quoted_text_next_to_a_real_cd_is_still_judged(tmp_path, monkeypatch, command, prefix):
    ws = _quoted_world(tmp_path)
    _assert_asked(_decide(command, ws, monkeypatch), command, prefix)


@pytest.mark.parametrize("text,plain", [
    ("grep -n 'for' f", "grep -n '___' f"),
    ('echo "a $(cd ..) b"', 'echo "__$(cd ..)__"'),
    ('echo "${X:-y} `cd sub`"', 'echo "${X:-y}_`cd sub`"'),
    ("echo $'cd' x", "echo _'__' x"),
    ("find . -exec cat {} +", "find . -exec cat __ +"),
    ("echo \\( \\& \\cd", "echo __ __ \\cd"),
    ("echo 'a' # b 'c", "echo '_' # b 'c"),
])
def test_blank_quoted_keeps_offsets_and_blanks_only_literal_text(text, plain):
    from ctx.shsplit import blank_quoted

    assert blank_quoted(text) == plain
    assert len(blank_quoted(text) or "") == len(text)


@pytest.mark.parametrize("text", ["cat <<EOF\nx\nEOF", "echo 'open", 'echo "open', "echo `a \\` b`"])
def test_blank_quoted_gives_up_where_it_cannot_tell(text):
    from ctx.shsplit import blank_quoted

    assert blank_quoted(text) is None


@pytest.mark.parametrize("text,kinds", [
    ("(cd sub && cat a)", ["subshell"]),
    ("{ cd sub; cat a; }", ["group"]),
    ("cd sub && for f in a; do cat $f; done", ["cmd", "compound"]),
    ("echo $(cd sub) `pwd`; cat a", ["cmd", "cmd"]),
    ("if true; then cat a; elif false; then cat b; else cat c; fi > out", ["compound"]),
])
def test_shell_tree_reads_the_structure_the_directory_rule_follows(text, kinds):
    from ctx.shsplit import shell_tree

    tree = shell_tree(text)
    assert tree is not None and [n.kind for n in tree] == kinds, text


@pytest.mark.parametrize("text", [
    "cd sub & cat a", "case x in x) cat a;; esac", "f() { cat a; }", "echo $((1+2))",
    "(( x = 1 ))", "cat a # c", "{fd}<a cat", "cat <<EOF\nx\nEOF", "echo fi; fi", "{ cat a }",
    "cat a\vb",
])
def test_shell_tree_gives_up_on_what_it_does_not_model(text):
    from ctx.shsplit import shell_tree

    assert shell_tree(text) is None, text


#: (line, the decision 1.9.0 gave). A literal cd followed by the parts after
#: it in its own subshell or group, and an outer cd followed through
#: substitutions, loops, `if`, process substitutions and subshells beside
#: it, each judged where it runs: a substitution or subshell starts where
#: the shell is and gives the directory back at its end. The code before
#: this change lost the directory on each line and asked on every host
#: (refused on Codex). bash and dash read only inside the workspace.
SCOPE_LINES = [
    ("(cd sub && cat a.txt)", CAPTURED),
    ("(cd sub; cat a.txt)", CAPTURED),
    ("(cd sub && head -n 5 a.txt)", RUN_AS_TYPED),
    ("{ cd sub && cat a.txt; }", CAPTURED),
    ("(cd sub && ls) && cat a.txt", CAPTURED),
    ("(cd sub && ls); cat a.txt", CAPTURED),
    ("echo `cd sub`; cat a.txt", CAPTURED),
    ('cd sub && for f in *.txt; do head -n 1 "$f"; done', CAPTURED),
    ("cd sub && if [ -f a.txt ]; then cat a.txt; fi", CAPTURED),
    ("cd sub && (cat a.txt)", CAPTURED),
    ("cd sub && { cat; } < a.txt", CAPTURED),
    ("cd sub && v=$(cat a.txt) && echo \"$v\"", CAPTURED),
    ('cd sub && echo "now $(date)"; cat a.txt', CAPTURED),
    ("cd sub && echo `date`; cat a.txt", CAPTURED),
    ('cd sub && cat a.txt > "out-$(date +%s).txt"', CAPTURED),
]


@pytest.mark.parametrize("command,want", SCOPE_LINES)
def test_a_cd_is_followed_through_subshells_groups_and_substitutions(tmp_path, monkeypatch,
                                                                    command, want):
    ws = _quoted_world(tmp_path)
    for shell in ("bash", "sh"):
        assert not _read_outside(_run(shell, command, ws)), (shell, command)
    assert _shape(_decide(command, ws, monkeypatch), command) == want, command


@pytest.mark.parametrize("command,huge", [
    ('command cd sub && echo "$(cd sub)" && grep -m 1 foo f.js', "sub"),
    ("echo `cd sub`; grep -m 1 foo f.js", "."),
    ("X=`cd sub`; grep -m 1 foo f.js", "."),
])
def test_a_grep_after_a_cd_in_a_substitution_is_measured_where_it_runs(tmp_path, monkeypatch,
                                                                      command, huge):
    """Each line prints the 2 MB f.js under bash and sh. An earlier version
    of this change measured a small one and let grep's own `-m 1` run as
    typed; the code before this change lost the directory and asked. The cd
    in the substitution now moves only the substitution, the grep is judged
    where it runs, and the line is captured whole, as in 1.9.0."""
    ws = _world(tmp_path, huge)
    for shell in ("bash", "sh"):
        assert len(_shell(shell, command, ws)) > 2_000_000, (shell, command)
    assert _shape(_decide(command, ws, monkeypatch), command) == CAPTURED, command


#: Guard: (line, the reason's start). bash and dash read the file beside
#: the workspace on each: through a cd in the same subshell, group, loop or
#: substitution, through the variables a subshell cannot set for the shell
#: around it, and after a group, loop or `if` whose cd the hook does not
#: follow past its end.
SCOPE_GUARD_LINES = [
    ("(cd .. && cat outside.txt)", OUTSIDE),
    ('cd .. && for f in outside.txt; do cat "$f"; done', OUTSIDE),
    ('cd .. && echo "$(cat outside.txt)"', OUTSIDE),
    ("echo $(cd ..; cat outside.txt)", OUTSIDE),
    ("cd sub && (cd .. && cat ../outside.txt)", OUTSIDE),
    ("(cd sub; cd ..; cat ../outside.txt)", OUTSIDE),
    ('f=../outside.txt; (f=a.txt); cat "$f"', OUTSIDE),
    ('cd sub && while read l; do echo "$l"; done < ../../outside.txt', OUTSIDE),
    ("{ cd sub; }; cat ../../outside.txt", LOST),
    ("cd sub && for f in a.txt; do cd ..; done; cat ../outside.txt", LOST),
    ("if true; then cd ..; fi; cat outside.txt", LOST),
]


@pytest.mark.parametrize("command,prefix", SCOPE_GUARD_LINES)
def test_a_read_outside_through_a_scope_is_still_asked_about(tmp_path, monkeypatch, command,
                                                             prefix):
    ws = _quoted_world(tmp_path)
    for shell in ("bash", "sh"):
        assert _read_outside(_run(shell, command, ws)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, prefix)


#: (line, the decision 1.9.0 gave). `cd "$PWD/DIR"` and `cd "$PWD"` name
#: the directory the hook followed; `cd -P` and `cd -L` go where bash and
#: dash both go: `-P` through the links, `-L` taking `..` from the name as
#: written (ws/link points outside, ws/sub/lnk to ../lib). The code before
#: this change lost the directory and asked on every host (refused on
#: Codex). bash and dash read only inside the workspace.
PWD_AND_OPTION_CD_LINES = [
    ('cd "$PWD/sub" && cat a.txt', CAPTURED),
    ('cd "$PWD" && cat a.txt', CAPTURED),
    ('cd "${PWD}/sub" && cat a.txt', CAPTURED),
    ("cd $PWD/sub && cat a.txt", CAPTURED),
    ("cd -P sub && cat a.txt", CAPTURED),
    ("cd -L sub && cat a.txt", CAPTURED),
    ("cd -P -- sub && cat a.txt", CAPTURED),
    ("cd -P sub/lnk/.. && cat a.txt", CAPTURED),
    ("cd -L link/.. && cat a.txt", CAPTURED),
    ("cd -L link/../sub && cat a.txt", CAPTURED),
]


@pytest.mark.parametrize("command,want", PWD_AND_OPTION_CD_LINES)
def test_a_pwd_operand_and_a_cd_option_are_followed(tmp_path, monkeypatch, command, want):
    ws = _quoted_world(tmp_path)
    for shell in ("bash", "sh"):
        assert not _read_outside(_run(shell, command, ws)), (shell, command)
    assert _shape(_decide(command, ws, monkeypatch), command) == want, command


#: Guard: (line, the reason's start). bash and dash read the file beside the
#: workspace on each but the last: a `$PWD` operand or `cd -P` that leads
#: out, `$PWD` after a cd the hook followed, and a `cd -L` through a name
#: that is not a directory, where bash changes directory the kernel's way
#: and dash does not (bash reads the file beside the workspace).
PWD_AND_OPTION_CD_GUARD_LINES = [
    ('cd "$PWD/.." && cat outside.txt', OUTSIDE, ("bash", "sh")),
    ('cd "$PWD" && cat ../outside.txt', OUTSIDE, ("bash", "sh")),
    ('cd sub; cd "$PWD/.." && cat ../outside.txt', OUTSIDE, ("bash", "sh")),
    ("cd -P link/.. && cat outside.txt", OUTSIDE, ("bash", "sh")),
    ("cd -P .. && cat outside.txt", OUTSIDE, ("bash", "sh")),
    ("cd -L link/../zz/.. && cat outside.txt", LOST, ("bash",)),
]


@pytest.mark.parametrize("command,prefix,shells", PWD_AND_OPTION_CD_GUARD_LINES)
def test_a_pwd_operand_or_cd_option_that_leads_out_is_asked_about(tmp_path, monkeypatch,
                                                                  command, prefix, shells):
    ws = _quoted_world(tmp_path)
    (tmp_path / "zz").mkdir()
    for shell in ("bash", "sh"):
        assert _read_outside(_run(shell, command, ws)) == (shell in shells), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, prefix)


# ------------------------------- here-document bodies that no shell runs
#: (line, the decision 1.9.0 gave). The body of a here-document that no
#: shell reads as its script is text a program gets, but for what the
#: shell expands in it: a cd in that text moves nothing. The code before
#: this change searched the text for a directory word on a line it could
#: not follow and lost the directory for the whole line, so each line was
#: asked about on every host (refused on Codex). bash and dash read only
#: inside the workspace.
DATA_BODY_LINES = [
    ("cat > out.txt <<'EOF'\ncd ..\nEOF\ncat a.txt", CAPTURED),
    ("cat > build.sh <<'EOF'\n#!/bin/sh\ncd sub && make\nEOF\ncat build.sh", CAPTURED),
    ("cat > env.sh <<'EOF'\nexport HOME=/tmp\nEOF\ncat a.txt", CAPTURED),
    ("cat > out.txt <<EOF\npushd sub\nEOF\ncat a.txt", CAPTURED),
    ("tee notes.md <<'EOF' >/dev/null\nRun cd .. first\nEOF\ncat a.txt", CAPTURED),
    ("cat > notes.md <<EOF\nRun cd sub first, then $HOME\nEOF\ncat a.txt", CAPTURED),
]


@pytest.mark.parametrize("command,want", DATA_BODY_LINES)
def test_a_cd_in_a_here_document_no_shell_runs_moves_nothing(tmp_path, monkeypatch, command,
                                                             want):
    ws = _quoted_world(tmp_path)
    for shell in ("bash", "sh"):
        assert not _read_outside(_run(shell, command, ws)), (shell, command)
    assert _shape(_decide(command, ws, monkeypatch), command) == want, command


def test_a_cd_in_the_data_body_of_a_shell_given_c_moves_nothing(tmp_path, monkeypatch):
    """`bash -c 'cat > out.txt' <<EOF` writes its body to out.txt. 1.9.0
    read the body as bash's script, followed nothing on a line with a
    here-document, and asked on every host (refused on Codex); so did the
    code before this change. It is captured now, as `cat > out.txt <<EOF`
    with that body is."""
    ws = _quoted_world(tmp_path)
    command = "bash -c 'cat > out.txt' <<EOF\ncd ..\nEOF\ncat a.txt"
    for shell in ("bash", "sh"):
        assert not _read_outside(_run(shell, command, ws)), (shell, command)
    assert _shape(_decide(command, ws, monkeypatch), command) == CAPTURED


#: Guard: (line, the reason's start). bash and dash read the file beside
#: the workspace on each. The first was captured on Antigravity before this
#: change and asked about on Antigravity and dsh in 1.9.0: a here-document
#: body that no shell runs held `pushd`, so the line lost its directory,
#: and a lost directory leaves a file redirected into `tr` unjudged. The
#: others were captured on Antigravity in 1.9.0 and before this change.
#: Asked about on every host now (refused on Codex).
DATA_BODY_OUTSIDE_LINES = [
    ("bash -c 'cat > out.txt' <<EOF\npushd sub\nEOF\ntr -d z < ../outside.txt", OUTSIDE),
    ("cat > out.txt <<EOF\npushd sub\nEOF\ntr -d z < ../outside.txt", OUTSIDE),
    ("cat > out.txt <<'EOF'\npushd ..\nEOF\nwhile read l; do echo \"$l\"; done < ../outside.txt",
     OUTSIDE),
    ("cat > out.txt <<EOF\npushd sub && `echo a.txt`\nEOF\ntr -d z < ../outside.txt", OUTSIDE),
    ("cat > out.txt <<EOF\ncd $(pwd)/..\nEOF\ntr -d z < ../outside.txt", OUTSIDE),
]


@pytest.mark.parametrize("command,prefix", DATA_BODY_OUTSIDE_LINES)
def test_a_read_after_a_here_document_no_shell_runs_is_judged(tmp_path, monkeypatch, command,
                                                              prefix):
    ws = _quoted_world(tmp_path)
    for shell in ("bash", "sh"):
        assert _read_outside(_run(shell, command, ws)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, prefix)


#: Guard: (line, the reason's start). A body the shell runs, or expands,
#: still loses the directory or is judged where it runs: `. /dev/stdin`
#: reads the body as its script; a substitution in a body runs a cd that
#: the rest of the substitution follows; `${CDPATH:=..}` in the body of a
#: builtin's here-document sets CDPATH in the shell, so `cd sub` goes to
#: the directory beside the workspace. bash and dash read the file beside
#: the workspace on each. Asked about on every host (refused on Codex), as
#: before this change.
DATA_BODY_GUARD_LINES = [
    (". /dev/stdin <<'EOF'\ncd ..\nEOF\ncat outside.txt", LOST),
    ("cat <<EOF\n$(cd .. && cat outside.txt)\nEOF\ncat a.txt", OUTSIDE),
    (": <<EOF\n${CDPATH:=..}\nEOF\ncd sub && cat a.txt", LOST),
]


@pytest.mark.parametrize("command,prefix", DATA_BODY_GUARD_LINES)
def test_a_here_document_the_shell_runs_or_expands_still_moves_the_shell(
        tmp_path, monkeypatch, command, prefix):
    ws = _quoted_world(tmp_path)
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.txt").write_text("outside sub\n", encoding="utf-8")
    for shell in ("bash", "sh"):
        assert _read_outside(_run(shell, command, ws)), (shell, command)
    _assert_asked(_decide(command, ws, monkeypatch), command, prefix)


@pytest.mark.parametrize("text,bodies", [
    ("cat > f <<'EOF'\ncd ..\nEOF\ncat a.txt", ["cd ..\n"]),
    ("bash -c 'cat > f' <<EOF\npushd sub\nEOF", ["pushd sub\n"]),
    ("cat <<-'EOF'\n\tcd ..\n\tEOF", ["\tcd ..\n"]),
    ("cat <<'A' > f; cat <<B > g\none\nA\ntwo\nB", ["one\n", "two\n"]),
    ("x=$(cat <<'EOF'\ncd ..\nEOF\n)", ["cd ..\n"]),
    ("bash <<EOF\ncd ..\nEOF", []),
    (". /dev/stdin <<'EOF'\ncd ..\nEOF", []),
    ("cat <<EOF\n$(cd ..)\nEOF", ["\n"]),
    ("cat <<EOF\n`cd ..`\nEOF", ["\n"]),
    (": <<EOF\n${CDPATH:=..}\nEOF", ["\n"]),
    ("cat <<EOF\nn $((1+2)) cd `pwd` x\nEOF", ["n ", " cd ", " x\n"]),
    ("cat <<EOF\ncd \\$(pwd) $HOME\nEOF", ["cd \\$(pwd) $HOME\n"]),
])
def test_split_spans_names_the_text_of_here_documents_no_shell_runs(text, bodies):
    """The text of each body no shell reads as its script, in pieces around
    what the shell expands in it (an escaped `$` is text)."""
    from ctx.shsplit import split_spans

    ranges: list[tuple[int, int]] = []
    assert split_spans(text, data_bodies=ranges) is not None
    assert [text[a:b] for a, b in ranges] == bodies
