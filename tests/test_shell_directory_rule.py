"""The directory a shell line runs its parts in, as the hook follows it.

Round 5 of the review of the shell hook (V5-1 to V5-8) replaced the
structural walk (subshell save and restore, keyword flow marks, background
marking, a directory stack) with one conservative rule:

* Directory changes are followed only in a flat list of simple commands
  joined by ``;``, ``&&``, ``||``, ``|`` or a newline. A line that mentions
  a directory change (``cd``, ``pushd``, ``popd``, or ``OLDPWD``, ``CDPATH``
  or ``HOME``) together with anything the flat model does not handle
  (a backtick, ``$(``, ``(``, ``{``, ``<<``, a lone ``&``, a comment,
  ``if``/``while``/``for``/``case`` and the other compound words, ``exec``)
  loses the directory for the whole line, and so does ``eval``, ``source``,
  ``.``, ``alias``, ``trap``, ``enable`` or a dynamic word in command
  position anywhere in it.
* In a flat list a ``cd DIR`` to a literal, existing directory is followed;
  ``cd -``, ``cd`` alone, ``cd ~``, a cd with an option or a dynamic
  operand, ``pushd`` and ``popd`` lose it from there.
* Where the directory is lost the Read rule judges every relative operand
  as outside: asked about, refused on Codex.
* The grep byte bound (a grep's own ``-m N`` run as typed) applies only to
  a grep that is the whole line; any other line with such a grep is
  captured whole, as 7be3f50 did.

Every line below was approved at ae50cd6 (allowed on Antigravity and dsh,
no decision on Claude Code and Codex) while bash read outside the
workspace or printed more than the bound.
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
    return subprocess.run([shell, "-c", command], cwd=ws, capture_output=True, timeout=60,
                          env=env, check=False).stdout


#: (line, the directory whose f.js is 2 MB): each grep prints it whole
#: under bash and sh, and ran as typed at ae50cd6.
GREP_LINES = [
    # V5-1: a later part found inside an earlier one lost its subshell,
    # substitution or background.
    ("FOO=1 cd sub; cd sub & grep -m 1 foo f.js", "sub"),
    ('command cd sub && echo "$(cd sub)" && grep -m 1 foo f.js', "sub"),
    # V5-3: `fi`, `done` or `}` as an ordinary word closed the block early.
    ("if false; then echo fi; cd sub; fi; grep -m 1 foo f.js", "."),
    ("if false; then fi=1; cd sub; fi; grep -m 1 foo f.js", "."),
    ("if false; then echo a,fi; cd sub; fi; grep -m 1 foo f.js", "."),
    ("if false; then # fi\ncd sub; fi; grep -m 1 foo f.js", "."),
    ("while false; do echo All done; cd sub; done; grep -m 1 foo f.js", "."),
    ("for i in; do echo done; cd sub; done; grep -m 1 foo f.js", "."),
    ("false && { echo }; cd sub; }; grep -m 1 foo f.js", "."),
    # V5-4: a cd inside backticks.
    ("echo `cd sub`; grep -m 1 foo f.js", "."),
    ("X=`cd sub`; grep -m 1 foo f.js", "."),
    # V5-5: `cd -` after an assignment to OLDPWD.
    ("cd .; OLDPWD=sub; cd -; grep -m 1 foo f.js", "sub"),
    ("cd .; OLDPWD=sub cd -; grep -m 1 foo f.js", "sub"),
    # V5-6: leaving a subshell restored the state from before a merge.
    ("if false; then cd sub; fi && (true) && cd lib && grep -m 1 foo f.js", "lib"),
    # V5-7: an and-or list sent to the background.
    ("cd sub && true & grep -m 1 foo f.js", "."),
    ("cd sub && cd sub & grep -m 1 foo f.js", "."),
]


@pytest.mark.parametrize("command,huge", GREP_LINES)
def test_a_grep_after_a_cd_the_flat_rule_does_not_follow_is_asked_about(tmp_path, monkeypatch,
                                                                        command, huge):
    """V5-1, V5-3 to V5-7 (introduced by the branch). Each line printed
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
    # V5-1
    "command cd sub; (cd sub); head -n 3 ../../outside.txt",
    'command cd sub && echo "$(cd sub)" && head -n 3 ../../outside.txt',
    "FOO=1 cd sub && X=$(cd sub && pwd) && head -n 3 ../../outside.txt",
    "FOO=1 cd sub; cd sub & head -n 3 ../../outside.txt",
    'CDPATH= cd sub && echo "$(cd sub)" && head -n 3 ../../outside.txt',
    # V5-2: a script that starts where the hook cannot name.
    "cd \"$X\" && sh -c 'head -n 3 ../outside.txt'",
    "cd \"$X\" && sh -c 'cd .. && head -n 3 outside.txt'",
    "cd \"$X\" && bash -c 'cd .. && head -n 3 outside.txt'",
    "cd \"$Y\" && bash -c 'cd ../.. && head -n 3 etc/hostname'",
    # V5-3 (pre-existing on the Read rule side)
    "if false; then echo fi; cd sub; fi; head -n 3 ../outside.txt",
    "if false; then # fi\ncd sub; fi; head -n 3 ../outside.txt",
    "while false; do echo done; cd sub; done; head -n 3 ../outside.txt",
    "false && { echo }; cd sub; }; head -n 3 ../outside.txt",
    # V5-4
    "echo `cd sub`; head -n 3 ../outside.txt", 'echo "`cd sub`"; head -n 3 ../outside.txt',
    "X=`cd sub`; head -n 3 ../outside.txt",
    # V5-5
    "cd sub; OLDPWD=/; cd -; head -n 3 etc/hostname",
    # V5-6
    "if false; then cd sub; fi && (true) && cd lib && head -n 3 ../../outside.txt",
    # V5-7
    "cd sub && true & head -n 3 ../outside.txt", "cd sub || true & head -n 3 ../outside.txt",
    # Quoting the flat model does not read: ANSI-C quotes, and `time -p`
    # (bash's keyword, which runs the cd in the shell).
    "$'cd' ..; head -n 3 outside.txt", "cd $'..'; head -n 3 outside.txt",
    "time -p cd ..; head -n 3 outside.txt",
]


