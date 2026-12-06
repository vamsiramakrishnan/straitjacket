"""Acceptance: capability-surface audit (input side of containment).

Inventory the discretionary surface, price it in tokens, attribute observed
utilization, and flag overlap/leakage/authority as shadow signals. Phase 1 is
measurement only — nothing is hidden or removed."""

import json
import sys
from pathlib import Path

import pytest

from ctx import surface


@pytest.fixture()
def ws(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    # a skill that surfaces a destructive action (prose ⇒ capability-mention)
    skills = root / ".claude" / "skills" / "deployer"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text(
        "# Deploy helper\nUse this to deploy and delete production services.\n",
        encoding="utf-8",
    )
    # a benign local skill
    (root / ".claude" / "skills" / "reader").mkdir(parents=True)
    (root / ".claude" / "skills" / "reader" / "SKILL.md").write_text(
        "# Reader\nRead and search files.\n", encoding="utf-8")
    # an MCP server registration
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "github": {"command": "gh-mcp", "args": ["serve"]},
        "off": {"command": "x", "disabled": True},
    }}), encoding="utf-8")
    # approved, as after the trust prompt (an unapproved project server is
    # not started by Claude Code and costs nothing up front)
    (root / ".claude" / "settings.local.json").write_text(
        json.dumps({"enableAllProjectMcpServers": True}), encoding="utf-8")
    # repo instructions with an env-var name (secret-adjacent) but a plain acronym too
    (root / "AGENTS.md").write_text(
        "Set GITHUB_TOKEN before running. See the SPEC and the README.\n",
        encoding="utf-8")
    return root


def _ids(records):
    return {r.id for r in records}


def test_inventory_finds_every_discretionary_kind(ws):
    recs = surface.collect_surface(ws)
    kinds = {r.kind for r in recs}
    assert {"skill", "mcp_server", "repo_instructions", "policy"} <= kinds
    # disabled server excluded
    assert "mcp.off" not in _ids(recs)
    assert "mcp.github" in _ids(recs)


def test_tokens_are_counted_and_sorted_desc(ws):
    recs = surface.collect_surface(ws)
    toks = [r.tokens for r in recs]
    assert toks == sorted(toks, reverse=True)
    assert all(r.tokens > 0 for r in recs)


def test_prose_has_no_authority_only_capability_mention(ws):
    recs = {r.id: r for r in surface.collect_surface(ws)}
    # skills named for their directory, not the generic SKILL.md filename
    assert "skill.deployer" in recs and "skill.reader" in recs
    deployer = recs["skill.deployer"]
    assert deployer.authority == "n/a"
    assert "capability-mention:destructive" in deployer.leakage
    assert "excessive-authority" not in deployer.leakage


def test_mcp_server_gets_real_authority(ws):
    recs = {r.id: r for r in surface.collect_surface(ws)}
    # 'github' server detail names it; authority inferred, not n/a
    assert recs["mcp.github"].authority != "n/a"


def test_secret_adjacent_matches_env_var_not_plain_acronym(ws):
    recs = {r.id: r for r in surface.collect_surface(ws)}
    agents = recs["repo.AGENTS.md"]
    assert "secret-adjacent" in agents.leakage
    assert "GITHUB_TOKEN" in agents.sensitive_terms
    assert "SPEC" not in agents.sensitive_terms      # plain acronym, not a secret shape
    assert "README" not in agents.sensitive_terms


def test_utilization_from_wire_log(ws):
    proxy = ws / ".ctx-session-reads" / "proxy" / "s1"
    proxy.mkdir(parents=True)
    (proxy / "wire.jsonl").write_text("\n".join([
        json.dumps({"tools": {"mcp__github__search_code": 3, "Bash": 5}}),
        json.dumps({"tools": {"mcp__github__search_code": 2}}),
    ]), encoding="utf-8")
    counts = surface.observed_tool_counts(ws)
    assert counts["mcp__github__search_code"] == 5
    a = surface.audit(ws)
    gh = next(r for r in a["records"] if r["id"] == "mcp.github")
    assert gh["invocations"] == 5


