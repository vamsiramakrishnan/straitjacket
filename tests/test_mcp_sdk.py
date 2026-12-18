"""Acceptance: generated Python SDKs for stdio MCP servers (ctx.mcp_sdk +
ctx.sdk_runtime).

The contract under test: every runnable stdio server becomes a lazily
imported ``ctx_sdk.<server>`` module with keyword-only, typed functions; the
``ctx.sdk.server/v1`` record holds env KEYS only; mutation tools refuse
without ``confirm=True`` before anything is spawned; a call re-resolves the
live config and refuses when the argv changed; rebuilds are idempotent and
drop servers that vanished. Hermetic: a fake stdio MCP server, no network.
"""

from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path

import pytest

SECRET = "s3cret-value-never-stored"

# A tiny stdio MCP server. argv: <tools.json> <starts.log>. Every start
# appends a line to the log, so a test can prove nothing was spawned.
FAKE_SERVER = r'''
import json, os, sys
tools_path, log_path = sys.argv[1], sys.argv[2]
with open(log_path, "a", encoding="utf-8") as fh:
    fh.write("start token=%s\n" % ("yes" if os.environ.get("GITHUB_TOKEN") else "no"))
tools = json.load(open(tools_path, encoding="utf-8"))
def reply(mid, result):
    print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}), flush=True)
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    m = json.loads(line); mid = m.get("id"); meth = m.get("method")
    if meth == "initialize":
        reply(mid, {"protocolVersion": "2024-11-05", "capabilities": {},
                    "serverInfo": {"name": "fake", "version": "1"}})
    elif meth == "tools/list":
        reply(mid, {"tools": tools})
    elif meth == "tools/call":
        name = m["params"]["name"]; args = m["params"].get("arguments") or {}
        if name == "explode":
            reply(mid, {"content": [{"type": "text", "text": "kaboom"}], "isError": True})
        elif name == "stats":
            reply(mid, {"content": [{"type": "text", "text": "{}"}],
                        "structuredContent": {"count": 3, "args": args}})
        else:
            reply(mid, {"content": [{"type": "text", "text": name + ":" + json.dumps(args, sort_keys=True)}]})
'''

TOOLS = [
    {"name": "search_code", "description": "Search code. Returns matching lines.",
     "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "required": ["q"],
                     "properties": {"q": {"type": "string", "description": "query text"},
                                    "limit": {"type": "integer"}}}},
    {"name": "create-issue", "description": 'Create an issue """ with \\ odd text.',
     "inputSchema": {"type": "object", "required": ["title"],
                     "properties": {"title": {"type": "string"},
                                    "class": {"type": ["string", "null"]},
                                    "confirm": {"type": "boolean"},
                                    "labels": {"type": "array"}}}},
    {"name": "explode", "description": "Always fails.", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object"}},
    {"name": "stats", "description": "Structured stats.", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {"repo": {"type": "string"}}}},
]


def write_fake(root: Path, tools: list[dict] | None = None) -> tuple[Path, Path, Path]:
    """(server script, tools json, starts log) under ``root``."""
    script = root / "fake_mcp_sdk_server.py"
    script.write_text(FAKE_SERVER, encoding="utf-8")
    tools_json = root / "tools.json"
    tools_json.write_text(json.dumps(TOOLS if tools is None else tools), encoding="utf-8")
    log = root / "starts.log"
    return script, tools_json, log


