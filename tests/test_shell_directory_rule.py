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
    "command cd sub; builtin cd ..; head -n 3 sub/a.txt", "echo $(date); head -n 3 a.txt",
    "(ls); head -n 3 a.txt", "head -n 3 a.txt", "cd ./sub && cd sub && head -n 3 ../../a.txt",
    "CDPATH= cd sub; head -n 3 ../a.txt", "cd sub\\\n && head -n 3 ../a.txt",
])
def test_a_read_after_a_cd_the_flat_rule_follows_keeps_base(tmp_path, monkeypatch, command):
    """Guard: in a flat list a cd to a literal directory is followed, also
    behind `NAME=VALUE`, `command` or `builtin`, and a line with a
    subshell or substitution but no directory change keeps its directory;
    a workspace read keeps base's decision (no Read rule question)."""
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
