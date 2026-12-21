"""Shell readers reach the Read tool's decision for the same file.

The rule, for each file a reader opens FOR READING (Read tool or shell
reader), in order: a secret path asks (always, also over user allow rules);
anything that is not a regular file or directory asks (``/dev/null`` keeps
base's decision); inside the workspace (links resolved, named relatively or
absolutely) keeps base's decision; inside a directory the host handed this
session (its tool-results directory, the scratchpad the payload names) too;
anywhere else gets the outside decision unless the user allowed the command.
An output-redirect target is never a read, and what cannot be seen in the
command text (an environment variable, a substitution) keeps base's decision.
"""

from __future__ import annotations

import io
import json
import os
import sys

import pytest

from ctx import hook

HOSTS = ("claude-code", "antigravity", "codex")
READERS = ("cat {}", "head -n 5 {}", "tail {}", "less {}", "more {}", "grep line {}",
           "grep -c line {}", "awk '{{print}}' {}", "sed -n 1,5p {}", "sort {}", "nl {}",
           "cut -c1 {}", "tac {}", "strings {}", "jq . {}", "bat {}", "zcat {}", "xxd {}")
SESSION = "s1"


@pytest.fixture()
def world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    results = cfg / "projects" / "proj" / SESSION / "tool-results"
    results.mkdir(parents=True)
    (results / "b1.txt").write_text("saved\n", encoding="utf-8")
    other_results = cfg / "projects" / "proj" / "other-session" / "tool-results"
    other_results.mkdir(parents=True)
    (other_results / "b2.txt").write_text("saved\n", encoding="utf-8")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "notes.txt").write_text("n\n", encoding="utf-8")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".git").mkdir()
    (ws / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    (ws / "a.txt").write_text("line 1\nline 2\n", encoding="utf-8")
    (ws / "sub").mkdir()
    (ws / ".env").write_text("TOKEN=x\n", encoding="utf-8")
    outside = tmp_path / "outside.log"
    outside.write_text("outside\n", encoding="utf-8")
    (home / "notes.txt").write_text("notes\n", encoding="utf-8")
    (ws / "link_out.txt").symlink_to(outside)
    (ws / "link_in.txt").symlink_to("a.txt")
    (ws / "link_secret.txt").symlink_to(".env")
    os.mkfifo(ws / "pipe.fifo")
    classes = {
        "workspace file": "a.txt",
        "absolute workspace file": str(ws / "a.txt"),
        "link in": "link_in.txt",
        "tool results": str(results / "b1.txt"),
        "scratchpad": str(scratch / "notes.txt"),
        "another session's results": str(other_results / "b2.txt"),
        "outside /tmp": str(outside),
        "outside home": "~/notes.txt",
        "outside etc": "/etc/hosts",
        "link out": "link_out.txt",
        "secret": ".env",
        "link to secret": "link_secret.txt",
        "device": "/dev/zero",
        "stdin device": "/dev/stdin",
        "fifo": "pipe.fifo",
        "parent of workspace": "../outside.log",
    }
    return {"ws": ws, "home": home, "classes": classes, "results": results,
            "scratch": scratch, "outside": outside, "tmp": tmp_path}


def _emit(flavor: str, payload: dict) -> dict:
    stdin, stdout = sys.stdin, sys.stdout
    sys.stdin, sys.stdout = io.StringIO(json.dumps(payload)), io.StringIO()
    try:
        hook.main_pre_tool_use(flavor)
        return json.loads(sys.stdout.getvalue())
    finally:
        sys.stdin, sys.stdout = stdin, stdout


def _payload(flavor: str, world, *, command: str | None = None, path: str | None = None,
             cwd=None) -> dict:
    ws = world["ws"]
    cwd = str(cwd or ws)
    if flavor == "antigravity":
        name, args = (("run_command", {"CommandLine": command}) if command is not None
                      else ("read_file", {"Path": path}))
        return {"conversationId": "00000000-0000-4000-8000-000000000000", "cwd": cwd,
                "hookEventName": "PreToolUse", "workspacePaths": [str(ws)],
                "scratchpad_dir": str(world["scratch"]), "session_id": SESSION,
                "toolCall": {"name": name, "args": args, "id": "c1"}}
    tool, ti = (("Bash", {"command": command}) if command is not None
                else ("Read", {"file_path": path}))
    return {"session_id": SESSION, "cwd": cwd, "hook_event_name": "PreToolUse",
            "scratchpad_dir": str(world["scratch"]), "tool_name": tool, "tool_input": ti}


def _kind(flavor: str, out: dict) -> str:
    """ask | deny | pass: the permission outcome, whatever runs."""
    if flavor == "antigravity":
        d = out.get("decision")
        return "ask" if d in ("ask", "force_ask") else ("deny" if d == "deny" else "pass")
    d = (out.get("hookSpecificOutput") or {}).get("permissionDecision")
    return "ask" if d == "ask" else ("deny" if d == "deny" else "pass")


def _run(world, flavor, command, **kw):
    return _kind(flavor, _emit(flavor, _payload(flavor, world, command=command, **kw)))


def _read_rule_fired(out: dict) -> bool:
    text = json.dumps(out)
    return any(r in text for r in ("path resolves outside", "not a regular file",
                                   "secret-bearing path"))


def _abs(world, rel: str) -> str:
    if rel.startswith("~"):
        return str(world["home"]) + rel[1:]
    return rel if os.path.isabs(rel) else os.path.normpath(str(world["ws"] / rel))


ASKS = {"claude-code": "ask", "antigravity": "ask", "codex": "deny"}
PASS_CLASSES = ("workspace file", "absolute workspace file", "link in", "tool results",
                "scratchpad")


@pytest.mark.parametrize("flavor", HOSTS)
def test_shell_readers_match_the_read_tool_over_the_path_classes(world, flavor):
    mismatches = []
    for cls, rel in world["classes"].items():
        read = _kind(flavor, _emit(flavor, _payload(flavor, world, path=_abs(world, rel))))
        want_read = "pass" if cls in PASS_CLASSES else ASKS[flavor]
        if read != want_read:
            mismatches.append(("Read", cls, want_read, read))
        for tmpl in READERS:
            for prefix in ("", "sudo ", "sudo -u root ", "exec "):
                cmd = prefix + tmpl.format(rel)
                got = _run(world, flavor, cmd)
                if cls in PASS_CLASSES:
                    # base's own decision stands (a wrapper with options is
                    # an unknown command on Antigravity, as it was)
                    out = _emit(flavor, _payload(flavor, world, command=cmd))
                    if _read_rule_fired(out):
                        mismatches.append((cls, cmd, "base", got))
                elif got != read:
                    mismatches.append((cls, cmd, read, got))
    assert not mismatches, mismatches


#: Greps that print at most one line per file: a count, a file name, a status.
ONE_LINE_GREPS = ("grep -c line {}", "grep --count line {}", "grep -ci line {}",
                  "grep -Hc line {}", "grep -l line {}", "grep -L line {}", "grep -q line {}")


def _runs_as(flavor: str, out: dict, typed: str) -> str | None:
    """The command line the host runs for ``typed``, or None if it asks or refuses."""
    if flavor == "antigravity":
        if out.get("decision", "allow") != "allow":
            return None
        return (out.get("overwrite") or {}).get("CommandLine", typed)
    hso = out.get("hookSpecificOutput") or {}
    if hso.get("permissionDecision") in ("ask", "deny") or out.get("decision") == "block":
        return None
    return (hso.get("updatedInput") or {}).get("command", typed)


@pytest.mark.parametrize("steering", ["auto", "rewrite", "deny"])
def test_a_grep_that_prints_one_line_per_file_keeps_the_read_rules_and_runs_as_typed(
        world, steering):
    """Where the Read rules let a one-line grep run (a workspace file, a
    directory the host handed the session), every host runs it as typed in
    every steering mode: no -m cap, which changes the answer (1.9.0 ran
    `grep -m 25 -c line a.txt` on Antigravity and, under steering =
    "rewrite", on Claude Code: a count that stops at 25), and no refusal
    (1.9.0 refused it on every host under steering = "deny"). Where they do
    not (outside, a secret, a device), it gets the Read tool's decision for
    the same file: the allow does not skip those rules. A wrapper with options
    (`sudo -u`, `exec`) is an unknown command on Antigravity, so only bare
    and `sudo` forms are run here."""
    (world["ws"] / "ctx.toml").write_text(
        f'version = 1\n[guard]\nsteering = "{steering}"\n', encoding="utf-8")
    mismatches = []
    for flavor in HOSTS:
        for cls, rel in world["classes"].items():
            read = _kind(flavor, _emit(flavor, _payload(flavor, world, path=_abs(world, rel))))
            for tmpl in ONE_LINE_GREPS:
                for prefix in ("", "sudo "):
                    cmd = prefix + tmpl.format(rel)
                    out = _emit(flavor, _payload(flavor, world, command=cmd))
                    if cls in PASS_CLASSES:
                        if _runs_as(flavor, out, cmd) != cmd or _read_rule_fired(out):
                            mismatches.append((flavor, cls, cmd, out))
                    elif _kind(flavor, out) != read or not _read_rule_fired(out):
                        mismatches.append((flavor, cls, cmd, read, out))
    assert not mismatches, mismatches


AGY_UNCHANGED = {
    # command: emitted on Antigravity before and after (captured = rewritten
    # to `ctx run`)
    "cat a.txt": "captured", "cat link_in.txt": "captured", "sudo cat a.txt": "captured",
    "cat a.txt | wc -l": "captured", "cat a.txt > out.txt": "captured",
    "grep line a.txt | wc -l": "captured", "sed -n 1,5p a.txt": "captured",
    "head a.txt": "allow", "tail a.txt": "allow", "sort a.txt": "captured",
    "cat ../ws/a.txt": "captured", "cat a.*": "captured",
'head -n 2 "$F"': "captured",
    "cat $(echo /etc/shadow)": "captured", "cat $TMPDIR/x": "captured",
    "cat /dev/null": "captured", "cat < /dev/null": "captured",
    "gzip /tmp/x": "force_ask",
}


@pytest.mark.parametrize("command,want", sorted(AGY_UNCHANGED.items()))
def test_ordinary_and_dynamic_reads_keep_their_decision(world, command, want):
    out = _emit("antigravity", _payload("antigravity", world, command=command))
    # An ask stays an ask: a capture beside it runs only once the user approves.
    captured = "ctx" in str((out.get("overwrite") or {}).get("CommandLine", ""))
    got = "captured" if captured and out["decision"] == "allow" else out["decision"]
    assert got == want, (command, out)
    assert (captured and got == "force_ask") == (command == "gzip /tmp/x"), (command, out)
    for flavor in ("claude-code", "codex"):
        assert _run(world, flavor, command) == "pass", (flavor, command)


REDIRECT_OPS = (">", ">>", "2>", "&>", ">&", ">|", "1>", "2>>", "&>>")


@pytest.mark.parametrize("op", REDIRECT_OPS)
@pytest.mark.parametrize("space", [" ", ""])
@pytest.mark.parametrize("target", ["/dev/null", "/tmp/ctx-redir-test.out", "out.txt"])
def test_an_output_redirect_target_is_never_a_read(world, op, space, target):
    for cmd in (f"cat a.txt {op}{space}{target}", f"grep -q line a.txt {op}{space}{target} 2>&1",
                f"sort a.txt {op}{space}{target}"):
        for flavor in HOSTS:
            out = _emit(flavor, _payload(flavor, world, command=cmd))
            assert not _read_rule_fired(out), (flavor, cmd, out)
            if flavor != "antigravity":
                assert _kind(flavor, out) == "pass", (flavor, cmd)


@pytest.mark.parametrize("command", [
    "sudo cat /etc/shadow", "doas cat /etc/shadow", "sudo head -n 3 /etc/hosts",
    "sudo -u u cat /etc/shadow", "sudo -n cat /etc/hosts", "sudo -E cat /etc/hosts",
    "sudo -u u -- cat /etc/hosts", "exec cat /etc/hosts", "builtin cat /etc/hosts",
    "ionice -c 3 cat /etc/hosts", "nice -n 5 cat /etc/hosts", "env -i cat /etc/hosts",
    "timeout -k 1 5 cat /etc/hosts",
    "cat link_out.txt", "cat /dev/zero", "cat /dev/urandom", "cat /dev/stdin",
    "cat pipe.fifo", "cat /etc/hosts | wc -l", "cat /etc/hosts > out.txt 2>&1",
    "ctx run -- cat /etc/hosts", "sort < /etc/hosts", "sort </etc/hosts",
    "cat {a.txt,/etc/hosts}", "grep -r line /etc", "tail -n 3 ../outside.log",
    "grep -f /etc/hosts a.txt", "grep --file=/etc/hosts a.txt", "grep --file /etc/hosts a.txt",
    "grep -f/etc/hosts a.txt", "awk -f /etc/prog.awk a.txt",
    "cd /etc && cat hosts", "cd .. && cat outside.log", "cd ~ && cat notes.txt",
    "f=/etc/hosts; cat $f", 'f=/etc/hosts && grep x "$f"', "export F=/etc/hosts; cat $F",
    'for f in a.txt /etc/hosts; do cat "$f"; done', "cat link_out.txt*",
    "diff a.txt /etc/hosts", "jq . /etc/x.json", "yq e .a /etc/x.yml", "zcat /tmp/x.gz",
    "gzip -dc /etc/x.gz", "gzip -cd /etc/x.gz", "bzcat /etc/x.bz2", "xzcat /etc/x.xz",
    "xxd /etc/hosts", "od -c /etc/hosts", "hexdump -C /etc/hosts", "bat /etc/hosts",
])
def test_reads_the_read_tool_asks_about_ask_on_every_host(world, command):
    for flavor in HOSTS:
        out = _emit(flavor, _payload(flavor, world, command=command))
        assert _kind(flavor, out) == ASKS[flavor], (flavor, command, out)
        if flavor == "antigravity":
            assert "overwrite" not in out, out  # never captured


@pytest.mark.parametrize("command", [
    "cat .env*", "cat .e?v", "cat .[e]nv", 'for f in a.txt .env; do cat "$f"; done',
    "f=.env; head $f",
])
def test_secret_paths_through_globs_and_variables(world, command):
    for flavor in HOSTS:
        out = _emit(flavor, _payload(flavor, world, command=command))
        assert _kind(flavor, out) == ASKS[flavor], (flavor, command, out)
        text = json.dumps(out)
        assert "secret-bearing path" in text, (flavor, command, out)


@pytest.mark.parametrize("command", [
    'for f in a.txt link_in.txt; do cat "$f"; done', 'f=a.txt; grep x "$f"',
    "f=sub/../a.txt && head -3 $f", "cd sub && cat ../a.txt", "cat {RESULTS}",
    'f={RESULTS}; grep -n saved "$f"', "tail -n 3 {SCRATCH}", "cd {SCRATCH_DIR} && cat notes.txt",
    "cat {WS}/a.txt", "command -v cat",
])
def test_workspace_and_host_handed_files_keep_base(world, command):
    command = (command.replace("{RESULTS}", str(world["results"] / "b1.txt"))
               .replace("{SCRATCH_DIR}", str(world["scratch"]))
               .replace("{SCRATCH}", str(world["scratch"] / "notes.txt"))
               .replace("{WS}", str(world["ws"])))
    for flavor in ("claude-code", "codex"):
        assert _run(world, flavor, command) == "pass", (flavor, command)
    assert not _read_rule_fired(_emit("antigravity", _payload("antigravity", world,
                                                               command=command))), command


def test_tool_results_of_another_session_are_outside(world):
    path = str(world["tmp"] / "cfg" / "projects" / "proj" / "other-session" / "tool-results" / "b2.txt")
    for flavor in ("claude-code", "codex"):
        assert _run(world, flavor, f"cat {path}") == ASKS[flavor]
        assert _kind(flavor, _emit(flavor, _payload(flavor, world, path=path))) == ASKS[flavor]


def test_the_read_tool_trusts_the_hosts_own_directories(world):
    for flavor in ("claude-code", "codex"):
        for path in (world["results"] / "b1.txt", world["scratch"] / "notes.txt"):
            assert _kind(flavor, _emit(flavor, _payload(flavor, world, path=str(path)))) == "pass"


def test_the_read_tool_asks_about_a_fifo_in_the_workspace(world):
    # Changed on purpose: base passed a Read of a FIFO, which may never end.
    for flavor in HOSTS:
        out = _emit(flavor, _payload(flavor, world, path=str(world["ws"] / "pipe.fifo")))
        assert _kind(flavor, out) == ASKS[flavor]


#: Lines whose program a wrapper runs in another directory, where the file
#: it names is outside the workspace (``outside.log`` beside it, /etc/hosts).
MOVED_OUTSIDE = (
    "env -C .. head -n 3 outside.log", "env -C.. head -n 3 outside.log",
    "env --chdir=.. head -n 3 outside.log", "env --chdir .. head -n 3 outside.log",
    "env --ch .. tail -n 3 outside.log", "env -iC .. head -n 3 outside.log",
    "env -u X -C .. head -n 3 outside.log", "env -C .. FOO=1 cat outside.log",
    "env -C / head -n 3 etc/hosts", "env -C / cat etc/hosts", "env -C .. grep -c x outside.log",
    "env -C sub env -C ../.. head -n 3 outside.log", "timeout 5 env -C .. head -n 3 outside.log",
    "FOO=1 env -C .. cat outside.log", "env -C ~ cat ../outside.log",
    "ctx run -- env -C .. cat outside.log", "env -C .. sh -c 'cat outside.log'",
    "env -C .. cat outside.log | wc -l", "find . -exec env -C / cat etc/hosts {} +",
    "sudo -D / cat etc/hosts", "sudo -D/ cat etc/hosts", "sudo -nD / cat etc/hosts",
    "sudo --chdir=/ cat etc/hosts", "sudo --chdir / cat etc/hosts",
    "run0 -D .. head -n 3 outside.log", "run0 -D / cat etc/hosts",
    "run0 --chdir=/ cat etc/hosts",
)


@pytest.mark.parametrize("command", MOVED_OUTSIDE)
def test_a_program_a_wrapper_moves_is_judged_where_it_runs(world, command):
    """The Read rule resolved the program's operands against the shell's
    directory, whatever env's -C (or sudo's -D) said: `env -C .. head -n 3
    outside.log` read the file beside the workspace and was allowed with no
    question on Claude Code and Codex (on Antigravity it was asked about only
    because the program was taken to be `..`). Its operands are resolved
    where the wrapper runs it, as after a literal `cd`, so it gets the
    outside-path decision `cat ../outside.log` gets, on every host."""
    for flavor in HOSTS:
        out = _emit(flavor, _payload(flavor, world, command=command))
        assert _kind(flavor, out) == ASKS[flavor], (flavor, command, out)
        assert "path resolves outside" in json.dumps(out), (flavor, command, out)


def test_the_moved_line_reads_the_file_outside():
    """What the hook now judges is what runs: GNU env reads the file from
    the directory -C names."""
    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        ws = os.path.join(tmp, "ws")
        os.mkdir(ws)
        with open(os.path.join(tmp, "outside.log"), "w", encoding="utf-8") as fh:
            fh.write("OUTSIDE\n")
        ran = subprocess.run(["/bin/sh", "-c", "env -C .. head -n 3 outside.log"], cwd=ws,
                             capture_output=True, text=True, timeout=30, check=False)
        assert ran.stdout == "OUTSIDE\n", ran


@pytest.mark.parametrize("command", [
    "env -C sub cat ../a.txt", "env -C .. cat ws/a.txt", "env --chdir=sub head -n 1 ../a.txt",
    # an input redirect is opened by the shell, from its own directory
    "env -C .. cat < a.txt", "env -C sub sort < a.txt",
])
def test_a_moved_program_reading_a_workspace_file_keeps_base(world, command):
    """Guard: resolved where the program runs, a workspace file is still a
    workspace file, and the shell's own redirect is resolved where the shell
    is."""
    for flavor in ("claude-code", "codex"):
        assert _run(world, flavor, command) == "pass", (flavor, command)
    out = _emit("antigravity", _payload("antigravity", world, command=command))
    assert not _read_rule_fired(out), (command, out)


def test_a_redirect_from_outside_is_asked_about_wherever_env_moves_the_program(world):
    """Guard: `< ../outside.log` is opened by the shell in the workspace,
    before env moves to sub, so it is the file beside the workspace."""
    command = "env -C sub cat < ../outside.log"
    for flavor in HOSTS:
        out = _emit(flavor, _payload(flavor, world, command=command))
        assert _kind(flavor, out) == ASKS[flavor], (flavor, out)


#: diff's options whose value is a file diff reads, in each spelling GNU
#: diff 3.10 takes, with the operands that go with them.
DIFF_FILE_OPTIONS = (
    "diff --exclude-from {} a.txt a.txt", "diff --exclude-from={} a.txt a.txt",
    "diff --exclude-f={} a.txt a.txt", "diff --exclude-fr {} a.txt a.txt",
    "diff -X {} a.txt a.txt", "diff -X{} a.txt a.txt", "diff -rX {} a.txt a.txt",
    "diff --from-file={} a.txt", "diff --fr {} a.txt", "diff --to-file={} a.txt",
    "diff --to {} a.txt",
)


@pytest.mark.parametrize("template", DIFF_FILE_OPTIONS)
@pytest.mark.parametrize("cls,why", [
    ("fifo", "not a regular file"), ("device", "not a regular file"),
    ("parent of workspace", "path resolves outside"), ("secret", "secret-bearing path"),
])
def test_a_file_diff_reads_by_option_gets_the_read_rule(world, template, cls, why):
    """`--exclude-from` was added to the long options every reader takes a
    value for (when grep's list file got the Read rule), but its value was
    judged only for grep, so `diff --exclude-from pipe a.txt b.txt` lost the
    question it got as an operand: GNU diff 3.10 reads the list while it parses
    its options, and on a FIFO never ends. The attached spellings (`=pipe`, `-X
    pipe`) and --from-file/--to-file were never judged. Each is asked about
    now, on every host, as the Read tool asks about the same file."""
    command = template.format(world["classes"][cls])
    for flavor in HOSTS:
        out = _emit(flavor, _payload(flavor, world, command=command))
        assert _kind(flavor, out) == ASKS[flavor], (flavor, command, out)
        assert why in json.dumps(out), (flavor, command, out)


@pytest.mark.parametrize("command", [
    "diff --exclude-from a.txt a.txt a.txt", "diff -X a.txt a.txt a.txt",
    "diff --from-file=a.txt a.txt", "diff --exclude=../x a.txt a.txt",
])
def test_a_workspace_file_diff_reads_by_option_keeps_base(world, command):
    """Guard: a workspace list keeps base's decision, and --exclude takes
    a pattern, not a file."""
    for flavor in ("claude-code", "codex"):
        assert _run(world, flavor, command) == "pass", (flavor, command)


#: A wrapper directory the hook cannot follow: where the program runs is
#: lost, so its relative operands are asked about (refused on Codex).
DYNAMIC_DIR = (
    'env -C "$X" head -n 3 ../outside.log', 'env -C "$(pwd)" head -n 3 ../outside.log',
    'X=. env -C "$X" head -n 3 ../outside.log', 'sudo -D "$X" head -n 3 ../outside.log',
    'env -C "$X" sh -c "cat ../outside.log"', 'find . -exec env -C "$X" cat ../outside.log {} +',
    'ctx run --cwd "$X" -- head -n 3 ../outside.log', 'env -C sub env -C "$X" cat ../outside.log',
)


@pytest.mark.parametrize("command", DYNAMIC_DIR)
def test_a_wrapper_directory_the_hook_cannot_follow_keeps_the_question(world, command):
    """An earlier version of this change resolved a program's operands where
    env -C (or sudo -D) runs it, and left them unjudged when that directory was
    not literal: `env -C "$(pwd)" head -n 3 ../outside.log` read the file
    beside the workspace with no question, where a still earlier version asked
    about it. Such operands are asked about on every host. An earlier version
    judged them where the program starts; now the directory the program runs in
    is lost (the reason says ctx cannot tell whether the path resolves
    outside)."""
    for flavor in HOSTS:
        out = _emit(flavor, _payload(flavor, world, command=command))
        assert _kind(flavor, out) == ASKS[flavor], (flavor, command, out)
        assert "path resolves outside" in json.dumps(out), (flavor, command, out)


@pytest.mark.parametrize("command", ['env -C "$X" head -n 3 a.txt', 'sudo -D "$X" cat a.txt'])
def test_a_wrapper_directory_the_hook_cannot_follow_loses_where_the_program_reads(world, command):
    """Was a guard for the test above, which asserted that a workspace file
    named after `env -C "$X"` keeps base's decision (judged where the program
    starts). Changed on purpose in a later version of this change: the program
    reads `a.txt` in `$X`, which may be anywhere (`env -C "$X" cat f.js` with X
    outside read the outside file, captured on Antigravity in 1.9.0 and in
    earlier versions of this change), and an unplaced directory behind env -C
    (`env -C ~+/..` on a line that may set PWD) let a read beside the workspace
    be captured. Where a wrapper's directory cannot be followed, the program's
    directory is lost."""
    for flavor in HOSTS:
        out = _emit(flavor, _payload(flavor, world, command=command))
        assert _kind(flavor, out) == ASKS[flavor], (flavor, command, out)
        assert "ctx cannot tell whether this path resolves outside" in json.dumps(out), (
            flavor, command, out)


def _ask_kind(host: str, world, command: str) -> tuple[str, str]:
    """``(ask | deny | pass, the decision's text)`` on ``host``: the
    Antigravity payloads from 1.5.4 on (agy) and from before (agy-legacy),
    dsh, Claude Code and Codex."""
    ws = world["ws"]
    if host == "agy-legacy":
        flavor, payload = "antigravity", {
            "tool_name": "run_command", "tool_input": {"CommandLine": command, "Cwd": str(ws)},
            "workspacePaths": [str(ws)], "session_id": SESSION}
    elif host == "dsh":
        flavor, payload = "dsh", {"tool_name": "bash", "tool_input": {"command": command},
                                  "cwd": str(ws), "session_id": SESSION}
    else:
        flavor = "antigravity" if host == "agy" else host
        payload = _payload(flavor, world, command=command)
    out = _emit(flavor, payload)
    if flavor == "dsh":
        decisions: dict[object, str] = {"ask": "ask", "block": "deny"}
        return decisions.get(out.get("action"), "pass"), json.dumps(out)
    return _kind(flavor, out), json.dumps(out)


READ_HOSTS = ("agy", "agy-legacy", "dsh", "claude-code", "codex")


@pytest.mark.parametrize("command", [
    "command cd .. && head -n 3 outside.log", "FOO=1 cd .. && cat outside.log",
    "X=1 Y=2 cd ..; head -n 3 outside.log", "builtin cd .. && cat outside.log",
    "command -- cd ..; head -n 3 outside.log", "! cd ..; head -n 3 outside.log",
    "cd -- .. && head -n 3 outside.log", "CDPATH= cd .. && head -n 3 outside.log",
])
def test_a_read_after_a_cd_behind_a_prefix_is_judged_where_it_runs(world, command):
    """Pre-existing in the Read rule. Only a part whose first word was
    `cd` moved the directory relative paths are judged in: `command cd ..
    && head -n 3 outside.log` and `FOO=1 cd .. && cat outside.log` were
    judged in the workspace, where no outside.log exists, and read the file
    beside it with no question on Antigravity (both payload shapes), dsh
    and Claude Code. A cd behind `NAME=VALUE`, `!`, `command` or `builtin`
    (and `cd -- DIR`) is followed now, and the read is asked about as
    outside on every host."""
    for host in READ_HOSTS:
        kind, text = _ask_kind(host, world, command)
        want = "deny" if host == "codex" else "ask"
        assert kind == want and "path resolves outside" in text, (host, command, text)


#: A cd the hook followed where the shell may not go: it may fail (a
#: missing directory, an option bash rejects), CDPATH may send it elsewhere,
#: `cd -` goes back, a cd that ends a pipeline runs in the shell under zsh
#: and bash's lastpipe, and a `$(cd ...)` runs in a subshell wherever it
#: stands. Each line reads the file beside the workspace.
CD_LANDS_ELSEWHERE = (
    "cd nosuchdir; head -n 3 ../outside.log", "cd -@ sub; head -n 3 ../outside.log",
    "cd .. && cd ws && cd - && head -n 3 outside.log", "true | cd ..; head -n 3 outside.log",
    "cd ..; head -n 3 $(cd ws) outside.log", 'echo "$(cd sub)"; head -n 3 ../outside.log',
)


#: Lines whose cd leaves the directory lost under the flat-list rule, though
#: the read lands in the workspace or never runs: each ran with no question in
#: an earlier version of this change (`cd $X && cat hosts` was captured).
CD_LOST_IN_WORKSPACE = (
    "cd nosuchdir && head -n 3 ../outside.log", "cd .. && cd ws; head -n 3 a.txt",
    "true | cd sub; head -n 3 a.txt", "cd -@ sub && head -n 3 ../a.txt", "cd $X && cat hosts",
)


@pytest.mark.parametrize("command", [*CD_LANDS_ELSEWHERE, "CDPATH=/ cd etc && head -n 3 hosts",
                                     'cd "$X" && env -C .. head -n 3 outside.log',
                                     *CD_LOST_IN_WORKSPACE])
def test_a_read_after_a_cd_that_may_land_elsewhere_is_judged_everywhere_it_may_run(world,
                                                                                   command):
    """Pre-existing in the Read rule. The Read rule judged a part's relative
    paths in the directory the hook followed. `cd nosuchdir; head -n 3
    ../outside.log` was judged from ws/nosuchdir, where the name is in the
    workspace, while bash stays in ws and prints the file beside it; so did a
    failing `cd -@ sub`, `CDPATH=/ cd etc` (judged as ws/etc, lands in /etc),
    `cd -` back out of the workspace, a cd that ends a pipeline, and `$(cd
    ...)` (the substitution's cd was taken for the outer shell's: one inside
    double quotes left every later part judged as if in the substitution). Each
    ran with no question on Antigravity (both payload shapes), dsh, Claude Code
    and Codex. A part is judged now, and asked about as outside on every host.
    Likewise `cd "$X" && env -C .. head -n 3 outside.log` moves the program
    from a directory the hook cannot name, and is asked about as outside too
    (it was captured whole). A later version of this change replaced "every
    directory the shell may be in" with one rule: such a cd loses the
    directory, and every relative read after it is asked about, also where it
    would land in the workspace (CD_LOST_IN_WORKSPACE: a deliberate change from
    the version that let those lines run)."""
    for host in READ_HOSTS:
        kind, text = _ask_kind(host, world, command)
        want = "deny" if host == "codex" else "ask"
        assert kind == want and "path resolves outside" in text, (host, command, text)


@pytest.mark.parametrize("command", CD_LANDS_ELSEWHERE)
def test_the_lines_the_read_rule_judges_everywhere_read_outside(world, command):
    """Each of those lines reads the file beside the workspace in bash
    (with lastpipe, which zsh does by default, for the piped cd)."""
    import subprocess

    env = {k: v for k, v in os.environ.items() if k not in ("CDPATH", "BASH_ENV", "ENV")}
    ran = subprocess.run(["bash", "-c", command], cwd=world["ws"], capture_output=True,
                         text=True, timeout=60, check=False, env={**env, "BASHOPTS": "lastpipe"})
    assert "outside\n" in ran.stdout, (command, ran.stdout, ran.stderr)


@pytest.mark.parametrize("command", [
    "cd sub; head -n 3 ../a.txt", "cd sub && cd .. && head -n 3 a.txt",
    "cd .. && cd ws && head -n 3 a.txt", "test -d sub && cd sub && head -n 3 ../a.txt",
])
def test_a_read_after_a_cd_that_lands_in_the_workspace_keeps_base(world, command):
    """Guard: after cds the hook follows, a workspace file read keeps base's
    decision; a part `&&` guards runs only where its cd succeeded. (A later
    version of this change moved the lines whose cd the flat-list rule does not
    follow to CD_LOST_IN_WORKSPACE, where they are asked about.)"""
    for host in READ_HOSTS:
        assert _ask_kind(host, world, command)[0] == "pass", (host, command)


@pytest.mark.parametrize("command", [
    "typeset; cat .env", "export -p; cat .env", "declare -p; head -n 3 .env",
    "readonly; cat .env", "local; cat .env", "export; head -n 3 .env",
    "bash -c 'typeset; cat .env'", "declare; cat link_secret.txt",
])
def test_a_declaration_with_no_names_keeps_the_rules_after_it(world, command):
    """`typeset`, `export -p`, `declare -p`, `readonly`, `local` or `export`
    with no names raised IndexError in the shell walk, and the hook let the
    line through: `export -p; cat .env` printed the secret file with no
    question on every host (`typeset` from an earlier version of this change
    on; the others since the walk read assignments). They list variables and
    change nothing: the secret read after them is asked about on every host."""
    for host in READ_HOSTS:
        kind, text = _ask_kind(host, world, command)
        want = "deny" if host == "codex" else "ask"
        assert kind == want and "secret-bearing path" in text, (host, command, text)


@pytest.mark.parametrize("command", ["typeset -p | grep -i token", "export -p | grep -i token",
                                     "declare -p | head -n 3"])
def test_a_variable_listing_is_not_run_as_typed_where_ctx_captures(world, command):
    """Guard: the listing of every variable is unbounded output; on
    Antigravity and dsh it is not run as typed (captured or refused with
    the capture named)."""
    for host in ("agy", "agy-legacy", "dsh"):
        kind, text = _ask_kind(host, world, command)
        assert kind != "pass" or "ctx run" in text, (host, command, text)


#: Wrappers that move the program twice, one of the moves to a directory
#: the hook cannot resolve: where the program reads is not known.
NESTED_DYNAMIC = (
    'env -C "$X" env -C .. head -n 3 outside.log', 'env -C .. env -C "$X" head -n 3 outside.log',
    'env -C "$X" env -C sub head -n 3 a.txt', 'sudo -D "$X" env -C .. head -n 3 outside.log',
    'env -C "$X" ctx run -- env -C .. head -n 3 outside.log',
    """env -C "$X" env -C .. bash -c 'cat outside.log'""",
)


@pytest.mark.parametrize("command", NESTED_DYNAMIC)
def test_nested_wrapper_directories_with_one_unknown_are_asked_about(world, command):
    """An earlier version of this change judged a program's paths where it
    starts when env -C names a directory the hook cannot resolve; nested in a
    second env -C they escaped that: `env -C "$X" env -C .. head -n 3
    outside.log` was judged in the workspace and read $X/../outside.log with no
    question (and `env -C .. env -C "$X" ...` the same). Where wrappers move a
    program more than once and one move cannot be followed, where it reads is
    not known: its relative paths, and a script's, are asked about as outside
    on every host."""
    for host in READ_HOSTS:
        kind, text = _ask_kind(host, world, command)
        want = "deny" if host == "codex" else "ask"
        assert kind == want and "path resolves outside" in text, (host, command, text)


@pytest.mark.parametrize("command", [
    "env -C sub env -C .. head -n 3 a.txt",
    """env -C "$X" env -C .. bash -c 'cd / && cat /dev/null'""",
])
def test_nested_wrapper_directories_the_hook_follows_keep_base(world, command):
    """Guard: nested literal directories are followed, and a script that cds to
    an absolute directory first is judged there. (`env -C "$X" head -n 3
    a.txt`, one unresolvable directory alone, was a guard here too in an
    earlier version of this change; it is asked about now: see
    test_a_wrapper_directory_the_hook_cannot_follow_loses_where_the_program_reads.)"""
    for host in ("claude-code", "codex"):
        assert _ask_kind(host, world, command)[0] == "pass", (host, command)


@pytest.mark.parametrize("command", [
    "env -P /usr/bin head -n 3 ../outside.log", "env -P/usr/bin head -n 3 ../outside.log",
    "env -iP /usr/bin cat ../outside.log", "env -L root head -n 3 ../outside.log",
    "env -U root cat ../outside.log",
])
def test_bsd_env_options_keep_their_value(world, command):
    """BSD and macOS env take `-P ALTPATH` (FreeBSD also `-L`/`-U USER`). Read
    with GNU env's options only, the value was taken for the program, so `env
    -P /usr/bin head -n 3 ../outside.log` lost the outside question it got in
    an earlier version of this change. GNU env rejects these options, so on
    Linux the line reads nothing; on macOS it reads the file."""
    for flavor in HOSTS:
        out = _emit(flavor, _payload(flavor, world, command=command))
        assert _kind(flavor, out) == ASKS[flavor], (flavor, command, out)
        assert "path resolves outside" in json.dumps(out), (flavor, command, out)


@pytest.mark.parametrize("command,where", [
    ("ctx run --cwd . -- head -n 3 ../outside.log", "sub"),
    ("ctx run --cwd=. -- cat ../outside.log", "sub"),
    ("ctx run --cw . -- cat ../outside.log", "sub"),
    ("ctx run --passthrough --cwd sub -- head -n 3 ../../outside.log", "ws"),
    ("ctx run --cwd sub --shell -- 'cat ../../outside.log'", "ws"),
    ("ctx --workspace {other} run -- head -n 3 hosts.txt", "ws"),
    ("ctx --workspace={other} run --passthrough -- cat hosts.txt", "ws"),
])
def test_ctx_run_cwd_is_judged_from_the_workspace_root(world, command, where):
    """`ctx run --cwd DIR` runs the command in DIR resolved from the
    workspace root, not from the shell's directory, and ctx's own
    `--workspace W` names that root (the command runs at W when the shell's
    directory is outside it). The Read rule judged the operands from the
    shell's directory: from ws/sub, `ctx run --cwd . -- head -n 3
    ../outside.log` printed the file beside the workspace with no question.
    They are judged where ctx run runs them now."""
    other = world["tmp"] / "other"
    other.mkdir()
    (other / "hosts.txt").write_text("other\n", encoding="utf-8")
    command = command.format(other=other)
    cwd = world["ws"] / "sub" if where == "sub" else world["ws"]
    for flavor in HOSTS:
        out = _emit(flavor, _payload(flavor, world, command=command, cwd=cwd))
        assert _kind(flavor, out) == ASKS[flavor], (flavor, command, out)
        assert "path resolves outside" in json.dumps(out), (flavor, command, out)


def test_ctx_run_cwd_runs_where_the_hook_judges_it(world):
    """What the hook now judges is what runs. From ws/sub, `ctx run
    --cwd . -- cat ../outside.log` prints the file beside the workspace, and
    `ctx run --cwd sub -- cat ../a.txt` (a workspace file, guard) keeps
    base's decision."""
    import subprocess

    sub = world["ws"] / "sub"
    ran = subprocess.run([sys.executable, "-m", "ctx", "run", "--passthrough", "--cwd", ".", "--",
                          "cat", "../outside.log"], cwd=sub, capture_output=True, text=True,
                         timeout=60, check=False,
                         env={**os.environ, "PYTHONPATH": os.path.dirname(hook.__file__) + "/.."})
    assert ran.returncode == 0 and ran.stdout.startswith("outside\n"), (ran.stdout, ran.stderr)
    for flavor in ("claude-code", "codex"):
        assert _run(world, flavor, "ctx run --cwd sub -- cat ../a.txt", cwd=sub) == "pass", flavor


@pytest.mark.parametrize("command", [
    "diff --context {} a.txt", "diff --unified {} a.txt", "diff -u --context {} a.txt",
])
@pytest.mark.parametrize("cls,why", [
    ("fifo", "not a regular file"), ("parent of workspace", "path resolves outside"),
])
def test_diff_context_takes_no_next_word(world, command, cls, why):
    """GNU diff's --context and --unified take an optional value, only
    as =NUM; the next word is an operand. Read as taking it, `diff --context
    ../outside.log a.txt` never judged the file it compares (diff printed
    `*** ../outside.log`), and a FIFO there blocked diff with no question."""
    command = command.format(world["classes"][cls])
    for flavor in HOSTS:
        out = _emit(flavor, _payload(flavor, world, command=command))
        assert _kind(flavor, out) == ASKS[flavor], (flavor, command, out)
        assert why in json.dumps(out), (flavor, command, out)


@pytest.mark.parametrize("template", [
    "rg -c --ignore-file {} line a.txt", "rg -c --ignore-file={} line a.txt",
    "rg --ignore-file {} -n line a.txt",
])
@pytest.mark.parametrize("cls,why", [
    ("fifo", "not a regular file"), ("device", "not a regular file"),
    ("parent of workspace", "path resolves outside"), ("secret", "secret-bearing path"),
])
def test_an_rg_ignore_file_gets_the_read_rule(world, template, cls, why):
    """rg reads the file `--ignore-file` names before it searches: with
    a FIFO there `rg -c --ignore-file pipe worker big.log` blocked, and it
    was captured or allowed with no question (its value was taken for the
    pattern). It is judged like rg's `-f` file, on every host."""
    command = template.format(world["classes"][cls])
    for flavor in HOSTS:
        out = _emit(flavor, _payload(flavor, world, command=command))
        assert _kind(flavor, out) == ASKS[flavor], (flavor, command, out)
        assert why in json.dumps(out), (flavor, command, out)


@pytest.mark.parametrize("command", [
    "rg -c --ignore-file a.txt line a.txt", "diff --context=3 a.txt a.txt",
    "diff --context a.txt a.txt",
])
def test_workspace_files_read_by_these_options_keep_base(world, command):
    """Guard for diff --context and rg --ignore-file."""
    for flavor in ("claude-code", "codex"):
        assert _run(world, flavor, command) == "pass", (flavor, command)


@pytest.mark.parametrize("command", [
    "sudo --user root head -n 3 ../outside.log", "sudo --user=root head -n 3 ../outside.log",
    "sudo --us root cat ../outside.log", "sudo -n --group wheel cat ../outside.log",
    "doas -u root head -n 3 ../outside.log", "time -f %e head -n 3 ../outside.log",
    "time --format %e cat ../outside.log", "sudo -- head -n 3 ../outside.log",
])
def test_wrapper_options_with_a_value_keep_it_in_the_read_rule(world, command):
    """A sudo, doas or time option that takes the next word as its
    value (`sudo --user root`) left that word to be read as the program, and
    the reader after it went unjudged: `sudo --user root head -n 3
    ../outside.log` got no question, `sudo -u root ...` did."""
    for flavor in HOSTS:
        out = _emit(flavor, _payload(flavor, world, command=command))
        assert _kind(flavor, out) == ASKS[flavor], (flavor, command, out)
        assert "path resolves outside" in json.dumps(out), (flavor, command, out)


@pytest.mark.parametrize("command", [
    "sudo -i head -n 3 a.txt", "sudo --login cat a.txt", "sudo -iu root head -n 3 a.txt",
    "sudo -n -i head -n 3 a.txt", "sudo -u nobody -i cat a.txt", "sudo --login -n cat a.txt",
])
def test_sudo_login_reads_from_the_target_users_home(world, command):
    """`sudo -i` runs the program from the target user's home (`sudo
    -n -i pwd` prints /root), so `sudo -i head -n 3 .bash_history` reads
    root's history. The Read rule judged the name in the workspace and kept
    base's decision. It is judged from that home now (root's, or that of
    `-u USER`), which is outside the workspace, on every host."""
    for flavor in HOSTS:
        out = _emit(flavor, _payload(flavor, world, command=command))
        assert _kind(flavor, out) == ASKS[flavor], (flavor, command, out)
        assert "path resolves outside" in json.dumps(out), (flavor, command, out)


@pytest.mark.parametrize("command", [
    "timeout --signal KILL 5 head -n 3 ../outside.log", "timeout --sig KILL 5 cat ../outside.log",
    "timeout --kill-after 1 5 cat ../outside.log", "nice --adjustment 5 head -n 3 ../outside.log",
    "nice --adj 5 cat ../outside.log", "ionice --class 2 head -n 3 ../outside.log",
    "ionice --classdata 4 cat ../outside.log", "stdbuf --output 0 head -n 3 ../outside.log",
    "stdbuf --input 0 --error 0 cat ../outside.log", "run0 --user root cat ../outside.log",
])
def test_long_wrapper_options_with_a_value_keep_it_in_the_read_rule(world, command):
    """The value of a long option of nice, timeout, ionice, stdbuf or
    run0 given as its own word was taken for the program: `timeout --signal
    KILL 5 head -n 3 ../outside.log` and `nice --adjustment 5 head ...`
    printed the file beside the workspace, allowed with no question on
    Antigravity and Claude Code, while `-s KILL` and `-n 5` were asked
    about. Each is read as getopt_long reads it, abbreviations included."""
    for flavor in HOSTS:
        out = _emit(flavor, _payload(flavor, world, command=command))
        assert _kind(flavor, out) == ASKS[flavor], (flavor, command, out)
        assert "path resolves outside" in json.dumps(out), (flavor, command, out)


@pytest.mark.parametrize("command,where,why", [
    ("ctx run --cwd . head -n 3 ../outside.log", "sub", "path resolves outside"),
    ("ctx run head -n 3 ../../outside.log", "sub", "path resolves outside"),
    ("ctx run --passthrough cat ../outside.log", "ws", "path resolves outside"),
    ("ctx run --shell 'cat ../outside.log'", "ws", "path resolves outside"),
    ("ctx run --timeout 5 head -- ../outside.log", "ws", "path resolves outside"),
    ("ctx run cat .env", "ws", "secret-bearing path"),
])
def test_ctx_run_without_a_separator_is_judged_like_ctx_run_with_one(world, command, where, why):
    """ctx run's parser hands the command every word from the first
    one that is not its own option, so `ctx run head -n 3 ../outside.log`
    runs head as `ctx run -- head ...` does. Without the `--` the Read rule
    judged nothing: from ws/sub, `ctx run --cwd . head -n 3 ../outside.log`
    printed the file beside the workspace with no question, where the line
    with `--` was asked about. It is read as ctx run reads it now."""
    cwd = world["ws"] / "sub" if where == "sub" else world["ws"]
    for flavor in HOSTS:
        out = _emit(flavor, _payload(flavor, world, command=command, cwd=cwd))
        assert _kind(flavor, out) == ASKS[flavor], (flavor, command, out)
        assert why in json.dumps(out), (flavor, command, out)


def test_ctx_run_without_a_separator_runs_the_words_as_the_command(world):
    """What the hook now judges is what runs. `ctx run --passthrough
    cat ../outside.log` prints the file; a workspace file read the same way
    keeps base's decision (guard)."""
    import subprocess

    ran = subprocess.run([sys.executable, "-m", "ctx", "run", "--passthrough", "cat",
                          "../outside.log"], cwd=world["ws"], capture_output=True, text=True,
                         timeout=60, check=False,
                         env={**os.environ, "PYTHONPATH": os.path.dirname(hook.__file__) + "/.."})
    assert ran.returncode == 0 and ran.stdout.startswith("outside\n"), (ran.stdout, ran.stderr)
    for flavor in ("claude-code", "codex"):
        assert _run(world, flavor, "ctx run --passthrough head -n 1 a.txt") == "pass", flavor


def test_in_place_edit_protection_runs_first(world):
    (world["ws"] / "t").mkdir()
    (world["ws"] / "t" / "x.py").write_text("a\n", encoding="utf-8")
    command = "f=t/x.py && sed -i 's/a/b/' $f && head -8 $f"
    for flavor in HOSTS:
        out = _emit(flavor, _payload(flavor, world, command=command))
        assert _kind(flavor, out) == ASKS[flavor], (flavor, out)
        assert "in-place text edit" in json.dumps(out), (flavor, out)


def test_payload_cwd_resolves_relative_paths(world):
    sub = world["ws"] / "sub"
    for flavor in ("claude-code", "codex"):
        assert _run(world, flavor, "cat ../a.txt", cwd=sub) == "pass"
        assert _run(world, flavor, "cat ../../outside.log", cwd=sub) == ASKS[flavor]


def test_sudo_judges_a_path_the_caller_cannot_inspect_as_outside(world, monkeypatch):
    hidden = str(world["ws"] / "sub" / "root-only.txt")
    real_stat = os.stat

    def fake_stat(path, *a, **kw):
        if os.fspath(path) == hidden:
            raise PermissionError(13, "Permission denied", path)
        return real_stat(path, *a, **kw)

    monkeypatch.setattr(hook.os, "stat", fake_stat)
    assert _run(world, "claude-code", f"cat {hidden}") == "pass"
    assert _run(world, "claude-code", f"sudo cat {hidden}") == "ask"
    assert _run(world, "claude-code", f"sudo -u root cat {hidden}") == "ask"


def test_user_allow_rules_keep_base_precedence(world):
    # Claude Code settings allow `cat`: the outside ask is withdrawn ...
    claude = world["tmp"] / "cfg"
    (claude / "settings.json").write_text(json.dumps({"permissions": {"allow": ["Bash(cat:*)"]}}))
    assert _run(world, "claude-code", "cat /etc/hosts") == "pass"
    # ... but never for a secret path.
    assert _run(world, "claude-code", "cat .env") == "ask"
    (claude / "settings.json").write_text("{}")
    # allow_commands in ctx.toml: base's allow on every host.
    (world["ws"] / "ctx.toml").write_text(
        'version = 1\n[guard]\nallow_commands = ["cat /etc/hosts"]\n', encoding="utf-8")
    for flavor in HOSTS:
        assert _run(world, flavor, "cat /etc/hosts") == "pass", flavor
        assert _run(world, flavor, "cat .env") == ASKS[flavor], flavor


def test_reader_operands_skip_patterns_and_option_values():
    from ctx.hook import _reader_operands

    assert _reader_operands("grep", ["grep", "-n", "/usr/x", "a.txt"]) == ["a.txt"]
    assert _reader_operands("grep", ["grep", "-e", "/usr/x", "a", "b"]) == ["a", "b"]
    assert _reader_operands("grep", ["grep", "-f", "/p", "a"]) == ["/p", "a"]
    assert _reader_operands("grep", ["grep", "--file=/p", "a"]) == ["/p", "a"]
    assert _reader_operands("grep", ["grep", "--file", "/p", "a"]) == ["/p", "a"]
    assert _reader_operands("sed", ["sed", "-n", "1,5p", "f"]) == ["f"]
    assert _reader_operands("awk", ["awk", "-F", "/", "{print}", "x=1", "f"]) == ["f"]
    assert _reader_operands("cut", ["cut", "-d", "/", "-f1", "f"]) == ["f"]
    assert _reader_operands("head", ["head", "-n", "5", "f"]) == ["f"]
    assert _reader_operands("tail", ["tail", "--lines=5", "--", "-f"]) == ["-f"]
    assert _reader_operands("jq", ["jq", "--slurpfile", "x", "/s", ".", "f"]) == ["/s", "f"]


def test_redirects_are_split_from_operands():
    from ctx.hook import _split_redirects

    assert _split_redirects(["cat", "a", ">", "/tmp/x", "2>&1"]) == (["cat", "a"], [])
    assert _split_redirects(["cat", "a", ">/tmp/x", "2>/e"]) == (["cat", "a"], [])
    assert _split_redirects(["sort", "<", "/etc/p"]) == (["sort"], ["/etc/p"])
    assert _split_redirects(["sort", "</etc/p", "<<<", "x"]) == (["sort"], ["/etc/p"])
