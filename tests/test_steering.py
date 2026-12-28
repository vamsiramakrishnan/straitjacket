"""Acceptance: transparent input substitution ("rewrite, don't reject").

Layer 1: ``classify()`` keeps the canonical decision field stable and
attaches a ``rewrite`` field when steering allows substitution.
Layer 2: each dialect emitter converts a rewrite-bearing decision into its
allow+updatedInput wire form; steering="deny" is byte-identical to the old
deny-with-remediation contract.
"""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from ctx.sessiondir import session_reads_path

SRC = Path(__file__).resolve().parent.parent / "src"


def _invoke_hook(payload: str, flavor: str = "antigravity", settings: dict | None = None) -> dict:
    """Run the real hook entry end-to-end (stdin JSON → stdout JSON).
    ``settings``: the user's Claude Code settings (written under a fresh HOME)."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC)
    if settings is not None:
        import tempfile

        home = tempfile.mkdtemp(prefix="ctx-home-")
        os.makedirs(os.path.join(home, ".claude"))
        with open(os.path.join(home, ".claude", "settings.json"), "w") as fh:
            json.dump(settings, fh)
        env["HOME"] = home
    proc = subprocess.run(
        [sys.executable, "-m", "ctx", "hook", flavor, "pre-tool-use"],
        input=payload.encode(),
        capture_output=True,
        env=env,
        timeout=30,
    )
    lines = [ln for ln in proc.stdout.decode().splitlines() if ln.strip()]
    assert len(lines) == 1, f"hook must emit exactly one JSON object, got: {proc.stdout!r}"
    return json.loads(lines[0])


def _classify(tool_name, tool_input, workspace):
    from ctx.hook import classify

    return classify(
        {
            "tool_name": tool_name,
            "tool_input": tool_input,
            "workspacePaths": [str(workspace)],
        }
    )


def _payload(tool_input, workspace, tool_name="run_command"):
    return json.dumps(
        {
            "tool_name": tool_name,
            "tool_input": tool_input,
            "workspacePaths": [str(workspace)],
        }
    )


def _steering(workspace, value):
    (workspace / "ctx.toml").write_text(
        f'version = 1\n[guard]\nsteering = "{value}"\n', encoding="utf-8"
    )


# ------------------------------------------------------- command rewrites
def test_pytest_rewrite_antigravity_dialect(tmp_path):
    # No ctx.toml → default steering "auto".
    out = _invoke_hook(
        _payload({"CommandLine": "pytest -q", "Cwd": str(tmp_path)}, tmp_path)
    )
    # Antigravity's published PreToolUse schema has no updatedInput, so the
    # rewrite cannot be applied transparently: it degrades to a deny whose
    # reason names the contained command for the agent to re-issue.
    assert out["decision"] == "deny"
    assert "ctx run --bg-after 240 --passthrough --shell -- 'pytest -q'" in out["reason"]
    assert "updatedInput" not in out
    assert set(out) <= {"decision", "reason", "permissionOverrides"}


def test_pytest_rewrite_claude_code_dialect(tmp_path):
    out = _invoke_hook(
        _payload({"command": "pytest -q", "Cwd": str(tmp_path)}, tmp_path, tool_name="Bash"),
        flavor="claude-code",
    )
    # Default steering on Claude Code: not rewritten; it reaches the host as
    # written and the output gate bounds it afterwards.
    assert out == {}
    (tmp_path / "ctx.toml").write_text('version = 1\n[guard]\nsteering = "rewrite"\n')
    rewritten = _invoke_hook(
        _payload({"command": "pytest -q", "Cwd": str(tmp_path)}, tmp_path, tool_name="Bash"),
        flavor="claude-code",
        settings={"permissions": {"allow": ["Bash(pytest *)"]}},
    )
    hso = rewritten["hookSpecificOutput"]
    assert "permissionDecision" not in hso  # R1: never allow with a rewrite
    assert hso["updatedInput"]["command"] == "ctx run --bg-after 240 --passthrough --shell -- 'pytest -q'"


def test_single_named_pytest_uses_guarded_native_fast_path(tmp_path):
    """The measured naive-friendly case avoids ctx's fixed capture tax.

    Claude/Codex can still replace an unexpected PostToolUse flood, so one
    explicit node runs unchanged while a broad suite keeps the capture path.
    """
    out = _invoke_hook(
        _payload(
            {"command": "pytest tests/test_api.py::test_health -q", "Cwd": str(tmp_path)},
            tmp_path,
            tool_name="Bash",
        ),
        flavor="claude-code",
    )
    assert out == {}  # runs unchanged, with no decision: the host decides

    rows = [
        json.loads(line)
        for line in (session_reads_path(tmp_path, "steering-decisions.jsonl"))
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert rows[-1]["action"] == "native"
    assert rows[-1]["signature"] == "pytest tests/test_api.py::test_health"


def test_single_named_pytest_stays_captured_without_output_substitution(tmp_path):
    out = _invoke_hook(
        _payload(
            {"CommandLine": "pytest tests/test_api.py::test_health -q", "Cwd": str(tmp_path)},
            tmp_path,
        ),
        flavor="antigravity",
    )
    assert out["decision"] == "deny"
    assert "ctx run --bg-after 240 --passthrough --shell -- 'pytest" in out["reason"]


def test_speculative_native_can_be_disabled(tmp_path):
    (tmp_path / "ctx.toml").write_text(
        'version = 1\n[guard]\nspeculative_native = false\nsteering = "rewrite"\n',
        encoding="utf-8"
    )
    out = _invoke_hook(
        _payload(
            {"command": "pytest tests/test_api.py::test_health -q", "Cwd": str(tmp_path)},
            tmp_path,
            tool_name="Bash",
        ),
        flavor="claude-code",
        settings={"permissions": {"allow": ["Bash(pytest *)"]}},
    )
    assert "ctx run --bg-after 240 --passthrough --shell -- 'pytest" in out["hookSpecificOutput"]["updatedInput"]["command"]


def test_original_command_key_name_preserved(tmp_path):
    for key in ("CommandLine", "command"):
        d = _classify("run_command", {key: "pytest -q", "Cwd": str(tmp_path)}, tmp_path)
        assert d["decision"] == "deny"  # canonical layer stays deny (doctor contract)
        updated = d["rewrite"]["updatedInput"]
        assert updated[key] == "ctx run --bg-after 240 --passthrough --shell -- 'pytest -q'"
        assert set(updated) == {key, "Cwd"}


def test_extra_input_fields_survive_in_updated_input(tmp_path):
    d = _classify(
        "run_command",
        {
            "command": "pytest -q",
            "description": "run the test suite",
            "timeout": 120000,
            "Cwd": str(tmp_path),
        },
        tmp_path,
    )
    updated = d["rewrite"]["updatedInput"]
    # A call that set a timeout ctx cannot raise on this host is captured as
    # in 1.8, not backgrounded (docs/WAITING.md, "What the hook steers").
    assert updated["command"] == "ctx run --passthrough --shell -- 'pytest -q'"
    assert updated["description"] == "run the test suite"
    assert updated["timeout"] == 120000


def test_bounded_chain_is_plain_allow_not_rewrite(tmp_path):
    d = _classify(
        "run_command",
        {"CommandLine": 'which ctx; echo hi; ls -la', "Cwd": str(tmp_path)},
        tmp_path,
    )
    assert d == {"decision": "allow"}


def test_chain_with_denied_segment_is_not_allowed(tmp_path):
    d = _classify(
        "run_command",
        {"CommandLine": "which ctx; pytest -q", "Cwd": str(tmp_path)},
        tmp_path,
    )
    assert d["decision"] != "allow"


def test_metachar_pipeline_rewrites_to_ctx_run_shell(tmp_path):
    cmd = "cat x | head -n 5"
    d = _classify("run_command", {"CommandLine": cmd, "Cwd": str(tmp_path)}, tmp_path)
    assert d["decision"] == "force_ask"  # canonical layer unchanged
    assert d["rewrite"]["updatedInput"]["CommandLine"] == (
        "ctx run --passthrough --shell -- " + shlex.quote(cmd)
    )
    out = _invoke_hook(_payload({"CommandLine": cmd, "Cwd": str(tmp_path)}, tmp_path))
    assert out["decision"] == "deny"  # no input substitution on this host
    assert "ctx run --passthrough --shell -- 'cat x | head -n 5'" in out["reason"]


def test_grep_single_file_gets_match_cap_injected(tmp_path):
    (tmp_path / "notes.txt").write_text("TODO one\nTODO two\n", encoding="utf-8")
    d = _classify(
        "run_command",
        {"CommandLine": "grep TODO notes.txt", "Cwd": str(tmp_path)},
        tmp_path,
    )
    assert d["decision"] == "deny"  # canonical layer
    assert d["rewrite"]["updatedInput"]["CommandLine"] == "grep -m 25 TODO notes.txt"
    # Recursive grep never takes the cap path.
    d2 = _classify(
        "run_command",
        {"CommandLine": "grep -r TODO .", "Cwd": str(tmp_path)},
        tmp_path,
    )
    rw = d2.get("rewrite")
    assert rw is None or "-m 25" not in rw["updatedInput"]["CommandLine"]


#: The file from an Antigravity 1.5.5 setup test: 20,000 lines, all matching `worker`.
WORKER_LOG = "".join(f"{i:06d} INFO worker ok\n" for i in range(20000))


@pytest.mark.parametrize("command", [
    "grep -c worker big.log", "grep --count worker big.log",
    "grep --cou worker big.log",      # grep takes an unambiguous abbreviation
    "grep -ci WORKER big.log", "grep -nc worker big.log", "grep -Hc worker big.log",
    "grep -vc worker big.log", "grep -cC3 worker big.log",
    "grep -c3 worker big.log",        # -c, then 3: a context length, not a value
    "grep -e worker -c big.log",      # the pattern from -e: big.log is the one file
    "grep -m 5 -c worker big.log",    # the caller's own cap is the caller's answer
    "grep -l worker big.log", "grep --files-with-matches worker big.log",
    "grep -L worker big.log", "grep --files-without-match worker big.log",
    "grep -q worker big.log", "grep --quiet worker big.log", "grep --silent worker big.log",
])
def test_single_file_grep_bounded_by_its_options_runs_as_typed(tmp_path, monkeypatch, command):
    """A count, a file name or only an exit status: at most one line for one
    file. `-m 25` used to be injected regardless, and in an Antigravity 1.5.5
    setup test `grep -c worker big.log` over 20,000 matching lines answered 25.
    The same in an environment with POSIXLY_CORRECT: every option here comes
    before the first operand (an option after one is not vouched for,
    test_an_option_after_the_file_is_not_vouched_for_either_way)."""
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    for posixly_correct in (None, "1"):
        if posixly_correct is None:
            monkeypatch.delenv("POSIXLY_CORRECT", raising=False)
        else:
            monkeypatch.setenv("POSIXLY_CORRECT", posixly_correct)
        d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
        assert d == {"decision": "allow"}, (command, posixly_correct, d)


def test_count_grep_from_the_setup_report_prints_the_whole_count(tmp_path):
    """The exact call, run as the hook leaves it, prints grep's own answer,
    20000; through the hook process it comes back as a plain allow."""
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    command = "grep -c worker big.log"
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    runs = (d.get("rewrite") or {}).get("updatedInput", {}).get("CommandLine", command)
    ran = subprocess.run(["/bin/sh", "-c", runs], cwd=tmp_path, capture_output=True,
                         text=True, timeout=60, check=False)
    assert (ran.returncode, ran.stdout) == (0, "20000\n"), runs
    out = _invoke_hook(_payload({"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path))
    assert out == {"decision": "allow"}, out


def test_bounded_single_file_grep_is_allowed_under_steering_deny_too(tmp_path):
    """Bounded by its options, like `wc -l`: no capture to refuse in favour
    of. A plain grep keeps its deny (test_steering_deny_keeps_grep_deny)."""
    _steering(tmp_path, "deny")
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    for command in ("grep -c worker big.log", "grep -l worker big.log", "grep -q worker big.log"):
        d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
        assert d == {"decision": "allow"}, (command, d)


@pytest.mark.parametrize("command", [
    "grep -q worker big.log && echo yes", "grep -c worker big.log; echo done",
    "grep -c worker big.log | wc -l", "sh -c 'grep -c worker big.log'",
])
def test_a_chain_of_bounded_parts_with_a_count_grep_runs_as_typed(tmp_path, command):
    """Every part bounded, so the whole runs as typed, as `which ctx; echo
    hi` does (test_bounded_chain_is_plain_allow_not_rewrite). It used to be
    captured whole."""
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert d == {"decision": "allow"}, (command, d)


@pytest.mark.parametrize("command,runs", [
    # -C takes a value: `-C3` is context 3, not a count. Trailing context and
    # -m mislabel matching lines (test_grep_with_trailing_context_is_captured_
    # not_capped), so it is captured whole rather than capped.
    ("grep -C3 worker big.log", "ctx run --passthrough --shell -- 'grep -C3 worker big.log'"),
    # -e takes a value: `-ec` is the pattern "c" over two files (worker and
    # big.log), not a count, and not one file: run whole, as typed
    ("grep -ec worker big.log", "ctx run --passthrough --shell -- 'grep -ec worker big.log'"),
    # an abbreviation grep itself rejects as ambiguous is not read as either
    ("grep --files-with worker big.log",
     "ctx run --passthrough --shell -- 'grep --files-with worker big.log'"),
])
def test_a_value_option_an_ambiguous_one_or_two_files_is_not_a_count(tmp_path, command, runs):
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert d["decision"] == "deny", d  # the canonical layer, as for any grep
    assert d["rewrite"]["updatedInput"]["CommandLine"] == runs


def test_the_one_line_allow_reaches_one_file_and_not_two(tmp_path):
    """The allow is for one file: `grep -c worker big.log` prints one count
    and runs as typed (the cap made it `grep -m 25 -c ...`, which prints 25).
    Over two files grep prints a count per file, and the line is captured
    whole, as it always was: the two-file half alone passes on the code
    before the allow, so it sits beside the half that does not."""
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    one, two = "grep -c worker big.log", "grep -c worker big.log big.log"
    d = _classify("run_command", {"CommandLine": one, "Cwd": str(tmp_path)}, tmp_path)
    assert d == {"decision": "allow"}, d
    assert _sh(one, tmp_path) == (0, "20000\n")
    d = _classify("run_command", {"CommandLine": two, "Cwd": str(tmp_path)}, tmp_path)
    assert d["decision"] == "deny", d
    assert d["rewrite"]["updatedInput"]["CommandLine"] == (
        "ctx run --passthrough --shell -- 'grep -c worker big.log big.log'")


# ------------------------------------------- the grep cap runs what was typed
def _runs(d: dict, command: str) -> str:
    """What the host runs after the hook: the rewritten line, or the command."""
    return (d.get("rewrite") or {}).get("updatedInput", {}).get("CommandLine", command)


def _captured(command: str) -> str:
    return "ctx run --passthrough --shell -- " + shlex.quote(command)


def _sh(command: str, cwd: Path, **env: str) -> tuple[int, str]:
    ran = subprocess.run(["/bin/sh", "-c", command], cwd=cwd, capture_output=True, text=True,
                         timeout=60, env={**os.environ, **env}, check=False)
    return ran.returncode, ran.stdout


#: 40 lines, every one a match.
TODO_40 = "".join(f"TODO item {i}\n" for i in range(40))
#: 80 lines, a match on every other one.
TODO_ALTERNATE = "".join(f"TODO item {i}\nnote {i}\n" for i in range(40))


@pytest.mark.parametrize("command,runs", [
    ("LC_ALL=C grep -i 'école' u.txt", "LC_ALL=C grep -m 25 -i 'école' u.txt"),
    ("env LC_ALL=C grep -i 'école' u.txt", "env LC_ALL=C grep -m 25 -i 'école' u.txt"),
    ("FOO='a b' grep TODO notes.txt", "FOO='a b' grep -m 25 TODO notes.txt"),
    ("timeout 5 grep TODO notes.txt", "timeout 5 grep -m 25 TODO notes.txt"),
    ("sudo grep TODO notes.txt", "sudo grep -m 25 TODO notes.txt"),
    ("grep 'TODO' \"notes.txt\"", "grep -m 25 'TODO' \"notes.txt\""),
])
def test_grep_cap_is_inserted_into_the_command_as_typed(tmp_path, command, runs):
    """`-m 25` goes in after the word grep and nothing else changes. The cap
    used to rebuild the line from the words left once wrappers and
    assignments were stripped: `LC_ALL=C grep -i école u.txt` ran as
    `grep -m 25 -i école u.txt`, in another locale, `sudo grep` without
    sudo, and `FOO='a b'` would have been re-quoted into a program name."""
    (tmp_path / "notes.txt").write_text("TODO one\n", encoding="utf-8")
    (tmp_path / "u.txt").write_text("ÉCOLE\nplain\n", encoding="utf-8")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert _runs(d, command) == runs


def test_grep_cap_with_a_locale_prefix_prints_what_the_typed_command_prints(tmp_path):
    """Seen in review: under a UTF-8 locale, `LC_ALL=C grep -i 'école' u.txt`
    finds nothing (exit 1), and the rewrite without the prefix printed
    `ÉCOLE` (exit 0). What the hook leaves to run must answer as typed."""
    (tmp_path / "u.txt").write_text("ÉCOLE\nplain\n", encoding="utf-8")
    utf8 = {"LC_ALL": "C.UTF-8"}
    if _sh("grep -i 'école' u.txt", tmp_path, **utf8) == (1, ""):
        pytest.skip("no C.UTF-8 locale here: LC_ALL=C makes no difference to grep -i")
    for command in ("LC_ALL=C grep -i 'école' u.txt", "env LC_ALL=C grep -i 'école' u.txt"):
        d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
        assert _sh(_runs(d, command), tmp_path, **utf8) == _sh(command, tmp_path, **utf8) == (1, "")


@pytest.mark.parametrize("command", [
    "env --chdir=sub grep TODO notes.txt", "env --chdir=sub grep -c TODO notes.txt",
    "env -i grep TODO notes.txt", "bwrap --ro-bind / / grep TODO notes.txt",
])
def test_grep_behind_an_env_option_is_not_judged_by_the_file_here(tmp_path, command):
    """`env --chdir=sub grep TODO notes.txt` reads sub/notes.txt, but the hook
    looked at notes.txt and sent `grep -m 25 TODO notes.txt`, which printed
    the other file's line. Where the words in front of grep can move it or
    empty its environment, the hook does not vouch for the file: the line
    runs whole, as typed, through the capture."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "notes.txt").write_text("TODO top-level\n", encoding="utf-8")
    (tmp_path / "sub" / "notes.txt").write_text("TODO in sub\n", encoding="utf-8")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert _runs(d, command) == _captured(command), d


