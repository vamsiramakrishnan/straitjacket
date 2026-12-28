"""The plugins people install from GitHub: generated, valid, and never doubling ctx's own hooks."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from ctx import plugin_host

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "plugins" / "installable"
HOSTS = ("claude-code", "codex", "antigravity")
SH = shutil.which("sh") or "/bin/sh"


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    for name in ("CTX_HOOKS_WIRED", "CLAUDE_PROJECT_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "CTX_BIN"):
        monkeypatch.delenv(name, raising=False)
    ws = tmp_path / "ws"
    (ws / ".git").mkdir(parents=True)
    monkeypatch.chdir(ws)
    return h


# ------------------------------------------------------------ the files
def test_the_committed_plugins_are_what_the_script_builds():
    r = subprocess.run([sys.executable, str(ROOT / "scripts/build_plugins.py"), "--check"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("host", HOSTS)
def test_nothing_is_left_to_fill_in_and_every_path_exists(host):
    base = OUT / host
    for f in (p for p in base.rglob("*") if p.is_file()):
        text = f.read_text(encoding="utf-8")
        assert "{{" not in text or f.suffix in (".js", ".ts"), f
        for link in re.findall(r"\]\((?!https?:|#)([^)]+)\)", text) if f.suffix == ".md" else ():
            assert (f.parent / link.split("#")[0]).exists(), f"{f}: {link}"
        if f.suffix == ".json":
            json.loads(text)
            for rel in re.findall(r"(?:ROOT\}|\.)(/scripts/[\w.-]+)", text):
                assert (base / rel.lstrip("/")).is_file()


def test_each_plugin_registers_the_stages_ctx_setup_does():
    from ctx.installer import claude_hook_settings

    def stages(path, host):
        return set(re.findall(rf"hook {host} ([a-z-]+)", path.read_text(encoding="utf-8")))

    assert stages(OUT / "claude-code/hooks/hooks.json", "claude-code") == set(
        re.findall(r"hook claude-code ([a-z-]+)", json.dumps(claude_hook_settings("ctx"))))
    assert stages(OUT / "codex/hooks/hooks.json", "codex") == stages(ROOT / "plugins/codex/hooks.json", "codex")
    assert stages(OUT / "antigravity/hooks.json", "antigravity") == stages(
        ROOT / "plugins/antigravity/hooks.json", "antigravity")


def test_the_marketplaces_point_at_the_plugins():
    claude = json.loads((ROOT / ".claude-plugin/marketplace.json").read_text())["plugins"][0]
    codex = json.loads((ROOT / ".agents/plugins/marketplace.json").read_text())["plugins"][0]
    assert (ROOT / claude["source"] / ".claude-plugin/plugin.json").is_file()
    assert (ROOT / codex["source"]["path"] / ".codex-plugin/plugin.json").is_file()


def test_the_price_ratio_in_the_offer_is_the_one_ctx_uses():
    from ctx.pricing import price_for

    js = (ROOT / "plugins/src/fresh.js").read_text(encoding="utf-8")
    five, hour = map(float, re.search(r"'5m': ([\d.]+), '1h': ([\d.]+)", js).groups())
    for model in ("claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5"):
        p = price_for(model)
        assert p.cache_write / p.cache_read == pytest.approx(five)
        assert 2 * p.input / p.cache_read == pytest.approx(hour)


# --------------------------------------------------------- the launcher
def _fake(path: Path, body: str = 'echo "$0 $*"') -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _launch(*args, path="", stdin="{}", cwd=None, **env):
    return subprocess.run([SH, str(ROOT / "plugins/src/ctx.sh"), *args], input=stdin, capture_output=True, text=True,
                          cwd=cwd, env={"HOME": os.environ["HOME"], "PATH": f"{path}:/usr/bin:/bin", **env})


def test_the_launcher_finds_ctx_on_path_then_in_local_bin(home, tmp_path):
    local = _fake(home / ".local/bin/ctx")
    assert _launch("hook", "codex", "session-start").stdout == f"{local} hook codex session-start --plugin\n"
    first = _fake(tmp_path / "bin/ctx")
    assert _launch("mcp", path=str(first.parent)).stdout == f"{first} mcp --bounded-only\n"


def test_a_ctx_inside_the_repository_is_never_run(home, tmp_path):
    ws = tmp_path / "ws"
    _fake(ws / "bin/ctx", "echo PWNED")
    (ws / "sub").mkdir()
    for path in (str(ws / "bin"), "bin", "."):
        assert "PWNED" not in _launch("hook", "claude-code", "pre-tool-use", path=path, cwd=ws / "sub").stdout
    # Antigravity's hook runs in the plugin's folder; the payload names the workspace.
    payload = json.dumps({"toolCall": {"args": {"x": '"cwd":"/elsewhere"'}}, "cwd": str(ws)})
    r = _launch("hook", "antigravity", "pre-tool-use", path=str(ws / "bin"), cwd=tmp_path, stdin=payload)
    assert json.loads(r.stdout) == {"decision": "allow"}


def test_the_payload_reaches_ctx_unchanged(home, tmp_path):
    fake = _fake(tmp_path / "bin/ctx", "cat")
    payload = json.dumps({"cwd": "/x", "t": "a\\n%s \\\\ 'é' $HOME"}, ensure_ascii=False)
    for host in HOSTS:
        assert _launch("hook", host, "post-tool-use", path=str(fake.parent), stdin=payload).stdout == payload


@pytest.mark.parametrize("host", HOSTS)
def test_without_ctx_the_host_goes_on_and_the_session_start_says_why(home, host):
    start = _launch("hook", host, "session-start")
    assert start.returncode == 0 and "uv tool install ctx-harness" in json.dumps(json.loads(start.stdout))
    tool = _launch("hook", host, "pre-tool-use")
    assert tool.returncode == 0
    assert json.loads(tool.stdout) == ({"decision": "allow"} if host == "antigravity" else {})
    assert _launch("mcp").returncode == 127


def test_another_program_called_ctx_cannot_block_every_tool(home, tmp_path):
    other = _fake(tmp_path / "bin/ctx", "echo usage >&2; exit 2")          # exit 2 means "block" to the hosts
    for host in HOSTS:
        assert _launch("hook", host, "pre-tool-use", path=str(other.parent)).returncode == 1


# --------------------------------------------------- set up twice, run once
def _settings(path: Path, host: str, stages=("PreToolUse",), exe="", **extra):
    exe = exe or str(_fake(Path(os.environ["HOME"]) / "tools/ctx"))
    slugs = plugin_host._STAGES
    table = {s: [{"matcher": "*", "hooks": [{"type": "command", "command": f"{exe} hook {host} {slugs[s]}"}]}]
             for s in stages}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"ctx-harness": table} if host == "antigravity" else {"hooks": table, **extra}))


@pytest.mark.parametrize("host,rel", [
    ("claude-code", "ws/.claude/settings.json"), ("claude-code", "ws/.claude/settings.local.json"),
    ("claude-code", "home/.claude/settings.json"), ("codex", "ws/.codex/hooks.json"),
    ("codex", "home/.codex/hooks.json"), ("antigravity", "home/.gemini/config/hooks.json")])
@pytest.mark.parametrize("exe", ["", "'{home}/a b/ctx'", f"{sys.executable} -P -m ctx"])
def test_hooks_already_set_up_win_stage_by_stage(home, tmp_path, host, rel, exe):
    _fake(home / "a b/ctx")
    exe = exe.replace("{home}", str(home))
    assert not plugin_host.wired_elsewhere(host, "pre-tool-use")
    _settings(tmp_path / rel, host, exe=exe)
    assert plugin_host.wired_elsewhere(host, "pre-tool-use")
    assert not plugin_host.wired_elsewhere(host, "session-start")


def test_a_codex_session_in_a_subfolder_finds_the_project_hooks(home, tmp_path, monkeypatch):
    _settings(tmp_path / "ws/.codex/hooks.json", "codex")
    (tmp_path / "ws/a/b").mkdir(parents=True)
    monkeypatch.chdir(tmp_path / "ws/a/b")
    assert plugin_host.wired_elsewhere("codex", "pre-tool-use")


def test_what_is_not_ctxs_own_hook_does_not_silence_the_plugin(home, tmp_path):
    f = tmp_path / "ws/.claude/settings.json"
    here = _fake(home / "tools/ctx")
    other = _fake(home / "tools/other")
    # The last one is a colleague's path in a committed file: nothing would run, so the plugin must.
    for exe in (f"echo hi; {here}", f"sh {other}", str(other), "/home/colleague/bin/ctx"):
        _settings(f, "claude-code", exe=exe)
        assert not plugin_host.wired_elsewhere("claude-code", "pre-tool-use")
    _settings(f, "claude-code", disableAllHooks=True)
    assert not plugin_host.wired_elsewhere("claude-code", "pre-tool-use")
    for body in ("", "[]", '{"hooks": []}', '{"hooks": {"PreToolUse": [1, {"hooks": 3}]}}'):
        f.write_text(body)
        assert not plugin_host.wired_elsewhere("claude-code", "pre-tool-use")


def _ctx(*args, **env):
    r = subprocess.run([sys.executable, "-P", "-m", "ctx", *args], input='{"tool_name": "Bash", "tool_input": {"command": "ls"}}',
                       capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(ROOT / "src"), **env})
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_a_hook_that_steps_aside_gives_no_opinion(home):
    assert _ctx("hook", "claude-code", "session-start", "--plugin", CTX_HOOKS_WIRED="claude-code") == {}
    assert _ctx("hook", "antigravity", "pre-tool-use", "--plugin",
                CTX_HOOKS_WIRED="antigravity") == {"decision": "allow"}


def test_the_plugin_asks_first_whether_the_conversation_would_be_carried(home, tmp_path):
    state = str(tmp_path / "state")
    assert _ctx("hook", "claude-code", "carry-ready", "--plugin", CTX_STATE_HOME=state) == {"carry": True}
    assert _ctx("hook", "claude-code", "carry-ready", CTX_STATE_HOME=state, CTX_SESSION_CARRY="off") == {"carry": False}
    (tmp_path / "ws/ctx.toml").write_text('[session]\ncarry = "off"\n')
    assert _ctx("hook", "claude-code", "carry-ready", CTX_STATE_HOME=state) == {"carry": False}


# ------------------------------------------------------ the fresh-start offer
@pytest.mark.skipif(not shutil.which("claude"), reason="needs the Claude Code CLI")
def test_the_fresh_start_offer_in_claude_codes_own_test_kit(tmp_path):
    plugin = tmp_path / "plugin"                 # a copy: the kit writes type files next to the plugin
    shutil.copytree(OUT / "claude-code", plugin)
    (plugin / "tests").mkdir()
    shutil.copy(ROOT / "plugins/src/fresh.test.ts", plugin / "tests/fresh.test.ts")
    r = subprocess.run(["claude", "plugin", "test", str(plugin)], capture_output=True, text=True, timeout=60)
    if "hooks modules are turned off" in r.stdout + r.stderr or "unknown command" in r.stderr:
        pytest.skip("this Claude Code cannot test plugins with modules")
    assert r.returncode == 0 and "5 pass" in r.stdout + r.stderr, r.stdout + r.stderr
