"""Regression tests for interrogate findings (#5, #6, base bugs #1/#2) and
MCP / CLI / statusline / doctor / SDK / hook UX upgrades.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from conftest import make_store, make_ws

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Tester",
    "GIT_AUTHOR_EMAIL": "tester@example.com",
    "GIT_COMMITTER_NAME": "Tester",
    "GIT_COMMITTER_EMAIL": "tester@example.com",
}


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**os.environ, **_GIT_ENV},
        text=True,
        capture_output=True,
        check=True,
    )


_SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")


def _run_cli(*args: str, cwd: Path | None = None, env: dict[str, str] | None = None,
             stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    merged = {**os.environ, **(env or {})}
    existing_pp = merged.get("PYTHONPATH", "")
    merged["PYTHONPATH"] = f"{_SRC_DIR}{os.pathsep}{existing_pp}" if existing_pp else _SRC_DIR
    return subprocess.run(
        [sys.executable, "-m", "ctx", *args],
        cwd=cwd,
        env=merged,
        input=stdin_text,
        text=True,
        capture_output=True,
    )


# ------------------------------------------------------------------ Part A: Finding #5
@pytest.mark.parametrize("raw_json", [
    '{"window_pct": NaN, "model": "claude-sonnet-4"}',
    '{"window_pct": Infinity, "model": "claude-sonnet-4"}',
    '{"window_pct": -Infinity, "model": "claude-sonnet-4"}',
    '{"window_pct": 50, "contained_tokens": Infinity}',
    '{"window_pct": 50, "saved_tokens": NaN}',
])
def test_nonfinite_window_file_fails_open_everywhere(
    tmp_path, state_home, workspace_dir, monkeypatch, raw_json
):
    from ctx import hook, proxywindow, resolver, statusline

    wf = tmp_path / "window.json"
    wf.write_text(raw_json, encoding="utf-8")
    monkeypatch.setenv("CTX_WINDOW_FILE", str(wf))

    # 1. proxywindow fails open
    assert proxywindow.read_window_doc(workspace_dir) == {}

    # 2. resolver fails open
    assert resolver.read_window(workspace_dir) == (None, None)

    # 3. hook window pressure never emits nan%/inf% or raises
    assert hook._window_pct(workspace_dir) is None
    pol = hook._apply_window_pressure({}, str(workspace_dir))
    assert "_window_note" not in pol

    # 4. statusline never raises OverflowError or emits nan%/inf%
    line = statusline.render("claude", {"model": "claude-sonnet-4"}, workspace_root=workspace_dir)
    assert "nan%" not in line.lower()
    assert "inf%" not in line.lower()


def test_statusline_nonfinite_payload_values_never_crash(state_home, workspace_dir):
    from ctx import statusline

    payload = {
        "model": "claude-sonnet-4",
        "context_window": {
            "used_percentage": float("nan"),
            "context_window_size": float("inf"),
            "current_usage": {
                "input_tokens": float("inf"),
                "cache_creation_input_tokens": float("nan"),
                "cache_read_input_tokens": float("-inf"),
            },
        },
    }
    line = statusline.render("claude", payload, workspace_root=workspace_dir)
    assert isinstance(line, str)
    assert "nan" not in line.lower()
    assert "inf" not in line.lower()


# ------------------------------------------------------------------ Part A: Finding #6
def _build_capsule_with_manifest(path: Path, manifest_obj: object) -> Path:
    from ctx.store import canonical_json
    import hashlib

    raw_manifest = canonical_json(manifest_obj)
    mid = hashlib.sha256(raw_manifest).hexdigest()
    member_name = f"manifests/{mid}.json"
    index_obj = {
        "schema": "ctx.capsule/v1",
        "handles": [f"run:{mid[:12]}"],
        "unresolved": [],
        "excluded": [],
        "members": [
            {"name": member_name, "sha256": mid, "bytes": len(raw_manifest)},
        ],
        "closure": {"manifests": [mid], "blobs": []},
    }
    raw_index = canonical_json(index_obj)
    with tarfile.open(path, "w:gz") as tf:
        for name, data in (("capsule.json", raw_index), (member_name, raw_manifest)):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return path


@pytest.mark.parametrize("bad_manifest", [
    {"id": "missing-schema"},
    {"schema": ""},
    {"schema": {"a": 1}},
    {"schema": 123},
    {"schema": ".."},
    {"schema": "ctx.evil/v1"},
    ["not-a-dict"],
])
def test_capsule_verify_and_import_reject_invalid_manifest_schemas(
    tmp_path, state_home, workspace_dir, bad_manifest
):
    from ctx.capsule import CapsuleError, import_capsule, verify

    tar = _build_capsule_with_manifest(tmp_path / "bad.tar.gz", bad_manifest)
    _, _, problems = verify(tar)
    assert problems, f"expected verification failure for {bad_manifest!r}"
    assert any(
        "schema" in p.lower() or "json object" in p.lower()
        for p in problems
    ), problems

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    try:
        with pytest.raises(CapsuleError):
            import_capsule(store, tar)
        # Store must remain clean (nothing imported)
        assert list(store.manifest_dir.glob("*.json")) == []
        assert store.db.execute("SELECT COUNT(*) FROM objects").fetchone()[0] == 0
    finally:
        store.close()


# ------------------------------------------------------------------ Part A: Base Bug #1
def test_confine_rejects_intra_workspace_symlink_chain_bouncing_outside(
    tmp_path, state_home, workspace_dir
):
    from ctx.workspace import PathEscapeError

    safe = workspace_dir / "safe.txt"
    safe.write_text("inside secret\n", encoding="utf-8")

    outside = tmp_path / "outside"
    outside.mkdir()
    back_inside = outside / "back_inside"
    back_inside.symlink_to(safe)

    sub = workspace_dir / "sub"
    sub.mkdir()
    hop2 = sub / "hop2"
    hop2.symlink_to(back_inside)
    hop1 = sub / "hop1"
    hop1.symlink_to("hop2")

    ws = make_ws(workspace_dir)
    with pytest.raises(PathEscapeError):
        ws.confine("sub/hop1", must_exist=True)

    # CLI must fail closed with exit code 2
    proc = _run_cli("--workspace", str(workspace_dir), "get", "repo:sub/hop1",
                    env={"CTX_STATE_HOME": str(state_home)})
    assert proc.returncode == 2


def test_confine_rejects_symlink_loop_and_allows_internal_chain(workspace_dir):
    from ctx.workspace import PathEscapeError

    safe = workspace_dir / "safe.txt"
    safe.write_text("ok\n", encoding="utf-8")
    (workspace_dir / "inner_b").symlink_to("safe.txt")
    (workspace_dir / "inner_a").symlink_to("inner_b")

    (workspace_dir / "loop_a").symlink_to("loop_b")
    (workspace_dir / "loop_b").symlink_to("loop_a")

    ws = make_ws(workspace_dir)
    assert ws.confine("inner_a", must_exist=True) == safe.resolve()
    with pytest.raises(PathEscapeError):
        ws.confine("loop_a", must_exist=True)


# ------------------------------------------------------------------ Part A: Base Bug #2
def test_mcp_stdio_handles_non_dict_params_without_crashing(state_home, workspace_dir):
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": []},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": "bad"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": 123},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": None},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/list"},
    ]
    stdin_payload = "\n".join(json.dumps(r) for r in requests) + "\n"
    proc = _run_cli(
        "mcp", "--bounded-only", "--workspace", str(workspace_dir),
        env={"CTX_STATE_HOME": str(state_home)},
        stdin_text=stdin_payload,
    )
    assert proc.returncode == 0, proc.stderr
    responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    by_id = {r["id"]: r for r in responses}
    for bad_id in (1, 2, 3, 4):
        assert by_id[bad_id]["error"]["code"] == -32602
    assert "tools" in by_id[5]["result"]
    assert by_id[5]["result"]["tools"][0]["name"] == "ctx"


# ------------------------------------------------------------------ Part B.1: MCP UX
def test_mcp_schema_annotations_and_dispatch_hardening(state_home, workspace_dir, monkeypatch):
    from ctx.mcp import TOOL_SCHEMA, dispatch_bounded
    from ctx.retrieval import RetrievalError

    assert TOOL_SCHEMA["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": False,
        "openWorldHint": False,
    }
    assert "checkpoint:<id>" in TOOL_SCHEMA["inputSchema"]["properties"]["ref"]["description"]

    (workspace_dir / "demo.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    monkeypatch.setenv("CTX_PRIVATE_LEDGERS_ALL", "1")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    try:
        # doctor on non-Antigravity workspace must NOT fail for missing Antigravity plugin
        doc_out = dispatch_bounded(ws, store, {"op": "doctor"})
        assert "plugin manifest" not in doc_out.lower()
        assert "PROBLEMS FOUND" not in doc_out

        # checkpoint rejects bare string for list fields
        with pytest.raises(RetrievalError, match="list"):
            dispatch_bounded(ws, store, {
                "op": "checkpoint",
                "options": {"goal": "ship", "evidence": "run:123456"},
            })

        # maxTokens=True (bool) does not collapse budget to 1 token; None options safe
        out = dispatch_bounded(ws, store, {
            "op": "search",
            "ref": "repo:",
            "patterns": ["alpha"],
            "options": {"maxTokens": True, "context": None, "budget": None, "depth": None},
        })
        assert "alpha" in out

        # unknown op gives close match + valid ops
        with pytest.raises(RetrievalError) as exc_info:
            dispatch_bounded(ws, store, {"op": "seach"})
        msg = str(exc_info.value)
        assert "search" in msg
        assert "Valid ops:" in msg or "valid ops" in msg.lower()
    finally:
        store.close()


def test_mcp_q_op_charges_turn_budget(state_home, workspace_dir, monkeypatch):
    from ctx.mcp import dispatch_bounded

    (workspace_dir / "mod.py").write_text("def target():\n    return 42\n", encoding="utf-8")
    monkeypatch.setenv("CTX_CONVERSATION_ID", "conv-q-budget")
    monkeypatch.setenv("CTX_TURN_ID", "turn-1")

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    try:
        before = store.add_turn_tokens("conv-q-budget", "turn-1", 0)
        out = dispatch_bounded(ws, store, {"op": "q", "options": {"pipeline": "search target"}})
        assert "target" in out
        after = store.add_turn_tokens("conv-q-budget", "turn-1", 0)
        assert after > before
    finally:
        store.close()


def test_mcp_pinned_workspace_error_and_alias_resolution(tmp_path, state_home, monkeypatch):
    from ctx import mcp
    from ctx.mcp import _tool_call

    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    (ws_a / "ctx.toml").write_text(f'version = 1\n[aliases]\nother = "{ws_b}"\n', encoding="utf-8")
    (ws_b / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    (ws_b / "b.py").write_text("MARKER_B = 1\n", encoding="utf-8")

    # Pinned to ws_a: mismatched workspace returns clear guidance
    err = _tool_call(
        {"name": "ctx", "arguments": {"op": "search", "ref": "repo:", "patterns": ["MARKER_B"], "workspace": str(ws_b)}},
        pinned_workspace=str(ws_a.resolve()),
    )
    assert err["isError"] is True
    assert "workspace is pinned for this MCP server; omit arguments.workspace" in err["content"][0]["text"]

    # Pinned to ws_a: passing the same resolved workspace succeeds
    ok = _tool_call(
        {"name": "ctx", "arguments": {"op": "map", "workspace": str(ws_a)}},
        pinned_workspace=str(ws_a.resolve()),
    )
    assert ok.get("isError") is not True

    # Unpinned with cwd=ws_a: alias "other" resolves to ws_b
    monkeypatch.chdir(ws_a)
    mcp._WS_CACHE.clear()
    aliased = _tool_call(
        {"name": "ctx", "arguments": {"op": "search", "ref": "repo:", "patterns": ["MARKER_B"], "workspace": "other"}},
    )
    assert aliased.get("isError") is not True
    assert "MARKER_B" in aliased["content"][0]["text"]


# ------------------------------------------------------------------ Part B.2: CLI, Statusline, Doctor, Gain, Errors
def test_cli_mcp_and_statusline_help_and_unknown_flag_fast_paths(state_home):
    for sub in ("mcp", "statusline"):
        h = _run_cli(sub, "--help", env={"CTX_STATE_HOME": str(state_home)}, stdin_text="")
        assert h.returncode == 0
        assert sub in h.stdout.lower()

        bad = _run_cli(sub, "--no-such-flag", env={"CTX_STATE_HOME": str(state_home)}, stdin_text="")
        assert bad.returncode == 2
        assert "usage:" in bad.stderr.lower()


def test_statusline_window_fallback_pressure_indicator_and_sidecar_detection(
    tmp_path, state_home, workspace_dir, monkeypatch
):
    from ctx import statusline

    # Clean behavior without CTX_WINDOW_FILE and workspace_root=None
    monkeypatch.delenv("CTX_WINDOW_FILE", raising=False)
    monkeypatch.delenv("CTX_PRIVATE_LEDGERS_ALL", raising=False)
    plain = statusline.render("antigravity", {"model": "gemini-2.5"}, workspace_root=None)
    assert "gemini-2.5" in plain

    # With CTX_WINDOW_FILE: falls back to model + window_pct, shows pressure indicator & idle (not off)
    wf = tmp_path / "win.json"
    wf.write_text(json.dumps({
        "model": "claude-sonnet-4",
        "window_pct": 85,
        "contained_tokens": 2400,
    }), encoding="utf-8")
    monkeypatch.setenv("CTX_WINDOW_FILE", str(wf))

    rendered = statusline.render("claude", {}, workspace_root=workspace_dir)
    assert "claude-sonnet-4" in rendered
    assert "85%" in rendered
    assert "⚠" in rendered
    assert "off" not in rendered

    # Multi-harness host marker recognition (e.g. .ctx/hosts/hermes.json) without window file
    monkeypatch.delenv("CTX_WINDOW_FILE", raising=False)
    marker = workspace_dir / ".ctx" / "hosts" / "hermes.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text('{"mcp": "ctx mcp --bounded-only"}', encoding="utf-8")
    rendered2 = statusline.render("claude", {"model": "claude-sonnet-4"}, workspace_root=workspace_dir)
    assert "idle" in rendered2 and "off" not in rendered2


def test_doctor_json_gain_json_stats_session_and_worktree_checks(tmp_path, state_home, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-b", "feat", str(wt), "HEAD")

    wf = tmp_path / "gateway-win.json"
    wf.write_text(json.dumps({"model": "claude-sonnet-4", "window_pct": 62, "contained_tokens": 1200}),
                  encoding="utf-8")
    env = {
        "CTX_STATE_HOME": str(state_home),
        "CTX_PRIVATE_LEDGERS_ALL": "1",
        "CTX_WINDOW_FILE": str(wf),
    }

    doc = _run_cli("--workspace", str(wt), "doctor", "--json", env=env)
    assert doc.returncode == 0, doc.stderr + doc.stdout
    doc_data = json.loads(doc.stdout)
    assert doc_data["schema"] == "ctx.doctor/v1"
    names = {c["name"]: c for c in doc_data["checks"]}
    assert "worktree" in names["workspace resolved"]["detail"]
    assert "session ledgers" in names
    assert "window telemetry" in names
    assert "sidecar" in names["an agent is wrapped"]["detail"]

    gain = _run_cli("--workspace", str(wt), "gain", "--json", env=env)
    assert gain.returncode == 0, gain.stderr
    gain_data = json.loads(gain.stdout)
    assert gain_data["schema"] == "ctx.gain/v1"

    stats = _run_cli("--workspace", str(wt), "stats", "--session", env=env)
    assert stats.returncode == 0, stats.stderr
    assert "62%" in stats.stdout


def test_store_missing_handle_hint_did_you_mean_and_hook_checkpoint_nudge(
    tmp_path, state_home, workspace_dir, monkeypatch
):
    from ctx import cliux, hook
    from ctx.store import Store, UnknownIdError

    # 1. Store 64-char missing id includes GC / ctx pin hint (+ local backend note)
    (workspace_dir / "ctx.toml").write_text('version = 1\n[store]\nbackend = "local"\n', encoding="utf-8")
    ws = make_ws(workspace_dir)
    store = Store(ws.workspace_id, workspace_root=ws.root)
    try:
        with pytest.raises(UnknownIdError) as exc_info:
            store.get_blob("a" * 64)
        msg = str(exc_info.value)
        assert "ctx pin" in msg
        assert "local" in msg.lower()
    finally:
        store.close()

    # 2. cliux did_you_mean for "status"
    sug = cliux.did_you_mean("status")
    assert "doctor" in sug and "gain" in sug

    # 3. hook.py checkpoint nudge at >=80%, absent at 75%
    wf = tmp_path / "win.json"
    monkeypatch.setenv("CTX_WINDOW_FILE", str(wf))

    wf.write_text(json.dumps({"window_pct": 84}), encoding="utf-8")
    hi = hook._apply_window_pressure({}, str(workspace_dir))
    assert "consider ctx checkpoint" in hi["_window_note"]
    assert hi["_window_note"].endswith(" [window 84% full — budgets tightened]")

    wf.write_text(json.dumps({"window_pct": 75}), encoding="utf-8")
    lo = hook._apply_window_pressure({}, str(workspace_dir))
    assert "consider ctx checkpoint" not in lo["_window_note"]
    assert lo["_window_note"].endswith(" [window 75% full — budgets tightened]")


# ------------------------------------------------------------------ Part B.3: Python SDK & CtxError
def test_top_level_exports_and_ctx_error_hierarchy():
    import ctx
    from ctx import CommandResult, CtxError, ToolSession
    from ctx.edit_transactions import EditTransactionError
    from ctx.execution import ExecutionError
    from ctx.intake import IntakeError
    from ctx.refs import RefError
    from ctx.retrieval import RetrievalError
    from ctx.store import StoreError
    from ctx.workspace import WorkspaceError

    assert ToolSession is not None
    assert CommandResult is not None
    assert "ToolSession" in ctx.__all__
    for err_cls in (
        StoreError,
        RefError,
        RetrievalError,
        WorkspaceError,
        ExecutionError,
        IntakeError,
        EditTransactionError,
    ):
        assert issubclass(err_cls, CtxError), f"{err_cls.__name__} must subclass CtxError"


def test_tool_session_new_methods_and_worktree_properties(tmp_path, state_home, monkeypatch):
    from ctx import ToolSession

    repo = tmp_path / "sdkrepo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    wt = tmp_path / "sdkwt"
    _git(repo, "worktree", "add", "-b", "feature", str(wt), "HEAD")

    wf = tmp_path / "sdk-win.json"
    wf.write_text(json.dumps({"window_pct": 42, "model": "claude-sonnet-4"}), encoding="utf-8")
    monkeypatch.setenv("CTX_WINDOW_FILE", str(wf))

    async def _exercise():
        s_main = ToolSession(repo)
        s_wt = ToolSession(wt, durable=True)

        assert s_main.workspace_id == s_wt.workspace_id
        assert s_wt.commondir == repo.resolve()
        assert s_wt.window_state()["window_pct"] == 42

        packed = await s_wt.pack("understand add and mul")
        assert "calc.py" in packed

        # Multi-pattern search with glob
        searched = await s_wt.search("repo:", ["def add", "def mul"], glob="*.py")
        assert "add" in searched and "mul" in searched

        # Enhanced get: symbol & hashlines
        sym = await s_wt.get("repo:calc.py", symbol="add")
        assert "return a + b" in sym
        hl = await s_wt.get("repo:calc.py", start_line=1, end_line=2, hashlines=True)
        assert "add" in hl

        # Durable intake returns IntakeReceipt and admits handle
        receipt = await s_wt.intake("hello intake line\n" * 5, label="note", name="memo.txt")
        assert receipt.address.startswith(("run:", "blob:"))
        assert any(h.startswith(("run:", "blob:")) for h in s_wt.handles)

        # Checkpoint create + show + string validation
        with pytest.raises(ValueError, match="sequence of strings"):
            await s_wt.checkpoint("bad", evidence="run:123456")

        cp_text = await s_wt.checkpoint(
            "verify sdk",
            state="testing",
            decisions=["use commondir"],
            evidence=[receipt.address],
            files=["calc.py"],
        )
        assert "checkpoint:" in cp_text
        cp_handles = [h for h in s_wt.handles if h.startswith("checkpoint:")]
        assert cp_handles
        shown = await s_wt.checkpoint(show=cp_handles[0])
        assert "verify sdk" in shown

    asyncio.run(_exercise())
