"""Acceptance: the guard steers waits at one cache-aware wait (A-HOOK-7).

hook._wait_steer, docs/WAITING.md:

a. a long-runner the guard already captures (``ctx run --passthrough --shell
   -- <cmd>``) gets ``--bg-after P``;
b. Claude Code's Bash ``timeout`` (ms) is raised to ``(P + 30) * 1000`` when
   the call set none, and never lowered; with its own, P = min(slice,
   own_s - 15), and no window at all when that is under 5 s;
c. ctx's own waits: ``ctx job <id> --wait`` (and --match/--until/--stall/
   --done-only) gets a timeout above its bound and a --timeout over the
   slice lowered to it; a model-typed ``ctx run … -- <long-runner>`` gets
   ``--bg-after P`` and stays an ALLOW (A-HOOK-4);
d. ``sleep N; ctx job <id>`` and the second plain ``ctx job <id>`` in a row
   become ``ctx job <id> --wait``.

Hermetic: the hook runs in-process on JSON payloads (and once as the real
subprocess entry point); HOME is a fresh directory (conftest), so no user
Claude Code rules apply unless a test writes them.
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

SRC = Path(__file__).resolve().parent.parent / "src"
_CAPTURE = "ctx run --passthrough --shell -- "


@pytest.fixture(autouse=True)
def _isolated(state_home, monkeypatch):
    """A private state directory (ccperm's rule cache lives there) and no
    slice from the developer's environment."""
    monkeypatch.delenv("CTX_JOB_WAIT_SLICE_S", raising=False)


@pytest.fixture()
def ws(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    return root


def _toml(ws: Path, body: str) -> None:
    (ws / "ctx.toml").write_text("version = 1\n" + body, encoding="utf-8")


def _rewrite_steering(ws: Path, extra: str = "") -> None:
    """Claude Code rewrites a captured shell command only under opt-in
    rewrite steering (R3); the default (R2) leaves it as typed."""
    _toml(ws, '[guard]\nsteering = "rewrite"\n' + extra)


def _payload(ws: Path, command: str, *, flavor: str = "claude-code", session: str = "s1",
             **fields) -> dict:
    if flavor == "antigravity":
        return {"tool_name": "run_command", "hookEventName": "PreToolUse",
                "tool_input": {"CommandLine": command, "Cwd": str(ws), **fields},
                "workspacePaths": [str(ws)], "conversation_id": session}
    name = {"claude-code": "Bash", "codex": "shell"}.get(flavor, "Bash")
    return {"tool_name": name, "tool_input": {"command": command, **fields},
            "cwd": str(ws), "session_id": session}


def _run(ws: Path, command: str, *, flavor: str = "claude-code", payload: dict | None = None,
         **kw) -> dict:
    """One PreToolUse call; asserts the hook wrote exactly one JSON object."""
    raw = hook._run_pre_tool_use(flavor, json.dumps(payload or _payload(ws, command, flavor=flavor,
                                                                        **kw)))
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    assert len(lines) == 1, raw
    return json.loads(lines[0])


def _hso(out: dict) -> dict:
    return out.get("hookSpecificOutput", {})


def _updated(out: dict) -> dict:
    return _hso(out).get("updatedInput", {})


# ------------------------------------------------------------ a, b: long-runners
@pytest.mark.parametrize("command", [
    "pytest -q", "cargo test", "npm test", "make", "cd x && pytest",
    "python -m pytest -x", "FOO=1 time pytest tests", "go test ./...",
    "docker compose up", "npm --prefix console test", "uv run pytest",
])
def test_long_runners_background_after_the_slice_with_a_raised_timeout(ws, command):
    _rewrite_steering(ws)
    out = _run(ws, command)
    hso = _hso(out)
    assert "permissionDecision" not in hso  # R1: a rewrite never carries an approval
    assert hso["updatedInput"]["command"] == (
        "ctx run --bg-after 240 --passthrough --shell -- " + shlex.quote(command))
    assert hso["updatedInput"]["timeout"] == 270000


@pytest.mark.parametrize("command", ["ls", "git status", "cat README.md", "grep -n x a.txt",
                                     "echo hi", "sh -c 'pytest'"])
def test_short_commands_are_not_backgrounded(ws, command):
    _rewrite_steering(ws)
    (ws / "README.md").write_text("hi\n", encoding="utf-8")
    (ws / "a.txt").write_text("x\n", encoding="utf-8")
    updated = _updated(_run(ws, command))
    assert "--bg-after" not in updated.get("command", "")
    assert "timeout" not in updated


@pytest.mark.parametrize("own, patience", [
    (300000, 240), (60000, 45), (20999, 5), (21000, 6), (600000, 240),
])
def test_a_call_with_its_own_timeout_keeps_it_and_backgrounds_before_it(ws, own, patience):
    _rewrite_steering(ws)
    updated = _updated(_run(ws, "pytest -q", timeout=own))
    assert updated["timeout"] == own  # never lowered, never raised
    assert updated["command"] == f"ctx run --bg-after {patience} --passthrough --shell -- 'pytest -q'"


@pytest.mark.parametrize("own", [3000, 10000, 16000, 19999])
def test_a_call_timeout_too_short_for_a_window_is_not_backgrounded(ws, own):
    """A window of at least 5 s, 15 s under the call's own timeout, does not
    fit in 20 s: backgrounding would let the host stop the call first and
    leave a job whose handle was never printed. The call is captured as
    before, or left as typed."""
    _rewrite_steering(ws)
    updated = _updated(_run(ws, "pytest -q", timeout=own))
    assert updated == {"command": _CAPTURE + "'pytest -q'", "timeout": own}
    _toml(ws, "")
    assert _run(ws, "ctx run -- pytest -q", timeout=own) == {}


def test_an_invalid_own_timeout_counts_as_none(ws):
    _rewrite_steering(ws)
    for bad in ("soon", True, -5, 0):
        updated = _updated(_run(ws, "pytest -q", timeout=bad))
        assert updated["command"].startswith("ctx run --bg-after 240 ")
        assert updated["timeout"] == 270000


def test_run_in_background_calls_are_never_touched(ws):
    _rewrite_steering(ws)
    updated = _updated(_run(ws, "pytest -q", run_in_background=True))
    assert updated["command"] == _CAPTURE + "'pytest -q'"  # the old capture, as before
    assert "timeout" not in updated
    for command in ("ctx job abc123 --wait", "sleep 30; ctx job abc123", "ctx run -- pytest",
                    "ctx job abc123 --wait --timeout 900"):
        assert _run(ws, command, run_in_background=True) == {}, command


def test_other_hosts_get_the_command_and_no_timeout_field(ws, monkeypatch):
    out = _run(ws, "pytest -q", flavor="antigravity")
    assert out["decision"] == "allow"
    assert out["overwrite"] == {
        "CommandLine": "ctx run --bg-after 240 --passthrough --shell -- 'pytest -q'"}
    # A host that cannot rewrite run_command (agy before 1.5.4) names the
    # contained command in its deny, the new flag included.
    legacy = _payload(ws, "pytest -q", flavor="antigravity")
    del legacy["hookEventName"]
    out = _run(ws, "", flavor="antigravity", payload=legacy)
    assert out["decision"] == "deny"
    assert "Re-run it as: ctx run --bg-after 240 --passthrough --shell -- 'pytest -q'" in out["reason"]
    # The slice is not capped by Claude Code's maximum elsewhere.
    monkeypatch.setenv("CTX_JOB_WAIT_SLICE_S", "3540")
    out = _run(ws, "cargo build", flavor="antigravity")
    assert out["overwrite"] == {
        "CommandLine": "ctx run --bg-after 3540 --passthrough --shell -- 'cargo build'"}


def test_default_steering_on_claude_code_still_runs_a_shell_command_as_typed(ws):
    """R2 is unchanged: under steering = "auto" the long-runner is not
    rewritten on Claude Code (the output gate bounds it afterwards)."""
    assert _run(ws, "pytest -q") == {}


# ------------------------------------------------------------ c: ctx's own waits
@pytest.mark.parametrize("command", [
    "ctx job abc123 --wait", "ctx job job:abc123def456 --wait",
    "ctx job abc123 --match 'listening on'", "ctx job abc123 --stall 60",
    "ctx job abc123 --until 'the build finished'", "ctx job abc123 --done-only",
    "ctx job abc123 --wait --timeout 240", "ctx job abc123 --wait --tail 5",
])
def test_a_ctx_job_wait_gets_a_timeout_above_its_bound(ws, command):
    hso = _hso(_run(ws, command))
    assert hso["updatedInput"] == {"command": command, "timeout": 270000}
    assert "permissionDecision" not in hso
    assert "additionalContext" not in hso  # nothing changed but the field


def test_a_ctx_job_wait_timeout_over_the_slice_is_lowered_to_it(ws):
    hso = _hso(_run(ws, "ctx job abc123 --wait --timeout 900"))
    assert hso["updatedInput"] == {"command": "ctx job abc123 --wait --timeout 240",
                                   "timeout": 270000}
    assert "prompt cache" in hso["additionalContext"]
    hso = _hso(_run(ws, "ctx job abc123 --timeout=900 --wait"))
    assert hso["updatedInput"]["command"] == "ctx job abc123 --timeout=240 --wait"
    out = _run(ws, "ctx job abc123 --wait --timeout 900", flavor="antigravity")
    assert out["overwrite"] == {"CommandLine": "ctx job abc123 --wait --timeout 240"}


def test_the_host_timeout_is_never_lowered(ws):
    # A short --timeout needs no more than Claude Code's 120 s default.
    assert _run(ws, "ctx job abc123 --wait --timeout 60") == {}
    # The model's own longer timeout stands.
    assert _run(ws, "ctx job abc123 --wait", timeout=600000) == {}
    assert _run(ws, "ctx job abc123 --wait", timeout=300000) == {}
    # A shorter one is raised above the wait.
    assert _updated(_run(ws, "ctx job abc123 --wait", timeout=60000))["timeout"] == 270000


def test_ctx_run_of_a_long_runner_backgrounds_after_the_slice_and_stays_allowed(ws):
    hso = _hso(_run(ws, "ctx run -- pytest -q"))
    assert hso["updatedInput"] == {"command": "ctx run --bg-after 240 -- pytest -q",
                                   "timeout": 270000}
    assert "permissionDecision" not in hso  # no deny, no ask: the host judges ctx
    hso = _hso(_run(ws, "ctx run --shell -- 'cd web && npm test'"))
    assert hso["updatedInput"]["command"] == "ctx run --bg-after 240 --shell -- 'cd web && npm test'"
    out = _run(ws, "ctx run -- cargo test", flavor="antigravity")
    assert out == {"decision": "allow",
                   "overwrite": {"CommandLine": "ctx run --bg-after 240 -- cargo test"},
                   "reason": out["reason"]}
    # A-HOOK-4 at the canonical layer: still an allow, now carrying the input.
    policy = hook._load_guard_policy(str(ws))
    policy["_flavor"] = "claude-code"
    d = hook.classify(_payload(ws, "ctx run -- pytest -q"), policy)
    assert d["decision"] == "allow" and d["rewrite"]["updatedInput"]["timeout"] == 270000


@pytest.mark.parametrize("command", [
    "ctx run --bg -- pytest", "ctx run --json -- pytest", "ctx run --bg-after 30 -- pytest",
    "ctx run -- ls -la", "ctx run -- sh -c 'make test'", "ctx get run:abcdef012345",
    "ctx job abc123 --kill", "ctx job abc123 --announce", "ctx job abc123 --wai",
    "ctx run --bg-aft 900 -- pytest",
])
def test_ctx_calls_that_need_nothing_are_left_alone(ws, command, monkeypatch):
    out = _run(ws, command)
    assert "updatedInput" not in _hso(out)
    monkeypatch.setenv("CTX_JOB_WAIT_SLICE_S", "0")
    assert _run(ws, command) == out  # the same answer as with no steering at all


def test_a_typed_bg_after_within_the_slice_only_gets_the_host_timeout(ws):
    hso = _hso(_run(ws, "ctx run --bg-after 240 -- pytest"))
    assert hso["updatedInput"] == {"command": "ctx run --bg-after 240 -- pytest",
                                   "timeout": 270000}
    assert "additionalContext" not in hso
    assert _run(ws, "ctx run --bg-after 240 -- pytest", timeout=300000) == {}


def test_a_typed_bg_after_over_the_slice_is_lowered(ws):
    hso = _hso(_run(ws, "ctx run --bg-after 900 -- pytest"))
    assert hso["updatedInput"] == {"command": "ctx run --bg-after 240 -- pytest",
                                   "timeout": 270000}
    hso = _hso(_run(ws, "ctx run --bg-after=900 -- ls"))
    assert hso["updatedInput"]["command"] == "ctx run --bg-after=240 -- ls"
    # Within the slice but past the call's own timeout: lowered to fit it.
    hso = _hso(_run(ws, "ctx run --bg-after 200 -- pytest", timeout=60000))
    assert hso["updatedInput"] == {"command": "ctx run --bg-after 45 -- pytest", "timeout": 60000}


# ------------------------------------------------------------ d: poll loops
@pytest.mark.parametrize("command, job", [
    ("sleep 30; ctx job abc123", "abc123"),
    ("sleep 30 && ctx job abc123 --tail 5", "abc123"),
    ("sleep 1m ; ctx job job:abc123def456", "job:abc123def456"),
    ("sleep 0.5&&ctx job ABC123 --tail=20", "ABC123"),
    ("sleep 30; ctx job abc123 --wait", "abc123"),
])
def test_sleep_then_poll_becomes_one_wait(ws, command, job):
    hso = _hso(_run(ws, command))
    assert hso["updatedInput"] == {"command": f"ctx job {job} --wait", "timeout": 270000}
    assert "permissionDecision" not in hso
    assert f"ctx job {job} --wait" in hso["additionalContext"]
    out = _run(ws, command, flavor="antigravity")
    assert out["decision"] == "allow"
    assert out["overwrite"] == {"CommandLine": f"ctx job {job} --wait"}


@pytest.mark.parametrize("command", [
    "while true; do ctx job abc123; sleep 5; done", "watch -n 5 ctx job abc123",
    "sleep 30", "sleep 30; ls", "sleep 30; ctx job abc123 --kill",
    "sleep $N; ctx job abc123", "sleep 30; ctx job abc123; ctx job abc123",
    "sleep 30 || ctx job abc123", "sleep 30 | ctx job abc123", "sleep 30; ctx job nothex",
    "sleep 30; ctx stats", "sleep 30; ./other/ctx job abc123",
])
def test_other_loops_are_left_alone(ws, command, monkeypatch):
    out = _run(ws, command)
    assert "ctx job abc123 --wait" not in json.dumps(out)
    monkeypatch.setenv("CTX_JOB_WAIT_SLICE_S", "0")
    assert _run(ws, command) == out  # the same answer as with no steering at all


def test_the_second_plain_poll_in_a_row_becomes_a_wait(ws):
    assert _run(ws, "ctx job abc123") == {}  # the first look stays a look
    hso = _hso(_run(ws, "ctx job abc123 --tail 20"))
    assert hso["updatedInput"] == {"command": "ctx job abc123 --wait", "timeout": 270000}
    assert "second status poll" in hso["additionalContext"]
    # The rewritten wait reset the count: the next poll is a first look again.
    assert _run(ws, "ctx job abc123") == {}
    # A wait the model typed resets it too.
    _run(ws, "ctx job abc123 --wait")
    assert _run(ws, "ctx job abc123") == {}
    assert _updated(_run(ws, "ctx job abc123"))["command"] == "ctx job abc123 --wait"


def test_polls_are_counted_per_job_and_per_session(ws):
    assert _run(ws, "ctx job abc123") == {}
    assert _run(ws, "ctx job def456") == {}
    assert _run(ws, "ctx job abc123", session="other") == {}
    assert _updated(_run(ws, "ctx job def456"))["command"] == "ctx job def456 --wait"
    assert _updated(_run(ws, "ctx job job:ABC123"))["command"] == "ctx job job:ABC123 --wait"


def test_the_poll_counter_is_bounded_and_fails_open(ws):
    from ctx.sessiondir import session_reads_dir

    for n in range(70):
        _run(ws, f"ctx job {n:06x}")
    path = Path(session_reads_dir(str(ws), "job-polls.json"))
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert len(doc["polls"]) <= 64
    assert all(" " in key and "ctx" not in key for key in doc["polls"])  # ids, no command text
    path.write_text("{not json", encoding="utf-8")
    assert _run(ws, "ctx job abc123") == {}  # a broken file only leaves a poll a poll
    assert _updated(_run(ws, "ctx job abc123"))["command"] == "ctx job abc123 --wait"
    path.unlink()
    path.mkdir()  # not a regular file: ignored, never read
    assert _run(ws, "ctx job abc123") == {}


# ------------------------------------------------------------ configuration
def test_a_zero_slice_turns_all_of_it_off(ws, monkeypatch):
    _rewrite_steering(ws)
    commands = ["pytest -q", "ctx job abc123 --wait", "ctx job abc123 --wait --timeout 900",
                "ctx run -- pytest", "ctx run --bg-after 900 -- ls", "sleep 30; ctx job abc123"]
    monkeypatch.setenv("CTX_JOB_WAIT_SLICE_S", "0")
    off = {c: _run(ws, c) for c in commands}
    assert _updated(off["pytest -q"]) == {"command": _CAPTURE + "'pytest -q'"}
    for c in commands[1:]:
        assert off[c] == {}, c
    for _ in range(3):
        assert _run(ws, "ctx job abc123") == {}  # no poll steering either
    monkeypatch.delenv("CTX_JOB_WAIT_SLICE_S")
    _rewrite_steering(ws, "[jobs]\nwait_slice_s = 0\n")
    assert {c: _run(ws, c) for c in commands} == off


def test_the_slice_comes_from_ctx_toml_and_the_environment_wins(ws, monkeypatch):
    _rewrite_steering(ws, "[jobs]\nwait_slice_s = 120\n")
    assert _updated(_run(ws, "pytest -q")) == {
        "command": "ctx run --bg-after 120 --passthrough --shell -- 'pytest -q'",
        "timeout": 150000}
    monkeypatch.setenv("CTX_JOB_WAIT_SLICE_S", "300")
    assert _updated(_run(ws, "pytest -q"))["timeout"] == 330000
    assert _updated(_run(ws, "ctx job abc123 --wait --timeout 900"))["command"] == (
        "ctx job abc123 --wait --timeout 300")
    monkeypatch.setenv("CTX_JOB_WAIT_SLICE_S", "soon")  # not a number: ignored
    assert _updated(_run(ws, "pytest -q"))["timeout"] == 150000
    monkeypatch.setenv("CTX_JOB_WAIT_SLICE_S", "5")  # clamped to the 30 s floor
    assert _updated(_run(ws, "pytest -q"))["command"].startswith("ctx run --bg-after 30 ")


def test_a_slice_longer_than_one_claude_code_call_is_held_to_its_maximum(ws, monkeypatch):
    _rewrite_steering(ws)
    monkeypatch.setenv("CTX_JOB_WAIT_SLICE_S", "3540")
    assert _updated(_run(ws, "pytest -q")) == {
        "command": "ctx run --bg-after 570 --passthrough --shell -- 'pytest -q'",
        "timeout": 600000}
    assert _updated(_run(ws, "ctx job abc123 --wait")) == {
        "command": "ctx job abc123 --wait --timeout 570", "timeout": 600000}
    assert _updated(_run(ws, "sleep 9; ctx job abc123")) == {
        "command": "ctx job abc123 --wait --timeout 570", "timeout": 600000}


def test_steering_deny_keeps_the_pure_deny_contract(ws):
    _toml(ws, '[guard]\nsteering = "deny"\n')
    for command in ("ctx job abc123 --wait", "sleep 30; ctx job abc123", "ctx run -- pytest"):
        assert _run(ws, command) == {}, command
    out = _run(ws, "pytest -q", flavor="antigravity")
    assert out["decision"] == "deny" and "--bg-after" not in out["reason"]


def test_hook_and_typed_config_agree_on_the_slice(ws, monkeypatch):
    from ctx import config

    assert hook._MIN_WAIT_SLICE_S == config.MIN_WAIT_SLICE_S
    assert hook._JOB_WAIT_SLICE_ENV == config.JOB_WAIT_SLICE_ENV
    for value in (None, True, "x", "", -5, 0, 1, 29, 30, 240, 3540, 9999, "60", " 90 ",
                  1e400, "nan", 45.9, [1]):
        assert hook._clamp_wait_slice(value) == config.clamp_wait_slice(value), value
    assert hook._load_guard_policy(None)["job_wait_slice_s"] == config.Config().jobs.wait_slice_s
    for body in ("", "[jobs]\nwait_slice_s = 0\n", "[jobs]\nwait_slice_s = 90\n",
                 "[jobs]\nwait_slice_s = 99999\n", '[jobs]\nwait_slice_s = "fast"\n'):
        _toml(ws, body)
        hook._MEM_POLICY_CACHE.clear()
        assert (hook._load_guard_policy(str(ws))["job_wait_slice_s"]
                == config.load_config(ws).jobs.wait_slice_s), body


# ------------------------------------------------------------ the user's rules
def test_a_user_rule_about_the_original_keeps_the_original(ws):
    home = Path(os.environ["HOME"])
    (home / ".claude").mkdir(exist_ok=True)
    (home / ".claude" / "settings.json").write_text(json.dumps({"permissions": {
        "ask": ["Bash(sleep:*)"], "deny": ["Bash(ctx run -- npm:*)"]}}), encoding="utf-8")
    # The host judges the command as typed: no rewrite, no decision of ctx's.
    assert _run(ws, "sleep 30; ctx job abc123") == {}
    assert _run(ws, "ctx run -- npm test") == {}
    # A command no rule names is still re-aimed.
    assert _updated(_run(ws, "ctx run -- pytest"))["command"] == "ctx run --bg-after 240 -- pytest"


def test_an_allow_rule_for_the_original_keeps_the_original(ws):
    """R5: a call an explicit allow rule lets run unasked is not re-aimed at
    a command that rule does not cover (the host would then ask)."""
    home = Path(os.environ["HOME"])
    (home / ".claude").mkdir(exist_ok=True)
    (home / ".claude" / "settings.json").write_text(json.dumps({"permissions": {"allow": [
        "Bash(ctx run -- npm test:*)", "Bash(sleep:*)", "Bash(ctx job abc123)",
        "Bash(ctx job def456:*)"]}}), encoding="utf-8")
    assert _run(ws, "ctx run -- npm test") == {}
    assert _run(ws, "sleep 30; ctx job abc123") == {}
    # A rule that covers the rewritten command too: re-aimed as before.
    assert _updated(_run(ws, "ctx job def456 --wait --timeout 900"))["command"] == (
        "ctx job def456 --wait --timeout 240")
    # No rule covers the original: re-aimed as before.
    assert _updated(_run(ws, "ctx run -- pytest"))["command"] == "ctx run --bg-after 240 -- pytest"


_CTX_CALLS = ("ctx run -- pytest -q", "ctx run --bg-after 900 -- pytest",
              "ctx job abc123 --wait --timeout 900", "ctx job abc123 --wait",
              "sleep 30; ctx job abc123", "ctx job abc123 --tail 3", "ctx job abc123 --tail 3")


@pytest.mark.parametrize("settings", [
    {"permissions": {"allow": ["command(*)"]}}, {"permissions": {"allow": ["command(ctx)"]}},
    {"permissions": "oops"}, "{not json",
])
def test_antigravity_rules_never_turn_an_allowed_ctx_call_into_a_question(ws, settings):
    """A-HOOK-4 on Antigravity: a ctx command 1.8 allowed is allowed. Where
    ctx cannot show that the user's rules (command(*), command(ctx), an
    unreadable file) treat the re-aimed command as they treat the original,
    the original goes out as typed, never force_ask; a re-aimed one carries
    a one-line reason of at most 240 characters."""
    f = Path(os.environ["HOME"]) / ".gemini" / "antigravity-cli" / "settings.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(settings if isinstance(settings, str) else json.dumps(settings), encoding="utf-8")
    for command in _CTX_CALLS:  # the last two: a second plain poll in one session
        out = _run(ws, command, flavor="antigravity")
        assert out["decision"] == "allow", (command, out)
        if "overwrite" in out:
            assert len(out["reason"]) <= 240 and "\n" not in out["reason"], out
        else:
            assert out == {"decision": "allow"}, (command, out)


def test_a_job_typed_as_a_prefix_and_in_full_is_one_job(ws):
    """`ctx job` takes a unique prefix: a wait on the full id resets a count
    kept under its prefix, and the reverse; polls of either count together."""
    assert _run(ws, "ctx job abc123") == {}
    _run(ws, "ctx job abc123def456 --wait")
    assert _run(ws, "ctx job abc123") == {}  # a first look again
    assert _updated(_run(ws, "ctx job job:abc123def456"))["command"] == (
        "ctx job job:abc123def456 --wait")
    _run(ws, "ctx job abc123 --wait")
    assert _run(ws, "ctx job abc123def456") == {}
    assert _run(ws, "ctx job abc124") == {}  # another job: counted on its own
    assert _updated(_run(ws, "ctx job ABC123"))["command"] == "ctx job ABC123 --wait"


def test_codex_withholds_the_rewrite_and_its_advice(ws):
    assert _run(ws, "sleep 30; ctx job abc123", flavor="codex") == {}
    assert _run(ws, "ctx job abc123 --wait --timeout 900", flavor="codex") == {}


# ------------------------------------------------------------ texts and wire
def test_steering_reasons_are_short_and_name_the_command():
    jid = "job:abc123def456"
    hints = [
        hook._steer_sleep_poll(f"sleep 30; ctx job {jid}", None, None, "s", True, 3540),
        hook._steer_ctx_job(f"ctx job {jid} --wait --timeout 99999.25", None, None, "s", True, 3540),
        hook._steer_ctx_job(f"ctx job {jid} --wait --timeout 1e300", None, None, "s", True, 3540),
        hook._steer_ctx_job(f"ctx job {jid} --wait --timeout=inf", None, None, "s", False, 3540),
        hook._steer_ctx_run("ctx run --bg-after 123456789012345678901234567890 -- ls", None,
                            True, 570, None),
        hook._steer_ctx_job(f"ctx job {jid} --wait", None, None, "s", True, 3540),
        hook._steer_ctx_job(f"ctx job {jid} --wait", None, None, "s", True, 240),
        hook._steer_ctx_run("ctx run --bg-after 99999.25 -- pytest", None, True, 570, None),
        hook._steer_ctx_run("ctx run -- pytest", None, True, 3540, None),
        hook._steer_ctx_run("ctx run --bg-after 60 -- pytest", None, True, 570, None),
    ]
    for hint in hints:
        assert hint is not None
        assert len(hint["reason"]) <= 240, hint["reason"]
        assert "\n" not in hint["reason"]
        assert "ctx job" in hint["reason"] or "timeout" in hint["reason"]


def test_the_entry_point_writes_exactly_one_json_object(ws):
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    env.pop("CTX_JOB_WAIT_SLICE_S", None)
    for command in ("sleep 30; ctx job abc123", "ctx job abc123 --wait --timeout 900"):
        proc = subprocess.run(
            [sys.executable, "-m", "ctx", "hook", "claude-code", "pre-tool-use"],
            input=json.dumps(_payload(ws, command)), capture_output=True, text=True,
            env=env, timeout=60, check=False)
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        assert proc.returncode == 0 and len(lines) == 1, proc.stdout
        assert json.loads(lines[0])["hookSpecificOutput"]["updatedInput"]["timeout"] == 270000


def test_the_steering_paths_load_no_expensive_module(ws):
    """The hot-path contract (tests/test_hook_hot_path.py) on the new paths:
    a poll loop, a ctx wait and a ctx run of a long-runner."""
    from test_hook_hot_path import _PROBE, _interpreter_baseline

    code = ("import sys\nfrom ctx.cli import main\ntry:\n    main()\nexcept SystemExit:\n"
            f"    pass\nsys.stderr.write({_PROBE})\n")
    floor = _interpreter_baseline()
    # The steady state: a parsed-policy cache exists (the first parse of a
    # ctx.toml imports tomllib, the one documented exception).
    hook._load_guard_policy(str(ws))
    for command in ("sleep 30; ctx job abc123", "ctx job abc123 --wait --timeout 900",
                    "ctx run -- pytest -q", "ctx job abc123"):
        proc = subprocess.run(
            [sys.executable, "-c", code, "hook", "claude-code", "pre-tool-use"],
            input=json.dumps(_payload(ws, command)), capture_output=True, text=True,
            env={"PYTHONPATH": str(SRC), "PATH": "/usr/bin:/bin", "HOME": os.environ["HOME"],
                 "CTX_STATE_HOME": os.environ["CTX_STATE_HOME"]},
            timeout=60, check=False)
        assert isinstance(json.loads(proc.stdout), dict), proc.stdout
        loaded = {m for m in proc.stderr.strip().split(",") if m}
        assert loaded - floor == set(), (command, loaded - floor)


# ------------------------------------------------------------ the long-runner table
@pytest.mark.parametrize("command, long_running", [
    ("pytest", True), ("py.test -x", True), ("python3 -m pytest -q", True),
    ("python -m http.server", False), ("tox -e py", True), ("nox", True),
    ("make -C build", True), ("ninja", True), ("cmake --build build", True), ("cmake .", False),
    ("cargo +nightly test", True), ("cargo --manifest-path x/Cargo.toml build", True),
    ("cargo fmt", False), ("go test ./...", True), ("go vet ./...", False),
    ("npm ci", True), ("pnpm -C web build", True), ("yarn run lint", True), ("bun install", True),
    ("npm view react", False), ("npx --yes vitest", True), ("bunx tsc", True), ("npx eslint .", False),
    ("jest", True), ("mvn package", True), ("./gradlew build", True), ("bazelisk test //...", True),
    ("docker build .", True), ("docker compose -f c.yml up", True), ("docker ps", False),
    ("pip install -e .", True), ("pip list", False), ("uv sync", True), ("uv pip install x", True),
    ("uv run pytest", True), ("uv run ruff check", False), ("poetry install", True),
    ("terraform plan", True), ("terraform fmt", False), ("dotnet test", True),
    ("swift build", True), ("xcodebuild", True), ("sbt", True), ("mix test", True),
    ("rspec", True), ("bundle exec rspec", True), ("bundle install", False), ("phpunit", True),
    ("ctest", True), ("env CI=1 nice -n 5 pytest", True), ("timeout 60 cargo test", True),
    ("sh -c 'pytest'", False), ("ls", False), ("git status", False),
    # Help, versions, listings and dry runs print and exit: not backgrounded.
    ("make -v", False), ("make -n", False), ("make --dry-run test", False), ("mvn -v", False),
    ("mvn -V clean install", True), ("npx tsc --version", False), ("npx jest -v", False),
    ("pytest --collect-only", False), ("pytest --co -q", False), ("python -m pytest --co", False),
    ("pytest -v", True), ("pytest -n 4", True), ("pytest --help", False),
    ("go test -list .", False), ("go test -list=.", False), ("go build -n", False),
    ("yarn run", False), ("npm run", False), ("bun run --silent", False), ("npm run build", True),
    ("cargo build --help", False), ("cargo test -- --help", True), ("docker build --help", False),
    ("uv run pytest --co", False), ("bundle exec rspec --help", False), ("tox -l", False),
    ("gradle -v", False), ("ninja -t targets", False), ("terraform plan -help", False),
    ("cmake --build build --help", False), ("make -j8 test", True),
])
def test_the_long_runner_table(command, long_running):
    assert hook._is_long_runner(shlex.split(command)) is long_running
    assert hook._runs_long(f"cd x && {command} | tee log") is long_running


# ------------------------------------------------------------ review round 2
@pytest.mark.parametrize("flavor, tool", [("opencode", "bash"), ("hermes", "terminal"),
                                          ("omp", "bash")])
def test_a_call_timeout_ctx_cannot_raise_keeps_the_call_as_typed(ws, flavor, tool):
    """On a host whose shell tool takes a per-call timeout ctx does not
    know how to raise, a call that set one is not turned into a wait or a
    window that would outlast it; one that set none is steered as before."""
    def run(command, **fields):
        payload = {"tool_name": tool, "tool_input": {"command": command, **fields},
                   "cwd": str(ws), "session_id": "s1"}
        return json.loads(hook._run_pre_tool_use(flavor, json.dumps(payload)))

    for command in ("sleep 30; ctx job abc123", "ctx run -- pytest -q",
                    "ctx job abc123 --wait --timeout 900"):
        assert run(command, timeout=60000)["action"] == "allow", command
    assert run("sleep 30; ctx job abc123") == {
        "action": "rewrite", "input": {"command": "ctx job abc123 --wait"}}


def test_only_polls_in_a_row_count(ws):
    """Another shell command between two looks at a job starts the count
    again: only the second look with nothing else between becomes a wait
    (a look at another job is not something else: two jobs can be watched)."""
    for other in ("ls", "git status", "echo hi", "ctx stats"):
        assert _run(ws, "ctx job abc123 --tail 40") == {}
        _run(ws, other)
    assert _run(ws, "ctx job abc123 --tail 40") == {}  # still a first look
    assert _run(ws, "ctx job def456") == {}
    assert _updated(_run(ws, "ctx job abc123"))["command"] == "ctx job abc123 --wait"
    _run(ws, "ls", session="other")  # another session's command is not between
    assert _updated(_run(ws, "ctx job def456"))["command"] == "ctx job def456 --wait"


def test_a_command_line_allow_rule_for_the_original_keeps_the_original(ws, monkeypatch):
    """R5 reads `claude --allowedTools` too: in headless mode the host runs
    only what an allow rule covers, so a rewrite that rule does not cover
    would be refused."""
    from ctx import ccperm

    argvs = [["sh", "-c", "ctx hook"],
             ["node", "/usr/bin/claude", "-p", "x", "--allowedTools", "Bash(ctx run -- pytest:*)",
              "Read"]]
    monkeypatch.setattr(ccperm, "_ancestor_argvs", lambda: argvs)
    assert _run(ws, "ctx run -- pytest -q") == {}
    assert _updated(_run(ws, "ctx run -- npm test"))["command"] == (
        "ctx run --bg-after 240 -- npm test")
    rules = ccperm.load_rules(str(ws), str(ws), argvs)
    assert "Bash(ctx run -- pytest:*)" in rules["allow_any"]
    assert "Bash(ctx run -- pytest:*)" not in rules["allow"]  # never proof for an approval


def test_a_rule_about_the_rewritten_form_keeps_the_original(ws):
    """A deny or ask rule that matches only the re-aimed command would turn
    an allowed call into a refusal or a question: the steer is dropped."""
    home = Path(os.environ["HOME"])
    (home / ".claude").mkdir(exist_ok=True)
    (home / ".claude" / "settings.json").write_text(json.dumps({"permissions": {
        "allow": ["Bash(ctx run:*)", "Bash(ctx job:*)"],
        "deny": ["Bash(ctx run --bg-after:*)"], "ask": ["Bash(ctx job abc123 --wait:*)"]}}),
        encoding="utf-8")
    assert _run(ws, "ctx run -- pytest -q") == {}
    assert _run(ws, "ctx job abc123") == {}
    assert _run(ws, "ctx job abc123") == {}  # the second look stays a look
    assert _run(ws, "sleep 30; ctx job abc123") == {}


@pytest.mark.parametrize("rules, command", [
    ({"allow": ["command(ctx run -- pytest)"]}, "ctx run -- pytest -q"),
    ({"allow": ["command(ctx job abc123 --wait --timeout 900)"]},
     "ctx job abc123 --wait --timeout 900"),
    ({"deny": ["command(ctx run --bg-after)"]}, "ctx run -- pytest -q"),
    ({"ask": ["command(ctx job abc123 --wait)"]}, "sleep 30; ctx job abc123"),
])
def test_antigravity_keeps_the_original_where_a_rule_would_judge_the_rewrite_otherwise(
        ws, rules, command):
    """An allow rule that ran the original unasked but does not cover the
    re-aimed line, or a deny or ask rule that matches only the re-aimed
    line: the original goes out as typed (a plain allow), and the coverage
    ledger records it as allowed, not denied."""
    f = Path(os.environ["HOME"]) / ".gemini" / "antigravity-cli" / "settings.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"permissions": rules}), encoding="utf-8")
    assert _run(ws, command, flavor="antigravity", session="g1") == {"decision": "allow"}
    ledger = ws / ".ctx-session-reads" / "coverage.jsonl"
    rows = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines()]
    pre = [r for r in rows if r.get("stage") == "pre" and r.get("session") == "g1"]
    assert pre[-1]["decision"] == "allowed", pre[-1]


def test_a_dropped_antigravity_steer_is_recorded_as_allowed(ws):
    f = Path(os.environ["HOME"]) / ".gemini" / "antigravity-cli" / "settings.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"permissions": {"ask": ["command(sleep)"]}}), encoding="utf-8")
    assert _run(ws, "sleep 30; ctx job abc123", flavor="antigravity", session="g9") == {
        "decision": "allow"}
    rows = [json.loads(x) for x in
            (ws / ".ctx-session-reads" / "coverage.jsonl").read_text().splitlines()]
    assert [r["decision"] for r in rows if r.get("session") == "g9"][-1] == "allowed"


@pytest.mark.parametrize("command", [
    "ctest -N", "ctest --show-only=json-v1", "rspec --dry-run", "phpunit --list-tests",
    "xcodebuild -list", "xcodebuild -showsdks", "bazel version", "bazel info", "make help",
    "pip install --dry-run x", "npm install --dry-run", "gradle tasks", "./gradlew help",
    "mvn help:describe -Dplugin=x", "uv sync --dry-run",
])
def test_listings_and_dry_runs_are_not_backgrounded(command):
    assert hook._is_long_runner(shlex.split(command)) is False



@pytest.mark.parametrize("value, want", [
    (0.5, 30), ("0.9", 30), (29.9, 30), (1, 30), (-1, 0), ("-0.5", 0), (0, 0), ("0.0", 0),
    ("inf", None), ("-inf", None), ("nan", None),
])
def test_a_fraction_of_a_second_is_clamped_not_read_as_no_slice(ws, monkeypatch, value, want):
    """Only 0 or less means no slice; a positive fraction is a slice under
    the 30 s floor, so it is clamped up like any other."""
    from ctx import config

    assert config.clamp_wait_slice(value) == want
    assert hook._clamp_wait_slice(value) == want
    if want == 30:
        _rewrite_steering(ws)
        monkeypatch.setenv("CTX_JOB_WAIT_SLICE_S", str(value))
        assert _updated(_run(ws, "pytest -q"))["command"].startswith("ctx run --bg-after 30 ")


# ------------------------------------------------------------ review round 3
@pytest.mark.parametrize("command", [
    "npm test --dry-run", "npm run build --dry-run", "pnpm test --dry-run",
    "yarn build --dry-run", "bun run build --dry-run", "npm --dry-run test",
])
def test_a_package_script_with_dry_run_still_runs_long(ws, command):
    """npm applies --dry-run to installs only, and pnpm, yarn and bun pass
    it to the script: `npm test --dry-run` runs the whole test script, so it
    is backgrounded like `npm test` (an install's --dry-run stays a dry run)."""
    assert hook._is_long_runner(shlex.split(command)) is True
    assert hook._is_long_runner(shlex.split("npm install --dry-run")) is False
    assert hook._is_long_runner(shlex.split("bun install --dry-run")) is False
    assert _updated(_run(ws, f"ctx run -- {command}"))["command"] == (
        f"ctx run --bg-after 240 -- {command}")


@pytest.mark.parametrize("command", ["yarn install --dry-run", "yarn --dry-run install"])
def test_a_yarn_install_with_dry_run_is_a_real_install(ws, command):
    """yarn 1 ignores --dry-run: it resolves, links, writes yarn.lock and
    node_modules and runs every install script, so the call is backgrounded
    like `yarn install`, typed through ctx or captured by the guard."""
    assert hook._is_long_runner(shlex.split(command)) is True
    assert _updated(_run(ws, f"ctx run -- {command}"))["command"] == (
        f"ctx run --bg-after 240 -- {command}")
    _rewrite_steering(ws)
    assert _updated(_run(ws, command)) == {
        "command": _CAPTURE.replace("ctx run ", "ctx run --bg-after 240 ") + shlex.quote(command),
        "timeout": 270000}


@pytest.mark.parametrize("rule", ["command(*)", "command(ctx)", "command(ctx job)",
                                  "command(ctx job abc123)"])
def test_antigravity_keeps_the_steer_where_an_allow_rule_covers_both_forms(ws, rule):
    """A global allow rule that runs `ctx job abc123` unasked and still
    covers `ctx job abc123 --wait` (ctx's own wait options run nothing):
    the second look is re-aimed at a wait, as with no rules file."""
    f = Path(os.environ["HOME"]) / ".gemini" / "antigravity-cli" / "settings.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"permissions": {"allow": [rule]}}), encoding="utf-8")
    assert _run(ws, "ctx job abc123", flavor="antigravity", session="g3") == {"decision": "allow"}
    out = _run(ws, "ctx job abc123", flavor="antigravity", session="g3")
    assert out["decision"] == "allow" and out["overwrite"] == {
        "CommandLine": "ctx job abc123 --wait"}, out


@pytest.mark.parametrize("rule", ["command(regex:ctx job [0-9a-f]+)",
                                  "command(regex:ctx job \\w+)"])
def test_antigravity_drops_the_steer_where_the_allow_rule_stops_at_the_original(ws, rule):
    """A rule that allows the look but cannot match the wait (a regex with
    one token per word of the look): the look goes out as typed."""
    from ctx import agyperm

    f = Path(os.environ["HOME"]) / ".gemini" / "antigravity-cli" / "settings.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"permissions": {"allow": [rule]}}), encoding="utf-8")
    for _ in range(2):
        assert _run(ws, "ctx job abc123", flavor="antigravity", session="g4") == {
            "decision": "allow"}
    # Options other than ctx's own wait options prove nothing.
    assert not agyperm.steer_kept("ctx job abc123", "ctx job abc123 --wait --kill")


@pytest.mark.parametrize("flavor, tool", [("opencode", "bash"), ("hermes", "terminal")])
def test_a_wait_that_sets_its_own_timeout_still_ends_a_run_of_looks(ws, flavor, tool):
    """A wait on the job resets its count even where the call is left as
    typed (another host's call that set its own timeout): the look after
    it is a first look again, not a second one."""
    def run(command, **fields):
        payload = {"tool_name": tool, "tool_input": {"command": command, **fields},
                   "cwd": str(ws), "session_id": "s1"}
        return json.loads(hook._run_pre_tool_use(flavor, json.dumps(payload)))

    assert "input" not in run("ctx job abc123")
    assert "input" not in run("ctx job abc123 --wait", timeout=60000)
    assert "input" not in run("ctx job abc123")  # a first look again
    assert run("ctx job abc123")["input"] == {"command": "ctx job abc123 --wait"}


def test_a_background_shell_command_ends_a_run_of_looks(ws):
    """A command the host runs in the background (run_in_background: true)
    is still a shell command between two looks: it is never steered
    itself, and the look after it is a first look."""
    assert _run(ws, "ctx job abc123") == {}
    assert _run(ws, "npm run dev", run_in_background=True) == {}
    assert _run(ws, "ctx job abc123") == {}  # a first look again
    assert _run(ws, "ctx job abc123 --wait", run_in_background=True) == {}  # a wait resets too
    assert _run(ws, "ctx job abc123") == {}
    assert _updated(_run(ws, "ctx job abc123"))["command"] == "ctx job abc123 --wait"


def test_a_parameter_rule_about_the_raised_timeout_keeps_the_original(ws):
    """A deny or ask rule on the Bash `timeout` parameter is checked against
    the rewritten input (the raised timeout included), as the host checks
    it: one that matches only the rewrite drops the steer."""
    home = Path(os.environ["HOME"])
    (home / ".claude").mkdir(exist_ok=True)
    settings = home / ".claude" / "settings.json"
    for ask, steered in (("Bash(timeout:270000)", False), ("Bash(timeout:*)", False),
                         ("Bash(timeout:5000)", True)):
        settings.write_text(json.dumps({"permissions": {
            "allow": ["Bash(ctx run:*)", "Bash(ctx job:*)"], "ask": [ask]}}), encoding="utf-8")
        out = _run(ws, "ctx run -- pytest -q")
        if steered:
            assert _updated(out) == {"command": "ctx run --bg-after 240 -- pytest -q",
                                     "timeout": 270000}, (ask, out)
        else:
            assert out == {}, (ask, out)


def test_a_parameter_rule_about_a_raised_timeout_alone_keeps_the_original(ws):
    """A steer that only raises the timeout (a `ctx job` wait, a typed
    `ctx run --bg-after T` with T within the window) is checked as one that
    changes the command is: a deny or ask rule that matches only the raised
    timeout drops it, and the call goes out as typed."""
    home = Path(os.environ["HOME"])
    (home / ".claude").mkdir(exist_ok=True)
    settings = home / ".claude" / "settings.json"
    allow = ["Bash(ctx run:*)", "Bash(ctx job:*)"]
    for ask, deny, steered in ((["Bash(timeout:270000)"], ["Bash(timeout:130000)"], False),
                               (["Bash(timeout:*)"], [], False),
                               (["Bash(timeout:5000)"], [], True)):
        settings.write_text(json.dumps({"permissions": {"allow": allow, "ask": ask,
                                                        "deny": deny}}), encoding="utf-8")
        wait = _run(ws, "ctx job abc123 --wait")
        run = _run(ws, "ctx run --bg-after 100 -- pytest -q")
        if steered:
            assert _updated(wait) == {"command": "ctx job abc123 --wait", "timeout": 270000}, wait
            assert _updated(run) == {"command": "ctx run --bg-after 100 -- pytest -q",
                                     "timeout": 130000}, run
        else:
            assert (wait, run) == ({}, {}), (ask, deny, wait, run)
