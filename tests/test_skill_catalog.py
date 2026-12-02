"""The skill/SDK catalog behind the hierarchical surface (ctx.skill_catalog).

Hermetic: host skill roots are a monkeypatched ``ctx.surface.skill_roots``
pointing at tmp trees, and the catalog home is ``$CTX_CATALOG_HOME``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import NamedTuple

import pytest


class _Root(NamedTuple):
    host: str
    scope: str
    path: Path


def write_skill(root: Path, dirname: str, name: str | None, description: str, body: str = "body\n") -> Path:
    d = root / dirname
    d.mkdir(parents=True, exist_ok=True)
    head = "---\n" + (f"name: {name}\n" if name else "") + f"description: {description}\n---\n"
    (d / "SKILL.md").write_text(head + body, encoding="utf-8")
    return d / "SKILL.md"


def server_record(name="github", tools=None, **extra):
    tools = tools if tools is not None else [
        {"name": "create_issue", "py_name": "create_issue", "description": "Open a new issue in a repository",
         "inputSchema": {"type": "object", "required": ["repo", "title"],
                         "properties": {"repo": {"type": "string"}, "title": {"type": "string"},
                                        "labels": {"type": "array"}}},
         "read_only": False, "destructive": False, "confirm_required": True, "terms": ["bug"]},
        {"name": "list_issues", "py_name": "list_issues", "description": "List issues",
         "inputSchema": {"type": "object", "properties": {"repo": {"type": "string"}}, "required": ["repo"]},
         "read_only": True, "destructive": False, "confirm_required": False, "terms": []},
    ]
    rec = {"schema": "ctx.sdk.server/v1", "name": name, "module": f"ctx_sdk.{name}", "host": "claude",
           "scope": "user", "source": "/x/.claude.json", "transport": "stdio", "argv_sha256": "0" * 64,
           "env_keys": ["GITHUB_TOKEN"], "provenance": "native", "surface_signature": "1" * 64,
           "tools": tools}
    rec.update(extra)
    return rec


@pytest.fixture()
def catalog(tmp_path, monkeypatch):
    cat = tmp_path / "catalog"
    monkeypatch.setenv("CTX_CATALOG_HOME", str(cat))
    return cat


@pytest.fixture()
def roots(tmp_path, monkeypatch):
    """A fake ``skill_roots`` (W1's function may or may not be present)."""
    import ctx.surface as surface

    listed: list[_Root] = []
    monkeypatch.setattr(surface, "skill_roots", lambda ws, home=None: list(listed), raising=False)

    def add(host, scope, rel):
        p = tmp_path / rel
        p.mkdir(parents=True, exist_ok=True)
        listed.append(_Root(host, scope, p))
        return p

    return add


# ------------------------------------------------------------------ paths
def test_catalog_home_precedence(tmp_path, monkeypatch):
    from ctx.skill_catalog import catalog_home

    monkeypatch.delenv("CTX_CATALOG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    assert catalog_home() == tmp_path / "h" / ".local" / "share" / "ctx" / "catalog"
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert catalog_home() == tmp_path / "xdg" / "ctx" / "catalog"
    monkeypatch.setenv("CTX_CATALOG_HOME", str(tmp_path / "explicit"))
    assert catalog_home() == tmp_path / "explicit"


# ------------------------------------------------------------ frontmatter
def test_frontmatter_scalars_quotes_blocks_and_nested_keys():
    from ctx.skill_catalog import parse_frontmatter

    text = (
        "---\nname: \"pstack\"\ndescription: >-\n  Rigorous engineering\n  skill stack.\n"
        "metadata:\n  category: efficiency\nfile_names:\n    - a.md\n    - b.md\n"
        "notes: |\n  line one\n  line two\n---\n# Body\ntext\n"
    )
    meta, body = parse_frontmatter(text)
    assert meta["name"] == "pstack"
    assert meta["description"] == "Rigorous engineering skill stack."
    assert meta["notes"] == "line one\nline two"
    assert "category" not in meta and "metadata" not in meta
    assert body == "# Body\ntext\n"
    assert parse_frontmatter("no header")[0] == {}


# ------------------------------------------------------------------ index
def test_index_reads_host_roots_and_catalog_with_stable_ids(tmp_path, roots, catalog):
    from ctx.skill_catalog import build_index

    user = roots("antigravity", "user", "home/.gemini/skills")
    write_skill(user, "dstack", "dstack", "Design engineering and art-direction critique stack")
    write_skill(user, "nameless", None, "falls back to the directory name")
    write_skill(catalog / "skills", "claude--pstack", "pstack", "engineering skill stack")
    cards = build_index(tmp_path)
    ids = [c["id"] for c in cards]
    assert ids == sorted(ids)
    assert "antigravity:user:dstack" in ids
    assert "antigravity:user:nameless" in ids
    assert "catalog:catalog:pstack" in ids
    pst = next(c for c in cards if c["name"] == "pstack")
    assert pst["quarantined_from"] == "claude"
    assert all(c["schema"] == "ctx.skill/v1" and len(c["summary"]) <= 200 for c in cards)
    assert build_index(tmp_path) == build_index(tmp_path)


def test_index_without_surface_skill_roots_still_reads_the_catalog(tmp_path, catalog, monkeypatch):
    import ctx.surface as surface
    from ctx.skill_catalog import build_index

    monkeypatch.delattr(surface, "skill_roots", raising=False)
    write_skill(catalog / "skills", "codex--x", "x", "only the catalog")
    assert [c["id"] for c in build_index(tmp_path)] == ["catalog:catalog:x"]


def test_duplicate_ids_keep_the_first_root_and_report_the_rest(tmp_path, roots, catalog):
    from ctx.skill_catalog import build_index

    a = roots("agents", "workspace", "ws/.agents/skills")
    b = roots("agents", "workspace", "ws/.agents/plugins/p/skills")
    first = write_skill(a, "lint", "lint", "first")
    second = write_skill(b, "lint", "lint", "second")
    cards = build_index(tmp_path)
    (card,) = [c for c in cards if c["name"] == "lint"]
    assert card["path"] == str(first) and card["summary"] == "first"
    assert card["shadowed"] == [str(second)]


def test_long_description_summary_is_clipped_to_200_chars(tmp_path, roots, catalog):
    from ctx.skill_catalog import build_index

    r = roots("claude", "user", "c/skills")
    write_skill(r, "big", "big", "word " * 200)
    (card,) = build_index(tmp_path)
    assert len(card["summary"]) == 200 and card["summary"].endswith("…")


# ---------------------------------------------------------------- mcp_sdk
def test_server_records_merge_with_generated_skill_cards(tmp_path, roots, catalog):
    from ctx.skill_catalog import build_index

    servers = catalog / "sdk" / "servers"
    servers.mkdir(parents=True)
    (servers / "github.json").write_text(json.dumps(server_record()), encoding="utf-8")
    (servers / "slack.json").write_text(json.dumps(server_record("slack", tools=[])), encoding="utf-8")
    write_skill(catalog / "sdk" / "skills", "mcp-github", "mcp-github", "GitHub issues and pull requests SDK")
    cards = {c["id"]: c for c in build_index(tmp_path)}
    gh = cards["generated:catalog:mcp-github"]
    assert gh["kind"] == "mcp_sdk"
    assert gh["sdk_import"] == "from ctx_sdk import github"
    assert gh["tools"] == ["create_issue", "list_issues"]
    assert gh["summary"] == "GitHub issues and pull requests SDK"
    assert gh["path"].endswith("mcp-github/SKILL.md")
    slack = cards["generated:catalog:mcp-slack"]
    assert slack["sdk_import"] == "from ctx_sdk import slack"
    assert slack["path"].endswith("slack.json")


@pytest.mark.parametrize("bad", [
    {"schema": "ctx.sdk.server/v0"},
    {"module": "os.path"},
    {"module": "ctx_sdk.bad-name"},
    {"name": "../escape"},
])
def test_malformed_server_records_are_skipped_not_guessed(tmp_path, roots, catalog, bad):
    from ctx.skill_catalog import build_index

    servers = catalog / "sdk" / "servers"
    servers.mkdir(parents=True)
    (servers / "x.json").write_text(json.dumps({**server_record(), **bad}), encoding="utf-8")
    (servers / "junk.json").write_text("{not json", encoding="utf-8")
    assert [c for c in build_index(tmp_path) if c["kind"] == "mcp_sdk"] == []


# ---------------------------------------------------------------- ranking
def _ranking_tree(roots, catalog):
    user = roots("antigravity", "user", "home/.gemini/skills")
    write_skill(user, "dstack", "dstack",
                "Rigorous design engineering and art-direction skill stack: blind-eye critique, "
                "pixel-court review of visual design.")
    write_skill(user, "pstack", "pstack", "Rigorous engineering skill stack: arena, swarm, interrogate review.")
    write_skill(user, "web-perf", "web-perf-optimizer", "Website performance audit: LCP, CLS, INP.")
    servers = catalog / "sdk" / "servers"
    servers.mkdir(parents=True)
    (servers / "github.json").write_text(json.dumps(server_record()), encoding="utf-8")


def test_design_critique_ranks_dstack_first_deterministically(tmp_path, roots, catalog):
    from ctx.skill_catalog import search

    _ranking_tree(roots, catalog)
    first = search(tmp_path, "design critique")
    assert first[0]["id"] == "antigravity:user:dstack"
    assert first == search(tmp_path, "design critique")
    assert all("_record" not in r and "_tool_text" not in r for r in first)


def test_tool_names_and_descriptions_rank_sdk_cards(tmp_path, roots, catalog):
    from ctx.skill_catalog import search

    _ranking_tree(roots, catalog)
    top = search(tmp_path, "open an issue")[0]
    assert top["id"] == "generated:catalog:mcp-github" and top["kind"] == "mcp_sdk"


def test_search_limits_and_rejects_an_empty_query(tmp_path, roots, catalog):
    from ctx.skill_catalog import SkillCatalogError, search

    _ranking_tree(roots, catalog)
    assert len(search(tmp_path, "skill stack", limit=1)) == 1
    assert search(tmp_path, "skill stack", limit=0) == []
    assert search(tmp_path, "zzzunmatched") == []
    with pytest.raises(SkillCatalogError):
        search(tmp_path, "  the of ")


def test_ties_break_on_id(tmp_path, roots, catalog):
    from ctx.skill_catalog import search

    r = roots("claude", "user", "c/skills")
    write_skill(r, "b", "bravo", "same words")
    write_skill(r, "a", "alpha", "same words")
    assert [x["id"] for x in search(tmp_path, "same words")] == ["claude:user:alpha", "claude:user:bravo"]


# ------------------------------------------------------------------- load
def test_load_skill_returns_body_and_resource_files(tmp_path, roots, catalog):
    from ctx.skill_catalog import load

    r = roots("antigravity", "user", "g/skills")
    md = write_skill(r, "dstack", "dstack", "design", body="# dstack\nDo the thing.\n")
    (md.parent / "references").mkdir()
    (md.parent / "references" / "grammar.md").write_text("x", encoding="utf-8")
    doc = load(tmp_path, "antigravity:user:dstack")
    assert doc["body"] == "# dstack\nDo the thing."
    assert doc["recipe"] is None
    assert doc["files"] == ["references/grammar.md"]
    assert load(tmp_path, "dstack")["card"]["id"] == "antigravity:user:dstack"  # unique bare name


def test_load_sdk_recipe_lists_signatures_and_confirm_rule(tmp_path, roots, catalog):
    from ctx.skill_catalog import load

    servers = catalog / "sdk" / "servers"
    servers.mkdir(parents=True)
    rec = server_record()
    rec["env"] = {"GITHUB_TOKEN": "ghp_shouldNeverAppear"}  # defensive: never read
    (servers / "github.json").write_text(json.dumps(rec), encoding="utf-8")
    doc = load(tmp_path, "generated:catalog:mcp-github")
    recipe = doc["recipe"]
    assert recipe.splitlines()[0] == "from ctx_sdk import github"
    assert ("github.create_issue(*, repo: str, title: str, labels: list | None = None, confirm=True)"
            "  # mutation — confirm=True required") in recipe
    assert "github.list_issues(*, repo: str)  # read-only" in recipe
    assert "GITHUB_TOKEN" in recipe and "ghp_shouldNeverAppear" not in json.dumps(doc)


def test_load_unknown_and_ambiguous_ids_are_typed_errors(tmp_path, roots, catalog):
    from ctx.skill_catalog import SkillCatalogError, load

    a = roots("claude", "user", "c/skills")
    b = roots("codex", "user", "x/skills")
    write_skill(a, "pstack", "pstack", "one")
    write_skill(b, "pstack", "pstack", "two")
    with pytest.raises(SkillCatalogError, match="pass an id"):
        load(tmp_path, "pstack")
    with pytest.raises(SkillCatalogError, match="did you mean"):
        load(tmp_path, "claude:user:pstak")
    with pytest.raises(SkillCatalogError):
        load(tmp_path, " ")