@pytest.mark.parametrize("command", READ_LINES)
def test_a_read_after_a_cd_the_flat_rule_does_not_follow_is_asked_about(tmp_path, monkeypatch,
                                                                        command):
    """V5-1 (introduced: a part was located by searching for its text, and
    `cd sub` was found inside `command cd sub`), V5-2 (introduced: a `sh
    -c` script after `cd "$X"` started in an unnamed directory and its
    relative reads went unjudged) and V5-3 to V5-7 (pre-existing on the
    Read rule side). Each read the file beside the workspace, or /etc,
    with no question on any host. The directory is lost now, and the read
    is asked about as outside on every host (refused on Codex)."""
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
    """Found by the round 5 differential fuzz (bash and dash against the
    hook). A line continuation in front of `|` hid the pipe: at ae50cd6 a
    cd that ends in a pipeline's subshell was followed, and `cd sub\\
    <newline> | head -n 3 ../outside.txt` read the file beside the
    workspace with no question on any host. A cd behind `CDPATH=DIR`
    searches DIR first (`CDPATH=/x cd sub; head -n 3 ../a.txt` reads
    /x/a.txt); ae50cd6 asked about it by following each place CDPATH may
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
    read keeps base's decision (no Read rule question). Round 6 moved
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
    """Item 4, round 5 (a deliberate change). The byte bound that lets a
    grep's own `-m N` run as typed is proven only for a grep that is the
    whole line, measured at the workspace root; ae50cd6 applied it to a
    grep anywhere in a compound and followed cds to measure it, which is
    where V5-1 and V5-3 to V5-7 went wrong. Any other line is captured
    whole on Antigravity (refused with the capture named where the payload
    takes no rewrite, and on dsh). The whole line, also behind sudo or
    time, still runs as typed."""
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
    """V5-1 (introduced). Parts were placed in the line by searching for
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
    """V5-1: each copy of a repeated part maps to where it stands, not to
    the first place its text occurs; each span splits back to its part."""
    from ctx.shsplit import split_spans

    spans = split_spans(line)
    assert spans is not None, line
    ends = [end for _seg, _start, end in spans]
    starts = [start for _seg, start, _end in spans]
    assert starts == sorted(starts) and all(e <= s for e, s in zip(ends, starts[1:])), spans
    for seg, start, end in spans:
        assert split_spans(line[start:end]) == [(seg, 0, end - start)], (line, seg, start)


