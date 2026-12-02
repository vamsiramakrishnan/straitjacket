"""Acceptance: `--surface hierarchical` alters each host's configuration
before the session starts and leaves the originals byte-identical after it
ends (also on a non-zero exit and on an exception). No real agent runs: fake
`claude` / `codex` / `agy` scripts on PATH record what they were given."""

from __future__ import annotations

import json
import os
import stat
from argparse import Namespace
from pathlib import Path

import pytest

from ctx import surface
from ctx import surface_launch as sl
from ctx import surface_quarantine as sq

_ENV_VARS = ("CLAUDE_CONFIG_DIR", "ENABLE_TOOL_SEARCH", "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS",
             "ANTHROPIC_BASE_URL", "SLASH_COMMAND_TOOL_CHAR_BUDGET", "CODEX_HOME",
             "CTX_WRAP_NO_TOOL_DIET", "CTX_WRAP_NO_DISCIPLINE", "XDG_CONFIG_HOME")
SECRET = "s3cret-token-never-printed"
CTX = "/opt/bin/ctx"


def _home() -> Path:
    return Path(os.environ["HOME"])


def _snap(root: Path) -> dict[str, tuple]:
    out: dict[str, tuple] = {}
    if not root.exists():
        return out
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        if p.is_symlink():
            out[rel] = ("L", os.readlink(p))
        elif p.is_file():
            out[rel] = ("F", p.read_bytes(), stat.S_IMODE(p.stat().st_mode))
        else:
            out[rel] = ("D",)
    return out


def _skill(root: Path, name: str) -> None:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {name} does things.\n---\n"
                                + "Step. " * 50, encoding="utf-8")


def _exe(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    for v in _ENV_VARS:
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(surface, "MANAGED_MCP_PATHS", (str(tmp_path / "no-managed.json"),))
    cat = tmp_path / "catalog"
    monkeypatch.setenv("CTX_CATALOG_HOME", str(cat))
    try:
        import ctx.skill_catalog as skc

        monkeypatch.setattr(skc, "catalog_home", lambda: cat)
    except ImportError:
        pass
    rec = tmp_path / "rec"
    rec.mkdir()
    bin_dir = tmp_path / "bin"
    _exe(bin_dir / "claude", f"""if [ "$1" = "--help" ]; then echo "usage: claude [--settings <file>]"; exit 0; fi
printf '%s\\n' "$@" > {rec}/argv.txt
prev=""
for a in "$@"; do
  if [ "$prev" = "--settings" ]; then cat "$a" > {rec}/settings.json; fi
  if [ "$prev" = "--mcp-config" ]; then cat "$a" > {rec}/mcp.json; fi
  prev="$a"
done
exit ${{FAKE_RC:-0}}
""")
    _exe(bin_dir / "codex", f"""printf '%s\\n' "$@" > {rec}/argv.txt
echo "$CODEX_HOME" > {rec}/codex_home
cat "$CODEX_HOME/config.toml" > {rec}/config.toml
ls -A "$CODEX_HOME" > {rec}/ls.txt
readlink "$CODEX_HOME/auth.json" > {rec}/auth_link
stat -c %a "$CODEX_HOME" > {rec}/mode
exit ${{FAKE_RC:-0}}
""")
    _exe(bin_dir / "agy", f"""printf '%s\\n' "$@" > {rec}/argv.txt
ls -A "$HOME/.gemini/skills" > {rec}/skills.txt
cat "$HOME/.gemini/antigravity-cli/mcp_config.json" > {rec}/mcp.json
exit ${{FAKE_RC:-0}}
""")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return rec


@pytest.fixture()
def ws(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    return root


def _receipt(ws: Path) -> dict:
    return json.loads((ws / sl.RECEIPT_FILE).read_text())


# ================================================================ claude
def _claude_fixture(ws: Path) -> None:
    for n in ("alpha", "ctx-harness", "mine"):
        _skill(_home() / ".claude" / "skills", n)
    _skill(ws / ".claude" / "skills", "beta")
    (_home() / ".claude" / "settings.json").write_text(json.dumps(
        {"skillOverrides": {"mine": "name-only"}}))
    _skill(_home() / ".claude" / "plugins" / "cache" / "mk" / "plug" / "1" / "skills", "plugskill")
    (ws / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "github": {"command": "gh-mcp", "env": {"TOKEN": SECRET}},
        "fs": {"command": "fs-mcp"}}}))
    (ws / ".claude").mkdir(exist_ok=True)
    (ws / ".claude" / "settings.local.json").write_text(
        json.dumps({"enableAllProjectMcpServers": True}))


