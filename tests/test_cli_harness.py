"""Tests for the in-process CLI test harness (`tests/_cli_harness.py`)."""

from __future__ import annotations

import os
from pathlib import Path

from _cli_harness import run_ctx_inproc


def test_inproc_text_and_binary_modes_isolate_env_and_cwd(tmp_path):
    (tmp_path / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    before_cwd = os.getcwd()
    env = {**os.environ, "HOME": str(tmp_path / "home"), "CTX_HARNESS_MARKER": "isolated"}
    res_text = run_ctx_inproc(["--help"], cwd=tmp_path, env=env, text=True)
    assert res_text.returncode == 0
    assert "usage" in res_text.stdout.lower()
    assert isinstance(res_text.stdout, str)
    assert os.getcwd() == before_cwd
    assert "CTX_HARNESS_MARKER" not in os.environ

    res_bytes = run_ctx_inproc(
        ["statusline", "claude-code"],
        cwd=tmp_path,
        env=env,
        stdin_bytes=b"not-json",
        text=False,
    )
    assert res_bytes.returncode == 0
    assert isinstance(res_bytes.stdout, bytes)
    assert res_bytes.stderr == b""


def test_inproc_captures_nonzero_exit_and_stdin_text(tmp_path):
    res = run_ctx_inproc(
        ["definitely-not-a-subcommand"],
        cwd=tmp_path,
        stdin_text="ignored",
        text=True,
    )
    assert res.returncode == 2
    assert res.stderr