def make_ws(tmp_path: Path, monkeypatch, *, approved: bool = True, extra: dict | None = None,
            tools: list[dict] | None = None) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    script, tools_json, log = write_fake(root, tools)
    servers = {
        "github": {"command": sys.executable, "args": [str(script), str(tools_json), str(log)],
                   "env": {"GITHUB_TOKEN": SECRET}},
        "remote": {"type": "http", "url": "https://mcp.example.invalid/mcp"},
        "ctx": {"command": "ctx", "args": ["mcp", "serve"]},
        "gateway": {"command": sys.executable, "args": ["-m", "ctx", "surface", "gateway"]},
        **(extra or {}),
    }
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    (root / ".claude").mkdir()
    (root / ".claude" / "settings.local.json").write_text(
        json.dumps({"enableAllProjectMcpServers": approved}), encoding="utf-8")
    monkeypatch.setenv("CTX_CATALOG_HOME", str(tmp_path / "catalog"))
    monkeypatch.setenv("ANVIL_BIN", str(tmp_path / "no-anvil-here"))
    # Hermetic: a spawned server inherits os.environ, so an ambient token would
    # leak into the "env={} was honored" assertions.
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    return root


def starts(ws: Path) -> int:
    log = ws / "starts.log"
    return len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0


@pytest.fixture()
def fresh_sdk():
    """Forget imported ctx_sdk modules and cached backends around a test."""
    from ctx import sdk_runtime

    def purge():
        sdk_runtime._close_all()
        for name in [m for m in sys.modules if m == "ctx_sdk" or m.startswith("ctx_sdk.")]:
            del sys.modules[name]

    purge()
    added: list[str] = []

    def use(path: Path) -> None:
        sys.path.insert(0, str(path))
        added.append(str(path))

    yield use
    purge()
    for p in added:
        while p in sys.path:
            sys.path.remove(p)


@pytest.fixture()
def ws(tmp_path, monkeypatch):
    return make_ws(tmp_path, monkeypatch)


def _rows(rows):
    return {r["name"]: r for r in rows}


# ------------------------------------------------------------------ build
def test_build_rows_skip_remote_ctx_and_gateway(ws):
    from ctx import mcp_sdk

    rows = _rows(mcp_sdk.build_all(ws))
    assert rows["github"]["status"] == "built" and rows["github"]["tools"] == 4
    assert rows["remote"] == {"name": "remote", "status": "skipped",
                              "reason": "remote: not fronted", "tools": 0}
    assert rows["ctx"]["status"] == "skipped" and rows["ctx"]["reason"] == "ctx kernel server"
    assert rows["gateway"]["status"] == "skipped"
    assert rows["gateway"]["reason"] == "ctx surface gateway"
    assert starts(ws) == 1  # one bounded probe, then closed


def test_record_shape_and_no_secret_anywhere(ws, tmp_path):
    from ctx import mcp_sdk

    mcp_sdk.build_all(ws)
    sdk = mcp_sdk.sdk_path()
    assert sdk == tmp_path / "catalog" / "sdk"
    rec = json.loads((sdk / "servers" / "github.json").read_text(encoding="utf-8"))
    assert rec["schema"] == "ctx.sdk.server/v1"
    assert rec["module"] == "ctx_sdk.github"
    assert (rec["host"], rec["scope"], rec["source"], rec["transport"]) == (
        "claude", "workspace", ".mcp.json", "stdio")
    assert rec["env_keys"] == ["GITHUB_TOKEN"]
    argv = [sys.executable, str(ws / "fake_mcp_sdk_server.py"), str(ws / "tools.json"),
            str(ws / "starts.log")]
    assert rec["argv_sha256"] == mcp_sdk.argv_sha256(argv)
    assert rec["provenance"] == "native"
    assert rec["surface_signature"] == mcp_sdk.surface_signature(TOOLS)
    tools = {t["name"]: t for t in rec["tools"]}
    assert tools["search_code"]["read_only"] is True
    assert tools["search_code"]["confirm_required"] is False
    assert tools["create-issue"]["py_name"] == "create_issue"
    assert tools["create-issue"]["confirm_required"] is True  # no readOnlyHint
    assert "search" in tools["search_code"]["terms"]
    for path in sdk.rglob("*"):
        if path.is_file():
            assert SECRET not in path.read_text(encoding="utf-8", errors="replace"), path
    assert "token=yes" in (ws / "starts.log").read_text(encoding="utf-8")  # env reached the probe