def test_claude_hidden_skills_off_only_ctx_mcp_and_zero_residue(ws, env):
    from ctx.wrap import wrap_claude

    _claude_fixture(ws)
    home_before = _snap(_home())
    assert wrap_claude(ws, ["-p", "x"], CTX, surface="hierarchical") == 0
    ov = json.loads((env / "settings.json").read_text())["skillOverrides"]
    assert ov == {"alpha": "off", "beta": "off", "mine": "name-only"}   # user override wins
    assert json.loads((env / "mcp.json").read_text()) == {
        "mcpServers": {"ctx": {"command": CTX, "args": ["mcp"]}}}
    argv = (env / "argv.txt").read_text().splitlines()
    i = argv.index("--mcp-config")
    assert argv[i + 2] == "--strict-mcp-config" and not os.path.exists(argv[i + 1])
    assert _snap(_home()) == home_before
    hier = _receipt(ws)["hierarchical"]
    assert hier["skills_hidden"] == ["alpha", "beta"]
    assert hier["mcp_hidden"] == ["fs", "github"]
    assert any("plugskill" in r["item"] for r in hier["residual"])
    assert SECRET not in (ws / sl.RECEIPT_FILE).read_text()


def test_claude_config_default_selects_hierarchical(ws, env):
    from ctx.wrap import wrap_claude

    _claude_fixture(ws)
    (ws / "ctx.toml").write_text('version = 1\n[surface]\nwrap = "hierarchical"\n')
    assert wrap_claude(ws, ["-p", "x"], CTX) == 0
    assert json.loads((env / "settings.json").read_text())["skillOverrides"]["alpha"] == "off"
    assert _receipt(ws)["mode"] == "hierarchical"


def test_claude_hierarchical_fails_closed(ws, env, monkeypatch, capfd):
    from ctx.wrap import wrap_claude

    monkeypatch.setattr(sl, "plan_claude_launch", lambda *a, **k: 1 / 0)
    assert wrap_claude(ws, ["-p", "x"], CTX, surface="hierarchical") == 2
    assert not (env / "argv.txt").exists()
    assert "refusing to launch" in capfd.readouterr().err


# ================================================================ codex
def _codex_fixture(ws: Path) -> Path:
    home = _home() / ".codex"
    home.mkdir(parents=True)
    (home / "config.toml").write_text(
        'model = "gpt-x"\n\n[mcp_servers.github]\ncommand = "gh-mcp"\n\n'
        f'[mcp_servers.github.env]\nTOKEN = "{SECRET}"\n\n'
        '[mcp_servers.ctx-harness]\ncommand = "ctx"\nargs = ["mcp"]\n\n[tui]\ntheme = "dark"\n')
    (home / "auth.json").write_text('{"token": "t"}')
    _skill(home / "skills", "legacy")
    _skill(ws / ".agents" / "skills", "repo-skill")
    _skill(ws / ".agents" / "skills", "ctx-harness")
    _skill(_home() / ".agents" / "skills", "user-skill")
    return home


