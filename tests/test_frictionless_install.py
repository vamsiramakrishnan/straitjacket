"""Tests for v0.45.0 frictionless packaging, global setup, ctx tools, private
ledgers config, and Antigravity Cloud VM detection."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

import ctx
from ctx.global_setup import apply_git_exclude, install_global
from ctx.hosts import antigravity_cloud_vm_path
from ctx.installer import doctor_checks
from ctx.sessiondir import _force_private_all, ledger_mode_reason
from ctx.tools_install import (
    TOOL_CATALOG,
    detect_repo_languages,
    install_tools,
    render_status_table,
    select_tools,
)
from ctx.workspace import resolve_workspace


def test_version_and_pyproject_extras():
    assert ctx.__version__ == "0.45.0"
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    extras = data["project"]["optional-dependencies"]
    assert any(dep.startswith("ast-grep-cli") for dep in extras["code"])
    assert "full" in extras
    assert any("code" in dep and "scip" in dep for dep in extras["full"])


def test_install_global_merges_and_is_idempotent(tmp_path: Path):
    home = tmp_path / "home"
    # Pre-seed existing user hooks & MCP server to verify merge preserves them.
    hooks_path = home / ".gemini" / "config" / "hooks.json"
    hooks_path.parent.mkdir(parents=True, exist_ok=True)
    hooks_path.write_text(
        json.dumps({"hooks": {"PreToolUse": [{"matcher": "custom", "hooks": [{"command": "echo hi"}]}]}}),
        encoding="utf-8",
    )
    mcp_path = home / ".gemini" / "antigravity-cli" / "mcp_config.json"
    mcp_path.parent.mkdir(parents=True, exist_ok=True)
    mcp_path.write_text(
        json.dumps({"mcpServers": {"other": {"command": "other-mcp", "args": []}}}),
        encoding="utf-8",
    )

    dry_lines = install_global(exe="/usr/local/bin/ctx", home=home, dry_run=True)
    assert any("dry-run" in line for line in dry_lines)
    assert not (home / ".gemini" / "skills" / "ctx-harness" / "SKILL.md").exists()

    lines = install_global(exe="/usr/local/bin/ctx", home=home, dry_run=False)
    assert any("global hooks" in line for line in lines)
    assert any("global mcp" in line for line in lines)
    assert any("global config" in line for line in lines)
    assert any("global skill" in line for line in lines)

    # Verify hooks preserved custom entry and added ctx entry.
    hooks_data = json.loads(hooks_path.read_text(encoding="utf-8"))
    pre = hooks_data["hooks"]["PreToolUse"]
    assert any(e.get("matcher") == "custom" for e in pre)
    assert any("/usr/local/bin/ctx" in json.dumps(e) for e in pre)

    # Verify MCP preserved `other` and added `ctx`.
    mcp_data = json.loads(mcp_path.read_text(encoding="utf-8"))
    assert "other" in mcp_data["mcpServers"]
    assert mcp_data["mcpServers"]["ctx"] == {"command": "/usr/local/bin/ctx", "args": ["mcp"]}

    # Verify global config sets [store] ledgers = "private".
    cfg = (home / ".config" / "ctx" / "config.toml").read_text(encoding="utf-8")
    assert 'ledgers = "private"' in cfg

    # Verify global skill was synced.
    skill = home / ".gemini" / "skills" / "ctx-harness" / "SKILL.md"
    assert skill.is_file()
    assert "name: ctx-harness" in skill.read_text(encoding="utf-8")


def test_apply_git_exclude_is_idempotent(tmp_path: Path):
    (tmp_path / ".git").mkdir()
    msg1 = apply_git_exclude(tmp_path)
    assert msg1 is not None and "+6 entries" in msg1
    exclude = (tmp_path / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert ".agents/plugins/ctx-harness/" in exclude
    assert "ctx.toml" in exclude

    msg2 = apply_git_exclude(tmp_path)
    assert msg2 is not None and "already clean" in msg2


def test_private_ledgers_from_ctx_toml_and_global_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("CTX_PRIVATE_LEDGERS_ALL", raising=False)
    monkeypatch.delenv("CTX_PRIVATE_LEDGER_PREFIXES", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    ws_root = tmp_path / "repo"
    ws_root.mkdir()
    assert _force_private_all(ws_root) is False

    # Global config enables private ledgers.
    g_cfg = tmp_path / "xdg" / "ctx" / "config.toml"
    g_cfg.parent.mkdir(parents=True, exist_ok=True)
    g_cfg.write_text('[store]\nledgers = "private"\n', encoding="utf-8")
    is_priv, reason = ledger_mode_reason(ws_root)
    assert is_priv is True
    assert "private" in reason

    # Repo ctx.toml can override back to repo-local.
    (ws_root / "ctx.toml").write_text('[store]\nledgers = "repo"\n', encoding="utf-8")
    assert _force_private_all(ws_root) is False

    # Env var overrides everything.
    monkeypatch.setenv("CTX_PRIVATE_LEDGERS_ALL", "1")
    assert _force_private_all(ws_root) is True
    monkeypatch.setenv("CTX_PRIVATE_LEDGERS_ALL", "0")
    assert _force_private_all(ws_root) is False


def test_tools_detect_select_and_dry_run(tmp_path: Path):
    (tmp_path / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (tmp_path / "main.go").write_text("package main\n", encoding="utf-8")

    langs = detect_repo_languages(tmp_path)
    assert langs == {"python", "go"}

    auto_specs = select_tools(tmp_path, auto=True)
    names = {s.name for s in auto_specs}
    assert {"ast-grep", "semgrep", "pyright", "gopls", "scip-python", "scip-go"} <= names
    assert "rust-analyzer" not in names

    # Fake PATH where only `uv` and `go` exist.
    fake_which = lambda b: f"/usr/bin/{b}" if b in ("uv", "go") else None
    rc, lines = install_tools(auto_specs, dry_run=True, which=fake_which)
    assert rc == 0
    assert any("uv tool install semgrep" in line for line in lines)
    assert any("uv tool install ast-grep-cli" in line for line in lines)

    table = render_status_table(TOOL_CATALOG, which=fake_which)
    assert "ast-grep" in table and "semgrep" in table


def test_antigravity_cloud_vm_detection_and_doctor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "home"
    (home / ".gemini" / "skills").mkdir(parents=True)
    # antigravity_cloud_vm_path returns either /opt/antigravity (if present on host)
    # or ~/.gemini/skills.
    vm_path = antigravity_cloud_vm_path({"HOME": str(home)})
    assert vm_path is not None

    ws = resolve_workspace(str(tmp_path))
    checks = dict((name, (ok, detail)) for name, ok, detail in doctor_checks(ws, antigravity=True))
    assert "companion tools" in checks
    assert "antigravity mode" in checks
    assert "global hooks" in checks