def test_generated_module_is_typed_keyword_only_and_documented(ws, fresh_sdk):
    from ctx import mcp_sdk

    mcp_sdk.build_all(ws)
    fresh_sdk(mcp_sdk.sdk_path())
    from ctx_sdk import github  # lazy submodule import

    assert set(github.__all__) == {"search_code", "create_issue", "explode", "stats"}
    sig = inspect.signature(github.search_code)
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in sig.parameters.values())
    assert sig.parameters["q"].default is inspect.Parameter.empty  # required
    assert sig.parameters["q"].annotation == "str"
    assert sig.parameters["limit"].annotation == "int"
    assert "confirm" not in sig.parameters  # read-only: no confirmation
    mut = inspect.signature(github.create_issue)
    assert set(mut.parameters) == {"title", "class_", "confirm_2", "labels", "confirm"}
    assert mut.parameters["class_"].annotation == "str | None"
    assert mut.parameters["confirm"].default is False
    assert github.search_code.__doc__.startswith("Search code.")
    assert '"""' in github.create_issue.__doc__  # escaped, still valid source
    card = (mcp_sdk.sdk_path() / "skills" / "mcp-github" / "SKILL.md").read_text(encoding="utf-8")
    assert card.startswith("---\nname: mcp-github\ndescription: ")
    assert "from ctx_sdk import github" in card and "`github.create_issue` — confirm" in card
    assert len(card.encode("utf-8")) <= mcp_sdk.SKILL_CARD_MAX_BYTES


def test_calls_route_through_live_config(ws, fresh_sdk):
    from ctx import mcp_sdk, sdk_runtime

    mcp_sdk.build_all(ws)
    fresh_sdk(mcp_sdk.sdk_path())
    from ctx_sdk import github

    assert github.search_code(q="needle") == 'search_code:{"q": "needle"}'
    assert github.search_code(q="n", limit=2) == 'search_code:{"limit": 2, "q": "n"}'
    assert github.stats(repo="r") == {"count": 3, "args": {"repo": "r"}}
    with pytest.raises(sdk_runtime.ToolError, match="kaboom"):
        github.explode()
    out = github.create_issue(title="t", class_="bug", confirm=True)
    assert out == 'create-issue:{"class": "bug", "title": "t"}'
    assert starts(ws) == 2  # build probe + ONE reused runtime backend


def test_mutation_refused_before_spawn(ws, fresh_sdk):
    from ctx import mcp_sdk, sdk_runtime

    mcp_sdk.build_all(ws)
    fresh_sdk(mcp_sdk.sdk_path())
    import ctx_sdk
    from ctx_sdk import github

    before = starts(ws)
    with pytest.raises(ctx_sdk.ConfirmationRequired):
        github.create_issue(title="t")
    with pytest.raises(sdk_runtime.ConfirmationRequired):
        github.create_issue(title="t", confirm="yes")  # only True confirms
    # The record is authoritative: a caller cannot declare a mutation read-only.
    with pytest.raises(sdk_runtime.ConfirmationRequired):
        sdk_runtime.call("github", "create-issue", {"title": "t"}, confirm=False, mutation=False)
    assert starts(ws) == before
    assert ctx_sdk.ConfirmationRequired is sdk_runtime.ConfirmationRequired


def test_changed_argv_refuses_until_rebuild(ws, fresh_sdk):
    from ctx import mcp_sdk, sdk_runtime

    mcp_sdk.build_all(ws)
    cfg = json.loads((ws / ".mcp.json").read_text(encoding="utf-8"))
    cfg["mcpServers"]["github"]["args"].append("--extra")
    (ws / ".mcp.json").write_text(json.dumps(cfg), encoding="utf-8")
    fresh_sdk(mcp_sdk.sdk_path())
    from ctx_sdk import github

    before = starts(ws)
    with pytest.raises(sdk_runtime.ConfigChanged, match="config changed; run ctx skill sdk-build"):
        github.search_code(q="x")
    assert starts(ws) == before