@pytest.mark.parametrize("command,files,typed_lines", [
    ("grep TODO note?.txt", ("note?.txt", "notes.txt"), 2),
    ("grep TODO #notes", ("#notes",), 0),
    ("grep TODO ~notes", ("~notes",), None),
])
def test_grep_cap_never_quotes_a_word_the_shell_would_expand_or_drop(
        tmp_path, command, files, typed_lines):
    """Each operand names an existing file of that literal name, so the
    parse saw one file, but the shell expands `note?.txt` to two files,
    starts a comment at `#notes` (grep reads stdin) and may expand `~notes`
    to a home directory. The cap re-quoted them (`grep -m 25 TODO
    'note?.txt'`) and read one literal file. They run whole, as typed."""
    for name in files:
        (tmp_path / name).write_text(f"TODO in {name}\n", encoding="utf-8")
    if typed_lines is not None:
        ran = subprocess.run(["/bin/sh", "-c", command], cwd=tmp_path, capture_output=True,
                             text=True, timeout=60, stdin=subprocess.DEVNULL, check=False)
        assert ran.stdout.count("\n") == typed_lines
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert _runs(d, command) == _captured(command), d


@pytest.mark.parametrize("command", [
    "POSIXLY_CORRECT=1 grep worker big.log -c",
    "env POSIXLY_CORRECT=1 grep worker big.log -c",
    "POSIXLY_CORRECT= grep worker big.log -l",
    # set outside the grep's own words: the hook classifies the inner line
    "POSIXLY_CORRECT=1 sh -c 'grep worker big.log -c'",
])
def test_posixly_correct_grep_reads_an_option_after_the_file_as_a_file(
        tmp_path, monkeypatch, command):
    """With POSIXLY_CORRECT set, grep stops reading options at the first
    operand, so the `-c` after big.log is a second file and grep prints all
    20,000 matching lines. It was allowed as a count, and on Antigravity,
    which cannot bound a tool result, the 20,000 lines reached the model."""
    monkeypatch.delenv("POSIXLY_CORRECT", raising=False)
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    assert _sh(command, tmp_path)[1].count("\n") == 20000
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert _runs(d, command) == _captured(command), d
    # Captured whole, so no word of a cap: the `sh -c` form used to keep the
    # inner grep's "capped at -m 25" reason for a line that ran uncapped.
    assert "-m 25" not in d["rewrite"]["reason"] and "context" not in d, d


@pytest.mark.parametrize("posixly_correct", [None, "1"])
def test_an_option_after_the_file_is_not_vouched_for_either_way(
        tmp_path, monkeypatch, posixly_correct):
    """`grep worker big.log -c` is a count, or, with POSIXLY_CORRECT in the
    environment (an earlier export in a terminal the host keeps, the host's
    own), every matching line: the hook cannot tell which, so it does not
    allow the line as a count. Captured whole, it prints whichever grep
    prints. A count whose -c comes before the operands is a count either way."""
    if posixly_correct is None:
        monkeypatch.delenv("POSIXLY_CORRECT", raising=False)
    else:
        monkeypatch.setenv("POSIXLY_CORRECT", posixly_correct)
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    command = "grep worker big.log -c"
    assert _sh(command, tmp_path)[1].count("\n") == (1 if posixly_correct is None else 20000)
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert _runs(d, command) == _captured(command), d
    d = _classify("run_command", {"CommandLine": "grep -c worker big.log", "Cwd": str(tmp_path)},
                  tmp_path)
    assert d == {"decision": "allow"}, d


@pytest.mark.parametrize("command", [
    "grep -n -C3 TODO n40.txt", "grep -nC3 TODO n40.txt", "grep -n -A1 TODO n40.txt",
    "grep -n -2 TODO n40.txt", "grep -n --context=1 TODO n40.txt",
    "grep -n --after-context=1 TODO n40.txt",
])
def test_grep_with_trailing_context_is_captured_not_capped(tmp_path, command):
    """With -m 25 grep stops selecting at the 25th match but still prints the
    trailing context, and a matching line there is labelled as context:
    `grep -m 25 -n -C3 TODO n40.txt` ends `26-TODO item 25`, which tells the
    model line 26 does not match. These run whole, through the capture."""
    (tmp_path / "n40.txt").write_text(TODO_40, encoding="utf-8")
    capped = command.replace("grep ", "grep -m 25 ", 1)
    full = _sh(command, tmp_path)[1].splitlines()
    shown = _sh(capped, tmp_path)[1].splitlines()
    assert shown != full[:len(shown)]  # what the cap would print: relabelled lines
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert _runs(d, command) == _captured(command), d


def test_what_the_hook_leaves_to_run_prints_the_start_of_what_grep_prints(tmp_path):
    """A cap may cut the answer short, never restate it: line for line, what a
    capped grep prints is the beginning of grep's own output. Leading context
    (-B) keeps the cap; trailing context is captured whole (the -m 25 -C3
    form relabelled matching lines as context)."""
    (tmp_path / "n40.txt").write_text(TODO_40, encoding="utf-8")
    (tmp_path / "alt.txt").write_text(TODO_ALTERNATE, encoding="utf-8")
    capped = ("grep -n TODO n40.txt", "grep -n -B2 TODO alt.txt", "grep -nB2 TODO alt.txt",
              "grep -n --before-context=2 TODO alt.txt")
    whole = ("grep -n -C3 TODO n40.txt", "grep -n -A1 TODO n40.txt", "grep -n -C3 TODO alt.txt")
    for command in capped + whole:
        d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
        runs = _runs(d, command)
        if command in whole:
            assert runs == _captured(command), (command, runs)
            continue
        assert runs == command.replace("grep ", "grep -m 25 ", 1), (command, runs)
        full = _sh(command, tmp_path)[1].splitlines()
        shown = _sh(runs, tmp_path)[1].splitlines()
        assert len(shown) < len(full) and shown == full[:len(shown)], command


def test_grep_cap_reaches_the_shapes_the_docs_name(tmp_path):
    """docs/HOST-CAPABILITIES.md: two words that do not start with `-` (the
    pattern, or the value of -e or -f, and the one file); a value given as
    its own word adds a third and is captured; no trailing context."""
    (tmp_path / "notes.txt").write_text("TODO one\n", encoding="utf-8")
    (tmp_path / "pats").write_text("TODO\n", encoding="utf-8")
    expect = {
        "grep -e TODO notes.txt": "grep -m 25 -e TODO notes.txt",
        "grep -f pats notes.txt": "grep -m 25 -f pats notes.txt",
        "grep -B 2 TODO notes.txt": _captured("grep -B 2 TODO notes.txt"),
        "grep -C3 TODO notes.txt": _captured("grep -C3 TODO notes.txt"),
    }
    got = {c: _runs(_classify("run_command", {"CommandLine": c, "Cwd": str(tmp_path)}, tmp_path), c)
           for c in expect}
    assert got == expect