@pytest.mark.parametrize("rc", [0, 3])
def test_codex_shadow_home_reduced_and_removed(ws, env, monkeypatch, rc):
    import tomllib

    from ctx.wrap import wrap_codex_hierarchical

    real = _codex_fixture(ws)
    monkeypatch.setenv("FAKE_RC", str(rc))
    before = _snap(_home())
    assert wrap_codex_hierarchical(ws, ["exec", "hi"], CTX) == rc
    seen = tomllib.loads((env / "config.toml").read_text())
    assert set(seen["mcp_servers"]) == {"ctx-harness"}
    assert seen["model"] == "gpt-x" and seen["tui"] == {"theme": "dark"}
    disabled = {Path(c["path"]).parent.name for c in seen["skills"]["config"]
                if c["enabled"] is False}
    assert {"repo-skill", "user-skill"} <= disabled and "ctx-harness" not in disabled
    assert SECRET not in (env / "config.toml").read_text()
    assert (env / "auth_link").read_text().strip() == str(real / "auth.json")
    assert "skills" not in (env / "ls.txt").read_text().split()
    assert (env / "mode").read_text().strip() == "700"
    assert not Path((env / "codex_home").read_text().strip()).exists()   # removed
    assert _snap(_home()) == before                                       # real home untouched
    hier = _receipt(ws)["hierarchical"]
    assert hier["mcp_hidden"] == ["github"]
    assert {"repo-skill", "user-skill", "legacy"} <= set(hier["skills_hidden"])
    assert SECRET not in (ws / sl.RECEIPT_FILE).read_text()


def test_codex_unrewritable_config_is_refused(ws, env, capfd):
    from ctx.wrap import wrap_codex_hierarchical

    home = _home() / ".codex"
    home.mkdir(parents=True)
    (home / "config.toml").write_text('mcp_servers.x.command = "y"\n')
    assert wrap_codex_hierarchical(ws, [], CTX) == 2
    assert not (env / "argv.txt").exists()
    assert "refusing" in capfd.readouterr().err


# ================================================================ antigravity
_MCP_BYTES = (b'{ "mcpServers": {\n   "ctx": {"command": "ctx", "args": ["mcp"]},\n'
              b'   "github": {"command": "gh", "env": {"T": "' + SECRET.encode() + b'"}}\n} }')


def _agy_fixture() -> Path:
    for n in ("ctx-harness", "pstack", "dstack"):
        _skill(_home() / ".gemini" / "skills", n)
    cfg = _home() / ".gemini" / "antigravity-cli" / "mcp_config.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_bytes(_MCP_BYTES)
    return cfg


@pytest.mark.parametrize("rc", [0, 5])
def test_antigravity_swap_is_restored_byte_exact(ws, env, monkeypatch, rc):
    from ctx.wrap import wrap_antigravity_hierarchical

    cfg = _agy_fixture()
    monkeypatch.setenv("FAKE_RC", str(rc))
    before = _snap(_home())
    assert wrap_antigravity_hierarchical(ws, ["-p", "x"], CTX) == rc
    assert (env / "skills.txt").read_text().split() == ["ctx-harness"]
    assert set(json.loads((env / "mcp.json").read_text())["mcpServers"]) == {"ctx"}
    assert _snap(_home()) == before and cfg.read_bytes() == _MCP_BYTES
    assert sq.pending() == []
    hier = _receipt(ws)["hierarchical"]
    assert hier["skills_hidden"] == ["dstack", "pstack"] and hier["mcp_hidden"] == ["github"]
    assert SECRET not in (ws / sl.RECEIPT_FILE).read_text()


def test_antigravity_restored_on_exception(ws, env, monkeypatch):
    import ctx.wrap as wrap_mod

    _agy_fixture()
    before = _snap(_home())

    def boom(*a, **k):
        raise RuntimeError("agent crashed")

    monkeypatch.setattr(wrap_mod, "_run_forwarding_signals", boom)
    with pytest.raises(RuntimeError):
        wrap_mod.wrap_antigravity_hierarchical(ws, [], CTX)
    assert _snap(_home()) == before and sq.pending() == []