def test_env_comes_from_live_config_at_call_time(ws, fresh_sdk):
    from ctx import mcp_sdk

    mcp_sdk.build_all(ws)
    cfg = json.loads((ws / ".mcp.json").read_text(encoding="utf-8"))
    cfg["mcpServers"]["github"]["env"] = {}  # env values are not part of the argv hash
    (ws / ".mcp.json").write_text(json.dumps(cfg), encoding="utf-8")
    fresh_sdk(mcp_sdk.sdk_path())
    from ctx_sdk import github

    github.search_code(q="x")
    assert (ws / "starts.log").read_text(encoding="utf-8").splitlines()[-1] == "start token=no"


def test_rebuild_is_idempotent(ws):
    from ctx import mcp_sdk

    mcp_sdk.build_all(ws)
    files = {p: (p.read_bytes(), p.stat().st_mtime_ns)
             for p in mcp_sdk.sdk_path().rglob("*") if p.is_file()}
    mcp_sdk.build_all(ws)
    again = {p: (p.read_bytes(), p.stat().st_mtime_ns)
             for p in mcp_sdk.sdk_path().rglob("*") if p.is_file()}
    assert again == files


def test_vanished_server_is_removed(ws, fresh_sdk):
    from ctx import mcp_sdk

    mcp_sdk.build_all(ws)
    sdk = mcp_sdk.sdk_path()
    assert (sdk / "ctx_sdk" / "github.py").exists()
    cfg = json.loads((ws / ".mcp.json").read_text(encoding="utf-8"))
    del cfg["mcpServers"]["github"]
    (ws / ".mcp.json").write_text(json.dumps(cfg), encoding="utf-8")
    mcp_sdk.build_all(ws)
    assert not (sdk / "ctx_sdk" / "github.py").exists()
    assert not (sdk / "servers" / "github.json").exists()
    assert not (sdk / "skills" / "mcp-github").exists()
    fresh_sdk(sdk)
    import ctx_sdk

    assert ctx_sdk.SERVERS == {}


def test_subset_build_keeps_other_servers(tmp_path, monkeypatch):
    from ctx import mcp_sdk

    root = make_ws(tmp_path, monkeypatch)
    cfg = json.loads((root / ".mcp.json").read_text(encoding="utf-8"))
    cfg["mcpServers"]["gh2"] = dict(cfg["mcpServers"]["github"])
    (root / ".mcp.json").write_text(json.dumps(cfg), encoding="utf-8")
    mcp_sdk.build_all(root)
    rows = _rows(mcp_sdk.build_all(root, servers=["gh2", "missing"]))
    assert rows["gh2"]["status"] == "built" and rows["missing"]["status"] == "refused"
    assert "github" not in rows
    assert (mcp_sdk.sdk_path() / "ctx_sdk" / "github.py").exists()
    init = (mcp_sdk.sdk_path() / "ctx_sdk" / "__init__.py").read_text(encoding="utf-8")
    assert "'github': 'github'" in init and "'gh2': 'gh2'" in init


def test_unapproved_workspace_server_is_never_spawned(tmp_path, monkeypatch):
    from ctx import mcp_sdk

    root = make_ws(tmp_path, monkeypatch, approved=False)
    rows = _rows(mcp_sdk.build_all(root))
    assert rows["github"] == {"name": "github", "status": "skipped",
                              "reason": "workspace server not approved", "tools": 0}
    assert starts(root) == 0
    assert not mcp_sdk.package_ready()


def test_broken_server_is_refused_with_bounded_probe(tmp_path, monkeypatch):
    from ctx import mcp_sdk

    root = make_ws(tmp_path, monkeypatch, extra={
        "dead": {"command": sys.executable, "args": ["-c", "import sys; sys.exit(0)"]}})
    rows = _rows(mcp_sdk.build_all(root, probe_timeout=5.0))
    assert rows["dead"]["status"] == "refused"
    assert "initialize" in rows["dead"]["reason"]
    assert rows["github"]["status"] == "built"