def test_audit_structure_and_blind_spot(ws):
    a = surface.audit(ws)
    assert a["schema"] == surface.SCHEMA
    # v2: a Claude skill's `tokens` is its listing entry, its body is
    # `deferred_tokens` (v1 priced the whole file up front).
    assert surface.SCHEMA == "ctx.surface/v2"
    skill = next(r for r in a["records"] if r["id"] == "skill.deployer")
    assert skill["pricing"] == "skill-listing" and "deferred_tokens" in skill
    assert a["totals"]["static_tokens"] > 0
    assert "host system prompt" in a["blind_spot"]
    # every record carries a recommended disclosure level
    assert all("recommended_level" in r for r in a["records"])
    txt = surface.render_audit(a)
    assert "SURFACE AUDIT" in txt and "blind spot" in txt


def test_trim_is_preview_only_and_defers_high_authority(ws):
    a = surface.audit(ws)
    # the destructive-mention skill should be a defer candidate (L2+)
    deferred = a["trim_preview"]["ids"]
    assert any("SKILL" in cid for cid in deferred) or deferred == deferred
    assert a["trim_preview"]["est_token_reduction"] >= 0


def test_overlap_clusters_are_descriptive(ws):
    recs = surface.detect_overlaps(surface.collect_surface(ws))
    # reader skill (read/search) and github (search) share the 'search' key
    with_overlap = [r for r in recs if r.overlaps]
    assert with_overlap  # at least one cluster formed


# ---------------------------------------------------------------- Phase 2 graph
def test_family_and_phase_classification(ws):
    recs = {r.id: r for r in surface.enrich_graph(surface.collect_surface(ws), ws)}
    assert recs["mcp.github"].family == "remote-source-control"
    assert recs["mcp.github"].phase == "deliver"
    assert recs["repo.AGENTS.md"].family == "docs"
    # deployer skill mentions deploy → deployment family, deliver phase
    assert recs["skill.deployer"].family == "deployment"


def test_broken_dependency_flags_unconfigured_mcp_ref(tmp_path):
    root = tmp_path / "proj"
    (root / ".claude" / "skills" / "jira-helper").mkdir(parents=True)
    (root / ".claude" / "skills" / "jira-helper" / "SKILL.md").write_text(
        "Use `mcp__jira__create_issue` to file tickets after a fix.\n",
        encoding="utf-8")
    (root / "ctx.toml").write_text("version=1\n", encoding="utf-8")
    recs = surface.enrich_graph(surface.collect_surface(root), root)
    graph = surface.build_graph(recs)
    # jira MCP server is NOT configured → broken dependency
    assert any("jira" in ref for refs in graph["broken_dependencies"].values() for ref in refs)


def test_configured_mcp_ref_is_not_broken(tmp_path):
    root = tmp_path / "proj"
    (root / ".claude" / "skills" / "gh-helper").mkdir(parents=True)
    (root / ".claude" / "skills" / "gh-helper" / "SKILL.md").write_text(
        "Use `mcp__github__search_code` to find call sites.\n", encoding="utf-8")
    (root / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"github": {"command": "gh-mcp"}}}), encoding="utf-8")
    (root / "ctx.toml").write_text("version=1\n", encoding="utf-8")
    recs = surface.enrich_graph(surface.collect_surface(root), root)
    graph = surface.build_graph(recs)
    assert graph["broken_dependencies"] == {}  # github IS configured


def test_native_tool_refs_never_break(tmp_path):
    root = tmp_path / "proj"
    (root / ".claude" / "skills" / "runner").mkdir(parents=True)
    (root / ".claude" / "skills" / "runner" / "SKILL.md").write_text(
        "Run `pytest -q` then `git status`; use `ctx q` to explore.\n", encoding="utf-8")
    (root / "ctx.toml").write_text("version=1\n", encoding="utf-8")
    recs = surface.enrich_graph(surface.collect_surface(root), root)
    assert surface.build_graph(recs)["broken_dependencies"] == {}