# ------------------------------------------------------------------ round 6
def _run(shell: str, command: str, ws: Path, **env_extra: str) -> bytes:
    env = {k: v for k, v in os.environ.items()
           if k not in ("CDPATH", "BASH_ENV", "ENV", "X", "Y", "OLDPWD", "EDITOR")}
    env.update(env_extra)
    return subprocess.run([shell, "-c", command], cwd=ws, capture_output=True, timeout=60,
                          env=env, check=False).stdout


#: (line, the shells that read the file beside the workspace). NEW5-1: each
#: names its file through `$PWD` where the directory is lost.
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
    """NEW5-1 (blocker, introduced by 7bc16e5). Where the directory is
    lost, `$PWD` expanded to nothing the hook could name, which counted as
    a path made at run time, and the Read rule skipped the operand: each
    line read the file beside the workspace (or one in HOME) and was
    captured on Antigravity, refused only to be re-run through ctx run on
    legacy Antigravity and dsh, and given no decision on Claude Code and
    Codex; the two `mkdir -p sub` lines ran as typed. ae50cd6 asked about
    all but the `cd "$X" && sh -c` line, which it captured too. `$PWD`
    there stands for a directory the hook does not know now, and the read
    is asked about as outside on every host (refused on Codex)."""
    ws, other = _pwd_world(tmp_path, monkeypatch)
    for shell in shells:
        assert b"outside" in _run(shell, command, ws, X=str(other)), (shell, command)
    _assert_asked_as_outside(_decide(command, ws, monkeypatch), command)


#: Lines that name a directory through `$PWD`, `$OLDPWD` or bash's
#: directory tildes in ways the hook did not judge at ae50cd6 or 7bc16e5.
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
    """Found by the round 6 differential fuzz and probes (pre-existing at
    7be3f50 and ae50cd6, except the `env -C sub bash -c "..."` line,
    which ae50cd6 asked about). Each line read a file outside the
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


#: Whitespace the shell does not split words on. NEW5-4 (pre-existing).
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
    """NEW5-4 (pre-existing at 7be3f50 and ae50cd6). bash and dash split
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


#: A cd that fails when the shell runs it. NEW5-5 (pre-existing).
FAILING_CD_LINES = [
    ("cd sub >&5; head -n 3 ../outside.txt", ("bash", "sh")),
    ("cd sub 2>&7; head -n 3 ../outside.txt", ("bash", "sh")),
    ("cd sub <&6; head -n 3 ../outside.txt", ("bash", "sh")),
    ("cd sub 2>&7; grep -m 1 outside ../outside.txt", ("bash", "sh")),
    ("set -r; cd sub; head -n 3 ../outside.txt", ("bash",)),
    ("bash -r -c 'cd sub; head -n 3 ../outside.txt'", ("bash", "sh")),
    # NEW5-8: dash has no `builtin`, so the cd does not run there.
    ("builtin cd sub; head -n 3 ../outside.txt", ("sh",)),
    ("builtin cd sub || head -n 3 ../outside.txt", ("sh",)),
]