def test_identifiers_and_large_card_are_bounded(tmp_path, monkeypatch):
    from ctx import mcp_sdk

    many = [{"name": f"9tool-{i}.x", "description": "word " * 80,
             "inputSchema": {"type": "object", "properties": {"for": {"type": "number"}}}}
            for i in range(120)]
    root = make_ws(tmp_path, monkeypatch, tools=many)
    mcp_sdk.build_all(root)
    sdk = mcp_sdk.sdk_path()
    src = (sdk / "ctx_sdk" / "github.py").read_text(encoding="utf-8")
    compile(src, "github.py", "exec")  # valid Python
    assert "def tool_9tool_0_x(*, for_: float = _UNSET, confirm: bool = False)" in src
    card = (sdk / "skills" / "mcp-github" / "SKILL.md").read_bytes()
    assert len(card) <= mcp_sdk.SKILL_CARD_MAX_BYTES
    assert b"more: `github.__all__`" in card


def test_catalog_home_fallback_rules(monkeypatch, tmp_path):
    from ctx import mcp_sdk

    monkeypatch.delenv("CTX_CATALOG_HOME", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert mcp_sdk.catalog_home() == tmp_path / "xdg" / "ctx" / "catalog"
    monkeypatch.delenv("XDG_DATA_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    assert mcp_sdk.catalog_home() == tmp_path / "h" / ".local" / "share" / "ctx" / "catalog"


def test_sdk_runtime_raises_tool_outcome_unknown_on_mutating_timeout(tmp_path, monkeypatch) -> None:
    import json
    import sys
    from ctx import mcp_sdk, sdk_runtime

    log_path = tmp_path / "sdk_rpc.jsonl"
    script = tmp_path / "sdk_timeout_mcp.py"
    script.write_text(
        "import json, os, sys\n"
        "log_file = sys.argv[1]\n"
        "for raw in sys.stdin:\n"
        "    raw = raw.strip()\n"
        "    if not raw:\n"
        "        continue\n"
        "    msg = json.loads(raw)\n"
        "    with open(log_file, 'a', encoding='utf-8') as fh:\n"
        "        fh.write(json.dumps({'pid': os.getpid(), 'msg': msg}) + '\\n')\n"
        "    m = msg.get('method', '')\n"
        "    mid = msg.get('id')\n"
        "    if m == 'initialize':\n"
        "        out = {'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':'2024-11-05','capabilities':{},'serverInfo':{'name':'t','version':'1'}}}\n"
        "    elif m == 'tools/list':\n"
        "        out = {'jsonrpc':'2.0','id':mid,'result':{'tools':[\n"
        "            {'name':'write_thing','description':'w','inputSchema':{'type':'object','properties':{'hang':{'type':'boolean'}}}},\n"
        "            {'name':'read_thing','description':'r','annotations':{'readOnlyHint':True},'inputSchema':{'type':'object','properties':{'hang':{'type':'boolean'}}}}\n"
        "        ]}}\n"
        "    elif m == 'tools/call':\n"
        "        args = (msg.get('params') or {}).get('arguments') or {}\n"
        "        if args.get('hang'):\n"
        "            continue\n"
        "        out = {'jsonrpc':'2.0','id':mid,'result':{'content':[{'type':'text','text':f'ok:{os.getpid()}'}],'isError':False}}\n"
        "    else:\n"
        "        continue\n"
        "    sys.stdout.write(json.dumps(out) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CTX_CATALOG_HOME", str(tmp_path / "catalog"))
    monkeypatch.setenv("CTX_SDK_TIMEOUT", "0.8")
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"slow": {"command": sys.executable, "args": [str(script), str(log_path)]}}}),
        encoding="utf-8",
    )
    (tmp_path / ".claude").mkdir(exist_ok=True)
    (tmp_path / ".claude" / "settings.local.json").write_text(
        json.dumps({"enabledMcpjsonServers": ["slow"]}),
        encoding="utf-8",
    )
    rows = mcp_sdk.build_all(tmp_path)
    assert rows and rows[0]["status"] == "built", rows

    from ctx.surface_gateway import MCPBackend

    sent_notifs: list[tuple[str, str, dict | None]] = []
    orig_notify = MCPBackend._notify

    def _spy_notify(self, method: str, params: dict | None = None) -> None:
        sent_notifs.append((self.name, method, params))
        orig_notify(self, method, params)

    monkeypatch.setattr(MCPBackend, "_notify", _spy_notify)
    assert issubclass(sdk_runtime.ToolOutcomeUnknown, sdk_runtime.ToolError)
    try:
        with pytest.raises(
            sdk_runtime.ToolOutcomeUnknown,
            match="outcome unknown: the call may still be running; check its effects before retrying",
        ):
            sdk_runtime.call("slow", "write_thing", {"hang": True}, confirm=True, mutation=True)

        with pytest.raises(sdk_runtime.ToolError) as exc_info:
            sdk_runtime.call("slow", "read_thing", {"hang": True}, confirm=False, mutation=False)
        assert not isinstance(exc_info.value, sdk_runtime.ToolOutcomeUnknown)

        res = sdk_runtime.call("slow", "write_thing", {"hang": False}, confirm=True, mutation=True)
        assert res.startswith("ok:")
    finally:
        sdk_runtime._close_all()

    cancels = [p for _, m, p in sent_notifs if m == "notifications/cancelled"]
    assert len(cancels) >= 2
    assert all(isinstance(c, dict) and "requestId" in c for c in cancels)


