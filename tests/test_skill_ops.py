"""`ctx skill` (CLI) and the skill_search / skill_load MCP ops.

Hermetic: catalog under ``$CTX_CATALOG_HOME`` in tmp; no server is run.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from argparse import Namespace
from pathlib import Path

import pytest

from conftest import make_store, make_ws
from test_skill_catalog import server_record, write_skill

SRC = Path(__file__).resolve().parent.parent / "src"


@pytest.fixture()
def cat_env(tmp_path, monkeypatch, state_home, workspace_dir):
    import ctx.surface as surface

    monkeypatch.setattr(surface, "skill_roots", lambda ws, home=None: [], raising=False)
    cat = tmp_path / "catalog"
    monkeypatch.setenv("CTX_CATALOG_HOME", str(cat))
    write_skill(cat / "skills", "antigravity--dstack", "dstack",
                "Design engineering and art-direction: blind-eye critique of visual design.",
                body="# dstack\n" + "Grammar-lock the design contract.\n" * 400)
    write_skill(cat / "skills", "antigravity--pstack", "pstack", "Engineering skill stack: arena, swarm.")
    servers = cat / "sdk" / "servers"
    servers.mkdir(parents=True)
    (servers / "github.json").write_text(json.dumps(server_record()), encoding="utf-8")
    return {"cat": cat, "ws": workspace_dir}


def _ctx(env_ws, *args):
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    p = subprocess.run([sys.executable, "-P", "-m", "ctx", "--workspace", str(env_ws), *args],
                       cwd=env_ws, env=env, capture_output=True, text=True, timeout=120)
    return p.returncode, p.stdout, p.stderr


# -------------------------------------------------------------------- CLI
def test_cli_search_ranks_and_points_at_load(cat_env):
    code, out, err = _ctx(cat_env["ws"], "skill", "search", "design", "critique")
    assert code == 0, err
    first = [ln for ln in out.splitlines() if ln.startswith("1. ")][0]
    assert "catalog:catalog:dstack" in first
    assert "ctx skill load catalog:catalog:dstack" in out


def test_cli_search_json_and_list(cat_env):
    code, out, _ = _ctx(cat_env["ws"], "skill", "search", "issue", "--json", "--limit", "1")
    rows = json.loads(out)
    assert code == 0 and len(rows) == 1
    assert rows[0]["kind"] == "mcp_sdk" and rows[0]["sdk_import"] == "from ctx_sdk import github"
    code, out, _ = _ctx(cat_env["ws"], "skill", "list")
    assert code == 0 and "generated:catalog:mcp-github" in out and "catalog:catalog:pstack" in out


def test_cli_load_sdk_prints_recipe(cat_env):
    code, out, _ = _ctx(cat_env["ws"], "skill", "load", "generated:catalog:mcp-github")
    assert code == 0
    assert "from ctx_sdk import github" in out and "confirm=True required" in out


def test_cli_load_body_is_bounded_and_unknown_is_typed(cat_env):
    code, out, _ = _ctx(cat_env["ws"], "skill", "load", "dstack")
    assert code == 0 and "Grammar-lock" in out
    assert len(out) < 400 * len("Grammar-lock the design contract.\n")  # result budget cut it
    code, _out, err = _ctx(cat_env["ws"], "skill", "load", "nosuch")
    assert code == 2 and "ctx skill load: unknown skill" in err


def test_sdk_build_without_generator_is_a_typed_error(cat_env, monkeypatch, capsys):
    from ctx.commands.skills import cmd_skill

    monkeypatch.setitem(sys.modules, "ctx.mcp_sdk", None)  # import raises ImportError
    ws = make_ws(cat_env["ws"])
    ns = Namespace(skill_cmd="sdk-build", server=None, anvil="auto", skill_json=False)
    assert cmd_skill(ws, ns) == 2
    assert "SDK generator unavailable" in capsys.readouterr().err


def test_sdk_build_reports_generator_rows(cat_env, monkeypatch, capsys):
    import types

    from ctx.commands.skills import cmd_skill

    seen = {}

    def build_all(workspace, *, servers=None, use_anvil="auto"):
        seen.update(workspace=workspace, servers=servers, use_anvil=use_anvil)
        return [{"name": "github", "status": "built", "reason": "", "tools": ["a", "b"]},
                {"name": "remote", "status": "skipped", "reason": "not stdio", "tools": []}]

    monkeypatch.setitem(sys.modules, "ctx.mcp_sdk", types.SimpleNamespace(build_all=build_all))
    ws = make_ws(cat_env["ws"])
    ns = Namespace(skill_cmd="sdk-build", server=["github"], anvil="never", skill_json=False)
    assert cmd_skill(ws, ns) == 0
    out = capsys.readouterr().out
    assert "github: built (2 tools)" in out and "remote: skipped — not stdio" in out
    assert seen == {"workspace": ws.root, "servers": ["github"], "use_anvil": "never"}


# -------------------------------------------------------------------- MCP
def _mcp(cat_env, args):
    from ctx.mcp import dispatch_bounded

    ws = make_ws(cat_env["ws"])
    return dispatch_bounded(ws, make_store(ws), args)


def test_mcp_ops_are_declared_and_glossed():
    from ctx.mcp import TOOL_SCHEMA

    enum = TOOL_SCHEMA["inputSchema"]["properties"]["op"]["enum"]
    assert "skill_search" in enum and "skill_load" in enum
    assert "skill_search (" in TOOL_SCHEMA["description"]


def test_mcp_skill_search_and_load(cat_env):
    out = _mcp(cat_env, {"op": "skill_search", "options": {"query": "design critique"}})
    assert out.splitlines()[1].startswith("1. catalog:catalog:dstack")
    out = _mcp(cat_env, {"op": "skill_load", "options": {"id": "generated:catalog:mcp-github"}})
    assert "github.create_issue(*, repo: str, title: str" in out


def test_mcp_skill_load_honours_max_tokens(cat_env):
    small = _mcp(cat_env, {"op": "skill_load", "options": {"id": "dstack"}, "maxTokens": 64})
    big = _mcp(cat_env, {"op": "skill_load", "options": {"id": "dstack"}, "maxTokens": 4000})
    assert len(small) < len(big)
    assert len(small.encode()) < 64 * 4 + 400  # budget plus truncation metadata
    assert "[ctx:truncated" in small and "next: read " in small and small.rstrip().endswith("by explicit line ranges")


def test_mcp_skill_search_limit_is_capped(cat_env):
    out = _mcp(cat_env, {"op": "skill_search", "options": {"query": "skill design issue", "limit": 999}})
    assert out.startswith("[ctx skill search")
    out0 = _mcp(cat_env, {"op": "skill_search", "options": {"query": "design", "limit": 0}})
    assert "· 0 of" in out0


@pytest.mark.parametrize("args, msg", [
    ({"op": "skill_search", "options": {}}, "requires options.query"),
    ({"op": "skill_load", "options": {}}, "requires options.id"),
    ({"op": "skill_load", "options": {"id": "nosuch"}}, "unknown skill"),
])
def test_mcp_skill_ops_errors_are_typed(cat_env, args, msg):
    from ctx.retrieval import RetrievalError

    with pytest.raises(RetrievalError, match=msg):
        _mcp(cat_env, args)