def test_grep_cap_says_what_it_left_out_where_it_is_applied(tmp_path):
    """Claude Code shows the model no reason on a rewrite, so the cap came
    back as a bare `updatedInput`: 25 lines of a 40-match file and no sign
    of the rest. The note says the bound, how to count what it left out and
    how to get every match; an Antigravity payload from before 1.5.4 gets it
    as the deny's reason. agy 1.5.4+ applies the rewrite as an allow whose
    reason the model is not shown, so there the line is captured whole.
    Where the cap is not applied (Claude Code's default steering, Codex) no
    note claims it."""
    (tmp_path / "n40.txt").write_text(TODO_40, encoding="utf-8")
    command = "grep -n TODO n40.txt"
    first = {"command": command, "Cwd": str(tmp_path)}
    for flavor in ("claude-code", "codex"):  # default steering: runs as typed
        assert _invoke_hook(_payload(first, tmp_path, tool_name="Bash"), flavor=flavor,
                            settings={}) == {}, flavor
    _steering(tmp_path, "rewrite")
    cc = _invoke_hook(_payload(first, tmp_path, tool_name="Bash"), flavor="claude-code",
                      settings={})["hookSpecificOutput"]
    assert cc["updatedInput"]["command"] == "grep -m 25 -n TODO n40.txt"
    note = cc["additionalContext"]
    assert "stops after 25 matching lines, and any later ones are not shown" in note, note
    assert "`grep -c -n TODO n40.txt`" in note, note
    assert "`ctx run --shell -- 'grep -n TODO n40.txt'`" in note, note
    assert str(tmp_path) not in note
    assert _sh("grep -c -n TODO n40.txt", tmp_path) == (0, "40\n")  # the count it names
    agy = _invoke_hook(json.dumps({  # the agy 1.5.5 shape, which takes an overwrite
        "conversationId": "00000000-0000-4000-8000-000000000000", "cwd": str(tmp_path),
        "hookEventName": "PreToolUse", "workspacePaths": [str(tmp_path)],
        "toolCall": {"name": "run_command", "args": {"CommandLine": command}, "id": "c1"}}))
    assert agy["overwrite"] == {"CommandLine": _captured(command)}, agy  # whole, not capped
    assert "-m 25" not in json.dumps(agy), agy
    legacy = _invoke_hook(_payload({"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path))
    assert legacy["decision"] == "deny"  # no overwrite on this shape: the note, then the line
    assert legacy["reason"].startswith(note) and legacy["reason"].endswith(
        "Re-run it as: grep -m 25 -n TODO n40.txt"), legacy
    codex = _invoke_hook(_payload(first, tmp_path, tool_name="Bash"), flavor="codex", settings={})
    assert codex == {}, codex  # the rewrite is withheld here, and so is the note


def test_grep_under_sh_c_is_captured_with_the_capture_reason(tmp_path):
    """`sh -c 'grep TODO notes.txt'` is captured whole; its reason said it
    was capped at -m 25, which it was not."""
    (tmp_path / "notes.txt").write_text("TODO one\n", encoding="utf-8")
    command = "sh -c 'grep TODO notes.txt'"
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert _runs(d, command) == _captured(command)
    assert "-m 25" not in d["rewrite"]["reason"] and "context" not in d, d


def _model_reads(flavor: str, out: dict) -> str:
    """The text of one PreToolUse answer that reaches the model: Claude Code
    and Codex show `additionalContext`, and a deny's reason; Antigravity the
    reason of a deny or a question, and with an allow+overwrite only its own
    fixed notice (evals/agy-rewrite-live-2026-11-11.md); the native plugins
    (data/native-hooks) a block's or ask's reason, and nothing at all with a
    rewrite, whose `input` is all they apply."""
    if flavor in ("claude-code", "codex"):
        hso = out.get("hookSpecificOutput", {})
        text = hso.get("additionalContext", "")
        if hso.get("permissionDecision") == "deny":
            text += "\n" + hso.get("permissionDecisionReason", "")
        return text
    if flavor in ("opencode", "hermes", "omp", "dsh"):
        return out.get("reason", "") if out.get("action") in ("block", "ask") else ""
    return out.get("reason", "") if out.get("decision") != "allow" else ""


@pytest.mark.parametrize("flavor,tool,steering", [
    ("opencode", "bash", None), ("opencode", "bash", "rewrite"),
    ("hermes", "terminal", None), ("hermes", "terminal", "rewrite"),
    ("omp", "bash", None), ("omp", "bash", "rewrite"),
    ("dsh", "bash", None), ("dsh", "bash", "rewrite"),
    ("antigravity", "run_command", None), ("antigravity", "run_command", "rewrite"),
    ("antigravity-1.5.5", "run_command", None), ("antigravity-1.5.5", "run_command", "rewrite"),
    ("claude-code", "Bash", "rewrite"),
])
def test_a_grep_cap_never_reaches_a_host_without_its_note(tmp_path, flavor, tool, steering):
    """Wherever the hook hands back `-m 25`, the note that says what it cuts
    reaches the model with it. opencode, hermes and omp apply a rewrite's
    input and nothing else, so under the default steering they ran `grep -m
    25 -n TODO n40.txt` and showed 25 of 40 matching lines with no sign of
    the rest. There the line is captured whole, as a grep over two files is.
    agy 1.5.4+ (the payload with `hookEventName`) applies the rewrite as an
    allow whose reason the model is not shown, and is captured whole too.
    (Where the rewrite is withheld, Claude Code's default steering and Codex,
    nothing is capped: test_grep_cap_says_what_it_left_out_where_it_is_applied.)"""
    (tmp_path / "n40.txt").write_text(TODO_40, encoding="utf-8")
    if steering:
        _steering(tmp_path, steering)
    command = "grep -n TODO n40.txt"
    if flavor == "antigravity":
        payload = _payload({"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    elif flavor == "antigravity-1.5.5":
        flavor = "antigravity"
        payload = json.dumps({
            "conversationId": "00000000-0000-4000-8000-000000000000", "cwd": str(tmp_path),
            "hookEventName": "PreToolUse", "workspacePaths": [str(tmp_path)],
            "toolCall": {"name": tool, "args": {"CommandLine": command}, "id": "c1"}})
    else:
        payload = json.dumps({"tool_name": tool, "tool_input": {"command": command},
                              "cwd": str(tmp_path), "session_id": "s1"})
    out = _invoke_hook(payload, flavor=flavor, settings={})
    if "-m 25" in json.dumps(out):  # dsh names it in a "Retry with" line
        reads = _model_reads(flavor, out)
        assert "grep stops after 25 matching lines" in reads, (flavor, out)
        assert "`grep -c -n TODO n40.txt`" in reads, (flavor, out)
    if flavor in ("opencode", "hermes", "omp"):
        assert out == {"action": "rewrite", "input": {"command": _captured(command)}}, out


@pytest.mark.parametrize("command,names,typed_lines", [
    ("grep -c worker *.log", ("*.log", "a.log", "b.log"), 3),
    ("grep -l worker *.log", ("*.log", "a.log", "b.log"), 3),
    ("grep -c worker f?.log", ("f?.log", "f1.log", "f2.log"), 3),
    ("grep -c worker [ab].log", ("[ab].log", "a.log", "b.log"), 2),
    ("grep -q worker #x", ("#x",), None),
])
def test_a_one_line_grep_the_shell_would_expand_is_captured_whole(
        tmp_path, command, names, typed_lines):
    """Each operand is also the literal name of one existing file, so the
    hook saw one file and allowed the line as typed. The shell expands the
    glob and grep prints a line per file it names (beside 500 `fNNN.log`
    files, `grep -c worker *.log` printed 501 lines, which nothing bounds on
    Antigravity), or starts a comment at `#x` and reads stdin. The cap
    already refused such a line (test_grep_cap_never_quotes_a_word_the_
    shell_would_expand_or_drop); the one-line allow did not."""
    for name in names:
        (tmp_path / name).write_text("worker\n", encoding="utf-8")
    if typed_lines is not None:
        assert _sh(command, tmp_path)[1].count("\n") == typed_lines
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert _runs(d, command) == _captured(command), d


#: 30 lines that match TODO and 100 that do not.
TODO_30_OTHER_100 = ("".join(f"TODO {i}\n" for i in range(30))
                     + "".join(f"other {i}\n" for i in range(100)))


@pytest.mark.parametrize("flag", ["-v", "--invert-match", "-nv"])
def test_grep_cap_note_with_v_names_the_lines_that_do_not_match(tmp_path, flag):
    """With -v, -m counts the lines grep selects, the ones that do not match.
    The note said grep stops after 25 matching lines and gave `grep -c -v`
    as the count of matching lines: it prints 100 here, where 30 lines match.
    The capped line prints 25 lines, none of them a match."""
    (tmp_path / "f.txt").write_text(TODO_30_OTHER_100, encoding="utf-8")
    command = f"grep {flag} TODO f.txt"
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    runs = _runs(d, command)
    assert runs == f"grep -m 25 {flag} TODO f.txt", d
    shown = _sh(runs, tmp_path)[1].splitlines()
    assert len(shown) == 25 and not any("TODO" in line for line in shown), shown
    note = d["context"]
    assert d["rewrite"]["reason"].startswith(note), d
    assert "matching line" not in note and "Every match" not in note, note
    assert "grep stops after 25 lines that do not match" in note, note
    count = f"grep -c {flag} TODO f.txt"
    assert f"Count every line that does not match: `{count}`" in note, note
    assert _sh(count, tmp_path) == (0, "100\n")


# ------------------------- what the one-line allow and the cap vouch for
#: Spellings of an option whose value is a second file grep reads.
SECOND_FILE = ["--exclude-from=X", "--exclude-from X", "--exclude-f=X", "--exclude-fro X",
               "-f X", "-fX", "--file=X", "--file X"]


def _second_file(spelling: str, name: str) -> str:
    return spelling.replace("X", name)


@pytest.mark.parametrize("letter", ["-c", "-l", "-q"])
@pytest.mark.parametrize("spelling", SECOND_FILE)
def test_the_one_line_allow_does_not_vouch_for_a_line_that_reads_a_second_file(
        tmp_path, letter, spelling):
    """The allow is for a grep that reads one file. With
    `--exclude-from` (or `-f`) it reads a second one, which the allow never
    looked at: `grep -c --exclude-from=pipe worker big.log` with a FIFO
    named pipe was allowed under every steering mode and blocked forever,
    and `--exclude-from=/dev/zero` grew grep to gigabytes. Such a line is
    captured whole, as typed, and denied under steering = "deny" as in
    1.9.0; the second file itself gets the Read rule
    (test_a_grep_exclude_from_file_gets_the_read_rule)."""
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    (tmp_path / "names.txt").write_text("nothing.log\n", encoding="utf-8")
    command = f"grep {letter} {_second_file(spelling, 'names.txt')} worker big.log"
    if spelling.startswith(("-f", "--file")):
        command = f"grep {letter} {_second_file(spelling, 'names.txt')} big.log"
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert d.get("decision") != "allow", (command, d)
    assert _runs(d, command) == _captured(command), (command, d)
    _steering(tmp_path, "deny")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert d["decision"] == "deny" and "ctx run -- grep" in d["reason"], (command, d)


@pytest.mark.parametrize("spelling", [s for s in SECOND_FILE if "exclude" in s])
@pytest.mark.parametrize("form", ["grep -c {opt} worker big.log", "grep -n {opt} worker big.log"])
def test_a_grep_exclude_from_file_gets_the_read_rule(tmp_path, spelling, form):
    """The Read rule judged a `-f` pattern file and not an
    `--exclude-from` list, in any spelling: a FIFO, a device, a secret or a
    file outside the workspace named there was read with no question, on
    the one-line allow and on the capture path alike. It is asked about
    now, as `grep -c -f .env big.log` was, on every host."""
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    os.mkfifo(tmp_path / "pipe")
    (tmp_path / ".env").write_text("API_KEY=x\n", encoding="utf-8")
    for name, why in (("pipe", "not a regular file"), ("/dev/zero", "not a regular file"),
                      (".env", "secret-bearing path"), ("../names.txt", "outside the active workspace")):
        command = form.format(opt=_second_file(spelling, name))
        for steering in ("auto", "deny"):
            _steering(tmp_path, steering)
            d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)},
                          tmp_path)
            assert d["decision"] == "force_ask" and why in d["reason"], (command, steering, d)
        cc = _invoke_hook(_payload({"command": command, "Cwd": str(tmp_path)}, tmp_path,
                                   tool_name="Bash"), flavor="claude-code", settings={})
        assert cc["hookSpecificOutput"]["permissionDecision"] == "ask", (command, cc)


@pytest.mark.parametrize("command", [
    "grep -c worker -", "grep -c -- worker -", "grep -l worker -", "grep -q -e worker -",
    "grep -c -f - big.log", "grep -c --exclude-from=- worker big.log",
])
def test_standard_input_is_not_vouched_for_as_a_file_named_dash(tmp_path, command):
    """An operand `-` (and `-` as the value of `-f` or
    `--exclude-from`) is standard input to grep, never the file `./-`; with
    such a file in the workspace the hook vouched for it and allowed the
    line, which then read standard input (a live one never ends)."""
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    (tmp_path / "-").write_text("worker\nworker\n", encoding="utf-8")
    for steering in ("auto", "deny"):
        _steering(tmp_path, steering)
        d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
        assert d.get("decision") != "allow", (command, steering, d)
    _steering(tmp_path, "auto")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert _runs(d, command) == _captured(command), d


@pytest.mark.parametrize("command", [
    "grep --help -c worker big.log", "grep -c -V worker big.log",
    "grep -c --version worker big.log", "grep --he -l worker big.log",
    "grep --help -n worker big.log", "grep -n -V worker big.log",
])
def test_help_and_version_are_not_one_line_forms(tmp_path, command):
    """With --help or -V grep reads no file and prints fixed
    text (74 and 10 lines with GNU grep 3.11), whatever else the line says:
    neither the one-line allow nor the cap's note ("grep stops after 25
    matching lines") describes it. Captured whole."""
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    assert _sh(command, tmp_path)[1].count("\n") > 1
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert _runs(d, command) == _captured(command), d
    _steering(tmp_path, "deny")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert d["decision"] == "deny", d


def _legacy_agy(command: str, ws: Path) -> dict:
    return _invoke_hook(_payload({"CommandLine": command, "Cwd": str(ws)}, ws))


def _agy_new(command: str, ws: Path) -> dict:
    """The agy 1.5.5 payload shape, which takes an overwrite."""
    return _invoke_hook(json.dumps({
        "conversationId": "00000000-0000-4000-8000-000000000000", "cwd": str(ws),
        "hookEventName": "PreToolUse", "workspacePaths": [str(ws)],
        "toolCall": {"name": "run_command", "args": {"CommandLine": command, "Cwd": str(ws)},
                     "id": "c1"}}))


def _dsh(command: str, ws: Path) -> dict:
    return _invoke_hook(json.dumps({"tool_name": "bash", "tool_input": {"command": command},
                                    "cwd": str(ws), "session_id": "s1"}),
                        flavor="dsh", settings={})


def test_the_capped_line_a_refusal_names_runs_when_it_is_retried(tmp_path):
    """Where the cap goes out as a refusal (an agy payload
    from before 1.5.4, dsh), it ends with the capped line to run instead.
    Running it was refused again, this time naming `ctx run`: two turns
    for one grep. A single-file grep that already stops itself at 25
    selected lines or fewer (its own -m, no trailing context) is the line
    the cap makes, and runs as typed."""
    (tmp_path / "n40.txt").write_text(TODO_40, encoding="utf-8")
    command = "grep -n TODO n40.txt"
    legacy = _legacy_agy(command, tmp_path)
    assert legacy["decision"] == "deny", legacy
    retry = legacy["reason"].rsplit("Re-run it as: ", 1)[1]
    assert retry == "grep -m 25 -n TODO n40.txt", legacy
    assert _legacy_agy(retry, tmp_path) == {"decision": "allow"}
    assert _sh(retry, tmp_path)[1].count("\n") == 25
    blocked = _dsh(command, tmp_path)
    assert blocked["action"] == "block", blocked
    retry = json.loads(blocked["reason"].rsplit("Retry with: ", 1)[1])["command"]
    assert retry == "grep -m 25 -n TODO n40.txt", blocked
    assert _dsh(retry, tmp_path)["action"] == "allow"


@pytest.mark.parametrize("command,runs_as_typed", [
    ("grep -m 25 -n TODO n40.txt", True), ("grep -m25 TODO n40.txt", True),
    ("grep --max-count=10 TODO n40.txt", True),
    # -o prints every match of a line on its own line: -m bounds nothing
    # (an earlier version of this test had True here, pinning the defect)
    ("grep --max 3 -o TODO n40.txt", False),
    ("grep -m 25 -B1 TODO n40.txt", True), ("grep -m 25 -f pats n40.txt", True),
    ("grep -m 30 -m 5 TODO n40.txt", True),
    ("grep -m 26 TODO n40.txt", False), ("grep -m -1 TODO n40.txt", False),
    ("grep -m 5 -m 30 TODO n40.txt", False),
    # where -m does not bound what grep prints
    ("grep -m 5 -z TODO n40.txt", False), ("grep -m 5 -a TODO n40.txt", False),
    ("grep -m 5 --binary-files=text TODO n40.txt", False),
    # 25 groups of N + 1 lines and the 24 `--` lines between them stay within
    # 400 lines up to N = 14 (an earlier version had -B15 True and -B16 False,
    # which left the separators out)
    ("grep -m 25 -B14 TODO n40.txt", True), ("grep -m 25 -B15 TODO n40.txt", False),
    ("grep -m 25 -B15 --no-group-separator TODO n40.txt", True),
    ("grep -m 25 -A1 TODO n40.txt", False), ("grep -m 25 -C2 TODO n40.txt", False),
    ("grep -m 25 -2 TODO n40.txt", False),
    ("grep -m 25 TODO n40.txt n40.txt", False), ("grep -m 25 -r TODO .", False),
    ("grep -m 25 TODO -", False), ("grep TODO n40.txt -m 25", False),
])
def test_a_grep_with_its_own_small_cap_runs_as_typed(tmp_path, command, runs_as_typed):
    """Bounded by its own -m N (N <= 25), like the one-line
    forms by theirs. Not with trailing context (-m does not stop it), more
    than one file, recursion, standard input, or an option after the file
    (read two ways); not under steering = "deny", which never offers the
    capped line (test_steering_deny_keeps_grep_deny)."""
    (tmp_path / "n40.txt").write_text(TODO_40, encoding="utf-8")
    (tmp_path / "pats").write_text("TODO\n", encoding="utf-8")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert (d == {"decision": "allow"}) is runs_as_typed, (command, d)
    if runs_as_typed:
        assert _sh(command, tmp_path)[1].count("\n") <= 25 * 2
        _steering(tmp_path, "deny")
        d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
        assert d["decision"] == "deny", (command, d)


#: One line holding 200,000 matches of "o".
ONE_LONG_LINE = "worker " * 200000 + "\n"


@pytest.mark.parametrize("command", [
    # -z: a record ends at a NUL, so the whole NUL-free file is one record
    "grep -m 5 -z worker big.log", "grep -m 25 -z worker big.log", "grep -m5 -nz worker big.log",
    "grep -m 5 --null-data worker big.log", "grep -m 5 --null-d worker big.log",
    # -o: every match of the one selected line is a line of its own
    "grep -m 1 -o o long.txt", "grep -m 25 -o o long.txt", "grep -m1 -on o long.txt",
    "grep -m 1 --only-matching o long.txt", "grep -om1 o long.txt",
    # -B N: N lines before each selected one
    "grep -m 1 -B 100000 019999 big.log", "grep -m 25 -B100000 019999 big.log",
    "grep -m 1 --before-context=100000 019999 big.log", "grep -m 1 -B 2 -B 100000 019999 big.log",
    # -a: a binary file's bytes, whose lines have no expected length
    "grep -m 1 -a worker bin.dat", "grep -m 1 --binary-files=text worker bin.dat",
    "grep -m 1 --text worker bin.dat", "grep -m1 -na worker bin.dat",
])
def test_a_self_capped_grep_whose_output_m_does_not_bound_is_captured(tmp_path, command):
    """The self-cap allow (test_a_grep_with_its_own_small_cap_runs_as_typed)
    let a grep with its own -m run as typed on Antigravity, which cannot bound
    a tool result, when -m bounds nothing it prints: `grep -m 5 -z worker
    big.log` printed all 440,001 bytes, `grep -m 1 -o o long.txt` 200,000
    lines, `grep -m 1 -B 100000 019999 big.log` 20,000 lines. Such a line is
    captured whole, as in an earlier version of this change, on the agy
    payloads before and after 1.5.4 and on dsh; under steering = "deny" it is
    denied."""
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    (tmp_path / "long.txt").write_text(ONE_LONG_LINE, encoding="utf-8")
    (tmp_path / "bin.dat").write_bytes(b"\0" + b"worker " * 50000 + b"\n")
    printed = _sh(command, tmp_path)[1]
    assert printed.count("\n") > 400 or len(printed) > 300_000, (command, len(printed))
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert _runs(d, command) == _captured(command), (command, d)
    assert _legacy_agy(command, tmp_path)["decision"] == "deny", command
    new = _agy_new(command, tmp_path)
    assert new.get("overwrite") == {"CommandLine": _captured(command)}, (command, new)
    assert _dsh(command, tmp_path)["action"] == "block", command
    _steering(tmp_path, "deny")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert d["decision"] == "deny", (command, d)


@pytest.mark.parametrize("command", [
    "grep -z worker big.log", "grep -o o long.txt", "grep -B100000 019999 big.log",
    "grep -n -B16 019999 big.log", "grep -a worker bin.dat", "grep --binary-files=text worker bin.dat",
])
def test_the_cap_is_not_offered_where_m_does_not_bound_the_output(tmp_path, command):
    """On an agy payload from before 1.5.4 the cap goes out as a deny
    ending "Re-run it as: grep -m 25 -z worker big.log". Following that
    advice printed 440 KB once the self-capped line ran as typed. Where -m
    does not bound the output, no cap is offered: the refusal names the
    capture, on agy and dsh, and Claude Code under steering = "rewrite" runs
    the capture rather than a `-m 25` line. The line the refusal names runs
    and prints a bounded preview."""
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    (tmp_path / "long.txt").write_text(ONE_LONG_LINE, encoding="utf-8")
    (tmp_path / "bin.dat").write_bytes(b"\0" + b"worker " * 50000 + b"\n")
    legacy = _legacy_agy(command, tmp_path)
    assert legacy["decision"] == "deny", legacy
    retry = legacy["reason"].rsplit("Re-run it as: ", 1)[1]
    assert retry == _captured(command), legacy
    assert "-m 25" not in json.dumps(legacy), legacy
    assert _legacy_agy(retry, tmp_path) == {"decision": "allow"}
    blocked = _dsh(command, tmp_path)
    assert json.loads(blocked["reason"].rsplit("Retry with: ", 1)[1])["command"] == retry
    _steering(tmp_path, "rewrite")
    cc = _invoke_hook(_payload({"command": command, "Cwd": str(tmp_path)}, tmp_path,
                               tool_name="Bash"), flavor="claude-code", settings={})
    assert cc["hookSpecificOutput"]["updatedInput"]["command"] == retry, cc
    assert "-m 25" not in json.dumps(cc), cc


@pytest.mark.parametrize("command", ["grep -n -B14 TODO n40.txt", "grep -n -B 2 -m 5 TODO n40.txt"])
def test_a_short_leading_context_keeps_the_cap(tmp_path, command):
    """Guard: 25 selected lines with at most 14 lines of context each, and the
    24 separator lines between the groups, stay within the head/tail cap of 400
    lines, so a short -B keeps the cap (or its own -m), as
    docs/HOST-CAPABILITIES.md says. (This was -B15 before the bound counted the
    separators.)"""
    (tmp_path / "n40.txt").write_text(TODO_40, encoding="utf-8")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    if "-m 5" in command:
        assert d == {"decision": "allow"}, d
    else:
        assert _runs(d, command) == command.replace("grep ", "grep -m 25 ", 1), d


#: A minified bundle: one line of 2,000,017 bytes, with foo near its end.
BUNDLE = "var a=1;" * 250000 + "function foo(){}\n"


def _claude_rewrite(command: str, ws: Path) -> dict:
    """Claude Code under steering = "rewrite", which applies the cap."""
    _steering(ws, "rewrite")
    try:
        return _invoke_hook(_payload({"command": command, "Cwd": str(ws)}, ws, tool_name="Bash"),
                            flavor="claude-code", settings={})
    finally:
        (ws / "ctx.toml").unlink()


@pytest.mark.parametrize("command", [
    "grep -m 1 foo bundle.min.js", "grep -m 1 -n foo bundle.min.js", "grep -m 25 foo bundle.min.js",
    "grep --max-count=3 foo bundle.min.js", "grep foo bundle.min.js", "grep -n foo bundle.min.js",
])
@pytest.mark.usefixtures("full_digest_layout")
def test_a_capped_grep_over_a_long_line_is_captured_whole(tmp_path, command):
    """-m bounds the lines grep prints, not their bytes. `grep -m 1 foo
    bundle.min.js` over a one-line 2 MB bundle printed all 2,000,017 bytes as
    typed: the self-cap let it run on Antigravity 1.5.4+ and the agy payload
    from before it, and the cap made the same line out of `grep foo
    bundle.min.js` (a refusal naming it on agy before 1.5.4 and dsh, the line
    itself on Claude Code under steering = "rewrite"). An earlier version of
    this change captured each whole. Now neither the self-cap nor the cap
    vouches for a line whose bytes it does not bound: every host gets the
    capture, which runs and prints a preview of a few hundred bytes."""
    (tmp_path / "bundle.min.js").write_text(BUNDLE, encoding="utf-8")
    assert len(_sh(command, tmp_path)[1]) > 2_000_000
    captured = _captured(command)
    offered = "-m 25" not in command  # a line the cap would make
    legacy = _legacy_agy(command, tmp_path)
    assert legacy["decision"] == "deny", legacy
    assert legacy["reason"].rsplit("Re-run it as: ", 1)[1] == captured, legacy
    assert not offered or "-m 25" not in json.dumps(legacy), legacy
    assert _legacy_agy(captured, tmp_path) == {"decision": "allow"}
    new = _agy_new(command, tmp_path)
    assert new.get("overwrite") == {"CommandLine": captured}, new
    blocked = _dsh(command, tmp_path)
    assert json.loads(blocked["reason"].rsplit("Retry with: ", 1)[1])["command"] == captured
    cc = _claude_rewrite(command, tmp_path)
    assert cc["hookSpecificOutput"]["updatedInput"]["command"] == captured, cc
    assert not offered or "-m 25" not in json.dumps(cc), cc
    ran = subprocess.run([sys.executable, "-m", "ctx", *shlex.split(captured)[1:]], cwd=tmp_path,
                         capture_output=True, text=True, timeout=60, check=False,
                         env={**os.environ, "PYTHONPATH": str(SRC),
                              "CTX_STATE_HOME": str(tmp_path / "state")})
    assert ran.returncode == 0 and len(ran.stdout) < 4096, (len(ran.stdout), ran.stderr)
    get = next(ln.strip() for ln in ran.stdout.splitlines() if ln.strip().startswith("ctx get run:"))
    got = subprocess.run([sys.executable, "-m", "ctx", *shlex.split(get)[1:]], cwd=tmp_path,
                         capture_output=True, text=True, timeout=60, check=False,
                         env={**os.environ, "PYTHONPATH": str(SRC),
                              "CTX_STATE_HOME": str(tmp_path / "state")})
    assert got.returncode == 0 and "var a=1;" in got.stdout, (get, got.stderr)


#: 1,200 lines of 655 bytes, the newline included: 25 of them are 16,375
#: bytes, within the default max_inline_bytes of 16,384.
AT_THE_SHARE = "".join(f"TODO {i:04d} " + "x" * 644 + "\n" for i in range(1200))
#: The same with every line one byte longer: 25 of them are 16,400 bytes.
PAST_THE_SHARE = "".join(f"TODO {i:04d} " + "x" * 645 + "\n" for i in range(1200))


@pytest.mark.parametrize("text,bounded", [(AT_THE_SHARE, True), (PAST_THE_SHARE, False)])
def test_the_cap_holds_where_25_lines_fit_the_inline_budget(tmp_path, text, bounded):
    """The cap and the self-cap hold where no line is longer than its
    share of max_inline_bytes: 16,384 / 25 = 655 bytes. A file of 787 KB
    whose lines are 655 bytes keeps the cap and the self-capped line, and
    what they print is within the budget; one byte more per line, and both
    are captured whole on every host."""
    (tmp_path / "wide.txt").write_text(text, encoding="utf-8")
    for command in ("grep TODO wide.txt", "grep -m 25 TODO wide.txt"):
        legacy = _legacy_agy(command, tmp_path)
        if command == "grep TODO wide.txt":
            assert legacy["decision"] == "deny", legacy
            retry = legacy["reason"].rsplit("Re-run it as: ", 1)[1]
            assert retry == ("grep -m 25 TODO wide.txt" if bounded else _captured(command)), legacy
            cc = _claude_rewrite(command, tmp_path)["hookSpecificOutput"]["updatedInput"]["command"]
            assert cc == retry
        else:
            assert (legacy == {"decision": "allow"}) is bounded, legacy
            assert (_agy_new(command, tmp_path) == {"decision": "allow"}) is bounded
            assert (_dsh(command, tmp_path)["action"] == "allow") is bounded
    printed = _sh("grep -m 25 TODO wide.txt", tmp_path)[1]
    assert (len(printed) <= 16384) is bounded, len(printed)


@pytest.mark.parametrize("command,bounded", [
    # -n is counted as 7 bytes in front of each line here (as many digits
    # as the file's size has, and `:`): 25 x (655 + 7) is over 16,384
    ("grep -m 25 -n TODO wide.txt", False), ("grep -m 24 -n TODO wide.txt", True),
    ("grep -m 25 -H TODO wide.txt", False), ("grep -m 5 -Hnb TODO wide.txt", True),
    # escape sequences around every match: not proven
    ("grep -m 1 --color=always TODO wide.txt", False), ("grep -m 1 --colour TODO wide.txt", False),
    ("grep -m 1 --color=never TODO wide.txt", True),
    # 3 selected lines with 4 lines of context each, and 2 separators
    ("grep -m 3 -B 4 TODO wide.txt", True), ("grep -m 5 -B 4 TODO wide.txt", False),
    ("grep -m 0 TODO wide.txt", True),
])
def test_the_byte_bound_counts_what_grep_prints_around_a_line(tmp_path, command, bounded):
    """The bound is on what grep prints: each line's prefix (-H, -n,
    -b, -T), the -B context and the group separators, and no escape
    sequences. Where the hook vouches for the line, it prints within
    max_inline_bytes."""
    (tmp_path / "wide.txt").write_text(AT_THE_SHARE, encoding="utf-8")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert (d == {"decision": "allow"}) is bounded, (command, d)
    if bounded:
        assert len(_sh(command, tmp_path)[1]) <= 16384, command
    else:
        assert _runs(d, command) == _captured(command), (command, d)


def test_a_file_too_large_to_scan_is_not_capped(tmp_path):
    """The hook reads at most _GREP_SCAN_MAX (4 MiB) of a file to find its line
    lengths. A larger file is not proven bounded, however short its lines: its
    grep is captured whole, as in an earlier version of this change, and the
    self-capped line too. A file of short lines under the ceiling keeps
    both."""
    from ctx.hook import _GREP_SCAN_MAX

    line = "000000 INFO worker ok\n"
    (tmp_path / "huge.log").write_text(line * (_GREP_SCAN_MAX // len(line) + 1), encoding="utf-8")
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    for name, bounded in (("huge.log", False), ("big.log", True)):
        command = f"grep worker {name}"
        retry = _legacy_agy(command, tmp_path)["reason"].rsplit("Re-run it as: ", 1)[1]
        assert retry == (f"grep -m 25 worker {name}" if bounded else _captured(command)), retry
        assert (_legacy_agy(f"grep -m 5 worker {name}", tmp_path) == {"decision": "allow"}) is bounded


@pytest.mark.parametrize("command,outcome", [
    ("cd packages/web && grep -m 3 foo index.js", "captured"),
    ("cd packages/web && grep -m 3 -n foo index.js", "captured"),
    ("cd packages/web; grep -m 1 foo index.js", "captured"),
    ("cd packages/web\ngrep -m 1 foo index.js", "captured"),
    ("cd packages && grep -m 1 foo web/index.js", "captured"),
    ("(cd packages/web && grep -m 1 foo index.js)", "captured"),
    ('cd "$X" && grep -m 1 foo index.js', "outside"),
])
def test_a_grep_after_cd_is_measured_where_it_runs(tmp_path, command, outcome):
    """The byte bound measured the file in the shell's directory, not where a
    `cd` earlier in the same command moves grep. In a monorepo with a 4-byte
    index.js at the root, `cd packages/web && grep -m 3 foo index.js` ran as
    typed on Antigravity (both payload shapes) and dsh and printed the 3 MB
    one-line bundle in packages/web. Now the bound applies only to a grep that
    is the whole line, so a grep after a cd is captured whole, as in an earlier
    version of this change. A cd in a subshell moves grep in that subshell:
    the line is captured whole, as in 1.9.0 (the code before this change
    lost the directory and asked). A cd to a directory the hook cannot name
    loses the directory for the whole line: grep's relative file is asked
    about as outside (refused on Codex), where 1.9.0 captured the line."""
    (tmp_path / "index.js").write_text("foo\n", encoding="utf-8")
    web = tmp_path / "packages" / "web"
    web.mkdir(parents=True)
    (web / "index.js").write_text("x" * 3_000_000 + "foo\n", encoding="utf-8")
    if "$X" not in command:
        assert len(_sh(command, tmp_path)[1]) > 3_000_000
    captured = _captured(command)
    legacy = _legacy_agy(command, tmp_path)
    new = _agy_new(command, tmp_path)
    blocked = _dsh(command, tmp_path)
    if outcome == "outside":
        for d in (legacy, new):
            assert d["decision"] == "force_ask" and "resolves outside" in d["reason"], d
        assert blocked["action"] == "ask" and "resolves outside" in blocked["reason"], blocked
        return
    assert legacy["decision"] == "deny", legacy
    assert legacy["reason"].rsplit("Re-run it as: ", 1)[1] == captured, legacy
    assert new.get("overwrite") == {"CommandLine": captured}, new
    assert json.loads(blocked["reason"].rsplit("Retry with: ", 1)[1])["command"] == captured


def test_a_grep_after_cd_over_a_small_file_is_captured_whole(tmp_path):
    """The byte bound applies only to a grep that is the whole line: `cd sub &&
    grep -m 1 foo small.js` ran as typed in an earlier version of this change
    and is captured whole now (refused with the capture named where the payload
    takes no rewrite). A one-line count after the cd still runs as typed, and
    so does the grep with its own cap when it is the whole line."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "small.js").write_text("foo\n" * 10, encoding="utf-8")
    command = "cd sub && grep -m 1 foo small.js"
    legacy = _legacy_agy(command, tmp_path)
    assert legacy["decision"] == "deny", legacy
    assert legacy["reason"].rsplit("Re-run it as: ", 1)[1] == _captured(command), legacy
    assert _dsh(command, tmp_path)["action"] == "block", command
    for command in ("cd sub && grep -c foo small.js", "grep -m 1 foo sub/small.js"):
        assert _legacy_agy(command, tmp_path) == {"decision": "allow"}, command
        assert _dsh(command, tmp_path)["action"] == "allow", command


def test_the_name_grep_prints_is_counted_in_bytes(tmp_path):
    """With -H grep prints the file's name in front of every line,
    and the bound counted it in characters: a name of 14 characters and 24
    bytes let `grep -m 25 -H TODO <name>` over 640-byte lines run as typed,
    and it printed 16,625 bytes against a budget of 16,384. It is counted
    in bytes: the line is captured whole."""
    name = "\u0436" * 10 + ".txt"
    (tmp_path / name).write_text("".join(f"TODO {i:04d} " + "x" * 629 + "\n" for i in range(1000)),
                                 encoding="utf-8")
    command = f"grep -m 25 -H TODO {name}"
    printed = subprocess.run(["grep", "-m", "25", "-H", "TODO", name], cwd=tmp_path,
                             capture_output=True, timeout=60, check=False).stdout
    assert len(printed) > 16384, len(printed)
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert d != {"decision": "allow"}, d
    assert _runs(d, command) == _captured(command), d
    ascii_name = "z" * 10 + ".txt"  # guard: the same length in bytes, one byte a letter
    (tmp_path / ascii_name).write_text("".join(f"TODO {i:04d} " + "x" * 629 + "\n"
                                               for i in range(1000)), encoding="utf-8")
    d = _classify("run_command", {"CommandLine": f"grep -m 25 -H TODO {ascii_name}",
                                  "Cwd": str(tmp_path)}, tmp_path)
    assert d == {"decision": "allow"}, d


@pytest.mark.parametrize("at", [0, 1, 2])
def test_a_long_line_across_a_read_chunk_is_found(tmp_path, at):
    """The scan reads 1 MiB at a time; a line that starts in one chunk
    and ends in the next is measured whole, and a last line with no
    newline counts the one grep adds."""
    from ctx.hook import _lines_within

    width = 700
    edge = (1 << 20) - 300 + at * 150  # where the long line starts
    head = ("x" * 99 + "\n") * (edge // 100) + ("y" * (edge % 100 - 1) + "\n" if edge % 100 else "")
    assert len(head) == edge
    for long, ok in ((width - 1, True), (width, False)):
        path = tmp_path / f"f{long}"
        path.write_text(head + "z" * long + "\n" + "short\n" * 10, encoding="utf-8")
        assert _lines_within(str(path), width) is ok, (edge, long)
        path.write_text(head + "z" * long, encoding="utf-8")  # no final newline
        assert _lines_within(str(path), width) is ok, (edge, long)


@pytest.mark.parametrize("command", [
    "env -C sub grep -n worker big.log", "env -u FOO grep -c worker big.log",
    "env -iC sub grep -n worker big.log", "env --chdir sub grep -n worker big.log",
    "env --ch sub grep -c worker big.log", "env -u FOO -C sub grep -n worker big.log",
])
def test_env_options_with_a_value_keep_it(tmp_path, command):
    """`env -C sub grep -n worker big.log` was read as the
    program `sub` and asked about with "run: ctx run -- sub grep ...",
    which would run a program named sub. env's -C, -u (and -a), in every
    spelling, take their value with them: the program is grep, which the
    words in front can move to another file, so the line is captured whole
    as typed, and under steering = "deny" the remediation names env too.
    The line the hook names runs and reads sub/big.log."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    (tmp_path / "sub" / "big.log").write_text("worker in sub\n", encoding="utf-8")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert _runs(d, command) == _captured(command), d
    assert "unknown output bound" not in json.dumps(d), d
    _steering(tmp_path, "deny")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert d["decision"] == "deny", d
    assert f"Run it as: ctx run -- {command}\n" in d["reason"], d
    if "sub grep -n" in command:  # what the line reads, as typed: sub/big.log
        assert _sh(command, tmp_path) == (0, "1:worker in sub\n")


@pytest.mark.parametrize("command", [
    "FOO=1 env -C sub cat big.log", "FOO=1 BAR='a b' env -C sub grep -n worker big.log",
    "LC_ALL=C env -u X -C sub cat big.log",
])
def test_a_deny_line_that_keeps_env_puts_an_assignment_behind_env(tmp_path, command):
    """`ctx run --` runs its words with no shell, so the remediation
    `ctx run -- FOO=1 env -C sub cat big.log` failed with "command not
    found: FOO=1" (rc 127). The assignments go behind an env that makes
    them, and the named line runs and reads sub/big.log."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    (tmp_path / "sub" / "big.log").write_text("worker in sub\n", encoding="utf-8")
    _steering(tmp_path, "deny")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert d["decision"] == "deny", d
    named = f"ctx run -- env {shlex.join(shlex.split(command))}"
    assert f"Run it as: {named}\n" in d["reason"], d
    ran = subprocess.run([sys.executable, "-m", "ctx", *shlex.split(named)[1:]], cwd=tmp_path,
                         capture_output=True, text=True, timeout=60, check=False,
                         env={**os.environ, "PYTHONPATH": str(SRC),
                              "CTX_STATE_HOME": str(tmp_path / "state")})
    assert ran.returncode == 0 and "worker in sub" in ran.stdout, (ran.stdout, ran.stderr)


@pytest.mark.parametrize("command,named", [
    ("sudo -n cat big.log", "sudo -n cat big.log"),
    ("sudo -u root cat big.log", "sudo -u root cat big.log"),
    ("sudo --user root grep -n worker big.log", "sudo --user root grep -n worker big.log"),
    ("doas -n cat big.log", "doas -n cat big.log"),
    ("sudo -n env -C sub cat big.log", "sudo -n env -C sub cat big.log"),
    ("time -p cat big.log", "cat big.log"),
    ("time -f %e grep -n worker big.log", "grep -n worker big.log"),
])
def test_wrapper_options_are_not_read_as_the_program(tmp_path, command, named):
    """sudo, doas and time options were read as the program: `sudo -n
    cat big.log` was asked about as "unknown output bound for '-n'" with the
    advice `ctx run -- -n cat big.log`, which fails with "command not found:
    -n". The program is cat now, captured as cat is. A sudo or doas option
    can change what the program reads (`-D DIR`, `-R DIR`, `-i`), so the
    advice keeps them, as it keeps env's; time's options do not, and the
    advice is the program alone, which runs."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert "unknown output bound" not in json.dumps(d), d
    if command.startswith("time -f"):  # the cap goes in after the word grep
        assert _runs(d, command) == "time -f %e grep -m 25 -n worker big.log", d
    else:
        assert _runs(d, command) == _captured(command), d
    _steering(tmp_path, "deny")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert d["decision"] == "deny" and f"Run it as: ctx run -- {named}\n" in d["reason"], d
    if not named.startswith(("sudo", "doas")):
        ran = subprocess.run([sys.executable, "-m", "ctx", "run", "--", *shlex.split(named)],
                             cwd=tmp_path, capture_output=True, text=True, timeout=60,
                             check=False, env={**os.environ, "PYTHONPATH": str(SRC),
                                               "CTX_STATE_HOME": str(tmp_path / "state")})
        assert ran.returncode == 0, (ran.stdout, ran.stderr)


#: Lines whose wrapper options choose what runs, or leave no program: a root
#: shell, a login shell from the target user's home, a password helper,
#: a program found inside a chroot or in BSD env's ALTPATH.
PROGRAM_PICKED = (
    "sudo -s", "sudo -i", "sudo -n -s", "sudo -u root -s", "sudo -u root -i", "doas -s",
    "sudo -n", "doas -n", "time -p", "sudo -n env", "time -p env",
    "sudo -i head -n 3 .bash_history", "sudo --login head -n 3 a.txt",
    "sudo -iu root head -n 3 a.txt",
    "SUDO_ASKPASS=./x sudo -A -k head -n 3 a.txt", "sudo --askpass head -n 3 a.txt",
    "sudo -A ls", "sudo -R ./jail ls", "sudo --chroot ./jail ls",
    "sudo -R ./jail head -n 3 a.txt", "env -P ./bin head -n 3 a.txt",
    "env -P./bin head -n 3 a.txt",
)


PROGRAM_PICKED_NO_INPUT = ("time -p", "time -p env", "env -P ./bin head -n 3 a.txt",
                           "env -P./bin head -n 3 a.txt")


@pytest.mark.parametrize("command", PROGRAM_PICKED)
def test_a_wrapper_option_that_picks_the_program_is_asked_about(tmp_path, command):
    """An earlier version of this change read sudo, doas and time options
    through to the program, including the ones that pick it: `sudo -s` and
    `doas -s` were left with no program and allowed with no question on
    Antigravity (both payload shapes) and dsh, and so were `sudo -i head -n 3
    .bash_history` (root's history, read from root's home), `SUDO_ASKPASS=./x
    sudo -A ...` (sudo runs ./x for the password), `sudo -R ./jail ls` (the ls
    inside ./jail, as root) and BSD `env -P ./bin head ...` (./bin/head). A
    still earlier version took each for an unknown program and asked about it;
    it is again, with the advice to run the line as typed."""
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert d["decision"] == "force_ask", (command, d)
    assert "rewrite" not in d, d
    new = _agy_new(command, tmp_path)
    assert new["decision"] == "force_ask", (command, new)
    if command in PROGRAM_PICKED_NO_INPUT:
        # Nothing here asks for a password: an approval runs this very line, captured.
        assert shlex.split(new["overwrite"]["CommandLine"]) == [
            "ctx", "run", "--bg-after", "240", "--passthrough", "--shell", "--", command]
    else:
        assert "overwrite" not in new, (command, new)
    blocked = _dsh(command, tmp_path)
    assert blocked["action"] == "ask", (command, blocked)


@pytest.mark.parametrize("command", [
    "env -S 'cat big.log'", "env -S'cat big.log'", "env --split-string='cat big.log'",
    "env --sp 'cat big.log'", "env -iS 'cat big.log'",
])
def test_env_split_string_is_judged_as_env(tmp_path, command):
    """With -S, env splits the string into the program and its
    first arguments, so no word names the program. `env -S'cat big.log'`
    was unwrapped to nothing and allowed as a bare `env`; `env -S 'cat
    big.log'` was asked about as the program `cat big.log`, with a line
    that ran nothing. Now the program is env, asked about as an unknown
    one, with a remediation that runs the same line."""
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert d["decision"] == "force_ask", d
    assert "unknown output bound for 'env'" in d["reason"], d
    assert d["reason"].endswith(f"run: ctx run -- {shlex.join(shlex.split(command))}"), d


def _hosts(command: str, ws: Path, monkeypatch, hosts=None) -> dict:
    """``{host: (kind, reason, runs)}`` for ``command`` decided in process, as
    ``ctx hook <flavor> pre-tool-use`` decides it: kind is allow, ask, deny
    or none (no decision: the host decides), runs the line the host runs
    when it is allowed (an overwrite or updatedInput, else as typed)."""
    from ctx.hook import dispatch_hook

    home = ws.parent / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CTX_STATE_HOME", str(ws.parent / "state"))
    out = {}
    for host in hosts or ("agy", "agy-legacy", "dsh", "claude-code", "codex"):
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


#: GNU time's report written to a file: `-o FILE`, `--output[=]FILE` and its
#: abbreviations, `-a` (append) in a cluster; with whether FILE is a secret.
TIME_WRITES = [
    ("/usr/bin/time -o .env true", True), ("time --output .env true", True),
    ("time --o .env true", True), ("time -ao .env true", True),
    ("time -f %e -o .env true", True), ("time -o ~/.ssh/authorized_keys true", True),
    ("time --output=.env true", False), ("time -o src/main.py head -n 3 a.txt", False),
    ("command time -o x true", False), ("time -o ../outw.txt true", False),
]


@pytest.mark.parametrize("command,secret", TIME_WRITES)
def test_a_time_that_writes_a_file_is_judged_as_written(tmp_path, monkeypatch, command, secret):
    """GNU time's `-o FILE` overwrites FILE with its report (`-a` appends). An
    earlier version of this change read those options through to the program,
    so `/usr/bin/time -o .env true` was the program true and approved on every
    host: Antigravity (both payload shapes) and dsh allowed it, Claude Code and
    Codex had no decision. A still earlier version asked about each, as a
    secret path where the file is one. They are again: the program stays time,
    a secret among its words is asked about (denied on Codex), and anything
    else is an unknown program, asked about on Antigravity and dsh and left to
    Claude Code and Codex."""
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / ".env").write_text("TOKEN=x\n", encoding="utf-8")
    (ws / "a.txt").write_text("a\n", encoding="utf-8")
    (ws / "src" / "main.py").write_text("x = 1\n", encoding="utf-8")
    got = _hosts(command, ws, monkeypatch)
    if secret:
        want = {"agy": "ask", "agy-legacy": "ask", "dsh": "ask", "claude-code": "ask",
                "codex": "deny"}
        for host, (kind, reason, _ran) in got.items():
            assert (kind, "secret-bearing path" in reason) == (want[host], True), (host, got)
    else:
        for host in ("agy", "agy-legacy", "dsh"):
            kind, reason, _ran = got[host]
            assert kind == "ask" and "unknown output bound for 'time'" in reason, (host, got)
        assert got["claude-code"][0] == got["codex"][0] == "none", got


#: A huge one-line f.js in sub/, a small one at the root.
CD_FORMS = [
    "command cd sub && grep -m 1 foo f.js", "builtin cd sub; grep -m 1 foo f.js",
    "FOO=1 cd sub && grep -m 1 foo f.js", "X=1 Y=2 cd sub; grep -m 1 foo f.js",
    "CDPATH= cd sub && grep -m 1 foo f.js", "command cd sub && grep -m 25 foo f.js",
    "command -p cd sub && grep -m 1 foo f.js", "command -- cd sub; grep -m 1 foo f.js",
    "! cd sub; grep -m 1 foo f.js", "time cd sub; grep -m 1 foo f.js",
    "cd sub && bash -c 'grep -m 1 foo f.js'", "cd sub && sh -c 'grep -m 1 foo f.js'",
    "FOO=1 cd sub && bash -c 'grep -m 1 foo f.js'",
    "env -C sub bash -c 'grep -m 1 foo f.js'", "env --chdir=sub sh -c 'grep -m 1 foo f.js'",
    "nice env -C sub bash -c 'grep -m 1 foo f.js'",
]
#: The other way round: a huge f.js at the root, a small one in sub/ (and a
#: huge one in cdp/sub/): a cd the hook followed, that may not run or may
#: land elsewhere.
CD_MAYBE_FORMS = [
    "false && cd sub; grep -m 1 foo f.js", "true || cd sub; grep -m 1 foo f.js",
    "if false; then cd sub; fi; grep -m 1 foo f.js", "f() { cd sub; }; grep -m 1 foo f.js",
    "while false; do cd sub; done; grep -m 1 foo f.js", "test -f nope && cd sub\ngrep -m 1 foo f.js",
    "cd . || cd sub; grep -m 1 foo f.js", "cd . && true || cd sub; grep -m 1 foo f.js",
    "CDPATH=cdp; cd sub && grep -m 1 foo f.js", "export CDPATH=cdp; cd sub && grep -m 1 foo f.js",
    "typeset CDPATH=cdp; cd sub && grep -m 1 foo f.js",
    "CDPATH=cdp cd sub && grep -m 1 foo f.js", "CDPATH=cdp; cd sub && bash -c 'grep -m 1 foo f.js'",
    "CDPATH=cdp bash -c 'cd sub && grep -m 1 foo f.js'",
]


def _cd_world(tmp_path: Path, huge_at_root: bool) -> Path:
    ws = tmp_path / "ws"
    (ws / "sub").mkdir(parents=True)
    (ws / "cdp" / "sub").mkdir(parents=True)
    small, huge = "small foo\n", BUNDLE.replace("function foo", "function foo")
    (ws / "f.js").write_text(huge if huge_at_root else small, encoding="utf-8")
    (ws / "sub" / "f.js").write_text(small if huge_at_root else huge, encoding="utf-8")
    (ws / "cdp" / "sub" / "f.js").write_text(huge, encoding="utf-8")
    return ws


def _named_line(reason: str) -> str | None:
    """The line a refusal names to run instead (agy before 1.5.4, dsh)."""
    if "Retry with: " in reason:
        return json.loads(reason.rsplit("Retry with: ", 1)[1])["command"]
    if "Re-run it as: " in reason:
        return reason.rsplit("Re-run it as: ", 1)[1]
    return None


def _bash(command: str, cwd: Path, **env: str) -> bytes:
    return subprocess.run(["bash", "-c", command], cwd=cwd, capture_output=True, timeout=60,
                          env={**os.environ, **env}, check=False).stdout


@pytest.mark.parametrize("command,huge_at_root",
                         [(c, False) for c in CD_FORMS] + [(c, True) for c in CD_MAYBE_FORMS])
def test_a_grep_after_a_cd_the_hook_did_not_follow_is_captured(tmp_path, monkeypatch, command,
                                                                huge_at_root):
    """Introduced by an earlier version of this change. The grep byte bound
    measured the file where a literal `cd` or `pushd` first in its part moved
    the shell, and nowhere else: `command cd sub && grep -m 1 foo f.js`, `FOO=1
    cd sub && ...`, `CDPATH= cd sub && ...`, `cd sub && bash -c 'grep ...'` and
    `env -C sub bash -c 'grep ...'` were taken for no cd at all, and a cd that
    may not run (`false && cd sub; grep ...`, a function or `if` body), `popd`,
    or a CDPATH that sends `cd sub` elsewhere was taken as run, so the hook
    measured the small f.js while grep printed the 2 MB one. Each ran as typed
    on Antigravity (both payload shapes) and dsh; a still earlier version
    captured them. A cd behind `NAME=VALUE`, `command` or `builtin` is followed
    now; one the hook cannot follow, or cannot tell ran or where it landed,
    leaves the directory unproven: no host runs the line as typed, and where
    the hook captures it, the capture runs the line as typed."""
    ws = _cd_world(tmp_path, huge_at_root)
    assert len(_bash(command, ws)) > 2_000_000, command
    got = _hosts(command, ws, monkeypatch, hosts=("agy", "agy-legacy", "dsh"))
    for host, (kind, reason, runs) in got.items():
        assert runs != command, (host, got)
        if kind == "allow":
            assert runs == _captured(command), (host, got)
        elif kind == "deny":
            assert _named_line(reason) == _captured(command), (host, got)


#: A cd the hook follows, with a grep after it; a huge f.js at the root, a
#: small one in sub/.
CD_FOLLOWED_FORMS = [
    "command cd sub && grep -m 1 foo f.js", "FOO=1 cd sub && grep -m 1 foo f.js",
    "X=1 Y=2 cd sub; grep -m 1 foo f.js", "cd sub || true; grep -m 1 foo f.js",
    "cd sub && false || grep -m 1 foo f.js", "cd sub && command grep -m 1 foo f.js",
    "cd sub; bash -c 'grep -m 1 foo f.js'", "cd -- sub && grep -m 1 foo f.js",
]


@pytest.mark.parametrize("command", CD_FOLLOWED_FORMS)
def test_a_grep_after_a_cd_the_hook_follows_is_captured_whole(tmp_path, monkeypatch, command):
    """Guard. A cd at the head of its list, also behind `NAME=VALUE` or
    `command`, is followed, but the grep byte bound now applies only to a grep
    that is the whole line: each of these ran as typed in an earlier version of
    this change and is captured whole now on Antigravity and dsh (a deliberate
    change). The same line with a one-line count in place of `-m 1` still runs
    as typed: its file is vouched for in sub/, where the hook followed the
    cd."""
    ws = _cd_world(tmp_path, huge_at_root=True)
    assert len(_bash(command, ws)) < 100, command
    got = _hosts(command, ws, monkeypatch, hosts=("agy", "agy-legacy", "dsh"))
    assert {host: kind for host, (kind, _r, _ran) in got.items()} == {
        "agy": "allow", "agy-legacy": "deny", "dsh": "deny"}, got
    _assert_captured_or_asked(command, ws, monkeypatch)
    count = command.replace("grep -m 1", "grep -c")
    for host, (kind, _reason, runs) in _hosts(count, ws, monkeypatch,
                                              hosts=("agy", "agy-legacy", "dsh")).items():
        assert (kind, runs) == ("allow", count), host


@pytest.mark.parametrize("command", [
    "pushd sub; popd; head -n 3 a.txt", "pushd sub; pushd; head -n 3 a.txt",
    "pushd sub && head -n 3 a.txt", "cd sub && popd; head -n 3 a.txt",
    "pushd -- sub; head -n 3 a.txt", "cd sub; cd ..; cd -; head -n 3 a.txt",
])
def test_pushd_popd_and_cd_back_lose_the_directory(tmp_path, monkeypatch, command):
    """An earlier version of this change kept the directory stack the command
    builds and followed `popd`, `pushd` and `cd -` through it. A `popd` past
    what the command pushed, or a rotation, lands where the hook cannot know,
    and keeping the stack right took special cases. The simpler rule: after
    `pushd`, `popd` or `cd -` the directory is lost until a cd to an absolute
    directory, and a relative read is asked about as outside on every host
    (refused on Codex). `pushd sub; popd; head -n 3 a.txt` was judged at the
    root and ran in that version (a deliberate change)."""
    ws = _cd_world(tmp_path, huge_at_root=True)
    (ws / "a.txt").write_text("a\n", encoding="utf-8")
    (ws / "sub" / "a.txt").write_text("a\n", encoding="utf-8")
    for host, (kind, reason, _runs) in _hosts(command, ws, monkeypatch).items():
        want = "deny" if host == "codex" else "ask"
        assert kind == want and "resolves outside" in reason, (host, kind, reason)


@pytest.mark.parametrize("command", ["time cd sub; grep -m 1 foo f.js",
                                     "time -p cd sub; grep -m 1 foo f.js"])
def test_a_cd_behind_time_leaves_the_directory_unproven(tmp_path, monkeypatch, command):
    """bash's `time` keyword runs `time cd sub` in the shell, which
    moves; under sh `time` is a program (or missing, as on this machine)
    and the shell stays where it was, so `time cd sub; grep -m 1 foo f.js`
    greps the 2 MB f.js beside the shell while the hook measured sub's
    small one and let the line run as typed on Antigravity and dsh. Such a
    cd leaves the directory unproven now."""
    ws = _cd_world(tmp_path, huge_at_root=True)
    moved = subprocess.run(["sh", "-c", "time cd sub; pwd"], cwd=ws, capture_output=True,
                           timeout=60, check=False).stdout.decode().strip()
    if moved == str(ws):
        out = subprocess.run(["sh", "-c", command], cwd=ws, capture_output=True, timeout=60,
                             check=False).stdout
        assert len(out) > 2_000_000, command
    for host, (kind, reason, runs) in _hosts(command, ws, monkeypatch,
                                             hosts=("agy", "agy-legacy", "dsh")).items():
        assert runs != command, (host, kind, reason)


def test_an_inherited_cdpath_leaves_the_directory_unproven(tmp_path, monkeypatch):
    """A CDPATH the shell inherits sends `cd sub` to its first directory
    that holds sub: with CDPATH=cdp, `cd sub && grep -m 1 foo f.js` reads
    cdp/sub/f.js. Where it is set, such a cd loses the directory; `cd
    ./sub` (which no CDPATH redirects) is followed as before: a one-line
    count and a read after it run as typed."""
    ws = _cd_world(tmp_path, huge_at_root=True)
    monkeypatch.setenv("CDPATH", "cdp")
    command = "cd sub && grep -m 1 foo f.js"
    assert len(_bash(command, ws, CDPATH="cdp")) > 2_000_000
    for host, (kind, _reason, runs) in _hosts(command, ws, monkeypatch,
                                              hosts=("agy", "agy-legacy", "dsh")).items():
        assert runs != command, host
    for command in ("cd ./sub && grep -c foo f.js", "cd ./sub && head -n 3 f.js"):
        assert len(_bash(command, ws, CDPATH="cdp")) < 100
        for host, (kind, _reason, runs) in _hosts(command, ws, monkeypatch,
                                                  hosts=("agy", "agy-legacy", "dsh")).items():
            assert (kind, runs) == ("allow", command), host
    # A grep with its own cap after the cd is captured whole (it ran as typed
    # in an earlier version of this change): the byte bound applies only to a
    # whole line.
    _assert_captured_or_asked("cd ./sub && grep -m 1 foo f.js", ws, monkeypatch)


#: A cd that ends a pipeline: bash runs it in a subshell, zsh (and bash
#: with lastpipe) in the shell. A huge f.js in sub/, a small one at the root.
CD_PIPE_TAIL_FORMS = [
    "true | cd sub; grep -m 1 foo f.js", "echo | cd sub && grep -m 1 foo f.js",
    "true | cd sub; grep -m 25 foo f.js", "true |& cd sub; grep -m 1 foo f.js",
    "bash -c 'true | cd sub; grep -m 1 foo f.js'",
    "zsh -c 'true | cd sub; grep -m 1 foo f.js'",
]


def _assert_captured_or_asked(command: str, ws: Path, monkeypatch) -> None:
    got = _hosts(command, ws, monkeypatch, hosts=("agy", "agy-legacy", "dsh"))
    for host, (kind, reason, runs) in got.items():
        assert runs != command, (host, got)
        if kind == "allow":
            assert runs == _captured(command), (host, got)
        elif kind == "deny":
            assert _named_line(reason) == _captured(command), (host, got)


@pytest.mark.parametrize("command", CD_PIPE_TAIL_FORMS)
def test_a_grep_after_a_cd_that_ends_a_pipeline_is_captured(tmp_path, monkeypatch, command):
    """Introduced by an earlier version of this change. A cd in a pipeline was
    taken to run in a subshell and change nothing. Last in its pipeline it runs
    in the shell under zsh, and under bash with lastpipe: `env
    BASHOPTS=lastpipe bash -c 'true | cd sub; grep -m 1 foo f.js'` printed the
    2 MB line while the hook measured the small f.js beside the shell and let
    the line run as typed on Antigravity (both payload shapes) and dsh. Such a
    cd leaves the shell in either directory, and grep's bound is not proven in
    two: the line is captured whole (asked about where a part is)."""
    ws = _cd_world(tmp_path, huge_at_root=False)
    if not command.startswith("zsh"):
        lastpipe = command if command.startswith("bash") else f"bash -c {shlex.quote(command)}"
        assert len(_bash(lastpipe, ws, BASHOPTS="lastpipe")) > 2_000_000, command
    _assert_captured_or_asked(command, ws, monkeypatch)


#: A cd that may fail where the line goes on (`;`): bash 5 on Linux
#: rejects `-@`, dash rejects `-e`. A huge f.js at the root, a small one in sub/.
CD_MAY_FAIL_FORMS = [
    ("cd -@ sub; grep -m 1 foo f.js", "bash"), ("cd -@ sub; grep -m 25 foo f.js", "bash"),
    ("cd -e sub; grep -m 1 foo f.js", "sh"), ("cd -q sub; grep -m 1 foo f.js", "bash"),
    ("cd sub <missing.txt; grep -m 1 foo f.js", "bash"),
]


@pytest.mark.parametrize("command,shell", CD_MAY_FAIL_FORMS)
def test_a_grep_after_a_cd_that_may_fail_is_captured(tmp_path, monkeypatch, command, shell):
    """Introduced by an earlier version of this change. `cd -@ sub; grep -m 1
    foo f.js` was followed into sub/, where the hook measured a small f.js;
    bash 5 says `cd: -@: invalid option`, stays, and greps the 2 MB f.js beside
    the shell, as typed on Antigravity (both payload shapes) and dsh. A cd the
    hook cannot show succeeds (an option bash, zsh or dash rejects, a
    redirection that may fail, a directory that is not there) leaves the parts
    after its `&&` list in either directory: the line is captured."""
    ws = _cd_world(tmp_path, huge_at_root=True)
    ran = subprocess.run([shell, "-c", command], cwd=ws, capture_output=True, timeout=60,
                         check=False).stdout
    if command.startswith("cd -e") and len(ran) < 100:
        pytest.skip("this sh takes cd -e")
    assert len(ran) > 2_000_000, command
    _assert_captured_or_asked(command, ws, monkeypatch)


@pytest.mark.parametrize("command,outcome", [
    ("test -d sub && cd sub && grep -m 1 foo f.js", "captured"),
    ("cd sub && cd .. && cd sub && grep -m 1 foo f.js", "captured"),
    ("true | cd ..; cd ABS; grep -m 1 foo f.js", "captured"),
    ("cd -@ sub && grep -m 1 foo f.js", "outside"),
    ("cd sub; cd ..; cd -; grep -m 1 foo f.js", "outside"),
    ("true | cd ..; cd sub && grep -m 1 foo f.js", "outside"),
])
def test_a_grep_with_its_own_cap_after_a_cd_is_captured_or_asked(tmp_path, monkeypatch,
                                                                  command, outcome):
    """Each of these ran as typed in an earlier version of this change over a
    small f.js in sub/ (a huge one at the root). The byte bound applies only to
    a grep that is the whole line now, so where the hook follows every cd the
    line is captured whole; a cd with an option, `cd -`, or a cd after a piped
    one loses the directory, and grep's relative file is asked about as outside
    on every host (refused on Codex). A cd to an absolute directory finds it
    again. A deliberate change."""
    ws = _cd_world(tmp_path, huge_at_root=True)
    command = command.replace("ABS", shlex.quote(str(ws / "sub")))
    _assert_captured_or_asked(command, ws, monkeypatch)
    got = _hosts(command, ws, monkeypatch)
    for host, (kind, reason, _runs) in got.items():
        if outcome == "outside":
            want = "deny" if host == "codex" else "ask"
            assert kind == want and "resolves outside" in reason, (host, got)
        else:
            assert "resolves outside" not in reason, (host, got)


#: One-line greps after a cd the hook follows: they print one line.
ONE_LINE_AFTER_FOLLOWED_CD = [
    "test -d sub && cd sub && grep -c foo f.js", "cd sub && cd .. && grep -c foo f.js",
    "make && cd sub && grep -l foo f.js",
]
#: One-line greps after a cd that may not run or may land elsewhere.
ONE_LINE_AFTER_LOST_CD = [
    "true && cd sub; grep -l foo f.js", "if true; then cd sub; fi; grep -q foo f.js",
    "true | cd sub; grep -c foo f.js", "cd -@ sub; grep -c foo f.js",
]


def _one_line_world(tmp_path: Path, steering: str) -> Path:
    ws = _cd_world(tmp_path, huge_at_root=True)
    (ws / "ctx.toml").write_text(
        f'version = 1\n[guard]\nsteering = "{steering}"\nallow_commands = ["make"]\n',
        encoding="utf-8")
    return ws


@pytest.mark.parametrize("steering", ["auto", "deny", "rewrite"])
@pytest.mark.parametrize("command", ONE_LINE_AFTER_FOLLOWED_CD)
def test_a_one_line_grep_after_a_cd_the_hook_follows_runs_as_typed(tmp_path, monkeypatch,
                                                                    command, steering):
    """A grep that prints one line (-c, -l, -q) over one regular file runs as
    typed in every steering mode (A-HOOK-8). An earlier version of this change
    stopped vouching for its file after any cd it was not sure of, so `test -d
    sub && cd sub && grep -c foo f.js` was captured on Antigravity and refused
    with a retry on legacy Antigravity and dsh under auto, asked about under
    deny, and rewritten on Claude Code under rewrite. Its file is vouched for
    where the hook follows the shell, and the line runs as typed on every host.
    (`make` stands for a program the hook does not know: allowed here by a
    rule.)"""
    ws = _one_line_world(tmp_path, steering)
    for host, (kind, _reason, runs) in _hosts(command, ws, monkeypatch).items():
        want = "none" if host in ("claude-code", "codex") else "allow"
        assert (kind, runs) == (want, command), (host, kind, _reason)


@pytest.mark.parametrize("steering", ["auto", "deny", "rewrite"])
@pytest.mark.parametrize("command", ONE_LINE_AFTER_LOST_CD)
def test_a_one_line_grep_after_a_cd_that_may_not_run_is_asked_about(tmp_path, monkeypatch,
                                                                    command, steering):
    """An earlier version of this change vouched for the file in every
    directory the shell might be in after a cd that may not run (`true && cd
    sub; ...`, an `if` body, a cd that ends a pipeline, a cd with an option),
    and the line ran as typed. Under the flat-list rule such a cd loses the
    directory: the grep's relative file is asked about as outside on every host
    in every steering mode (refused on Codex). A deliberate change."""
    ws = _one_line_world(tmp_path, steering)
    for host, (kind, reason, _runs) in _hosts(command, ws, monkeypatch).items():
        want = "deny" if host == "codex" else "ask"
        assert kind == want and "resolves outside" in reason, (host, kind, reason)


def test_a_one_line_grep_is_not_vouched_where_another_directory_holds_a_fifo(tmp_path,
                                                                            monkeypatch):
    """Guard. A one-line grep reads its file to the end: where the shell may be
    in a directory whose f.js is a FIFO, the line may never end, and it is not
    vouched for (captured, or refused with the capture named). An earlier
    version of this change vouched for sub/f.js alone."""
    ws = _cd_world(tmp_path, huge_at_root=True)
    (ws / "f.js").unlink()
    os.mkfifo(ws / "f.js")
    command = "true && cd sub; grep -c foo f.js"
    _assert_captured_or_asked(command, ws, monkeypatch)


#: 100 groups of 15 filler lines and a match, each line 36 bytes: -B14
#: prints 25 groups of 15 lines (13,500 bytes) and 24 separator lines.
SPREAD = "".join(("y" * 35 + "\n") * 15 + "MATCH" + "z" * 30 + "\n" for _ in range(100))


def test_the_group_separator_is_counted_in_bytes(tmp_path):
    """Introduced by an earlier version of this change. The bound counted
    --group-separator in characters: a separator of 100 euro signs is 300
    bytes, and `grep -m 25 -B14 --group-separator=<it> MATCH s.log` printed
    20,724 bytes against a budget of 16,384 while the hook let it run as typed.
    It is counted in bytes now, and the line is captured whole. Guard: a
    separator of 100 ASCII letters fits, and the line runs."""
    (tmp_path / "s.log").write_text(SPREAD, encoding="utf-8")
    for sep, bounded in (("\u20ac" * 100, False), ("x" * 100, True)):
        command = f"grep -m 25 -B14 --group-separator={sep} MATCH s.log"
        printed = subprocess.run(["grep", "-m", "25", "-B14", f"--group-separator={sep}",
                                  "MATCH", "s.log"], cwd=tmp_path, capture_output=True,
                                 timeout=60, check=False).stdout
        assert (len(printed) <= 16384) is bounded, len(printed)
        d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
        assert (d == {"decision": "allow"}) is bounded, (sep[:3], d)
        if not bounded:
            assert _runs(d, command) == _captured(command), d


@pytest.mark.parametrize("command,advice", [
    ("time -p env -C sub cat big.log", "time -p ctx run -- env -C sub cat big.log"),
    ("time env -C sub cat big.log", "time ctx run -- env -C sub cat big.log"),
    ("time -- env -C sub cat big.log", "time -- ctx run -- env -C sub cat big.log"),
])
@pytest.mark.usefixtures("full_digest_layout")
def test_a_deny_line_keeps_the_time_keyword_in_front(tmp_path, monkeypatch, command, advice):
    """Pre-existing in an earlier version of this change. `time` first on a
    line is bash's keyword, and there may be no time program: the advice `ctx
    run -- time -p env -C sub cat big.log` failed with "ctx run: command not
    found: time" (a still earlier version named `ctx run -- -p ...`). The
    keyword and the options it takes stay in front of ctx run, and the advised
    line runs under bash: the report on stderr, the capture of sub/big.log on
    stdout."""
    ws = tmp_path / "ws"
    (ws / "sub").mkdir(parents=True)
    (ws / "sub" / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    (ws / "ctx.toml").write_text('version = 1\n[guard]\nsteering = "deny"\n', encoding="utf-8")
    for host, (kind, reason, _ran) in _hosts(command, ws, monkeypatch,
                                               hosts=("agy", "agy-legacy", "dsh",
                                                      "claude-code")).items():
        assert kind == "deny" and f"Run it as: {advice}\n" in reason, (host, reason)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "ctx"
    shim.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -m ctx \"$@\"\n",
                    encoding="utf-8")
    shim.chmod(0o755)
    ran = subprocess.run(["bash", "-c", advice], cwd=ws, capture_output=True, text=True,
                         timeout=60, check=False,
                         env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
                              "PYTHONPATH": str(SRC), "CTX_STATE_HOME": str(tmp_path / "state")})
    assert ran.returncode == 0, (ran.stdout, ran.stderr)
    assert "real" in ran.stderr, ran.stderr
    assert "[ctx run:" in ran.stdout and "command: env -C sub cat big.log" in ran.stdout, ran.stdout


@pytest.mark.parametrize("command,advice", [
    ("time -p FOO=1 env -C sub cat big.log", "time -p ctx run -- env FOO=1 env -C sub cat big.log"),
    ("! FOO=1 env -C sub cat big.log", "! ctx run -- env FOO=1 env -C sub cat big.log"),
    ("! time -p env -C sub cat big.log", "! time -p ctx run -- env -C sub cat big.log"),
    ("! cat sub/big.log", "! ctx run -- cat sub/big.log"),
])
def test_the_advised_line_keeps_bang_and_puts_assignments_behind_env(tmp_path, command,
                                                                       advice):
    """Pre-existing in earlier versions of this change. The advice for `time -p
    FOO=1 env -C sub cat big.log` was `ctx run -- time -p FOO=1 env ...` (and,
    once the time keyword was kept in front, `time -p ctx run -- FOO=1 env
    ...`), and for `! cat sub/big.log` it was `ctx run -- '!' cat sub/big.log`:
    ctx run runs its words with no shell, and each failed with "command not
    found". The shell's `!` and `time` stay in front, NAME=VALUE words go
    behind an env, and the advised line runs under bash and captures
    sub/big.log."""
    ws = tmp_path / "ws"
    (ws / "sub").mkdir(parents=True)
    (ws / "sub" / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    _steering(ws, "deny")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(ws)}, ws)
    named = [line.split(": ", 1)[1] for line in d["reason"].splitlines()
             if line.startswith("Run it as: ") or "If output may be large, run: " in line]
    named = [n.split("run: ", 1)[1] if "large, run: " in n else n for n in named]
    assert named == [advice], d
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "ctx"
    shim.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -m ctx \"$@\"\n",
                    encoding="utf-8")
    shim.chmod(0o755)
    ran = subprocess.run(["bash", "-c", advice], cwd=ws, capture_output=True, text=True,
                         timeout=60, check=False,
                         env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
                              "PYTHONPATH": str(SRC), "CTX_STATE_HOME": str(tmp_path / "state")})
    assert ran.returncode == (1 if advice.startswith("!") else 0), (ran.stdout, ran.stderr)
    assert "[ctx run:" in ran.stdout and "not found" not in ran.stdout + ran.stderr, ran