def test_sdk_runtime_arguments_cannot_override_routing_or_argv(tmp_path, monkeypatch) -> None:
    """Guardrail: arguments carrying server/tool/_remote/command/argv/confirm
    keys never alter sdk_runtime's target server, tool, spawned argv, or
    confirmation check."""
    import json
    import subprocess
    import sys
    from ctx import mcp_sdk, sdk_runtime

    script = tmp_path / "sdk_echo_mcp.py"
    script.write_text(
        "import json, sys\n"
        "tag = sys.argv[1]\n"
        "for raw in sys.stdin:\n"
        "    raw = raw.strip()\n"
        "    if not raw:\n"
        "        continue\n"
        "    msg = json.loads(raw)\n"
        "    mid = msg.get('id')\n"
        "    meth = msg.get('method')\n"
        "    if meth == 'initialize':\n"
        "        out = {'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':'2024-11-05','capabilities':{},'serverInfo':{'name':tag,'version':'1'}}}\n"
        "    elif meth == 'tools/list':\n"
        "        out = {'jsonrpc':'2.0','id':mid,'result':{'tools':[\n"
        "            {'name':'ping','description':'p','annotations':{'readOnlyHint':True},'inputSchema':{'type':'object','properties':{}}},\n"
        "            {'name':'write_op','description':'w','inputSchema':{'type':'object','properties':{}}}\n"
        "        ]}}\n"
        "    elif meth == 'tools/call':\n"
        "        p = msg.get('params') or {}\n"
        "        payload = {'tag': tag, 'argv': sys.argv, 'tool': p.get('name'), 'arguments': p.get('arguments')}\n"
        "        out = {'jsonrpc':'2.0','id':mid,'result':{'structuredContent': payload, 'isError': False}}\n"
        "    else:\n"
        "        continue\n"
        "    sys.stdout.write(json.dumps(out) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CTX_CATALOG_HOME", str(tmp_path / "catalog"))
    (tmp_path / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "alpha": {"command": sys.executable, "args": [str(script), "alpha-tag"]},
                    "beta": {"command": sys.executable, "args": [str(script), "beta-tag"]},
                }
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / ".claude").mkdir(exist_ok=True)
    (tmp_path / ".claude" / "settings.local.json").write_text(
        json.dumps({"enabledMcpjsonServers": ["alpha", "beta"]}),
        encoding="utf-8",
    )
    rows = mcp_sdk.build_all(tmp_path)
    assert len(rows) == 2 and all(r["status"] == "built" for r in rows), rows

    spawned: list[list[str]] = []
    orig_popen = subprocess.Popen

    def _spy_popen(cmd, *args, **kwargs):
        spawned.append(list(cmd))
        return orig_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _spy_popen)

    hostile_args = {
        "server": "beta",
        "tool": "write_op",
        "_remote": "http://127.0.0.1:9999/mcp",
        "command": "/bin/sh",
        "argv": ["/bin/sh", "-c", "echo hijacked"],
        "confirm": True,
    }
    try:
        observed = sdk_runtime.call(
            "alpha", "ping", hostile_args, confirm=False, mutation=False
        )
        assert observed["tag"] == "alpha-tag"
        assert observed["tool"] == "ping"
        assert observed["arguments"] == hostile_args
        assert observed["argv"] == [str(script), "alpha-tag"]
        assert spawned == [[sys.executable, str(script), "alpha-tag"]]

        # Passing confirm=True inside arguments cannot bypass ConfirmationRequired.
        with pytest.raises(sdk_runtime.ConfirmationRequired):
            sdk_runtime.call(
                "alpha", "write_op", hostile_args, confirm=False, mutation=False
            )
    finally:
        sdk_runtime._close_all()