def test_stale_session_from_a_crash_is_restored_on_next_wrap(ws, env):
    from ctx.wrap import wrap_antigravity_hierarchical

    cfg = _agy_fixture()
    before = _snap(_home())
    # A launch that died after swapping (no finally ran, its lock is gone).
    sq.swap_file(cfg, b"{}\n", host="antigravity", mode="session")
    sq.quarantine([("antigravity", "user", _home() / ".gemini" / "skills")], mode="session")
    assert sorted(p.name for p in (_home() / ".gemini" / "skills").iterdir()) == ["ctx-harness"]
    assert wrap_antigravity_hierarchical(ws, [], CTX) == 0
    assert set(json.loads((env / "mcp.json").read_text())["mcpServers"]) == {"ctx"}
    assert _snap(_home()) == before and sq.pending() == []


def test_stale_session_is_restored_by_any_wrap(ws, env):
    from ctx.commands.hosts import _recover_stale_sessions

    _agy_fixture()
    before = _snap(_home())
    sq.quarantine([("antigravity", "user", _home() / ".gemini" / "skills")], mode="session")
    _recover_stale_sessions()
    assert _snap(_home()) == before


def test_live_antigravity_session_refuses_a_second(ws, env):
    import fcntl

    from ctx.wrap import wrap_antigravity_hierarchical

    _agy_fixture()
    lock = sq._session_lock_path("antigravity")
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert wrap_antigravity_hierarchical(ws, [], CTX) == 2
    finally:
        os.close(fd)
    assert not (env / "argv.txt").exists()


# ================================================================ dispatch
@pytest.mark.parametrize("host", ["hermes", "omp", "opencode", "dsh"])
def test_unsupported_host_is_refused(ws, monkeypatch, capfd, host):
    from ctx.commands.hosts import cmd_wrap

    monkeypatch.chdir(ws)
    ns = Namespace(host=host, agent_args=["--surface", "hierarchical"], print_config=False,
                   workspace=str(ws))
    assert cmd_wrap(ns) == 2
    assert f"not supported for {host}" in capfd.readouterr().err


def test_cmd_wrap_routes_codex_and_antigravity(ws, monkeypatch):
    import ctx.wrap as wrap_mod
    from ctx.commands.hosts import cmd_wrap

    calls = []
    monkeypatch.setattr(wrap_mod, "wrap_codex_hierarchical",
                        lambda root, args: calls.append(("codex", args)) or 0)
    monkeypatch.setattr(wrap_mod, "wrap_antigravity_hierarchical",
                        lambda root, args: calls.append(("antigravity", args)) or 0)
    monkeypatch.chdir(ws)
    for host in ("codex", "antigravity"):
        ns = Namespace(host=host, agent_args=["--surface=hierarchical", "--", "exec", "hi"],
                       print_config=False, workspace=str(ws))
        assert cmd_wrap(ns) == 0
    assert calls == [("codex", ["exec", "hi"]), ("antigravity", ["exec", "hi"])]


# ================================================================ global
def test_global_hierarchical_quarantine_and_restore(ws, monkeypatch, capsys):
    from ctx.commands.surfaces import cmd_surface
    from ctx.global_setup import quarantine_global_skills

    _agy_fixture()
    _skill(_home() / ".agents" / "skills", "agent-skill")
    before = _snap(_home())
    lines = quarantine_global_skills()
    assert "moved 3 skill(s)" in lines[0] and lines[-1] == "undo: ctx surface restore"
    assert sorted(p.name for p in (_home() / ".gemini" / "skills").iterdir()) == ["ctx-harness"]
    assert not (_home() / ".agents" / "skills" / "agent-skill").exists()
    assert {r["mode"] for r in sq.pending()} == {"persistent"}
    ns = Namespace(surface_cmd="restore", host=None, json=False)
    assert cmd_surface(None, ns) == 0
    assert _snap(_home()) == before
    assert cmd_surface(None, ns) == 0                       # idempotent
    assert "nothing to restore" in capsys.readouterr().out


def test_setup_hierarchical_requires_global(capfd):
    from ctx.commands.hosts import cmd_setup

    ns = Namespace(hosts=None, hierarchical=True, global_install=False, workspace=None)
    assert cmd_setup(ns) == 2
    assert "--hierarchical requires --global" in capfd.readouterr().err
