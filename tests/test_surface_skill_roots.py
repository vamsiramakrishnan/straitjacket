"""skill_roots() and user-scope discovery across hosts (v1.2.0).

Hermetic: a temp HOME and workspace; HOME, CLAUDE_CONFIG_DIR and CODEX_HOME
are set per test. Nothing outside tmp_path is read."""

import json
from pathlib import Path

import pytest

from ctx import surface
from ctx.surface import SkillRoot, skill_roots

SECRET = "sk-live-DO-NOT-RENDER-0123456789abcdef"


def _skill(root: Path, name: str, desc: str = "A skill.", body: str = "body") -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    p = d / "SKILL.md"
    p.write_text(f"---\nname: {name}\ndescription: {desc}\n---\n{body}\n", encoding="utf-8")
    return p


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    home.mkdir()
    ws.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    return {"home": home, "ws": ws, "tmp": tmp_path}


def test_no_roots_when_nothing_exists(env):
    assert skill_roots(env["ws"]) == []


def test_every_default_root_found_in_order(env):
    h, ws = env["home"], env["ws"]
    for d in (h / ".claude/skills", h / ".codex/skills", h / ".agents/skills",
              h / ".gemini/skills", ws / ".claude/skills", ws / ".agents/skills",
              ws / ".agents/plugins/zeta/skills", ws / ".agents/plugins/alpha/skills"):
        d.mkdir(parents=True)
    (ws / ".agents/plugins/noskills").mkdir(parents=True)  # no skills/ dir: skipped
    roots = skill_roots(ws)
    assert all(isinstance(r, SkillRoot) for r in roots)
    assert [(r.host, r.scope, r.path) for r in roots] == [
        ("claude", "user", h / ".claude/skills"),
        ("codex", "user", h / ".codex/skills"),
        ("agents", "user", h / ".agents/skills"),
        ("antigravity", "user", h / ".gemini/skills"),
        ("claude", "workspace", ws / ".claude/skills"),
        ("agents", "workspace", ws / ".agents/skills"),
        ("antigravity", "workspace", ws / ".agents/plugins/alpha/skills"),
        ("antigravity", "workspace", ws / ".agents/plugins/zeta/skills"),
    ]
    assert skill_roots(ws) == roots  # deterministic


def test_nonexistent_and_file_roots_skipped(env):
    h = env["home"]
    (h / ".gemini").mkdir()
    (h / ".gemini" / "skills").write_text("not a dir", encoding="utf-8")
    (h / ".agents/skills").mkdir(parents=True)
    assert [r.path for r in skill_roots(env["ws"])] == [h / ".agents/skills"]


def test_claude_config_dir_and_codex_home_honored(env, monkeypatch):
    h, tmp = env["home"], env["tmp"]
    (h / ".claude/skills").mkdir(parents=True)  # shadowed by CLAUDE_CONFIG_DIR
    (h / ".codex/skills").mkdir(parents=True)   # shadowed by CODEX_HOME
    cdir, codex = tmp / "claude-cfg", tmp / "codex-home"
    (cdir / "skills").mkdir(parents=True)
    (codex / "skills").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cdir))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    roots = skill_roots(env["ws"])
    assert [(r.host, r.path) for r in roots] == [
        ("claude", cdir / "skills"), ("codex", codex / "skills")]


def test_explicit_home_argument(env, tmp_path):
    other = tmp_path / "other"
    (other / ".gemini/skills").mkdir(parents=True)
    assert skill_roots(env["ws"], home=other) == [
        SkillRoot("antigravity", "user", other / ".gemini/skills")]


def test_workspace_is_home_dedupes_resolved_paths(env):
    h = env["home"]
    (h / ".claude/skills").mkdir(parents=True)
    (h / ".agents/skills").mkdir(parents=True)
    roots = skill_roots(h)
    assert [(r.host, r.scope) for r in roots] == [("claude", "user"), ("agents", "user")]
    # and a symlinked alias of a root is the same root
    (env["ws"] / ".claude").mkdir()
    (env["ws"] / ".claude" / "skills").symlink_to(h / ".claude/skills")
    assert len([r for r in skill_roots(env["ws"]) if r.host == "claude"]) == 1


def test_collect_surface_reads_every_user_root(env):
    h, ws = env["home"], env["ws"]
    _skill(h / ".claude/skills", "c-skill")
    _skill(h / ".codex/skills", "x-skill")
    _skill(h / ".agents/skills", "a-skill")
    _skill(h / ".gemini/skills", "g-skill")
    (h / ".gemini/skills/g-skill/references").mkdir()
    (h / ".gemini/skills/g-skill/references/more.md").write_text("ref\n", encoding="utf-8")
    recs = {r.id: r for r in surface.collect_surface(ws)}
    want = {"skill.c-skill": "claude-user", "skill.x-skill": "codex-user",
            "skill.a-skill": "agents-user", "skill.g-skill": "antigravity-user"}
    for cid, provider in want.items():
        assert recs[cid].provider == provider and recs[cid].scope == "user"
        assert recs[cid].pricing == "skill-listing"
    assert "skill.more" not in recs  # folded into g-skill, not its own capability
    # user_scope=False never reaches user roots
    assert not any(r.scope == "user" for r in surface.collect_surface(ws, user_scope=False))