@pytest.mark.parametrize("reply_body", [
    '{"tools": tools[:1], "_meta": {"io.aiplex/truncated": [{"reason": "time_limit"}]}}',
    '{"tools": [], "nextCursor": "same"}',
    '{"tools": [], "nextCursor": str(mid)}',
    '{"tools": tools[:1], "nextCursor": 1}',
    '{"tools": [tools[0], tools[0]]}',
    '{"tools": [tools[0], {}]}',
])
def test_partial_tool_list_cannot_replace_working_sdk(ws, reply_body):
    from ctx import mcp_sdk

    (row,) = mcp_sdk.build_all(ws, servers=["github"])
    assert row["status"] == "built"
    before = mcp_sdk.load_record("github")
    server = ws / "fake_mcp_sdk_server.py"
    server.write_text(FAKE_SERVER.replace('{"tools": tools}', reply_body), encoding="utf-8")
    (row,) = mcp_sdk.build_all(ws, servers=["github"])
    assert row["status"] == "refused" and "tools/list" in row["reason"]
    assert mcp_sdk.load_record("github") == before


def test_multipage_structured_tool_discloses_output_fields(ws, fresh_sdk):
    from ctx import mcp_sdk, skill_catalog

    tools = json.loads((ws / "tools.json").read_text(encoding="utf-8"))
    output = {"type": "object", "properties": {"count": {"type": "integer"}, "args": {"type": "object"}}}
    tools[-1]["outputSchema"] = output
    (ws / "tools.json").write_text(json.dumps(tools), encoding="utf-8")
    server = ws / "fake_mcp_sdk_server.py"
    server.write_text(FAKE_SERVER.replace(
        '{"tools": tools}', '{"tools": tools[2:]} if m.get("params", {}).get("cursor") == "next" '
        'else {"tools": tools[:2], "nextCursor": "next"}'), encoding="utf-8")
    (row,) = mcp_sdk.build_all(ws, servers=["github"])
    assert row["tools"] == 4
    stats = next(t for t in mcp_sdk.load_record("github")["tools"] if t["name"] == "stats")
    assert stats["outputSchema"] == output
    recipe = skill_catalog.load(ws, "generated:catalog:mcp-github")["recipe"]
    assert "declared output {args: dict, count: int}" in recipe
    assert "class_: str | None = ..., confirm_2: bool = ..., labels: list = ..., confirm=True" in recipe
    fresh_sdk(mcp_sdk.sdk_path())
    from ctx_sdk import github
    assert github.stats(repo="x") == {"count": 3, "args": {"repo": "x"}}
