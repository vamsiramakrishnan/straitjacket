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
    "grep worker big.log -c",         # grep reads options after the operands too
    "grep -e worker -c big.log",      # the pattern from -e: big.log is the one file
    "grep -m 5 -c worker big.log",    # the caller's own cap is the caller's answer
    "grep -l worker big.log", "grep --files-with-matches worker big.log",
    "grep -L worker big.log", "grep --files-without-match worker big.log",
    "grep -q worker big.log", "grep --quiet worker big.log", "grep --silent worker big.log",
])
def test_single_file_grep_bounded_by_its_options_runs_as_typed(tmp_path, command):
    """A count, a file name or only an exit status: at most one line for one
    file. `-m 25` used to be injected regardless, and in an Antigravity 1.5.5
    setup test `grep -c worker big.log` over 20,000 matching lines answered 25."""
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert d == {"decision": "allow"}, (command, d)


def test_count_grep_from_the_setup_report_prints_the_whole_count(tmp_path):
    """The exact call, run as the hook leaves it, prints grep's own answer,
    20000; through the hook process it comes back as a plain allow."""
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    command = "grep -c worker big.log"
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    runs = (d.get("rewrite") or {}).get("updatedInput", {}).get("CommandLine", command)
    ran = subprocess.run(["/bin/sh", "-c", runs], cwd=tmp_path, capture_output=True,
                         text=True, timeout=60)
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
    # -C takes a value: `-C3` is context 3, so this is a plain grep and capped
    ("grep -C3 worker big.log", "grep -m 25 -C3 worker big.log"),
    # -e takes a value: `-ec` is the pattern "c" over two files (worker and
    # big.log), not a count, and not one file: run whole, as typed
    ("grep -ec worker big.log", "ctx run --passthrough --shell -- 'grep -ec worker big.log'"),
    # an abbreviation grep itself rejects as ambiguous is not read as either
    ("grep --files-with worker big.log",
     "ctx run --passthrough --shell -- 'grep --files-with worker big.log'"),
    # several files: a count per file, captured as before
    ("grep -c worker big.log big.log",
     "ctx run --passthrough --shell -- 'grep -c worker big.log big.log'"),
])
def test_a_value_option_an_ambiguous_one_or_two_files_is_not_a_count(tmp_path, command, runs):
    (tmp_path / "big.log").write_text(WORKER_LOG, encoding="utf-8")
    d = _classify("run_command", {"CommandLine": command, "Cwd": str(tmp_path)}, tmp_path)
    assert d["decision"] == "deny", d  # the canonical layer, as for any grep
    assert d["rewrite"]["updatedInput"]["CommandLine"] == runs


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