def test_new_user_roots_emit_one_capability_per_skill_dir(env):
    h = env["home"]
    _skill(h / ".gemini/skills", "g", body="b")
    refs = h / ".gemini/skills/g/references"
    refs.mkdir()
    for i in range(5):
        (refs / f"ref{i}.md").write_text("reference text " * 200, encoding="utf-8")
    (h / ".gemini/skills/g/assets").mkdir()
    (h / ".gemini/skills/g/assets/blob.bin").write_bytes(b"\0" * 10)
    _skill(h / ".codex/skills", "x")
    (h / ".codex/skills/x/notes.md").write_text("n " * 400, encoding="utf-8")
    skills = [r for r in surface.collect_surface(env["ws"]) if r.kind == "skill"]
    assert sorted(r.id for r in skills) == ["skill.g", "skill.x"]
    by = {r.id: r for r in skills}
    assert by["skill.g"].pricing == "skill-listing"
    assert by["skill.g"].deferred_tokens > 5 * 200  # body + five folded refs
    assert by["skill.x"].deferred_tokens >= 100  # body + folded notes.md


def test_claude_user_root_still_lists_resources(env):
    h = env["home"]
    _skill(h / ".claude/skills", "c")
    (h / ".claude/skills/c/reference.md").write_text("ref\n", encoding="utf-8")
    recs = {r.id: r for r in surface.collect_surface(env["ws"])}
    assert recs["skill.c"].provider == "claude-user"
    assert recs["skill.reference"].pricing == "skill-resource"
    assert recs["skill.reference"].provider == "claude-user"


def test_collect_surface_workspace_is_home_counts_once(env):
    h = env["home"]
    _skill(h / ".agents/skills", "once")
    ids = [r.id for r in surface.collect_surface(h) if r.kind == "skill"]
    assert ids == ["skill.once"]


def test_listing_cap_claude_only(env):
    h = env["home"]
    long = "word " * 1000  # ~5,000 chars
    _skill(h / ".claude/skills", "c-long", desc=long)
    _skill(h / ".gemini/skills", "g-long", desc=long)
    recs = {r.id: r for r in surface.collect_surface(env["ws"])}
    assert recs["skill.c-long"].tokens < recs["skill.g-long"].tokens
    assert surface._listing_cap("claude") == surface.SKILL_LISTING_CAP_CHARS
    assert surface._listing_cap("antigravity") is None


def _write_agy_mcp(home: Path, servers: dict) -> Path:
    p = home / ".gemini" / "antigravity-cli" / "mcp_config.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    return p


def test_antigravity_user_mcp_parsed_and_env_never_rendered(env):
    h, ws = env["home"], env["ws"]
    path = _write_agy_mcp(h, {
        "github": {"command": "npx", "args": ["-y", "gh-mcp", "--token", SECRET],
                   "env": {"GITHUB_TOKEN": SECRET}},
        "off": {"command": "x", "disabled": True},
    })
    specs = [s for s in surface.mcp_server_specs(ws) if s.host == "antigravity"]
    assert [(s.name, s.scope, s.source, s.transport) for s in specs] == [
        ("github", "user", str(path), "stdio")]
    assert SECRET not in repr(specs[0])
    assert "GITHUB_TOKEN" in repr(specs[0])
    assert surface.mcp_server_specs(ws, user_scope=False) == []
    recs = surface.collect_surface(ws)
    blob = json.dumps([r.as_dict() for r in recs]) + repr(recs)
    assert "mcp.github" in blob and SECRET not in blob


def test_workspace_plugin_beats_antigravity_user_config(env):
    h, ws = env["home"], env["ws"]
    _write_agy_mcp(h, {"srv": {"command": "user-bin"}})
    plug = ws / ".agents" / "plugins" / "p" / "mcp_config.json"
    plug.parent.mkdir(parents=True)
    plug.write_text(json.dumps({"mcpServers": {"srv": {"command": "ws-bin"}}}), encoding="utf-8")
    specs = [s for s in surface.mcp_server_specs(ws) if s.host == "antigravity"]
    assert [(s.name, s.scope, s.command) for s in specs] == [("srv", "workspace", "ws-bin")]


def test_malformed_antigravity_user_mcp_fails_open(env):
    p = env["home"] / ".gemini" / "antigravity-cli" / "mcp_config.json"
    p.parent.mkdir(parents=True)
    p.write_text("{not json", encoding="utf-8")
    assert [s for s in surface.mcp_server_specs(env["ws"]) if s.host == "antigravity"] == []
