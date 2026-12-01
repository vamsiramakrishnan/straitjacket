"""Tests for upgraded `ctx gain` visual savings dashboard, safe global skill
preservation in `ctx.global_setup`, and the portable `scripts/install.sh`."""

from __future__ import annotations

import ast
import datetime as dt
import json
import os
import shlex
import stat
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from ctx.commands.admin import (
    _load_telemetry_entries,
    _parse_ts,
    _render_bar,
    _summarize_gain_events,
    cmd_gain,
)
from ctx.global_setup import _GLOBAL_SKILL_MARKER, _GLOBAL_SKILL_MD, install_global
from ctx.installer import install_antigravity_statusline
from ctx.pricing import Price
from ctx.store import Store
from ctx.workspace import resolve_workspace

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"


def _make_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "proj"):
    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("CTX_PRIVATE_LEDGERS_ALL", raising=False)
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    (root / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    ws = resolve_workspace(str(root))
    return ws


# ------------------------------------------------------- gain pure helpers
def test_render_bar_bounds_and_width():
    assert _render_bar(0.0) == "░" * 16
    assert _render_bar(50.0) == "█" * 8 + "░" * 8
    assert _render_bar(100.0) == "█" * 16
    assert _render_bar(-25.0) == "░" * 16
    assert _render_bar(180.0) == "█" * 16
    for pct in (0.0, 12.5, 33.3, 66.7, 99.4, 100.0):
        bar = _render_bar(pct)
        assert len(bar) == 16
        assert set(bar) <= {"█", "░"}


def test_summarize_gain_events_windows_missing_ts_and_plan_receipts():
    # Use local noon so `now - 3600` is unambiguously after local midnight in any TZ.
    now = dt.datetime(2026, 11, 15, 14, 0, 0).timestamp()
    price = Price(
        match="test-tier",
        vendor="test",
        tier="standard",
        input=4.0,
        output=20.0,
        cache_write=4.0,
        cache_read=0.40,
    )
    entries = [
        # Today (1h ago): saved = 396_000 B -> 99_000 tok
        {"ts": now - 3600, "op": "run", "raw_bytes": 400_000, "emitted_bytes": 4_000},
        # Today (30s ago), real byte-bearing plan execution: saved = 36_000 B -> 9_000 tok
        {"ts": now - 30, "op": "plan", "raw_bytes": 40_000, "emitted_bytes": 4_000},
        # Non-byte resolver.py plan receipt: MUST be ignored completely
        {
            "ts": now - 60,
            "op": "plan",
            "plan_id": "deadbeef",
            "mode": "digest",
            "reasons": ["over-budget"],
        },
        # 3 days ago (in last_7d, not today): saved = 180_000 B -> 45_000 tok
        {"ts": now - 3 * 86400, "op": "search", "raw_bytes": 200_000, "emitted_bytes": 20_000},
        # 12 days ago (all_time only): saved = 50_000 B -> 12_500 tok
        {"ts": now - 12 * 86400, "op": "get", "raw_bytes": 100_000, "emitted_bytes": 50_000},
        # Legacy row missing ts (all_time only): saved = 80_000 B -> 20_000 tok
        {"op": "run", "raw_bytes": 80_000, "emitted_bytes": 0},
        # Legacy row with invalid ts (all_time only): saved = 30_000 B -> 7_500 tok
        {"ts": "not-a-float", "op": "code", "raw_bytes": 40_000, "emitted_bytes": 10_000},
    ]

    summary = _summarize_gain_events(entries, now=now, price=price, model="test-model")
    assert summary["events"] == 6  # resolver plan receipt excluded
    assert summary["by_verb"]["plan"]["events"] == 1
    assert summary["rate_per_mtok_in"] == 4.0
    assert summary["rate_per_mtok_cache_read"] == 0.40

    today = summary["windows"]["today"]
    assert today["events"] == 2
    assert today["raw_bytes"] == 440_000
    assert today["emitted_bytes"] == 8_000
    assert today["saved_bytes"] == 432_000
    assert today["saved_pct"] == round(432_000 / 440_000 * 100.0, 1)
    assert today["est_tokens_saved"] == 108_000
    assert today["est_spend_avoided_usd"] == round(108_000 * 4.0 / 1e6, 4)
    assert today["est_spend_avoided_cached_usd"] == round(108_000 * 0.40 / 1e6, 4)
    assert today["est_spend_avoided_cached_usd"] < today["est_spend_avoided_usd"]

    last_7d = summary["windows"]["last_7d"]
    assert last_7d["events"] == 3
    assert last_7d["raw_bytes"] == 640_000
    assert last_7d["emitted_bytes"] == 28_000
    assert last_7d["saved_bytes"] == 612_000
    assert last_7d["est_tokens_saved"] == 153_000
    assert last_7d["est_spend_avoided_usd"] == round(153_000 * 4.0 / 1e6, 4)
    assert last_7d["est_spend_avoided_cached_usd"] == round(153_000 * 0.40 / 1e6, 4)

    all_time = summary["windows"]["all_time"]
    assert all_time["events"] == 6
    assert all_time["raw_bytes"] == 860_000
    assert all_time["emitted_bytes"] == 88_000
    assert all_time["saved_bytes"] == 772_000
    assert all_time["est_tokens_saved"] == 193_000
    assert all_time["est_spend_avoided_usd"] == round(193_000 * 4.0 / 1e6, 4)
    assert all_time["est_spend_avoided_cached_usd"] == round(193_000 * 0.40 / 1e6, 4)
    assert summary["est_tokens_saved"] == all_time["est_tokens_saved"]
    assert summary["est_spend_avoided_usd"] == all_time["est_spend_avoided_usd"]
    assert summary["est_spend_avoided_cached_usd"] == all_time["est_spend_avoided_cached_usd"]


def test_cmd_gain_only_plan_receipts_treated_as_empty(tmp_path, monkeypatch, capsys):
    ws = _make_workspace(tmp_path, monkeypatch, "plan-only")
    store = Store(ws.workspace_id, workspace_root=ws.root)
    try:
        tpath = store.audit_dir / "telemetry.jsonl"
        tpath.write_text(
            json.dumps({"op": "plan", "plan_id": "abc123", "mode": "digest", "reasons": [], "ts": 1_700_000_000.0})
            + "\n",
            encoding="utf-8",
        )
    finally:
        store.close()

    rc = cmd_gain(ws, SimpleNamespace(as_json=False, verbose=False))
    cap = capsys.readouterr()
    assert rc == 1
    assert cap.out == ""
    assert "no telemetry" in cap.err

    rc_json = cmd_gain(ws, SimpleNamespace(as_json=True, verbose=False))
    out_json = capsys.readouterr().out
    assert rc_json == 0
    doc = json.loads(out_json)
    assert doc["schema"] == "ctx.gain/v1"
    assert doc["events"] == 0
    assert doc["est_spend_avoided_cached_usd"] == 0.0
    assert set(doc["windows"]) == {"today", "last_7d", "all_time"}
    assert all(w["events"] == 0 for w in doc["windows"].values())


def test_cmd_gain_visual_dashboard_verbose_and_json(tmp_path, monkeypatch, capsys):
    import time

    from ctx.cli import main

    ws = _make_workspace(tmp_path, monkeypatch, "dashboard")
    now = time.time()
    store = Store(ws.workspace_id, workspace_root=ws.root)
    try:
        rows = [
            # Today
            {"ts": now - 10, "op": "run", "raw_bytes": 1_600_000, "emitted_bytes": 4_000},
            # 3 days ago
            {"ts": now - 3 * 86400, "op": "search", "raw_bytes": 400_000, "emitted_bytes": 8_000},
            # 20 days ago
            {"ts": now - 20 * 86400, "op": "get", "raw_bytes": 200_000, "emitted_bytes": 40_000},
            # Legacy missing ts
            {"op": "run", "raw_bytes": 100_000, "emitted_bytes": 2_000},
            # Non-byte resolver plan receipt (filtered)
            {"ts": now - 5, "op": "plan", "plan_id": "p1", "mode": "digest", "reasons": ["big"]},
        ]
        tpath = store.audit_dir / "telemetry.jsonl"
        tpath.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    finally:
        store.close()

    # 1. Default CLI output
    rc = main(["--workspace", str(ws.root), "gain"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[ctx gain" in out
    assert "Today" in out
    assert "Last 7 days" in out
    assert "All time" in out
    assert "█" in out
    assert "in / $" in out and "cached" in out
    assert "~4 B/tok heuristic; hot-cache savings use cache-read rate" in out
    assert "bytes raw" not in out
    assert "2,300,000" not in out
    assert "input-priced" in out
    assert "no model seen yet" in out
    assert "/Mtok in" in out
    assert "ctx wrap" in out
    for vendor_model in ("sonnet", "haiku"):
        assert vendor_model not in out

    # 2. Verbose breakdown via cmd_gain
    rc_v = cmd_gain(ws, SimpleNamespace(as_json=False, verbose=True))
    assert rc_v == 0
    out_v = capsys.readouterr().out
    by_verb_section = out_v.split("by verb:\n", 1)[1]
    assert "run" in by_verb_section
    assert "tok" in by_verb_section
    assert "in / $" in by_verb_section and "cached" in by_verb_section

    # 3. Structured JSON (`ctx.gain/v1`) preserves legacy keys + adds windows & cached spend
    rc_j = main(["--workspace", str(ws.root), "gain", "--json"])
    assert rc_j == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["schema"] == "ctx.gain/v1"
    for required_key in (
        "workspace_id",
        "events",
        "raw_bytes",
        "emitted_bytes",
        "compression_ratio",
        "est_tokens_saved",
        "est_spend_avoided_usd",
        "est_spend_avoided_cached_usd",
        "model",
        "rate_per_mtok_in",
        "rate_per_mtok_cache_read",
        "windows",
        "by_verb",
    ):
        assert required_key in doc
    assert doc["events"] == 4  # plan receipt excluded
    assert "plan" not in doc["by_verb"]
    assert doc["windows"]["today"]["events"] == 1
    assert doc["windows"]["last_7d"]["events"] == 2
    assert doc["windows"]["all_time"]["events"] == 4
    assert doc["est_spend_avoided_cached_usd"] == round(
        doc["est_tokens_saved"] * doc["rate_per_mtok_cache_read"] / 1e6, 4
    )
    assert doc["est_spend_avoided_cached_usd"] < doc["est_spend_avoided_usd"]

    # 4. Known session model uses that model's input & cache_read rates
    monkeypatch.setattr("ctx.engagement.session_model", lambda _root: "gemini-4-carbon")
    rc_m = cmd_gain(ws, SimpleNamespace(as_json=False, verbose=False))
    assert rc_m == 0
    out_m = capsys.readouterr().out
    assert "gemini-4-carbon" in out_m
    assert "$4/Mtok in" in out_m
    assert "$0.2/Mtok cached" in out_m


def test_admin_module_keeps_only_allowed_module_scope_imports():
    """Mirrors tests/test_cli_dispatch.py:138 invariant for admin.py."""
    allowed = {"__future__", "sys", "ctx.commands.emit"}
    admin_path = REPO_ROOT / "src" / "ctx" / "commands" / "admin.py"
    tree = ast.parse(admin_path.read_text(encoding="utf-8"))
    offenders = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            offenders += [a.name for a in node.names if a.name not in allowed]
        elif isinstance(node, ast.ImportFrom) and node.module not in allowed:
            offenders.append(node.module)
    assert not offenders, f"admin.py has forbidden module-scope imports: {offenders}"


# ---------------------------------------------- safe global skill preservation
def test_install_global_preserves_unmanaged_skill_and_respects_force(tmp_path: Path):
    home = tmp_path / "home"
    skill_path = home / ".gemini" / "skills" / "ctx-harness" / "SKILL.md"
    skill_path.parent.mkdir(parents=True, exist_ok=True)
    custom_body = "---\nname: ctx-harness\n---\n# My rich custom skill\nDo not clobber me.\n"
    skill_path.write_text(custom_body, encoding="utf-8")

    # Default install_global preserves unmanaged SKILL.md
    lines = install_global(exe="/usr/local/bin/ctx", home=home)
    expected_msg = f"global skill: {skill_path} (preserved existing; pass --force to overwrite)"
    assert expected_msg in lines
    assert skill_path.read_text(encoding="utf-8") == custom_body

    # Dry-run also preserves unmanaged SKILL.md
    dry_lines = install_global(exe="/usr/local/bin/ctx", home=home, dry_run=True)
    assert expected_msg in dry_lines
    assert skill_path.read_text(encoding="utf-8") == custom_body

    # force=True with dry_run=True reports dry-run without touching file
    dry_force_lines = install_global(exe="/usr/local/bin/ctx", home=home, dry_run=True, force=True)
    assert f"global skill: {skill_path} (dry-run)" in dry_force_lines
    assert skill_path.read_text(encoding="utf-8") == custom_body

    # force=True overwrites with managed template containing marker
    force_lines = install_global(exe="/usr/local/bin/ctx", home=home, force=True)
    assert f"global skill: {skill_path} (synced)" in force_lines
    synced_text = skill_path.read_text(encoding="utf-8")
    assert _GLOBAL_SKILL_MARKER in synced_text
    assert synced_text == _GLOBAL_SKILL_MD

    # Subsequent update to a managed skill (marker present) syncs without needing force=True
    stale_managed = f"---\nname: ctx-harness\n---\n{_GLOBAL_SKILL_MARKER}\nold body\n"
    skill_path.write_text(stale_managed, encoding="utf-8")
    refresh_lines = install_global(exe="/usr/local/bin/ctx", home=home)
    assert f"global skill: {skill_path} (synced)" in refresh_lines
    assert skill_path.read_text(encoding="utf-8") == _GLOBAL_SKILL_MD


# ------------------------------------------------------- scripts/install.sh
def _make_fake_bin(tmp_path: Path, name: str, binaries: tuple[str, ...]) -> Path:
    bin_dir = tmp_path / f"bin-{name}"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for binary in binaries:
        p = bin_dir / binary
        p.write_text("#!/usr/bin/env sh\nexit 0\n", encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bin_dir


def test_install_sh_exists_executable_and_passes_sh_syntax():
    assert INSTALL_SH.is_file()
    assert os.access(INSTALL_SH, os.X_OK), "scripts/install.sh must be executable (+x)"
    res = subprocess.run(["sh", "-n", str(INSTALL_SH)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


@pytest.mark.parametrize(
    ("only_tool", "expected_cmd"),
    [
        ("uv", "uv tool install --upgrade ctx-harness[full]"),
        ("pipx", "pipx install --force ctx-harness[full]"),
        ("python3", "python3 -m pip install --user --upgrade ctx-harness[full]"),
    ],
)
def test_install_sh_dry_run_installer_chain(tmp_path: Path, only_tool: str, expected_cmd: str):
    fake_bin = _make_fake_bin(tmp_path, only_tool, (only_tool,))
    fake_home = tmp_path / f"home-{only_tool}"
    fake_home.mkdir()
    env = {"PATH": str(fake_bin), "HOME": str(fake_home)}

    res = subprocess.run(
        ["/bin/sh", str(INSTALL_SH), "--dry-run"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert f"[dry-run] {expected_cmd}" in res.stdout
    assert "[dry-run] ctx setup --global" in res.stdout
    assert "[dry-run] ctx tools install --auto" in res.stdout
    assert "ctx doctor --antigravity" in res.stdout
    assert "ctx gain" in res.stdout
    assert ".local/bin" in res.stdout


def test_install_sh_dry_run_flags_version_extra_and_skips(tmp_path: Path):
    fake_bin = _make_fake_bin(tmp_path, "uv-flags", ("uv",))
    fake_home = tmp_path / "home-flags"
    fake_home.mkdir()
    env = {"PATH": str(fake_bin), "HOME": str(fake_home)}

    # --no-setup --no-tools --version 1.1.0
    res = subprocess.run(
        ["/bin/sh", str(INSTALL_SH), "--dry-run", "--no-setup", "--no-tools", "--version", "1.1.0"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert "[dry-run] uv tool install --upgrade ctx-harness[full]==1.1.0" in res.stdout
    assert "ctx setup --global" not in res.stdout
    assert "ctx tools install --auto" not in res.stdout
    assert "ctx doctor --antigravity" in res.stdout
    assert "ctx gain" in res.stdout

    # --extra none + CTX_VERSION env var
    env_ver = dict(env, CTX_VERSION="1.1.0")
    res_min = subprocess.run(
        ["/bin/sh", str(INSTALL_SH), "--dry-run", "--extra", "none", "--no-setup", "--no-tools"],
        capture_output=True,
        text=True,
        env=env_ver,
    )
    assert res_min.returncode == 0, res_min.stderr + res_min.stdout
    assert "[dry-run] uv tool install --upgrade ctx-harness==1.1.0" in res_min.stdout

    # --help works even under stripped PATH
    res_help = subprocess.run(
        ["/bin/sh", str(INSTALL_SH), "--help"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert res_help.returncode == 0, res_help.stderr
    assert "--version" in res_help.stdout
    assert "--extra" in res_help.stdout
    assert "--no-setup" in res_help.stdout
    assert "--no-tools" in res_help.stdout
    assert "--dry-run" in res_help.stdout


def test_install_sh_detects_ctx_in_local_bin_and_errors_without_installer(tmp_path: Path):
    # When ctx exists in $HOME/.local/bin, install.sh adds it to PATH and omits missing-PATH hint
    fake_bin = _make_fake_bin(tmp_path, "uv-ctx", ("uv",))
    fake_home = tmp_path / "home-with-ctx"
    local_bin = fake_home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    ctx_shim = local_bin / "ctx"
    ctx_shim.write_text("#!/usr/bin/env sh\nexit 0\n", encoding="utf-8")
    ctx_shim.chmod(ctx_shim.stat().st_mode | stat.S_IXUSR)

    res = subprocess.run(
        ["/bin/sh", str(INSTALL_SH), "--dry-run"],
        capture_output=True,
        text=True,
        env={"PATH": str(fake_bin), "HOME": str(fake_home)},
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert "not currently on PATH" not in res.stdout

    # When no installer exists at all, exit non-zero with clear stderr guidance
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    res_none = subprocess.run(
        ["/bin/sh", str(INSTALL_SH), "--dry-run"],
        capture_output=True,
        text=True,
        env={"PATH": str(empty_bin), "HOME": str(fake_home)},
    )
    assert res_none.returncode == 1
    assert "no supported installer found" in res_none.stderr


# ----------------------------------------- interrogate regressions: admin.py
def test_admin_module_scope_imports_strictly_future_and_sys():
    admin_path = REPO_ROOT / "src" / "ctx" / "commands" / "admin.py"
    tree = ast.parse(admin_path.read_text(encoding="utf-8"))
    found = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            found.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    assert found <= {"__future__", "sys"}, f"unexpected module-scope imports in admin.py: {found}"


def test_load_telemetry_entries_handles_invalid_utf8_bytes(tmp_path: Path):
    path = tmp_path / "telemetry.jsonl"
    raw_bytes = (
        b"\xff\xfe not valid utf-8 or json\n"
        b'{"op": "run", "raw_bytes": 4000, "emitted_bytes": 400}\n'
        b'{"op": "search\xff", "raw_bytes": 2000, "emitted_bytes": 200}\n'
    )
    path.write_bytes(raw_bytes)
    entries = _load_telemetry_entries(path)
    assert len(entries) == 2
    assert entries[0]["op"] == "run"
    assert entries[0]["raw_bytes"] == 4000
    assert "\ufffd" in entries[1]["op"]


def test_parse_ts_rejects_overflow_non_finite_and_bad_types():
    assert _parse_ts(10**400) is None
    assert _parse_ts(float("inf")) is None
    assert _parse_ts(float("-inf")) is None
    assert _parse_ts(float("nan")) is None
    assert _parse_ts("1e400") is None
    assert _parse_ts("inf") is None
    assert _parse_ts("nan") is None
    assert _parse_ts(True) is None
    assert _parse_ts(False) is None
    assert _parse_ts(None) is None
    assert _parse_ts({"a": 1}) is None
    assert _parse_ts([1]) is None
    assert _parse_ts("not-a-float") is None
    assert _parse_ts(1_700_000_000) == 1_700_000_000.0
    assert _parse_ts("1700000000.5") == 1_700_000_000.5


def test_summarize_gain_rejects_corrupt_bytes_and_far_future_windows():
    now = dt.datetime(2026, 11, 15, 14, 0, 0).timestamp()
    price = Price(
        match="test-tier",
        vendor="test",
        tier="standard",
        input=4.0,
        output=20.0,
        cache_write=4.0,
        cache_read=0.40,
    )
    entries = [
        # Valid row today
        {"ts": now - 60, "op": "run", "raw_bytes": 10_000, "emitted_bytes": 1_000},
        # Valid row within 1h clock skew -> counts in today & last_7d
        {"ts": now + 3600.0, "op": "run", "raw_bytes": 2_000, "emitted_bytes": 200},
        # Far-future timestamps -> MUST count ONLY in all_time, NOT today or last_7d
        {"ts": 1e300, "op": "get", "raw_bytes": 4_000, "emitted_bytes": 400},
        {"ts": now + 3601.0, "op": "get", "raw_bytes": 4_000, "emitted_bytes": 400},
        # Overflow timestamp -> _parse_ts returns None -> all_time only
        {"ts": 10**400, "op": "search", "raw_bytes": 4_000, "emitted_bytes": 400},
        # Invalid byte counts (all MUST be skipped cleanly)
        {"ts": now - 10, "op": "run", "raw_bytes": True, "emitted_bytes": 0},
        {"ts": now - 10, "op": "run", "raw_bytes": 1000, "emitted_bytes": False},
        {"ts": now - 10, "op": "run", "raw_bytes": float("inf"), "emitted_bytes": 0},
        {"ts": now - 10, "op": "run", "raw_bytes": float("nan"), "emitted_bytes": 0},
        {"ts": now - 10, "op": "run", "raw_bytes": 100, "emitted_bytes": -5000},
        {"ts": now - 10, "op": "run", "raw_bytes": -100, "emitted_bytes": 0},
        {"ts": now - 10, "op": "run", "raw_bytes": 10**18 + 1, "emitted_bytes": 0},
        {"ts": now - 10, "op": "run", "raw_bytes": 10**400, "emitted_bytes": 0},
        {"ts": now - 10, "op": "run", "raw_bytes": 1e300, "emitted_bytes": 0},
        {"ts": now - 10, "op": "run", "raw_bytes": 1000, "emitted_bytes": 10**18 + 1},
        {"ts": now - 10, "op": "run", "raw_bytes": "", "emitted_bytes": 0},
    ]

    summary = _summarize_gain_events(entries, now=now, price=price, model="test-model")
    assert summary["events"] == 5
    assert summary["windows"]["all_time"]["events"] == 5
    assert summary["windows"]["today"]["events"] == 2
    assert summary["windows"]["last_7d"]["events"] == 2
    assert 0.0 <= summary["saved_pct"] <= 100.0
    for bucket in (*summary["windows"].values(), *summary["by_verb"].values()):
        assert 0.0 <= bucket["saved_pct"] <= 100.0
    # Strict JSON serialization (rejects NaN / Infinity)
    serialized = json.dumps(summary, allow_nan=False)
    assert "Infinity" not in serialized and "NaN" not in serialized


def test_cmd_gain_survives_corrupt_utf8_and_hostile_telemetry_end_to_end(tmp_path, monkeypatch, capsys):
    ws = _make_workspace(tmp_path, monkeypatch, "hostile-gain")
    store = Store(ws.workspace_id, workspace_root=ws.root)
    try:
        tpath = store.audit_dir / "telemetry.jsonl"
        lines = [
            b"\xff\xfe bad utf8 line",
            b'{"ts": 1e300, "op": "get", "raw_bytes": 8000, "emitted_bytes": 1000}',
            b'{"ts": 1e309, "op": "run", "raw_bytes": 100, "emitted_bytes": -5000}',
            b'{"op": "run", "raw_bytes": 1e309, "emitted_bytes": 0}',
            b'{"op": "run", "raw_bytes": ' + (b"9" * 40) + b', "emitted_bytes": 0}',
            b'{"op": "run", "raw_bytes": true, "emitted_bytes": false}',
            b'{"op": "run", "raw_bytes": 10000, "emitted_bytes": 1000}',
        ]
        tpath.write_bytes(b"\n".join(lines) + b"\n")
    finally:
        store.close()

    rc = cmd_gain(ws, SimpleNamespace(as_json=True, verbose=False))
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["events"] == 2
    assert doc["windows"]["today"]["events"] == 0
    assert doc["windows"]["last_7d"]["events"] == 0
    assert doc["windows"]["all_time"]["events"] == 2
    assert doc["raw_bytes"] == 18_000
    assert doc["emitted_bytes"] == 2_000

    rc_cx1 = cmd_gain(ws, SimpleNamespace(as_json=True, verbose=False, wire="cx1"))
    assert rc_cx1 == 0
    out_cx1 = capsys.readouterr().out
    assert out_cx1.strip()
    assert "inf" not in out_cx1.lower()

    rc_txt = cmd_gain(ws, SimpleNamespace(as_json=False, verbose=False))
    assert rc_txt == 0
    out_txt = capsys.readouterr().out
    assert "5100" not in out_txt
    assert "[ctx gain" in out_txt


# ------------------------------------ interrogate regressions: global_setup.py
@pytest.mark.parametrize("payload", ["{broken json", "[1, 2, 3]", '"just a string"'])
def test_install_global_refuses_malformed_hooks_and_mcp_json(tmp_path: Path, payload: str):
    home = tmp_path / "home"
    hooks_path = home / ".gemini" / "config" / "hooks.json"
    mcp_path = home / ".gemini" / "antigravity-cli" / "mcp_config.json"
    hooks_path.parent.mkdir(parents=True, exist_ok=True)
    mcp_path.parent.mkdir(parents=True, exist_ok=True)
    hooks_path.write_text(payload, encoding="utf-8")
    mcp_path.write_text(payload, encoding="utf-8")

    lines = install_global(exe="/usr/local/bin/ctx", home=home)
    assert hooks_path.read_text(encoding="utf-8") == payload
    assert mcp_path.read_text(encoding="utf-8") == payload
    assert any("global hooks: refused" in line and "did not modify" in line for line in lines)
    assert any("global mcp: refused" in line and "did not modify" in line for line in lines)


def test_install_global_refuses_wrong_shape_hooks_and_mcp_fields(tmp_path: Path):
    home = tmp_path / "home"
    hooks_path = home / ".gemini" / "config" / "hooks.json"
    mcp_path = home / ".gemini" / "antigravity-cli" / "mcp_config.json"
    hooks_path.parent.mkdir(parents=True, exist_ok=True)
    mcp_path.parent.mkdir(parents=True, exist_ok=True)
    hooks_raw = json.dumps({"hooks": []})
    mcp_raw = json.dumps({"mcpServers": []})
    hooks_path.write_text(hooks_raw, encoding="utf-8")
    mcp_path.write_text(mcp_raw, encoding="utf-8")

    lines = install_global(exe="/usr/local/bin/ctx", home=home)
    assert hooks_path.read_text(encoding="utf-8") == hooks_raw
    assert mcp_path.read_text(encoding="utf-8") == mcp_raw
    assert any("global hooks: refused" in line for line in lines)
    assert any("global mcp: refused" in line for line in lines)


def test_install_global_refuses_direct_and_parent_symlinks(tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    victims = {}
    for name, body in (
        ("hooks.json", '{"keep": "hooks"}\n'),
        ("mcp_config.json", '{"keep": "mcp"}\n'),
        ("settings.json", '{"keep": "settings"}\n'),
        ("config.toml", 'keep = "config"\n'),
        ("SKILL.md", "keep skill\n"),
    ):
        v = outside / name
        v.write_text(body, encoding="utf-8")
        victims[name] = (v, body)

    # 1. Direct file symlinks (including SKILL.md with force=True)
    home1 = tmp_path / "home-direct"
    targets = {
        "hooks.json": home1 / ".gemini" / "config" / "hooks.json",
        "mcp_config.json": home1 / ".gemini" / "antigravity-cli" / "mcp_config.json",
        "settings.json": home1 / ".gemini" / "antigravity-cli" / "settings.json",
        "config.toml": home1 / ".config" / "ctx" / "config.toml",
        "SKILL.md": home1 / ".gemini" / "skills" / "ctx-harness" / "SKILL.md",
    }
    for name, target in targets.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(victims[name][0])

    lines = install_global(exe="/usr/local/bin/ctx", home=home1, force=True)
    for name, (v, body) in victims.items():
        assert v.read_text(encoding="utf-8") == body, f"clobbered symlink victim {name}"
    for prefix in ("global hooks:", "global mcp:", "global statusline:", "global config:", "global skill:"):
        assert any(line.startswith(prefix) and "refused" in line for line in lines), (prefix, lines)

    # 2. Dangling symlinks must not create files outside target_home
    home_dangling = tmp_path / "home-dangling"
    dangling_targets = []
    for rel in (
        ".gemini/config/hooks.json",
        ".gemini/antigravity-cli/mcp_config.json",
        ".config/ctx/config.toml",
        ".gemini/skills/ctx-harness/SKILL.md",
    ):
        link = home_dangling / rel
        link.parent.mkdir(parents=True, exist_ok=True)
        ext = outside / ("dangling-" + link.name)
        link.symlink_to(ext)
        dangling_targets.append(ext)
    install_global(exe="/usr/local/bin/ctx", home=home_dangling, force=True)
    for ext in dangling_targets:
        assert not ext.exists(), f"created dangling symlink target {ext}"

    # 3. Parent directory symlinks escaping target_home
    home2 = tmp_path / "home-parent"
    home2.mkdir()
    escape_gemini = outside / "escape-gemini"
    escape_config = outside / "escape-config"
    escape_gemini.mkdir()
    escape_config.mkdir()
    (home2 / ".gemini").symlink_to(escape_gemini)
    (home2 / ".config").symlink_to(escape_config)

    lines2 = install_global(exe="/usr/local/bin/ctx", home=home2, force=True)
    assert list(escape_gemini.iterdir()) == []
    assert list(escape_config.iterdir()) == []
    for prefix in ("global hooks:", "global mcp:", "global statusline:", "global config:", "global skill:"):
        assert any(line.startswith(prefix) and "refused" in line for line in lines2), (prefix, lines2)


def test_install_global_and_statusline_quote_exe_with_spaces_and_quotes(tmp_path: Path):
    home = tmp_path / "home"
    tricky_exe = '/opt/my "ctx" tools/it\'s bin/ctx'
    lines = install_global(exe=tricky_exe, home=home)
    assert not any("refused" in line for line in lines), lines

    hooks_path = home / ".gemini" / "config" / "hooks.json"
    hooks_doc = json.loads(hooks_path.read_text(encoding="utf-8"))
    commands: list[str] = []
    for entries in hooks_doc["hooks"].values():
        for entry in entries:
            if "hooks" in entry:
                commands.extend(h["command"] for h in entry["hooks"])
            elif "command" in entry:
                commands.append(entry["command"])
    assert len(commands) >= 4
    for cmd in commands:
        argv = shlex.split(cmd)
        assert argv[0] == tricky_exe
        assert argv[1:3] == ["hook", "antigravity"]

    settings_path = home / ".gemini" / "antigravity-cli" / "settings.json"
    settings_doc = json.loads(settings_path.read_text(encoding="utf-8"))
    assert shlex.split(settings_doc["statusLine"]["command"]) == [tricky_exe, "statusline", "antigravity"]

    mcp_path = home / ".gemini" / "antigravity-cli" / "mcp_config.json"
    mcp_doc = json.loads(mcp_path.read_text(encoding="utf-8"))
    assert mcp_doc["mcpServers"]["ctx"] == {"command": tricky_exe, "args": ["mcp"]}

    # Direct install_antigravity_statusline also preserves multi-token python -P -m ctx form
    py_settings = tmp_path / "py-settings.json"
    install_antigravity_statusline("/usr/bin/python3 -P -m ctx", settings_path=py_settings)
    py_doc = json.loads(py_settings.read_text(encoding="utf-8"))
    assert shlex.split(py_doc["statusLine"]["command"]) == [
        "/usr/bin/python3", "-P", "-m", "ctx", "statusline", "antigravity"
    ]


def test_install_global_hooks_removes_only_ctx_antigravity_hooks(tmp_path: Path):
    home = tmp_path / "home"
    hooks_path = home / ".gemini" / "config" / "hooks.json"
    hooks_path.parent.mkdir(parents=True, exist_ok=True)
    seed = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "run_command",
                    "hooks": [{"type": "command", "command": "/usr/local/bin/ctx-webhook-notify --pre"}],
                },
                {
                    "matcher": "Bash",
                    "hooks": [{"type": "command", "command": "/usr/local/bin/ctx hook claude-code pre-tool-use"}],
                },
                {
                    "matcher": "old-ctx",
                    "hooks": [{"type": "command", "command": "/old/bin/ctx hook antigravity pre-tool-use"}],
                },
                {
                    "matcher": "mixed",
                    "hooks": [
                        {"type": "command", "command": "ctx-webhook-notify --keep"},
                        {"type": "command", "command": "/old/bin/ctx hook antigravity pre-tool-use"},
                    ],
                },
            ],
            "SessionStart": [
                {"type": "command", "command": "/usr/local/bin/ctx-webhook-notify --start"},
                {"type": "command", "command": "/old/bin/ctx hook antigravity session-start"},
            ],
        }
    }
    hooks_path.write_text(json.dumps(seed, indent=2), encoding="utf-8")

    # Run twice to prove idempotency as well as preservation.
    install_global(exe="/new/bin/ctx", home=home)
    install_global(exe="/new/bin/ctx", home=home)

    after = json.loads(hooks_path.read_text(encoding="utf-8"))
    pre_cmds = [h["command"] for e in after["hooks"]["PreToolUse"] for h in e.get("hooks", [])]
    assert "/usr/local/bin/ctx-webhook-notify --pre" in pre_cmds
    assert "ctx-webhook-notify --keep" in pre_cmds
    assert "/usr/local/bin/ctx hook claude-code pre-tool-use" in pre_cmds
    assert "/old/bin/ctx hook antigravity pre-tool-use" not in pre_cmds
    assert pre_cmds.count("/new/bin/ctx hook antigravity pre-tool-use") == 1

    start_cmds = [e["command"] for e in after["hooks"]["SessionStart"]]
    assert "/usr/local/bin/ctx-webhook-notify --start" in start_cmds
    assert "/old/bin/ctx hook antigravity session-start" not in start_cmds
    assert start_cmds.count("/new/bin/ctx hook antigravity session-start") == 1


def test_install_global_config_toml_comment_safe_and_fails_closed(tmp_path: Path):
    # 1. Malformed TOML is refused without clobbering
    home_bad = tmp_path / "home-bad"
    cfg_bad = home_bad / ".config" / "ctx" / "config.toml"
    cfg_bad.parent.mkdir(parents=True, exist_ok=True)
    bad_toml = "[store\nbad = [\n"
    cfg_bad.write_text(bad_toml, encoding="utf-8")
    lines_bad = install_global(exe="/usr/local/bin/ctx", home=home_bad)
    assert cfg_bad.read_text(encoding="utf-8") == bad_toml
    assert any("global config: refused" in line and "not valid TOML" in line for line in lines_bad)

    # 2. Commented `# [store]` and `# ledgers = "private"` are ignored; real [store] appended
    home_commented = tmp_path / "home-commented"
    cfg_commented = home_commented / ".config" / "ctx" / "config.toml"
    cfg_commented.parent.mkdir(parents=True, exist_ok=True)
    cfg_commented.write_text(
        '# Example:\n# [store]\n# ledgers = "private"\n[budgets]\ndigest_tokens = 400\n',
        encoding="utf-8",
    )
    install_global(exe="/usr/local/bin/ctx", home=home_commented)
    parsed_c = tomllib.loads(cfg_commented.read_text(encoding="utf-8"))
    assert parsed_c == {"budgets": {"digest_tokens": 400}, "store": {"ledgers": "private"}}
    assert "# [store]" in cfg_commented.read_text(encoding="utf-8")

    # 3. Commented `# ledgers = "private"` inside real `[store]` still adds real key
    home_real = tmp_path / "home-real"
    cfg_real = home_real / ".config" / "ctx" / "config.toml"
    cfg_real.parent.mkdir(parents=True, exist_ok=True)
    cfg_real.write_text(
        '# [store]\n[store]\n# ledgers = "private"\nretention_days = 14\n',
        encoding="utf-8",
    )
    install_global(exe="/usr/local/bin/ctx", home=home_real)
    parsed_r = tomllib.loads(cfg_real.read_text(encoding="utf-8"))
    assert parsed_r == {"store": {"ledgers": "private", "retention_days": 14}}

    # 4. Explicit `ledgers = "repo"` is preserved
    home_repo = tmp_path / "home-repo"
    cfg_repo = home_repo / ".config" / "ctx" / "config.toml"
    cfg_repo.parent.mkdir(parents=True, exist_ok=True)
    cfg_repo.write_text('[store]\nledgers = "repo"\n', encoding="utf-8")
    lines_repo = install_global(exe="/usr/local/bin/ctx", home=home_repo)
    assert tomllib.loads(cfg_repo.read_text(encoding="utf-8")) == {"store": {"ledgers": "repo"}}
    assert any("left unchanged" in line for line in lines_repo)


# ------------------------------------ interrogate regressions: scripts/install.sh
@pytest.mark.parametrize(
    "args",
    [
        ["--version"],
        ["--version", "--dry-run"],
        ["--version", ""],
        ["--version="],
        ["--version=--dry-run"],
        ["--extra"],
        ["--extra", "--dry-run"],
        ["--extra", ""],
        ["--extra="],
        ["--extra=-f"],
    ],
)
def test_install_sh_rejects_missing_or_flag_like_option_values(tmp_path: Path, args: list[str]):
    marker = tmp_path / "uv-ran"
    fake_bin = tmp_path / "bin-canary"
    fake_bin.mkdir(parents=True, exist_ok=True)
    uv_shim = fake_bin / "uv"
    uv_shim.write_text(f"#!/usr/bin/env sh\nprintf ran > '{marker}'\nexit 0\n", encoding="utf-8")
    uv_shim.chmod(uv_shim.stat().st_mode | stat.S_IXUSR)
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    res = subprocess.run(
        ["/bin/sh", str(INSTALL_SH), *args],
        capture_output=True,
        text=True,
        env={"PATH": str(fake_bin), "HOME": str(fake_home)},
    )
    assert res.returncode == 2, (args, res.returncode, res.stdout, res.stderr)
    assert res.stderr.strip(), f"expected error message on stderr for {args}"
    assert not marker.exists(), f"installer executed despite invalid args {args}"


@pytest.mark.parametrize(
    ("extra", "ok"),
    [
        ("none", True),
        ("full", True),
        ("code,map,fast", True),
        ("full,code,map,fast,image,scip,sem,agent,dev", True),
        ("bogus", False),
        ("none,code", False),
        (",code", False),
        ("code,", False),
        ("code,,map", False),
        ("code, map", False),
        ("full];evil", False),
        ("*", False),
    ],
)
def test_install_sh_validates_extra_values(tmp_path: Path, extra: str, ok: bool):
    fake_bin = _make_fake_bin(tmp_path, "extra-val", ("uv",))
    fake_home = tmp_path / "home-extra"
    fake_home.mkdir(exist_ok=True)
    env = {"PATH": str(fake_bin), "HOME": str(fake_home)}

    res_flag = subprocess.run(
        ["/bin/sh", str(INSTALL_SH), "--dry-run", "--no-setup", "--no-tools", "--extra", extra],
        capture_output=True,
        text=True,
        env=env,
    )
    res_env = subprocess.run(
        ["/bin/sh", str(INSTALL_SH), "--dry-run", "--no-setup", "--no-tools"],
        capture_output=True,
        text=True,
        env={**env, "CTX_EXTRA": extra},
    )
    if ok:
        assert res_flag.returncode == 0, res_flag.stderr
        assert res_env.returncode == 0, res_env.stderr
    else:
        assert res_flag.returncode == 2, (extra, res_flag.stdout, res_flag.stderr)
        assert res_flag.stderr.strip()
        assert res_env.returncode == 2, (extra, res_env.stdout, res_env.stderr)
        assert res_env.stderr.strip()


@pytest.mark.parametrize(
    ("version", "ok"),
    [
        ("1.1.0", True),
        ("0.45.0a1", True),
        ("1.0.0.post1+local.1", True),
        ("1.0.0-rc1", True),
        ("v1.0.0", False),
        ("1.0.0;id", False),
        ("1.0.0==2.0", False),
        ("1.0.0 @ https://evil.example/pkg.whl", False),
        ("1.0.0[dev]", False),
        ("1.0.0$(id)", False),
    ],
)
def test_install_sh_validates_version_values(tmp_path: Path, version: str, ok: bool):
    fake_bin = _make_fake_bin(tmp_path, "ver-val", ("uv",))
    fake_home = tmp_path / "home-ver"
    fake_home.mkdir(exist_ok=True)
    env = {"PATH": str(fake_bin), "HOME": str(fake_home)}

    res_flag = subprocess.run(
        ["/bin/sh", str(INSTALL_SH), "--dry-run", "--no-setup", "--no-tools", "--version", version],
        capture_output=True,
        text=True,
        env=env,
    )
    res_env = subprocess.run(
        ["/bin/sh", str(INSTALL_SH), "--dry-run", "--no-setup", "--no-tools"],
        capture_output=True,
        text=True,
        env={**env, "CTX_VERSION": version},
    )
    if ok:
        assert res_flag.returncode == 0, res_flag.stderr
        assert res_env.returncode == 0, res_env.stderr
    else:
        assert res_flag.returncode == 2, (version, res_flag.stdout, res_flag.stderr)
        assert res_flag.stderr.strip()
        assert res_env.returncode == 2, (version, res_env.stdout, res_env.stderr)
        assert res_env.stderr.strip()
