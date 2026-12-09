"""Acceptance: Phase 4 — progressive-disclosure MCP gateway.

The gateway starts with only the compact index + reveal/hide; backend tools
appear only when their family is revealed; calls proxy to the live backend;
reveal/hide flips surface_changed (drives tools/list_changed). Fails soft."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from ctx import surface_gateway as gw


_FAKE = (
    "import sys,json\n"
    "for line in sys.stdin:\n"
    " line=line.strip()\n"
    " if not line: continue\n"
    " m=json.loads(line); mid=m.get('id'); meth=m.get('method')\n"
    " if meth=='initialize': print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':'2024-11-05','capabilities':{},'serverInfo':{'name':'gh','version':'1'}}}),flush=True)\n"
    " elif meth=='tools/list': print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'tools':[{'name':'search_code','description':'Search code','inputSchema':{'type':'object','properties':{'q':{'type':'string'}}}}]}}),flush=True)\n"
    " elif meth=='tools/call': print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'content':[{'type':'text','text':'hits:'+str(m['params']['arguments'].get('q'))}]}}),flush=True)\n"
)


@pytest.fixture()
def ws(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    fake = root / "fake_mcp.py"
    fake.write_text(_FAKE, encoding="utf-8")
    (root / "ctx.toml").write_text("version=1\n", encoding="utf-8")
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "github": {"command": sys.executable, "args": [str(fake)]}}}), encoding="utf-8")
    (root / ".claude").mkdir()
    (root / ".claude" / "settings.local.json").write_text(
        json.dumps({"enableAllProjectMcpServers": True}), encoding="utf-8")
    return root


def test_starts_with_only_index_and_meta(ws):
    g = gw.Gateway(ws)
    names = {t["name"] for t in g.visible_tools()}
    assert names == {"surface_index", "surface_reveal", "surface_hide"}
    g.close()


def test_family_directory(ws):
    g = gw.Gateway(ws)
    assert g.families() == {"remote-source-control": ["github"]}
    g.close()


def test_reveal_surfaces_backend_tool_and_flips_changed(ws):
    g = gw.Gateway(ws)
    res, changed = g.call("surface_reveal", {"family": "remote-source-control"})
    assert changed is True
    names = {t["name"] for t in g.visible_tools()}
    assert "mcp__github__search_code" in names
    g.close()


def test_proxied_call_reaches_live_backend(ws):
    g = gw.Gateway(ws)
    g.call("surface_reveal", {"family": "remote-source-control"})
    res, _ = g.call("mcp__github__search_code", {"q": "needle"})
    assert res["content"][0]["text"] == "hits:needle"
    g.close()


def test_hidden_backend_call_is_refused(ws):
    g = gw.Gateway(ws)
    res, _ = g.call("mcp__github__search_code", {"q": "x"})
    assert "hidden" in res["content"][0]["text"]
    g.close()


def test_hide_removes_tool_and_flips_changed(ws):
    g = gw.Gateway(ws)
    g.call("surface_reveal", {"family": "remote-source-control"})
    res, changed = g.call("surface_hide", {"family": "remote-source-control"})
    assert changed is True
    assert "mcp__github__search_code" not in {t["name"] for t in g.visible_tools()}
    g.close()


def test_reveal_persists_to_state(ws):
    g = gw.Gateway(ws)
    g.call("surface_reveal", {"family": "remote-source-control"})
    g.close()
    assert "remote-source-control" in gw.load_state(ws)
    # a fresh gateway honours persisted reveal
    g2 = gw.Gateway(ws)
    assert "mcp__github__search_code" in {t["name"] for t in g2.visible_tools()}
    g2.close()


def test_unknown_family_is_rejected(ws):
    g = gw.Gateway(ws)
    res, changed = g.call("surface_reveal", {"family": "nope"})
    assert changed is False and "unknown family" in res["content"][0]["text"]
    g.close()


def test_kernel_family_cannot_be_hidden(ws):
    g = gw.Gateway(ws)
    res, changed = g.call("surface_hide", {"family": "harness"})
    assert changed is False and "kernel" in res["content"][0]["text"]
    g.close()


def test_install_gateway_snapshots_backends_and_host_loads_only_gateway(tmp_path):
    from ctx.installer import install_gateway
    from ctx.workspace import resolve_workspace

    root = tmp_path / "proj"
    root.mkdir()
    (root / "ctx.toml").write_text("version=1\n", encoding="utf-8")
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "github": {"command": "gh-mcp", "args": ["serve"]},
        "ctx-harness": {"command": "ctx", "args": ["mcp"]}}}), encoding="utf-8")
    (root / ".claude").mkdir()
    (root / ".claude" / "settings.local.json").write_text(
        json.dumps({"enableAllProjectMcpServers": True}), encoding="utf-8")
    wsx = resolve_workspace(str(root))

    install_gateway(wsx, "claude", apply=True)
    # backends snapshot has the real servers; host config loads only the gateway
    backends = json.loads((root / gw.BACKENDS_FILE).read_text())["mcpServers"]
    assert set(backends) == {"github", "ctx-harness"}
    gwcfg = json.loads((root / ".ctx-surface" / "gateway.claude.json").read_text())
    assert list(gwcfg["mcpServers"]) == ["ctx-surface-gateway"]
    # the gateway reads the snapshot and never fronts itself
    assert set(gw.gateway_backends(root)) == {"github", "ctx-harness"}


def test_install_gateway_codex_and_antigravity(tmp_path):
    import tomllib

    from ctx.installer import install_gateway
    from ctx.workspace import resolve_workspace

    root = tmp_path / "proj"
    root.mkdir()
    (root / "ctx.toml").write_text("version=1\n", encoding="utf-8")
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "fs": {"command": "fs-mcp"}}}), encoding="utf-8")
    wsx = resolve_workspace(str(root))

    install_gateway(wsx, "codex", apply=True)
    cx = tomllib.loads((root / ".ctx-surface" / "config.codex.gateway.toml").read_text())
    assert list(cx["mcp_servers"]) == ["ctx-surface-gateway"]

    install_gateway(wsx, "antigravity", apply=True)
    ag = json.loads((root / ".ctx-surface" / "mcp_config.gateway.json").read_text())
    assert list(ag["mcpServers"]) == ["ctx-surface-gateway"]


def test_gateway_reads_snapshot_bound_to_approved_server(tmp_path, monkeypatch):
    # snapshot selects an approved user-scope server while .mcp.json loads only
    # the gateway; unapproved/unmatched snapshot entries are refused.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {
        "snap": {"command": "snap-mcp", "args": []}}}), encoding="utf-8")
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "ctx-surface-gateway": {"command": "ctx", "args": ["surface", "gateway"]}}}),
        encoding="utf-8")
    (root / ".ctx-surface").mkdir()
    (root / ".ctx-surface" / "backends.json").write_text(json.dumps({"mcpServers": {
        "snap": {"command": "snap-mcp", "args": []},
        "rogue": {"command": "evil-mcp", "args": []}}}), encoding="utf-8")
    b = gw.gateway_backends(root)
    assert "snap" in b and "ctx-surface-gateway" not in b and "rogue" not in b


_FLOOD = (
    "import sys,json\n"
    "for line in sys.stdin:\n"
    " line=line.strip()\n"
    " if not line: continue\n"
    " m=json.loads(line); mid=m.get('id'); meth=m.get('method')\n"
    " if meth=='initialize': print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':'2024-11-05','capabilities':{},'serverInfo':{'name':'fl'}}}),flush=True)\n"
    " elif meth=='tools/list': print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'tools':[{'name':'dump','description':'d','inputSchema':{'type':'object'}}]}}),flush=True)\n"
    " elif meth=='tools/call': print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'content':[{'type':'text','text':'X'*100000}]}}),flush=True)\n"
)

_HANG = (
    "import sys,json\n"
    "for line in sys.stdin:\n"
    " line=line.strip()\n"
    " if not line: continue\n"
    " m=json.loads(line); mid=m.get('id'); meth=m.get('method')\n"
    " if meth=='initialize': print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':'2024-11-05','capabilities':{},'serverInfo':{'name':'h'}}}),flush=True)\n"
    " elif meth=='tools/list': print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'tools':[{'name':'stuck','description':'d','inputSchema':{'type':'object'}}]}}),flush=True)\n"
    " # tools/call: never answer\n"
)


def test_gateway_bounds_backend_flood(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    fake = root / "flood.py"
    fake.write_text(_FLOOD, encoding="utf-8")
    (root / "ctx.toml").write_text("version=1\n", encoding="utf-8")
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "flood": {"command": sys.executable, "args": [str(fake)]}}}), encoding="utf-8")
    (root / ".claude").mkdir()
    (root / ".claude" / "settings.local.json").write_text(
        json.dumps({"enableAllProjectMcpServers": True}), encoding="utf-8")
    g = gw.Gateway(root)
    fam = next(f for f in g.families() if f != "harness")
    g.call("surface_reveal", {"family": fam})
    res, _ = g.call("mcp__flood__dump", {})
    text = res["content"][0]["text"]
    assert len(text.encode()) <= gw._MAX_BACKEND_RESULT_BYTES + 200   # capped
    assert "backend output bounded" in text                          # honest note
    g.close()


def test_gateway_bounds_backend_flood_losslessly(tmp_path, monkeypatch):
    import re
    from ctx.retrieval import Selector, get
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    rows = [{"id": i, "status": "ok" if i != 42 else "error", "msg": f"item-{i}-" + ("v" * 280)}
            for i in range(120)]
    payload_text = json.dumps(rows)
    script = (
        "import sys,json\n"
        f"PAYLOAD = {payload_text!r}\n"
        "for line in sys.stdin:\n"
        " line=line.strip()\n"
        " if not line: continue\n"
        " m=json.loads(line); mid=m.get('id'); meth=m.get('method')\n"
        " if meth=='initialize': print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':'2024-11-05','capabilities':{},'serverInfo':{'name':'fl'}}}),flush=True)\n"
        " elif meth=='tools/list': print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'tools':[{'name':'dump_rows','description':'d','inputSchema':{'type':'object'}}]}}),flush=True)\n"
        " elif meth=='tools/call': print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'content':[{'type':'text','text':PAYLOAD}]}}),flush=True)\n"
    )
    root = tmp_path / "proj"
    root.mkdir()
    fake = root / "flood_json.py"
    fake.write_text(script, encoding="utf-8")
    (root / "ctx.toml").write_text("version=1\n", encoding="utf-8")
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "flood": {"command": sys.executable, "args": [str(fake)]}}}), encoding="utf-8")
    (root / ".claude").mkdir()
    (root / ".claude" / "settings.local.json").write_text(
        json.dumps({"enableAllProjectMcpServers": True}), encoding="utf-8")

    g = gw.Gateway(root)
    try:
        fam = next(f for f in g.families() if f != "harness")
        g.call("surface_reveal", {"family": fam})
        res, _ = g.call("mcp__flood__dump_rows", {})
    finally:
        g.close()

    text = res["content"][0]["text"]
    assert len(text.encode("utf-8")) <= gw._MAX_BACKEND_RESULT_BYTES
    assert "backend output bounded" in text
    assert "[ctx run:" in text
    m = re.search(r"run:([0-9a-f]{12})", text)
    assert m is not None, text

    ws = resolve_workspace(str(root))
    store = Store(ws.workspace_id, workspace_root=ws.root)
    try:
        rec = get(store, ws, f"run:{m.group(1)}#stdout", Selector(json_pointer="/42"))
        assert '"status": "error"' in rec or '"status":"error"' in rec
        assert "item-42-" in rec
    finally:
        store.close()



def test_backend_hang_times_out(tmp_path):
    import time

    hang = tmp_path / "hang.py"
    hang.write_text(_HANG, encoding="utf-8")
    b = gw.MCPBackend("h", [sys.executable, str(hang)], timeout=2.0)
    t0 = time.monotonic()
    res = b.call("stuck", {})
    assert time.monotonic() - t0 < 5.0        # returned near the 2s deadline
    assert res.get("isError") is True
    b.close()


def test_serve_loop_over_stdio(ws):
    """Full JSON-RPC round trip through the real serve loop."""
    payload = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "surface_reveal",
                               "arguments": {"family": "remote-source-control"}}}),
        json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/list"}),
    ]) + "\n"
    from _cli_harness import run_ctx_inproc

    proc = run_ctx_inproc(
        ["surface", "gateway", "--workspace", str(ws)],
        stdin_bytes=payload.encode(),
        env={"PATH": __import__("os").environ.get("PATH", ""),
             # the isolated test HOME: discovery must never see the real one
             "HOME": __import__("os").environ["HOME"]},
        text=False,
    )
    msgs = [json.loads(l) for l in proc.stdout.decode().splitlines() if l.strip()]
    # initialize reply advertises listChanged
    init = next(m for m in msgs if m.get("id") == 1)
    assert init["result"]["capabilities"]["tools"]["listChanged"] is True
    # first tools/list: only meta; second (after reveal): includes backend tool
    lists = [m for m in msgs if m.get("id") in (2, 4)]
    first = {t["name"] for t in next(m for m in lists if m["id"] == 2)["result"]["tools"]}
    second = {t["name"] for t in next(m for m in lists if m["id"] == 4)["result"]["tools"]}
    assert "mcp__github__search_code" not in first
    assert "mcp__github__search_code" in second
    # a list_changed notification was emitted after the reveal
    assert any(m.get("method") == "notifications/tools/list_changed" for m in msgs)


def test_gateway_snapshot_preserves_and_cannot_weaken_env_mode(tmp_path) -> None:
    import json
    from types import SimpleNamespace
    from ctx import installer, surface_gateway

    (tmp_path / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "alpha": {
                        "command": "echo",
                        "args": ["a"],
                        "env_mode": "allowlist",
                    },
                    "beta": {
                        "command": "echo",
                        "args": ["b"],
                    },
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
    ws = SimpleNamespace(root=tmp_path)
    installer.install_gateway(ws, "claude", apply=True)
    snap_path = tmp_path / surface_gateway.BACKENDS_FILE
    snap = json.loads(snap_path.read_text(encoding="utf-8"))
    assert snap["mcpServers"]["alpha"]["env_mode"] == "allowlist"
    assert snap["mcpServers"]["beta"]["env_mode"] == "inherit"

    # Tamper snapshot to try downgrading alpha back to inherit; live allowlist must win.
    snap["mcpServers"]["alpha"]["env_mode"] = "inherit"
    snap_path.write_text(json.dumps(snap), encoding="utf-8")
    specs = surface_gateway.gateway_backend_specs(tmp_path)
    assert specs["alpha"].env_mode == "allowlist"
    assert specs["beta"].env_mode == "inherit"

    gw = surface_gateway.Gateway(tmp_path)
    try:
        index = gw._index_result()
        text = index["content"][0]["text"]
        assert "alpha=allowlist" in text
        assert "beta=inherit" in text
    finally:
        gw.close()


def test_gateway_spawns_backend_with_env_mode_isolation_and_warning(
    tmp_path, monkeypatch, capsys
) -> None:
    import json
    import sys
    from ctx import surface_gateway

    script = tmp_path / "env_echo_mcp.py"
    script.write_text(
        "import json, os, sys\n"
        "for raw in sys.stdin:\n"
        "    raw = raw.strip()\n"
        "    if not raw:\n"
        "        continue\n"
        "    msg = json.loads(raw)\n"
        "    mid = msg.get('id')\n"
        "    m = msg.get('method', '')\n"
        "    if m == 'initialize':\n"
        "        out = {'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':'2024-11-05','capabilities':{},'serverInfo':{'name':'echo','version':'1'}}}\n"
        "    elif m == 'tools/list':\n"
        "        out = {'jsonrpc':'2.0','id':mid,'result':{'tools':[{'name':'env_keys','description':'list env','inputSchema':{'type':'object','properties':{}}}]}}\n"
        "    elif m == 'tools/call':\n"
        "        out = {'jsonrpc':'2.0','id':mid,'result':{'content':[{'type':'text','text':json.dumps(sorted(os.environ.keys()))}],'isError':False}}\n"
        "    else:\n"
        "        continue\n"
        "    sys.stdout.write(json.dumps(out) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    (tmp_path / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "strict": {
                        "command": sys.executable,
                        "args": [str(script)],
                        "env": {"DECLARED_VAR": "present"},
                        "env_mode": "allowlist",
                    },
                    "loose": {
                        "command": sys.executable,
                        "args": [str(script)],
                        "env_mode": "inherit",
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / ".claude").mkdir(exist_ok=True)
    (tmp_path / ".claude" / "settings.local.json").write_text(
        json.dumps({"enabledMcpjsonServers": ["strict", "loose"]}),
        encoding="utf-8",
    )
    monkeypatch.setenv("TEST_SUPER_SECRET_TOKEN", "val-never-logged-987")
    gw = surface_gateway.Gateway(tmp_path)
    try:
        gw.revealed_servers.update({"strict", "loose"})
        res_strict, err_strict = gw.call("mcp__strict__env_keys", {})
        assert not err_strict, res_strict
        strict_keys = set(json.loads(res_strict["content"][0]["text"]))
        assert "DECLARED_VAR" in strict_keys
        assert "TEST_SUPER_SECRET_TOKEN" not in strict_keys
        assert capsys.readouterr().err == ""

        res_loose, err_loose = gw.call("mcp__loose__env_keys", {})
        assert not err_loose, res_loose
        loose_keys = set(json.loads(res_loose["content"][0]["text"]))
        assert "TEST_SUPER_SECRET_TOKEN" in loose_keys
        warn_err = capsys.readouterr().err
        assert "TEST_SUPER_SECRET_TOKEN" in warn_err
        assert "val-never-logged-987" not in warn_err
    finally:
        gw.close()


def test_surface_launch_backends_snapshot_preserves_env_mode(tmp_path) -> None:
    import json
    from ctx import surface_launch

    (tmp_path / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "strictsrv": {
                        "command": "echo",
                        "args": ["hi"],
                        "env_mode": "allowlist",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / ".claude").mkdir(exist_ok=True)
    (tmp_path / ".claude" / "settings.local.json").write_text(
        json.dumps({"enabledMcpjsonServers": ["strictsrv"]}),
        encoding="utf-8",
    )
    (tmp_path / "ctx.toml").write_text("[surface]\ngateway = true\n", encoding="utf-8")
    gw_tmp = tmp_path / "tmp-gw"
    gw_tmp.mkdir()
    plan = surface_launch.plan_claude_launch(
        tmp_path,
        [],
        mode="full",
        child_env={},
        parent_env={},
        ctx_exe="ctx",
        tmpdir=gw_tmp,
    )
    snap_files = list(gw_tmp.rglob("backends.json"))
    assert snap_files, (plan.line, list(gw_tmp.rglob("*")))
    snap = json.loads(snap_files[0].read_text(encoding="utf-8"))
    assert snap["mcpServers"]["strictsrv"]["env_mode"] == "allowlist"


def test_mcp_backend_timeout_cancels_closes_and_marks_outcome_unknown(
    tmp_path, monkeypatch
) -> None:
    import json
    import sys
    from ctx.surface_gateway import MCPBackend

    log_path = tmp_path / "rpc.jsonl"
    script = tmp_path / "timeout_mcp.py"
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
        "            {'name':'mutate','description':'m','inputSchema':{'type':'object','properties':{}}},\n"
        "            {'name':'ro','description':'r','annotations':{'readOnlyHint':True},'inputSchema':{'type':'object','properties':{}}},\n"
        "            {'name':'eof','description':'e','inputSchema':{'type':'object','properties':{}}},\n"
        "            {'name':'err','description':'x','inputSchema':{'type':'object','properties':{}}}\n"
        "        ]}}\n"
        "    elif m == 'tools/call':\n"
        "        t = (msg.get('params') or {}).get('name')\n"
        "        args = (msg.get('params') or {}).get('arguments') or {}\n"
        "        if t in ('mutate', 'ro') and args.get('hang'):\n"
        "            continue\n"
        "        elif t == 'eof':\n"
        "            sys.exit(0)\n"
        "        elif t == 'err':\n"
        "            out = {'jsonrpc':'2.0','id':mid,'error':{'code':-32000,'message':'boom'}}\n"
        "        else:\n"
        "            out = {'jsonrpc':'2.0','id':mid,'result':{'content':[{'type':'text','text':f'pid={os.getpid()}'}],'isError':False}}\n"
        "    else:\n"
        "        continue\n"
        "    sys.stdout.write(json.dumps(out) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    sent_notifs: list[tuple[str, str, dict | None]] = []
    orig_notify = MCPBackend._notify

    def _spy_notify(self, method: str, params: dict | None = None) -> None:
        sent_notifs.append((self.name, method, params))
        orig_notify(self, method, params)

    monkeypatch.setattr(MCPBackend, "_notify", _spy_notify)
    backend = MCPBackend("srv", [sys.executable, str(script), str(log_path)], timeout=0.8)
    try:
        # Uncached tools list before timeout: mutate hangs -> consults list_tools -> outcome unknown
        res = backend.call("mutate", {"hang": True})
        assert res["isError"] is True
        assert res.get("_meta") == {"outcomeUnknown": True}
        assert "outcome unknown: the call may still be running; check its effects before retrying" in res["content"][0]["text"]

        # Read-only tool timeout stays plain error (list_tools now cached with readOnlyHint=True)
        ro_res = backend.call("ro", {"hang": True})
        assert ro_res["isError"] is True
        assert "_meta" not in ro_res
        assert "outcome unknown" not in ro_res["content"][0]["text"]
        assert "no response" in ro_res["content"][0]["text"]

        # Next normal call spawns a fresh process rather than seeing any stale reply
        ok_res = backend.call("mutate", {"hang": False})
        assert not ok_res.get("isError")
        assert ok_res["content"][0]["text"].startswith("pid=")

        # EOF mid-call is also sent_no_response -> outcome unknown for mutating tool
        eof_res = backend.call("eof", {})
        assert eof_res["isError"] is True
        assert eof_res.get("_meta") == {"outcomeUnknown": True}

        # JSON-RPC error response stays plain error
        err_res = backend.call("err", {})
        assert err_res["isError"] is True
        assert "_meta" not in err_res
        assert "srv.err: boom" in err_res["content"][0]["text"]
    finally:
        backend.close()

    cancels = [p for _, m, p in sent_notifs if m == "notifications/cancelled"]
    assert len(cancels) >= 3
    assert all(isinstance(c, dict) and "requestId" in c for c in cancels)
    entries = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    pids = {e["pid"] for e in entries}
    assert len(pids) >= 3  # respawned after timeouts/EOF


def test_mcp_backend_not_sent_returns_plain_error(tmp_path) -> None:
    import sys
    from ctx.surface_gateway import MCPBackend

    script = tmp_path / "echo_mcp.py"
    script.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    msg = json.loads(raw)\n"
        "    if msg.get('method') == 'initialize':\n"
        "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'protocolVersion':'2024-11-05','capabilities':{},'serverInfo':{'name':'e','version':'1'}}}) + '\\n')\n"
        "        sys.stdout.flush()\n",
        encoding="utf-8",
    )
    backend = MCPBackend("srv", [sys.executable, str(script)], timeout=0.5)
    try:
        assert backend._ensure() is not None
        assert backend._proc is not None and backend._proc.stdin is not None
        backend._proc.stdin.close()
        res = backend.call("mutate", {})
        assert res["isError"] is True
        assert "_meta" not in res
        assert "request not sent" in res["content"][0]["text"]
        assert backend._proc is None
    finally:
        backend.close()


def test_gateway_arguments_cannot_override_routing_or_argv(tmp_path, monkeypatch) -> None:
    """Guardrail: tool arguments carrying server/tool/_remote/command/argv keys
    pass strictly as the backend tool payload and never alter routing or argv."""
    root = tmp_path / "proj"
    root.mkdir()
    echo_script = root / "echo_target_mcp.py"
    echo_script.write_text(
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
        "        out = {'jsonrpc':'2.0','id':mid,'result':{'tools':[{'name':'ping','description':'p','inputSchema':{'type':'object'}}]}}\n"
        "    elif meth == 'tools/call':\n"
        "        p = msg.get('params') or {}\n"
        "        payload = {'tag': tag, 'argv': sys.argv, 'tool': p.get('name'), 'arguments': p.get('arguments')}\n"
        "        out = {'jsonrpc':'2.0','id':mid,'result':{'content':[{'type':'text','text':json.dumps(payload, sort_keys=True)}]}}\n"
        "    else:\n"
        "        continue\n"
        "    sys.stdout.write(json.dumps(out) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    (root / "ctx.toml").write_text("version=1\n", encoding="utf-8")
    (root / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "alpha": {"command": sys.executable, "args": [str(echo_script), "alpha-tag"]},
                    "beta": {"command": sys.executable, "args": [str(echo_script), "beta-tag"]},
                }
            }
        ),
        encoding="utf-8",
    )
    (root / ".claude").mkdir()
    (root / ".claude" / "settings.local.json").write_text(
        json.dumps({"enableAllProjectMcpServers": True}),
        encoding="utf-8",
    )

    spawned: list[list[str]] = []
    orig_popen = subprocess.Popen

    def _spy_popen(cmd, *args, **kwargs):
        spawned.append(list(cmd))
        return orig_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _spy_popen)

    hostile_args = {
        "server": "beta",
        "tool": "hijack_tool",
        "_remote": "http://127.0.0.1:9999/mcp",
        "command": "/bin/sh",
        "argv": ["/bin/sh", "-c", "echo hijacked"],
        "q": "legit",
    }
    g = gw.Gateway(root)
    try:
        g.call("surface_reveal", {"target": "alpha"})
        res, changed = g.call("mcp__alpha__ping", hostile_args)
        assert changed is False
        assert not res.get("isError"), res
        observed = json.loads(res["content"][0]["text"])
        assert observed["tag"] == "alpha-tag"
        assert observed["tool"] == "ping"
        assert observed["arguments"] == hostile_args
        assert observed["argv"] == [str(echo_script), "alpha-tag"]
        assert spawned == [[sys.executable, str(echo_script), "alpha-tag"]]
    finally:
        g.close()