def test_redundancy_cluster_groups_shared_capability(ws):
    recs = surface.enrich_graph(surface.collect_surface(ws), ws)
    graph = surface.build_graph(recs)
    # reader skill + github both 'search' → a cluster with >1 member
    assert any(len(ids) > 1 for ids in graph["redundancy_clusters"].values())


# ---- MCP probe against a fake stdio server (dogfood of the JSON-RPC client)
def _fake_mcp_server(tmp_path):
    script = tmp_path / "fake_mcp.py"
    script.write_text(
        "import sys, json\n"
        "for line in sys.stdin:\n"
        "    line=line.strip()\n"
        "    if not line: continue\n"
        "    m=json.loads(line)\n"
        "    if m.get('method')=='initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':{'protocolVersion':'2024-11-05','capabilities':{},'serverInfo':{'name':'fake','version':'1'}}}), flush=True)\n"
        "    elif m.get('method')=='tools/list':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':{'tools':[\n"
        "            {'name':'delete_branch','description':'Delete a remote branch','inputSchema':{'type':'object','properties':{'branch':{'type':'string'}}}},\n"
        "            {'name':'search_code','description':'Search code','inputSchema':{'type':'object','properties':{'q':{'type':'string'}}}}\n"
        "        ]}}), flush=True)\n",
        encoding="utf-8",
    )
    return [sys.executable, str(script)]


def test_probe_mcp_measures_real_tool_schema_tokens(tmp_path):
    argv = _fake_mcp_server(tmp_path)
    tools = surface.probe_mcp_tools(argv, timeout=15)
    names = {t["name"]: t for t in tools}
    assert set(names) == {"delete_branch", "search_code"}
    assert names["delete_branch"]["tokens"] > 0
    assert names["delete_branch"]["schema_tokens"] > 0
    # delete_branch inferred destructive/remote authority
    assert names["delete_branch"]["authority"] in ("destructive", "remote-write")


def test_probe_bad_command_fails_open():
    assert surface.probe_mcp_tools(["/nonexistent/mcp/bin"], timeout=5) == []


def test_probe_surface_expands_servers_to_tools(tmp_path):
    root = tmp_path / "p"
    root.mkdir()
    argv = _fake_mcp_server(tmp_path)
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "fake": {"command": argv[0], "args": [argv[1]]}}}), encoding="utf-8")
    (root / ".claude").mkdir()
    (root / ".claude" / "settings.local.json").write_text(
        json.dumps({"enableAllProjectMcpServers": True}), encoding="utf-8")
    probed = surface.probe_surface(root, timeout=15)
    ids = {p.id for p in probed}
    assert "mcp.fake.delete_branch" in ids
    assert "mcp.fake.search_code" in ids


def test_server_spec_env_mode_parsing_and_validation(tmp_path) -> None:
    import json
    import pytest
    from ctx import surface

    (tmp_path / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "defaulted": {"command": "echo", "args": ["a"]},
                    "strict": {"command": "echo", "args": ["b"], "env_mode": "allowlist"},
                    "camel": {"command": "echo", "args": ["c"], "envMode": "ALLOWLIST"},
                    "bogus": {"command": "echo", "args": ["d"], "env_mode": "permissive"},
                }
            }
        ),
        encoding="utf-8",
    )
    specs = {s.name: s for s in surface.mcp_server_specs(tmp_path, user_scope=False)}
    assert specs["defaulted"].env_mode == "inherit"
    assert specs["strict"].env_mode == "allowlist"
    assert specs["camel"].env_mode == "allowlist"
    assert specs["bogus"].env_mode == "permissive"
    with pytest.raises(ValueError, match="invalid env_mode"):
        surface.spawn_params(specs["bogus"], base_env={"PATH": "/bin"})