@pytest.mark.parametrize("command,shells", FAILING_CD_LINES)
def test_a_cd_that_may_fail_when_it_runs_loses_the_directory(tmp_path, monkeypatch,
                                                            command, shells):
    """NEW5-5 (pre-existing at 7be3f50 and ae50cd6) and NEW5-8. A
    redirection onto a descriptor above 2 fails when that descriptor is
    not open, and the cd does not run; bash's restricted mode (`set -r`,
    `bash -r`) refuses every cd; dash has no `builtin`. The hook followed
    each cd into sub and judged `../outside.txt` from there (inside), while
    the shell stayed in the workspace and read the file beside it:
    captured on Antigravity (no decision on Claude Code and Codex, which
    7be3f50 asked about for `builtin cd`). The directory is lost there now:
    asked about as outside on every host (refused on Codex)."""
    ws = _world(tmp_path)
    for shell in shells:
        assert b"outside" in _run(shell, command, ws), (shell, command)
    _assert_asked_as_outside(_decide(command, ws, monkeypatch), command)


def test_builtin_cd_loses_the_directory(tmp_path, monkeypatch):
    """NEW5-8, the deliberate change to the followed-cd guard above: under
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
    """Guard for NEW5-5: a redirection onto descriptor 0, 1 or 2, closing
    one, and `set` without -r keep the cd followed."""
    ws = _world(tmp_path)
    for host, (_kind, reason, _runs) in _decide(command, ws, monkeypatch).items():
        assert "resolves outside" not in reason, (host, command, reason)


#: (line, what it prints more than 2 MB of): a part ctx cannot vouch for
#: beside a part whose output has no proven bound.
UNVOUCHED_BOUND_LINES = [
    # NEW5-2 (introduced: ae50cd6 started reading env -C, which 7be3f50
    # did not unwrap and asked about).
    "env -C sub sh -c 'echo fi'; grep -m 1 foo f.js",
    "env -C sub sh -c 'echo fi'; cat f.js",
    # The same with no wrapper (pre-existing at 7be3f50 and ae50cd6).
    "sh -c 'true'; grep -m 1 foo f.js", "mkdir -p sub; grep -m 1 foo f.js",
    "bash -c 'true' && grep -m 1 foo f.js", "nice -n 5 sh -c true; grep -m 1 foo f.js",
    "mkdir -p sub; cat f.js",
]


@pytest.mark.parametrize("command", UNVOUCHED_BOUND_LINES)
def test_an_unvouched_part_beside_an_unbounded_one_is_asked_about(tmp_path, monkeypatch,
                                                                   command):
    """NEW5-2. A compound with an allowed part ctx does not vouch for (a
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
    """Guard for NEW5-2: where every other part is allowed as it is, the
    line is still left to the host as typed."""
    ws = _world(tmp_path)
    for host, (kind, _reason, runs) in _decide(command, ws, monkeypatch).items():
        want = "none" if host in ("claude-code", "codex") else "allow"
        assert (kind, runs) == (want, command), (host, command)


#: A shell that runs a command string behind options other than a plain
#: leading `-c`, with a script ctx cannot find or cannot split. Found by the
#: round 6 differential fuzz (`bash -r -c 'case x in x) cat ~-/f;; esac'`);
#: pre-existing at 57ff133, 7be3f50, ae50cd6 and 7bc16e5.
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
    (`bash --norc -c`, `bash -o pipefail -c`: its own reason since round 7,
    where it said "cannot be split" of a script that splits)."""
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
    """Guard for NEW5-4. bash and dash run `\\vsudo` as one word (not
    found), but a host that trims the line before its shell sees it (as
    JavaScript's trim does) runs `sudo -n grep ... ../outside.txt`. The Read
    rule judges both readings, and the read is asked about as outside, as
    it was before the line kept that whitespace."""
    ws = _world(tmp_path)
    assert b"outside" in _run("bash", command.strip(), ws), command
    _assert_asked_as_outside(_decide(command, ws, monkeypatch), command)


# ---------------------------------------------------------------------------
# Round 7: every path is judged where the kernel opens it, through one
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
    # NEW-R2-1 (introduced by 2ef1c04): `~+` after a cd into a link was
    # joined and normalised as text, ws/link/../f.js to ws/f.js.
    ("cd link && head -n 3 ~+/../f.js", ("bash",)),
    ("cd link; head -n 3 ~+/../f.js", ("bash",)),
    ("cd link && tail -n 2 ~+/../outside.txt", ("bash",)),
    ("cd link && head -c 100 ~+/../f.js", ("bash",)),
    ("cd link && cat ~+/../outside.txt", ("bash",)),
    ("cd link && grep -c outside ~+/../outside.txt", ("bash",)),
    ("cd link && grep -m 1 foo ~+/../f.js", ("bash",)),
    ("cd link && sudo -n grep -m 1 foo ~+/../f.js", ()),
    # NEW-R2-3 (introduced by the branch): a wrapper's directory was
    # normalised as text; `env -C` is a chdir, which the kernel resolves.
    ("env -C link/.. head -n 3 outside.txt", ("bash", "sh")),
    ("env -C sub/lnk/.. head -n 3 ../outside.txt", ("bash", "sh")),
    ("env -C link/.. cat outside.txt", ("bash", "sh")),
    ("env --chdir=link/.. head -n 3 outside.txt", ("bash", "sh")),
    ("env -C link head -n 3 ../outside.txt", ("bash", "sh")),
    ("env -C sub/lnk head -n 3 ../../outside.txt", ("bash", "sh")),
    ("ctx run --cwd sub/lnk -- head -n 3 ../../outside.txt", ()),
    # NEW-R2-4 (pre-existing): the Read rule normalised `..` after a link.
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
    """NEW-R2-1, NEW-R2-3 and NEW-R2-4. Each line reads tmp/f.js or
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
    """NEW-R2-4 through the Read tool's door: ws/link/../f.js is tmp/f.js,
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
    # NEW-R2-2 (introduced by 2ef1c04): the verifier's lines.
    ('X=P; Y=WD; unset "$X$Y"; head -n 3 "${PWD:-..}/outside.txt"', ("bash", "sh")),
    ('X=P; Y=WD; unset "$X$Y"; head -n 3 "${PWD-..}/outside.txt"', ("bash", "sh")),
    ('X=P; Y=WD; unset "$X$Y"; head -n 3 "${PWD:=..}/outside.txt"', ("bash", "sh")),
    ('X=P; Y=WD; unset "$X$Y"; cat "${PWD:-..}/outside.txt"', ("bash", "sh")),
    ('X=P; Y=WD; unset "$X$Y"; grep -c outside "${PWD:-..}/outside.txt"', ("bash", "sh")),
    ('X=P; Y=WD; export "$X$Y="; head -n 3 "${PWD:-..}/outside.txt"', ("bash", "sh")),
    ('N=PW; unset "${N}D"; tail -n 2 "${PWD:-..}/outside.txt"', ("bash", "sh")),
    # Dynamic writes that set PWD to `..` (pre-existing at 57ff133).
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
    """NEW-R2-2. Each line reads tmp/outside.txt beside the workspace and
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


#: NEW-R2-CHDIR (pre-existing): dash's and zsh's `chdir` is `cd`.
CHDIR_LINES = [
    "chdir ..; head -n 3 outside.txt", "chdir .. && head -n 3 outside.txt",
    "chdir ..; cat outside.txt", "chdir ..; grep -c outside outside.txt",
]


@pytest.mark.parametrize("command", CHDIR_LINES)
def test_chdir_loses_the_directory(tmp_path, monkeypatch, command):
    """NEW-R2-CHDIR. Under dash `chdir ..` is `cd ..` and the line reads
    the file beside the workspace; the hook judged the read from the
    workspace (asked about as unvouched on Antigravity and dsh, no decision
    on Claude Code and Codex). `chdir` is a directory word that loses the
    directory, like `pushd`: asked about on every host (refused on Codex)."""
    ws = _link_world(tmp_path)
    assert _read_outside(_run("sh", command, ws)), command
    _assert_asked(_decide(command, ws, monkeypatch), command, LOST)


#: NEW-R2-NEW5-7: common lines after a directory change ctx does not
#: follow, all reading workspace files. They stay asked about (refused on
#: Codex), with their own reason.
LOST_REASON_LINES = [
    "source .venv/bin/activate && cat a.txt", ". .venv/bin/activate && grep -c foo f.js",
    "(cd sub && make) && cat a.txt", "cd sub && cat a.txt # show it",
    'cd "$(git rev-parse --show-toplevel)" && cat a.txt', "make && cd sub; cat a.txt",
    "env -C sub sh -c 'head -n 3 a.txt'",
]


@pytest.mark.parametrize("command", LOST_REASON_LINES)
def test_a_read_where_the_directory_is_lost_says_ctx_cannot_tell(tmp_path, monkeypatch,
                                                                 command):
    """NEW-R2-NEW5-7. These read workspace files, yet were refused on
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
    """NEW-R2-DOC. A script behind shell options ctx does not read is put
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
    # Introduced in round 7 and found by its symlink fuzz: `~+` on a line
    # that may set PWD names no directory, and an unplaced env -C directory
    # left the operands judged where the program starts.
    ("printf '%s\\n' x; env -C ~+/.. head -n 3 outside.txt", ("bash",), {}),
    ("printf '%s\\n' x\nenv -C ~+/.. grep -m 1 foo ./f.js", ("bash",), {}),
    ('N=PWD; export "$N"=..; env -C "$PWD" head -n 3 outside.txt', ("bash", "sh"), {}),
    # Introduced by the branch: `~-` (asked about at 57ff133 and 7be3f50).
    ("env -C ~- head -n 3 outside.txt", ("bash",), {"OLDPWD": ".."}),
    # Pre-existing (captured on Antigravity at 57ff133 and 7be3f50).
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


# ------------------------------------------------------------------ round 8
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
#: NEW-V6-1 (introduced by 02e220e except the cd lines, which 2ef1c04 let
#: run too): a NUL or a lone surrogate in one path raised inside the one
#: resolver, and the internal-error policy (allow by default) let the
#: whole line run, the other operands unread.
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
    """NEW-V6-1. Each line ran as typed on Antigravity, legacy Antigravity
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
    """NEW-V6-1 and NEW-V6-2 through the Read tool's door: a path with a
    NUL or a lone surrogate, or one through /proc (as written, through
    /dev/fd, or through a workspace link to /proc/self/cwd), is asked
    about, never let through by an internal error. The hook runs in the
    workspace, as hosts start it, so /proc/self/cwd is the workspace in its
    own process: `/proc/self/cwd/a.txt` and `me/a.txt` got no decision, and
    `me/../outside.txt` (the parent of the reading process's directory)
    none at 2ef1c04."""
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


#: (line, the shells it reads a file outside the workspace under). NEW-V6-2
#: (introduced by the branch for the wrapper lines; the cd lines are older):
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
    """NEW-V6-2. /proc/self/cwd names the directory of the process that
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


#: (line, the shells it reads a file outside the workspace under). NEW-V6-3
#: (pre-existing at every tree): a write to PWD the PWD rule missed. `{TMP}`
#: is the directory the workspace is in (an unset PWD makes "$PWD{TMP}"
#: that directory). ws/0 -> .. is a link an arithmetic PWD=0 reads through.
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
    """NEW-V6-3. Each line sets or unsets PWD through a name made at run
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
    """NEW-V6-4 (introduced by 02e220e): any line that named the word chdir
    lost the directory and was asked about (refused on Codex). In a flat
    list chdir counts only as the word a part runs."""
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
    """Guard for NEW-V6-4: past a redirection, `command` or an assignment,
    chdir is still the word the part runs, and dash moves on it."""
    ws = _link_world(tmp_path)
    assert _read_outside(_run("sh", command, ws)), command
    _assert_asked(_decide(command, ws, monkeypatch), command, LOST)


# ------------------------------------------------------------------ round 9
#: (line, the shells that read a file outside the workspace, variables).
#: N-A (introduced by the branch): `ctx run --cwd DIR` was resolved from
#: the session's workspace root, while ctx resolves it from the root it
#: finds where it starts (cli.py resolve_workspace): after `cd ..`, the
#: directory above the workspace.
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
    # HOOK12-GITFILE-ANCESTOR: such a .git file in an ancestor below the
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
    """N-A. At a31383f and 2ef1c04 each line ran as typed on Antigravity
    (both payload shapes) and dsh, and got no decision on Claude Code and
    Codex; 7be3f50 asked about them. Now `--cwd` is resolved from the root
    ctx finds from the shell's directory, so the read is judged where ctx
    runs it: asked about on every host (refused on Codex)."""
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
    """Guard for N-A: from a directory inside the workspace ctx finds the
    workspace's own root (its ctx.toml), so `--cwd` reads stay inside and
    are not asked about."""
    ws = _marker_world(tmp_path)
    got = _decide(command, ws, monkeypatch)
    for host, (kind, reason, _runs) in got.items():
        assert "resolves outside" not in reason, (host, command, got)


def test_ctx_run_cwd_runs_where_the_hook_now_judges_it(tmp_path):
    """N-A end to end: the real ctx, started in the directory above the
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
    # From below a .git file ctx does not read (HOOK12-GITFILE-ANCESTOR),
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
#: N-I (pre-existing) and N-I2 (introduced by the branch): find's start
#: point ctx cannot expand was skipped, so a reader find -exec runs on the
#: files under it was not judged.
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
    """N-I and N-I2. Each line hands a reader the files beside the
    workspace (under the shells named). The start point was skipped, so the
    line ran as typed on Antigravity and dsh, and the two wrapped lines,
    captured at 7be3f50, ran as typed at a31383f. Now the files are read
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
    """Guard for N-I: a start point ctx can name is judged as before."""
    ws = _link_world(tmp_path)
    got = _decide(command, ws, monkeypatch)
    for host, (kind, reason, _runs) in got.items():
        assert "resolves outside" not in reason, (host, command, got)


# ------------------------------------------------------------------ round 10
#: (line, the shells that read a file outside the workspace). s.sh runs
#: `cd ..`, s.txt holds `; cd ..`. HOOK10-GAP-NARROW: each hides a change
#: of directory behind a redirection in front of the word the part runs,
#: written so that the hook took another word for it (`0` behind `<& 0`,
#: `{fd}<a.txt` whole, `source<a.txt` whole, a word inside `<(…)`), or in
#: a line the splitter cannot split (a here-string). At ce3db80 each was
#: captured on Antigravity and got no decision on Claude Code and Codex.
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
    """HOOK10-GAP-NARROW. The word a part runs is found behind every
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
#: here-string or whose here-document it read as data. At ce3db80 each was
#: captured on Antigravity and got no decision on Claude Code and Codex.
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
    """HOOK10-GAP-NARROW, the same family on the Read rule's side: the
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
    """Guard for HOOK10-GAP-NARROW: redirections on lines that read only
    inside the workspace keep the decision they had at ce3db80; none is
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
    """Guard: these were asked about at ce3db80 and still are (a process
    substitution stays one word, so `>&2)` inside it is not taken for the
    word the part runs)."""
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
