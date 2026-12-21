"""An ask about output size carries the capture that answers it (Antigravity).

Found by a Terminal-Bench run (2026-12-21): ``apt-get update && apt-get
install -y …`` and ``mkdir … && make`` were asked about, and once approved ran
raw: 38,000 to 44,000 characters each, the largest outputs of the run.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from ctx import hook

SRC = str(Path(hook.__file__).resolve().parents[1])


def _env():
    return {**os.environ, "PYTHONPATH": SRC}


@pytest.fixture
def ws(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CTX_JOB_WAIT_SLICE_S", raising=False)
    root = tmp_path / "ws"
    root.mkdir()
    return root


def emit(ws, command, flavor="antigravity", legacy=False, **args):
    payload = {"conversationId": "c", "cwd": str(ws), "workspacePaths": [str(ws)],
               "toolCall": {"name": "run_command", "id": "1", "args": {"CommandLine": command, **args}}}
    if not legacy:
        payload["hookEventName"] = "PreToolUse"
    out = subprocess.run([sys.executable, "-m", "ctx", "hook", flavor, "pre-tool-use"],
                         input=json.dumps(payload), capture_output=True, text=True, cwd=ws, check=True, env=_env())
    return json.loads(out.stdout)


@pytest.mark.parametrize("command", [
    "apt-get update && apt-get install -y gcc",
    "apt-get install -y gcc",
    "mkdir -p b && cd b && make",
    "diff -u a b",
    "./configure --prefix=/usr && make",
    "nohup python3 server.py > s.log 2>&1 &\nsleep 1\n./client",
])
def test_volume_ask_is_still_an_ask_and_carries_the_same_command(ws, command):
    got = emit(ws, command)
    assert got["decision"] == "force_ask"
    words = shlex.split(got["overwrite"]["CommandLine"])
    assert words[:3] == ["ctx", "run", "--bg-after"]
    assert words[-1] == command  # verbatim, one argument
    assert "If you approve" in got["reason"] and "as written" not in got["reason"]


@pytest.mark.parametrize("command", [
    "sudo apt-get install -y gcc",         # may ask for a password
    "apt-get install gcc",                 # asks before installing
    "gh auth login", "./tool login", "./tool --interactive", "vim a.txt",
    "mkdir -p b && psql db",
])
def test_a_command_that_may_want_input_runs_as_typed(ws, command):
    assert "overwrite" not in emit(ws, command)


@pytest.mark.parametrize("command", ["cat .env", "cat ../secret.log", "mkdir -p b && cat .env"])
def test_safety_asks_are_unchanged(ws, command):
    got = emit(ws, command)
    assert got["decision"] == "force_ask" and "overwrite" not in got


def test_users_deny_rule_still_denies(ws, monkeypatch):
    import ctx.agyperm as ap
    monkeypatch.setattr(ap, "rewrite_verdict", lambda o, r, home=None: ("deny", "your rule"))
    p = {"hookEventName": "PreToolUse", "tool_name": "run_command",
         "tool_input": {"CommandLine": "mkdir -p b && make"}}
    d = {"decision": "force_ask", "reason": "r", "_ask_capture": "ctx run -- x"}
    assert hook._to_antigravity_schema(d, p) == {"decision": "deny", "reason": "your rule"}
    assert hook._pre_decision_label(d, "antigravity", p) == "denied"


def test_label_records_the_asked_rewrite(ws):
    p = {"hookEventName": "PreToolUse", "tool_name": "run_command",
         "tool_input": {"CommandLine": "diff a b"}}
    d = {"decision": "force_ask", "reason": "r", "_ask_capture": "ctx run -- x"}
    assert hook._to_antigravity_schema(d, p)["decision"] == "force_ask"
    assert hook._pre_decision_label(d, "antigravity", p) == "rewritten_asked"


def test_old_host_no_slice_and_deny_steering_keep_the_plain_ask(ws, monkeypatch):
    assert "overwrite" not in emit(ws, "diff a b", legacy=True)
    monkeypatch.setenv("CTX_JOB_WAIT_SLICE_S", "0")  # ctx could not background it
    assert "overwrite" not in emit(ws, "diff a b")
    monkeypatch.delenv("CTX_JOB_WAIT_SLICE_S")
    (ws / "ctx.toml").write_text('[guard]\nsteering = "deny"\n')
    assert "overwrite" not in emit(ws, "diff a b")


def _pytest_shim(ws, code):
    shim = ws / "pytest"
    shim.write_text("#!/bin/sh\ni=0\nwhile [ $i -lt 420 ]; do\n"
                    "echo \"PASSED test/test_mod.py::TestCase::test_with_a_long_name_$i\"; i=$((i+1)); done\n"
                    f"exit {code}\n")
    shim.chmod(0o755)


@pytest.mark.parametrize("code,whole", [(0, False), (1, True)])
def test_rerunning_a_passing_suite_does_not_raise_the_inline_limit(ws, code, whole):
    """The densify latch doubled the limit for any re-run, so `pytest -rA`
    after an edit printed 26,000 characters of PASSED lines each time."""
    _pytest_shim(ws, code)
    run = [sys.executable, "-m", "ctx", "run", "--passthrough", "--shell", "--", "./pytest -rA"]
    sizes = []
    for _ in range(3):
        got = subprocess.run(run, capture_output=True, text=True, cwd=ws, env=_env())
        assert got.returncode == code
        sizes.append(len(got.stdout))
    assert (max(sizes) > 20_000) is whole, sizes