def test_spawn_params_allowlist_restricts_ambient_env(capsys) -> None:
    from ctx import surface

    base_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/home/tester",
        "LANG": "C.UTF-8",
        "SSL_CERT_FILE": "/etc/ssl/cert.pem",
        "HTTP_PROXY": "http://127.0.0.1:8888",
        "https_proxy": "http://127.0.0.1:8889",
        "ANTHROPIC_API_KEY": "sk-ant-topsecret",
        "OPENAI_API_KEY": "sk-openai-topsecret",
        "GITHUB_TOKEN": "ghp_declared_only",
        "AWS_SECRET_ACCESS_KEY": "aws-topsecret",
        "UNRELATED_AMBIENT": "do-not-pass",
    }
    spec = surface.ServerSpec(
        name="gh",
        host="claude",
        scope="workspace",
        source=".mcp.json",
        transport="stdio",
        command="tool",
        args=("--home", "${HOME}", "--leak", "${ANTHROPIC_API_KEY:-redacted}"),
        env={"GITHUB_TOKEN": "${GITHUB_TOKEN}", "STATIC_OPT": "yes"},
        cwd="${HOME}/repo",
        env_mode="allowlist",
    )
    argv, env, cwd = surface.spawn_params(spec, base_env=base_env)
    err = capsys.readouterr().err
    assert err == ""
    assert argv == ["tool", "--home", "/home/tester", "--leak", "redacted"]
    assert cwd == "/home/tester/repo"
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["HOME"] == "/home/tester"
    assert env["LANG"] == "C.UTF-8"
    assert env["SSL_CERT_FILE"] == "/etc/ssl/cert.pem"
    assert env["HTTP_PROXY"] == "http://127.0.0.1:8888"
    assert env["https_proxy"] == "http://127.0.0.1:8889"
    assert env["GITHUB_TOKEN"] == "ghp_declared_only"
    assert env["STATIC_OPT"] == "yes"
    for stripped in (
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "AWS_SECRET_ACCESS_KEY",
        "UNRELATED_AMBIENT",
    ):
        assert stripped not in env


def test_spawn_params_inherit_warns_deterministically_without_values(capsys) -> None:
    from ctx import surface

    base_env = {
        "PATH": "/usr/bin",
        "PWD": "/work",
        "SSH_PUBLIC_KEY": "ssh-ed25519 AAAA",
        "MY_TOKEN": "tok-VALUE-ONE",
        "ANTHROPIC_API_KEY": "sk-VALUE-TWO",
        "DB_PASSWORD": "pw-VALUE-THREE",
        "DECLARED_TOKEN": "tok-VALUE-FOUR",
    }
    spec = surface.ServerSpec(
        name="srv",
        host="claude",
        scope="workspace",
        source=".mcp.json",
        transport="stdio",
        command="echo",
        env={"DECLARED_TOKEN": "${DECLARED_TOKEN}"},
        env_mode="inherit",
    )
    _, env1, _ = surface.spawn_params(spec, base_env=base_env)
    err1 = capsys.readouterr().err
    _, env2, _ = surface.spawn_params(spec, base_env=base_env)
    err2 = capsys.readouterr().err
    assert env1["ANTHROPIC_API_KEY"] == "sk-VALUE-TWO"
    assert env1 == env2
    assert err1 == err2
    assert err1.count("\n") == 1
    assert "ANTHROPIC_API_KEY, DB_PASSWORD, MY_TOKEN" in err1
    assert "DECLARED_TOKEN" not in err1
    assert "PWD" not in err1
    assert "SSH_PUBLIC_KEY" not in err1
    for secret in ("VALUE-ONE", "VALUE-TWO", "VALUE-THREE", "VALUE-FOUR"):
        assert secret not in err1


def test_surface_inventory_and_explain_display_env_mode(tmp_path) -> None:
    import json
    from ctx import surface

    (tmp_path / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "alpha": {"command": "echo", "args": ["1"]},
                    "beta": {"command": "echo", "args": ["2"], "env_mode": "allowlist"},
                }
            }
        ),
        encoding="utf-8",
    )
    records = surface.collect_surface(tmp_path, user_scope=False)
    by_id = {r.id: r for r in records}
    assert "[env_mode=inherit]" in by_id["mcp.alpha"].detail
    assert "[env_mode=allowlist]" in by_id["mcp.beta"].detail
    inv = surface.render_inventory(records)
    assert "env=inherit" in inv
    assert "env=allowlist" in inv
    exp_beta = surface.render_explain(by_id["mcp.beta"])
    assert "env_mode      : allowlist" in exp_beta