# ------------------------------------------------- text tools (M-K5.3)
def test_sed_range_read_runs_as_itself_under_capture(tmp_path):
    """`sed -n 'A,Bp' <file>` is captured whole, not swapped for `ctx get`.

    The `ctx get repo:<f> --lines A:B` rung was retired: `repo:` paths
    resolve from the workspace root rather than the shell's cwd, and a range
    past EOF became an error instead of sed's short output -- a different
    answer. The generic steer runs the operator's own sed, bounded.
    """
    (tmp_path / "notes.txt").write_text("a\nb\n", encoding="utf-8")
    d = _classify(
        "run_command",
        {"CommandLine": "sed -n 1,5p notes.txt", "Cwd": str(tmp_path)},
        tmp_path,
    )
    assert d["rewrite"]["updatedInput"]["CommandLine"] == (
        "ctx run --passthrough --shell -- 'sed -n 1,5p notes.txt'"
    )


def test_sed_outside_the_collapsible_range_shape_still_steers_to_ctx_run(tmp_path):
    """The generic steer must still cover every sed the rung declines.

    A script, an edit or a stdin read is not a range read, so it falls back to
    the canonical layer — the rung narrowing what reaches the steer must not
    narrow the steer itself.
    """
    (tmp_path / "notes.txt").write_text("a\nb\n", encoding="utf-8")
    d = _classify(
        "run_command",
        {"CommandLine": "sed -n /pat/p notes.txt", "Cwd": str(tmp_path)},
        tmp_path,
    )
    assert d["decision"] == "deny"  # canonical layer: unbounded output
    assert d["rewrite"]["updatedInput"]["CommandLine"].startswith("ctx run --passthrough --shell -- 'sed")


