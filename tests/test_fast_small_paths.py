"""Tests for Unit L2: lazy digest profiles, command-targeted CLI parser, passthrough fast path, and read-delta skip."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from ctx import cli, hook
from ctx.digest.base import Profile


def test_digest_import_and_extractor_epoch_do_not_load_profiles() -> None:
    src = str(Path(__file__).resolve().parent.parent / "src")
    code = (
        "import sys, ctx.digest as d\n"
        "loaded = [m for m in ('ctx.digest.nbprof', 'ctx.digest.commprof', "
        "'ctx.digest.markupprof', 'ctx.digest.containerprof', "
        "'ctx.digest.pytestprof', 'ctx.digest.jsonprof', 'ctx.digest.text') "
        "if m in sys.modules]\n"
        "assert loaded == [], loaded\n"
        "ep = d.extractor_epoch()\n"
        "loaded_after = [m for m in ('ctx.digest.nbprof', 'ctx.digest.pytestprof', 'ctx.digest.text') "
        "if m in sys.modules]\n"
        "assert loaded_after == [], loaded_after\n"
        "print(ep)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-P", "-c", code],
        capture_output=True,
        text=True,
        env={"PYTHONPATH": src, "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        check=True,
    )
    assert proc.stdout.strip() == "ca2758719da1"


def test_lazy_profiles_registry_matches_static_specs() -> None:
    from ctx.digest import _PROFILES, _PROFILE_SPECS

    assert len(_PROFILES) == len(_PROFILE_SPECS)
    for prof, (_mod, _cls, ver, has_ext) in zip(_PROFILES, _PROFILE_SPECS):
        assert prof.version == ver
        assert (type(prof).extract is not Profile.extract) is has_ext


def test_build_parser_targets_single_command_without_changing_parse() -> None:
    full = cli._build_parser()
    full_top = next(a for a in full._actions if isinstance(a, argparse._SubParsersAction))
    assert len(full_top.choices) == len(cli._COMMANDS)

    targeted = cli._build_parser(only_command="run")
    targ_top = next(a for a in targeted._actions if isinstance(a, argparse._SubParsersAction))
    assert set(targ_top.choices) == {"run"}

    sample = ["--workspace", "/tmp/ws", "run", "--passthrough", "--shell", "--", "echo hi"]
    assert vars(full.parse_args(sample)) == vars(targeted.parse_args(sample))


def test_verbatim_passthrough_skips_digest_registry_and_stays_retrievable(
    state_home, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "ctx.toml").write_text("version = 1\n", encoding="utf-8")

    # Subprocess check proves verbatim passthrough does not even import ctx.digest!
    src = str(Path(__file__).resolve().parent.parent / "src")
    code = (
        "import sys\n"
        "from ctx.cli import main\n"
        f"rc = main(['--workspace', {str(ws)!r}, 'run', '--passthrough', '--', "
        f"{sys.executable!r}, '-c', \"print('ok-fast-42')\"])\n"
        "assert rc == 0\n"
        "assert 'ctx.digest.pytestprof' not in sys.modules\n"
        "assert 'ctx.digest.nbprof' not in sys.modules\n"
    )
    proc = subprocess.run(
        [sys.executable, "-P", "-c", code],
        capture_output=True,
        text=True,
        env=dict(os.environ, PYTHONPATH=src),
        check=True,
    )
    assert "ok-fast-42" in proc.stdout
    m = re.search(r"\[ctx run:([0-9a-f]+) · exit 0\]", proc.stdout)
    assert m, proc.stdout

    # Retrieving the artifact by handle must still deliver the exact captured stream.
    rc = cli.main(["--workspace", str(ws), "get", f"run:{m.group(1)}#stdout"])
    assert rc == 0
    assert "ok-fast-42" in capsys.readouterr().out


def test_try_read_delta_over_budget_first_read_skips_disk_read(
    state_home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    big = ws / "big.py"
    lines = [f"x_{i} = {i}" for i in range(1500)]
    big.write_text("\n".join(lines) + "\n", encoding="utf-8")

    reads = 0
    orig_read_bytes = Path.read_bytes

    def counting_read(self: Path) -> bytes:
        nonlocal reads
        if self.resolve() == big.resolve():
            reads += 1
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", counting_read)

    payload = {
        "session_id": "s-fast",
        "cwd": str(ws),
        "tool_name": "Read",
        "tool_input": {"file_path": str(big), "offset": 1, "limit": 20},
        "tool_response": {
            "type": "text",
            "file": {
                "filePath": str(big),
                "content": "\n".join(lines[:20]) + "\n",
                "numLines": 20,
                "startLine": 1,
                "totalLines": 1500,
            },
        },
    }
    res, recorded = hook._try_read_delta(
        payload,
        "claude-code",
        payload["tool_response"],
        payload["tool_response"]["file"]["content"],
        str(ws),
        {"mode": "rewrite", "read_diff_dedup": True},
        True,
        16384,
        0,
        is_error=False,
        over_budget=True,
        window=None,
    )
    assert res is None and recorded is False
    assert reads == 0
