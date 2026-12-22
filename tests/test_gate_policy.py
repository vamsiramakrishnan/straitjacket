"""Tests for unified gate policy, raise direction, shadow pressure, and telemetry."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ctx import gate_policy, hook, proxywindow, replay
from ctx.commands import execute
from ctx.sessiondir import session_reads_dir
from ctx.store import Store
from ctx.workspace import resolve_workspace


def _bash_payload(
    ws_root: Path,
    command: str,
    stdout: str,
    *,
    stderr: str = "",
    is_error: bool = False,
    exit_code: int | None = None,
) -> dict:
    tr: dict[str, object] = {
        "stdout": stdout,
        "stderr": stderr,
        "interrupted": False,
    }
    if is_error:
        tr["is_error"] = True
        tr["isError"] = True
    if exit_code is not None:
        tr["exitCode"] = exit_code
    elif is_error:
        tr["exitCode"] = 1
    else:
        tr["exitCode"] = 0
    return {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "tool_response": tr,
        "cwd": str(ws_root),
    }


def _setup_ws(tmp_path: Path, toml_text: str = "") -> Path:
    ws_root = tmp_path / "repo"
    ws_root.mkdir(parents=True, exist_ok=True)
    if toml_text:
        (ws_root / "ctx.toml").write_text(toml_text, encoding="utf-8")
    return ws_root


def _synthetic_passing_pytest(min_bytes: int = 8192) -> str:
    header = (
        "============================= test session starts ==============================\n"
        "platform linux -- Python 3.12.3, pytest-8.2.0, pluggy-1.5.0 -- /usr/bin/python3\n"
        "cachedir: .pytest_cache\n"
        "rootdir: /tmp/repo\n"
        "collected 200 items\n\n"
    )
    lines: list[str] = []
    idx = 0
    size = len(header)
    while size < min_bytes:
        line = f"tests/test_suite_alpha_{idx // 20}.py::test_behavior_case_{idx:03d} PASSED [{min(100, idx)}%]      \n"
        lines.append(line)
        size += len(line)
        idx += 1
    footer = f"\n============================== {idx} passed in 0.42s ===============================\n"
    return header + "".join(lines) + footer


def test_command_intent_modes_protect_direct_answers() -> None:
    # Gate mode protects direct answers and separates verdict from projection/flood.
    for tname in ("Read", "Grep", "Glob", "mcp__ctx__read_file", "view_file"):
        assert gate_policy.command_intent("", tool_name=tname, mode="gate") == "read"
    for cmd in (
        "cat src/ctx/hook.py",
        "sed -n '1,50p' README.md",
        "git diff HEAD~1",
        "git show HEAD",
    ):
        assert gate_policy.command_intent(cmd, mode="gate") == "read"

    for cmd in (
        "pytest tests/test_x.py -q",
        "go test ./...",
        "cargo test",
        "ruff check .",
        "npm test",
    ):
        assert gate_policy.command_intent(cmd, mode="gate") == "verdict"
        assert gate_policy.command_intent(cmd, mode="legacy") == "standard"
    assert gate_policy.command_intent("python3 -m pytest -q", mode="gate") == "verdict"
    assert gate_policy.command_intent("python3 -m pytest -q", mode="legacy") == "projection"

    for cmd in (
        "python3 -c 'print(1)'",
        "jq '.items' out.json",
        "pytest tests/test_x.py | head -n 20",
    ):
        assert gate_policy.command_intent(cmd, mode="gate") == "projection"

    for cmd in ("git log -n 50", "ps aux", "env"):
        assert gate_policy.command_intent(cmd, mode="gate") == "flood"

    # Legacy mode preserves toolresult historical classifications.
    assert gate_policy.command_intent("git diff HEAD~1", mode="legacy") == "flood"
    assert gate_policy.command_intent("git show HEAD", mode="legacy") == "flood"
    assert gate_policy.command_intent("pytest tests/test_x.py -q", mode="legacy") == "standard"


def test_raise_direction_emission_gate_and_passthrough(tmp_path: Path) -> None:
    ws_root = _setup_ws(tmp_path)
    payload_20k = "line of output 0123456789abcdef\n" * 640  # ~20.5 KiB > 16 KiB, <= 24 KiB

    # 20 KiB projection stays inline in emission gate and passthrough.
    assert (
        hook._emission_gate(
            _bash_payload(ws_root, "python3 -c 'print(1)'", payload_20k),
            "claude-code",
        )
        is None
    )

    # 20 KiB failing non-flood command stays inline in emission gate.
    assert (
        hook._emission_gate(
            _bash_payload(ws_root, "echo check", payload_20k, is_error=True, exit_code=1),
            "claude-code",
        )
        is None
    )

    # 20 KiB passing standard command is digested.
    digested_std = hook._emission_gate(
        _bash_payload(ws_root, "echo hello", payload_20k, is_error=False, exit_code=0),
        "claude-code",
    )
    assert digested_std is not None
    assert "ctx get run:" in digested_std

    # Passthrough follows the same raise rules via resolve_gate.
    ws = resolve_workspace(str(ws_root))
    man_ok = {
        "result": {"exitCode": 0},
        "streams": {
            "stdout": {"bytes": len(payload_20k.encode()), "lines": 100, "mediaType": "text/plain"},
            "stderr": {"bytes": 0, "lines": 0, "mediaType": "text/plain"},
        },
    }
    man_err = {
        "result": {"exitCode": 1},
        "streams": {
            "stdout": {"bytes": len(payload_20k.encode()), "lines": 100, "mediaType": "text/plain"},
            "stderr": {"bytes": 0, "lines": 0, "mediaType": "text/plain"},
        },
    }
    assert execute._passthrough_fits(ws, man_ok, cmd_str="python3 -c 'print(1)'") is True
    assert execute._passthrough_fits(ws, man_err, cmd_str="mytool --check") is True
    assert execute._passthrough_fits(ws, man_ok, cmd_str="echo hello") is False


def test_explicit_tight_cap_is_never_widened(tmp_path: Path) -> None:
    ws_root = _setup_ws(tmp_path, "[budgets]\nmax_tool_output_bytes = 8192\n")
    payload_10k = "row item payload value 0123456789\n" * 310  # ~10.2 KiB > 8192

    proj_note = hook._emission_gate(
        _bash_payload(ws_root, "python3 -c 'print(1)'", payload_10k),
        "claude-code",
    )
    assert proj_note is not None
    assert "ctx get run:" in proj_note

    err_note = hook._emission_gate(
        _bash_payload(ws_root, "failing-cmd", payload_10k, is_error=True, exit_code=2),
        "claude-code",
    )
    assert err_note is not None
    assert "ctx get run:" in err_note

    tpath = Path(session_reads_dir(str(ws_root), gate_policy.GATE_TELEMETRY_FILENAME))
    rows = [json.loads(line) for line in tpath.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [r["direction"] for r in rows] == ["explicit", "explicit"]
    assert all(r["threshold_bytes"] == 8192 for r in rows)


def test_window_pressure_84_scales_emission_gate_once(tmp_path: Path) -> None:
    ws_root = _setup_ws(tmp_path)
    wpath = Path(proxywindow.window_path(ws_root))
    wpath.parent.mkdir(parents=True, exist_ok=True)
    wpath.write_text(json.dumps({"budget_pct": 84.0}), encoding="utf-8")

    factor, shadow_lam = gate_policy.shadow_pressure(84.0, 70.0)
    assert factor == pytest.approx(0.72)
    assert shadow_lam > 0.0
    expected_threshold = int(16384 * 0.72)
    assert expected_threshold == 11796

    # Under 11796 fits inline (would fail if pressure were double-scaled to ~8493).
    ok_11k = "a" * 11_000
    assert (
        hook._emission_gate(
            _bash_payload(ws_root, "python3 -c 'print(1)'", ok_11k),
            "claude-code",
        )
        is None
    )

    # Above 11796 triggers emission gate.
    over_12k = "b" * 12_200
    dig = hook._emission_gate(
        _bash_payload(ws_root, "python3 -c 'print(1)'", over_12k),
        "claude-code",
    )
    assert dig is not None
    assert "ctx get run:" in dig

    tpath = Path(session_reads_dir(str(ws_root), gate_policy.GATE_TELEMETRY_FILENAME))
    rows = [json.loads(line) for line in tpath.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert rows[-1]["threshold_bytes"] == 11796
    assert rows[-1]["direction"] == "pressured"
    assert rows[-1]["budget_pct"] == pytest.approx(84.0)


def test_verdict_coverage_gate_opt_in_only(tmp_path: Path) -> None:
    pytest_out = _synthetic_passing_pytest(8500)
    assert 6144 < len(pytest_out.encode()) < 16384

    # Default (verdict_coverage_gate = false): stays inline.
    ws_default = _setup_ws(tmp_path / "default")
    assert (
        hook._emission_gate(
            _bash_payload(ws_default, "pytest -v", pytest_out),
            "claude-code",
        )
        is None
    )

    # Opt-in (verdict_coverage_gate = true): digests completely when coverage == 100%.
    ws_opt = _setup_ws(tmp_path / "optin", "[budgets]\nverdict_coverage_gate = true\n")
    dig = hook._emission_gate(
        _bash_payload(ws_opt, "pytest -v", pytest_out),
        "claude-code",
    )
    assert dig is not None
    assert "profile=pytest/" in dig
    assert "run:" in dig
    assert "passed 117" in dig

    tpath = Path(session_reads_dir(str(ws_opt), gate_policy.GATE_TELEMETRY_FILENAME))
    rows = [json.loads(line) for line in tpath.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert rows[-1]["intent"] == "verdict"
    assert rows[-1]["direction"] == "verdict_lowered"
    assert rows[-1]["coverage_complete"] is True
    assert rows[-1]["decision"] == "replaced"

    # Non-verdict Read answer (cat) is NEVER lowered even with opt-in enabled.
    assert (
        hook._emission_gate(
            _bash_payload(ws_opt, "cat README.md", pytest_out),
            "claude-code",
        )
        is None
    )


def test_gate_telemetry_report_joins_fetches_and_reruns(tmp_path: Path) -> None:
    ws_root = _setup_ws(tmp_path)
    payload_20k = "standard log line 0123456789abcdef\n" * 640
    dig = hook._emission_gate(
        _bash_payload(ws_root, "echo logs", payload_20k),
        "claude-code",
    )
    assert dig is not None

    tpath = Path(session_reads_dir(str(ws_root), gate_policy.GATE_TELEMETRY_FILENAME))
    rows = [json.loads(line) for line in tpath.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    ev = rows[0]
    ref = str(ev["ref"]).split("#", 1)[0]
    ts = float(ev["ts"])
    assert ev["decision"] == "replaced"
    assert ev["digest_bytes"] and ev["digest_bytes"] < ev["raw_bytes"]

    # Record matching follow-up get in store telemetry and a starvation rerun within 120s.
    ws = resolve_workspace(str(ws_root))
    store = Store(ws.workspace_id, workspace_root=ws.root)
    try:
        audit_tel = store.root / "audit" / "telemetry.jsonl"
        audit_tel.parent.mkdir(parents=True, exist_ok=True)
        audit_tel.write_text(
            json.dumps({"op": "get", "ref": ref, "ts": ts + 1.0}) + "\n",
            encoding="utf-8",
        )
    finally:
        store.close()

    int_path = Path(session_reads_dir(str(ws_root), "interventions.jsonl"))
    int_path.parent.mkdir(parents=True, exist_ok=True)
    int_path.write_text(
        json.dumps({"op": "starvation", "ts": ts + 5.0}) + "\n",
        encoding="utf-8",
    )

    rep = replay.gate_telemetry_report(ws_root)
    assert rep["total_events"] == 1
    std = rep["intents"]["standard"]
    assert std["events"] == 1
    assert std["gated"] == 1
    assert std["followed_by_fetch"] == 1
    assert std["reruns"] == 1
    rendered = replay.render_gate_report(rep)
    assert "gate telemetry (1 events)" in rendered
    assert "standard" in rendered


@pytest.mark.parametrize("command,program", [
    ("env -C sub grep -n x f", ["grep", "-n", "x", "f"]),
    ("env -Csub grep -n x f", ["grep", "-n", "x", "f"]),
    ("env -iC sub grep x f", ["grep", "x", "f"]),
    ("env -u FOO cat f", ["cat", "f"]),
    ("env -uFOO cat f", ["cat", "f"]),
    ("env --unset FOO cat f", ["cat", "f"]),
    ("env --unset=FOO cat f", ["cat", "f"]),
    ("env --chdir sub cat f", ["cat", "f"]),
    ("env --ch sub cat f", ["cat", "f"]),
    ("env -a name cat f", ["cat", "f"]),
    ("env FOO=1 -u BAR BAZ=2 cat f", ["cat", "f"]),
    ("env -i -0 cat f", ["cat", "f"]),
    ("env - cat f", ["cat", "f"]),
    ("env -- cat f", ["cat", "f"]),
    ("env --block-signal cat f", ["cat", "f"]),
    ("env -S 'cat f'", ["env", "-S", "cat f"]),
    ("env -S'cat f'", ["env", "-Scat f"]),
    ("env -iS 'cat f' g", ["env", "-iS", "cat f", "g"]),
    ("env --split-string='cat f'", ["env", "--split-string=cat f"]),
    ("env --sp 'cat f'", ["env", "--sp", "cat f"]),
    ("timeout 5 env -C sub cat f", ["cat", "f"]),
    ("env -C sub", []),
])
def test_unwrap_takes_the_value_of_env_options_with_them(command, program):
    """env's -C, -u and -a take a value (the rest of the word or
    the next one, as getopt does): `env -C sub grep ...` was unwrapped to the
    program `sub`. With -S env takes the program from a string, so no word
    names it: unwrapping stops at env."""
    import shlex

    assert gate_policy.unwrap_argv(shlex.split(command)) == program


@pytest.mark.parametrize("command,program", [
    ("sudo -n cat f", ["cat", "f"]),
    ("sudo -u root cat f", ["cat", "f"]),
    ("sudo -uroot cat f", ["cat", "f"]),
    ("sudo --user root cat f", ["cat", "f"]),
    ("sudo --user=root cat f", ["cat", "f"]),
    ("sudo --us root cat f", ["cat", "f"]),
    ("sudo -nu root -g wheel cat f", ["cat", "f"]),
    ("sudo -E -H cat f", ["cat", "f"]),
    ("sudo --preserve-env cat f", ["cat", "f"]),
    ("sudo -- cat f", ["cat", "f"]),
    ("doas -n cat f", ["cat", "f"]),
    ("doas -u root cat f", ["cat", "f"]),
    ("time -p cat f", ["cat", "f"]),
    ("time -f %e cat f", ["cat", "f"]),
    ("time --format %e cat f", ["cat", "f"]),
    ("time -q --verbose cat f", ["cat", "f"]),
    # (`time -o out.txt -a cat f` was here, read through to cat: time
    # writes out.txt, so it keeps time as the program now, A below)
    ("sudo -n env -C sub cat f", ["cat", "f"]),
    ("sudo -N --no-up cat f", ["cat", "f"]),
    ("env -L root cat f", ["cat", "f"]),
])
def test_unwrap_reads_sudo_doas_and_time_options(command, program):
    """sudo, doas and time options were read as the program
    (`sudo -n cat f` was the program `-n`, and the advice named `ctx run --
    -n cat f`); BSD env's `-L USER` lost its value to the program. Each is
    read as getopt reads it, value included. (BSD env's `-P ALTPATH` was
    here too, read through to the program; it picks the program, so it now
    keeps env in front: see the test below.)"""
    import shlex

    assert gate_policy.unwrap_argv(shlex.split(command)) == program


@pytest.mark.parametrize("command", [
    # a root shell, a login shell from the target user's home, an editor
    "sudo -s", "sudo -i", "sudo -n -s", "sudo -u root -s", "sudo -u root -i", "doas -s",
    "sudo -i head -n 3 .bash_history", "sudo --login head -n 3 notes.txt",
    "sudo -iu root head -n 3 notes.txt", "sudo -ni cat f", "sudo --shell cat f", "sudo -e f",
    # a program another option names: SUDO_ASKPASS, one inside a chroot, one in ALTPATH
    "sudo -A -k head -n 3 a.txt", "sudo --askpass head -n 3 a.txt", "sudo -A ls",
    "sudo -R ./jail ls", "sudo --chroot ./jail ls", "sudo -R./jail head -n 3 a.txt",
    "env -P ./bin head -n 3 a.txt", "env -P./bin head -n 3 a.txt", "env -iP ./bin head a.txt",
    "env -P /usr/bin cat f",
    # list, validate, help, background, an unknown or ambiguous option
    "sudo -l", "sudo -k head a.txt", "sudo -b cat f", "sudo -h", "sudo -x cat f",
    "sudo --ch x cat f", "doas -C doas.conf", "doas -L", "time -V", "time --help cat f",
    # options and no program
    "sudo -n", "doas -n", "time -p", "sudo --", "sudo -n env", "time -p env", "sudo -E env",
])
def test_unwrap_keeps_a_wrapper_whose_options_pick_the_program(command):
    """Reading every sudo, doas and time option through to the program, as an
    earlier version of this change did, also read through the ones that choose
    what runs: `sudo -s`, `sudo -i` and `doas -s` (a root shell) were left with
    no program, and an empty program was allowed with no question on
    Antigravity and dsh; `SUDO_ASKPASS=./x sudo -A head ...`, `sudo -R ./jail
    ls` and BSD `env -P ./bin head ...` became the harmless head or ls. A still
    earlier version took each for the unknown program `-s`, `-A`, ... and asked
    about it. Only the options that change who runs the program or what it is
    given are looked through now; any other keeps the wrapper as the program,
    and so do options that leave no program."""
    import shlex

    argv = shlex.split(command)
    assert gate_policy.unwrap_argv(argv) == argv


@pytest.mark.parametrize("command", [
    "time -o .env true", "/usr/bin/time -o .env true", "time --output .env true",
    "time --output=.env true", "time --o .env true", "time --out=.env true", "time -ao .env true",
    "time -a -o .env true", "time --append -o .env true", "time -f %e -o .env true",
    "time -p -o out.txt cat f", "time -o out.txt -a cat f", "time -oout.txt cat f",
    "time -a true", "time --append true", "time --ap cat f",
])
def test_unwrap_keeps_time_when_it_writes_a_file(command):
    """GNU time's `-o FILE`/`--output=FILE` overwrites FILE with its report and
    `-a`/`--append` appends to it. An earlier version of this change looked
    through them, so `time -o .env true` was the harmless program true and
    approved on every host, where a still earlier version asked about the
    secret path. No rule judges the file time writes, so these keep time as the
    program, and the hook judges the line as written."""
    import shlex

    argv = shlex.split(command)
    assert gate_policy.unwrap_argv(argv) == argv