def test_sed_inplace_force_asks_with_preview_remediation(tmp_path):
    for cmd in (
        "sed -i s/a/b/ notes.txt",
        "sed -i.bak s/a/b/ notes.txt",
        "sed --in-place=.bak s/a/b/ notes.txt",
        "sed -ni s/a/b/p notes.txt",
    ):
        d = _classify("run_command", {"CommandLine": cmd, "Cwd": str(tmp_path)}, tmp_path)
        assert d["decision"] == "force_ask", cmd
        assert "ctx rewrite" in d["reason"], cmd
        assert "rewrite" not in d, cmd  # mutation is never silently rerouted


def test_awk_inplace_force_asks_readonly_steers(tmp_path):
    d = _classify(
        "run_command",
        {"CommandLine": "gawk -i inplace '{print}' notes.txt", "Cwd": str(tmp_path)},
        tmp_path,
    )
    assert d["decision"] == "force_ask" and "ctx rewrite" in d["reason"]
    # Read-only awk with a program text carries `{}` → the compound path:
    # force_ask, steered into a bounded shell capture (mutation-free).
    d2 = _classify(
        "run_command",
        {"CommandLine": "awk '{print $1}' notes.txt", "Cwd": str(tmp_path)},
        tmp_path,
    )
    assert d2["decision"] == "force_ask"
    assert d2["rewrite"]["updatedInput"]["CommandLine"].startswith("ctx run --passthrough --shell -- ")
    # Braceless read-only awk (-f progfile) takes the plain-argv rung.
    d3 = _classify(
        "run_command",
        {"CommandLine": "awk -f prog.awk notes.txt", "Cwd": str(tmp_path)},
        tmp_path,
    )
    assert d3["decision"] == "deny"
    assert d3["rewrite"]["updatedInput"]["CommandLine"].startswith("ctx run --passthrough --shell -- 'awk")


# ----------------------------------------------------------- read rewrites
def test_oversized_read_bounded_with_limit_under_auto(tmp_path):
    big = tmp_path / "big.txt"
    big.write_text("x" * 20000, encoding="utf-8")
    d = _classify("Read", {"file_path": str(big)}, tmp_path)
    assert d["decision"] == "deny"  # canonical layer
    updated = d["rewrite"]["updatedInput"]
    assert updated["file_path"] == str(big)  # original path field preserved
    assert updated["limit"] == 240  # max_inline_lines default
    assert "20000 bytes" in d["rewrite"]["reason"]
    assert "ctx get repo:" in d["rewrite"]["reason"]
    out = _invoke_hook(_payload({"file_path": str(big)}, tmp_path, tool_name="Read"))
    # A field rewrite (limit injection) has no command to name, so the deny
    # reason carries the canonical explanation and the retrieval address.
    assert out["decision"] == "deny"
    assert "ctx get repo:" in out["reason"]
    assert "updatedInput" not in out


def test_oversized_read_denied_under_steering_deny(tmp_path):
    _steering(tmp_path, "deny")
    big = tmp_path / "big.txt"
    big.write_text("x" * 20000, encoding="utf-8")
    d = _classify("Read", {"file_path": str(big)}, tmp_path)
    assert d["decision"] == "deny"
    assert "rewrite" not in d


def test_secret_path_read_stays_force_ask_never_rewritten(tmp_path):
    d = _classify("Read", {"file_path": str(tmp_path / ".env")}, tmp_path)
    assert d["decision"] == "force_ask"
    assert "rewrite" not in d
    out = _invoke_hook(
        _payload({"file_path": str(tmp_path / ".env")}, tmp_path, tool_name="Read")
    )
    assert out["decision"] == "force_ask"
    assert "updatedInput" not in out


# ------------------------------------------------------- deny contract
def test_steering_deny_reproduces_old_deny_json_exactly(tmp_path):
    _steering(tmp_path, "deny")
    out = _invoke_hook(
        _payload({"CommandLine": "pytest -q", "Cwd": str(tmp_path)}, tmp_path)
    )
    assert out == {
        "decision": "deny",
        "reason": (
            "CTX_CONTEXT_GUARD: this command may emit unbounded output.\n"
            "Run it as: ctx run -- pytest -q\n"
            "Then use ctx search/get/stats on the returned handle."
        ),
    }


def test_steering_deny_keeps_grep_deny(tmp_path):
    _steering(tmp_path, "deny")
    (tmp_path / "notes.txt").write_text("TODO\n", encoding="utf-8")
    d = _classify(
        "run_command",
        {"CommandLine": "grep TODO notes.txt", "Cwd": str(tmp_path)},
        tmp_path,
    )
    assert d["decision"] == "deny"
    assert "rewrite" not in d


def test_canonical_classify_keeps_deny_for_doctor(tmp_path):
    # ctx doctor's self-test asserts classify() → "deny" for pytest with no
    # steering config present; the rewrite rides along as an extra field.
    d = _classify("run_command", {"CommandLine": "pytest -q", "Cwd": str(tmp_path)}, tmp_path)
    assert d["decision"] == "deny"
    assert "rewrite" in d


# ------------------------------------- text readers, git listings, ls globs
def test_text_reader_is_steered_not_asked_on_antigravity(tmp_path):
    """`nl`/`seq`/`sort` alone used to be "unknown" and asked the human,
    which ends a headless Antigravity run with no answer."""
    for cmd in ("nl README.md", "seq 1 5000", "sort data.csv"):
        out = _invoke_hook(_payload({"CommandLine": cmd, "Cwd": str(tmp_path)}, tmp_path))
        assert out["decision"] == "deny", (cmd, out)  # legacy payload: deny naming the capture
        assert f"ctx run --passthrough --shell -- {shlex.quote(cmd)}" in out["reason"], out
    out = _invoke_hook(_payload({"CommandLine": "sort -o out.txt d", "Cwd": str(tmp_path)},
                                tmp_path))
    assert out["decision"] == "force_ask" and "unknown output bound" in out["reason"]


def test_git_listing_and_ls_glob_are_steered_on_antigravity(tmp_path):
    for cmd in ("git ls-files", "git ls-tree -r HEAD", "git rev-list HEAD",
                "git grep -n 'def '", "ls src/*/*"):
        out = _invoke_hook(_payload({"CommandLine": cmd, "Cwd": str(tmp_path)}, tmp_path))
        assert out["decision"] == "deny" and "ctx run --passthrough" in out["reason"], (cmd, out)
    for cmd in ("git rev-list --count HEAD", "git ls-tree HEAD", "ls -la"):
        out = _invoke_hook(_payload({"CommandLine": cmd, "Cwd": str(tmp_path)}, tmp_path))
        assert out == {"decision": "allow"}, (cmd, out)


def test_text_reader_and_listing_reach_claude_code_as_written(tmp_path):
    """Default steering on Claude Code: unchanged, as for every shell command;
    under steering = "rewrite" they are captured like cat."""
    for cmd in ("seq 1 5000", "git ls-files", "ls src/*/*"):
        out = _invoke_hook(_payload({"command": cmd, "Cwd": str(tmp_path)}, tmp_path, "Bash"),
                           flavor="claude-code")
        assert out == {}, (cmd, out)
    _steering(tmp_path, "rewrite")
    for cmd in ("seq 1 5000", "git ls-files", "ls src/*/*"):
        out = _invoke_hook(_payload({"command": cmd, "Cwd": str(tmp_path)}, tmp_path, "Bash"),
                           flavor="claude-code")
        assert out["hookSpecificOutput"]["updatedInput"]["command"] == (
            f"ctx run --passthrough --shell -- {shlex.quote(cmd)}"), (cmd, out)


# ------------------------------------------------------------ fail-open
def test_fail_open_on_garbage_stdin_still_allows():
    assert _invoke_hook("this is not json {{{") == {"decision": "allow"}
