"""Acceptance tests for multi-worktree CAS sharing, concurrent index safety,
confinement/redaction hardening, git-clean private ledgers, LSP reuse,
gateway CTX_WINDOW_FILE bridge, and MCP pack/checkpoint/pinning.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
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


def _make_git_repo(path: Path, *, remote: str | None = None, ctx_toml: str | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    if remote:
        _git(path, "remote", "add", "origin", remote)
    (path / "app.py").write_text("def greet():\n    return 'MAIN'\n", encoding="utf-8")
    if ctx_toml is not None:
        (path / "ctx.toml").write_text(ctx_toml, encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "init")
    return path


# ------------------------------------------------------------------ Unit 1
def test_linked_worktrees_share_workspace_id_and_cas_store_with_remote(tmp_path, monkeypatch):
    from ctx.execution import run_capture
    from ctx.retrieval import Selector, get
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    state = tmp_path / "state"
    monkeypatch.setenv("CTX_STATE_HOME", str(state))
    repo = _make_git_repo(tmp_path / "repo", remote="https://github.com/example/demo.git")
    wt_branch = repo / ".branchyard" / "worktrees" / "child1"
    wt_detach = repo / ".branchyard" / "worktrees" / "child_detach"
    wt_branch.parent.mkdir(parents=True)
    _git(repo, "worktree", "add", "-b", "feat/child1", str(wt_branch), "HEAD")
    _git(repo, "worktree", "add", "--detach", str(wt_detach), "HEAD")

    ws_main = resolve_workspace(cwd=repo)
    ws_b = resolve_workspace(cwd=wt_branch)
    ws_d = resolve_workspace(cwd=wt_detach)

    assert ws_main.workspace_id == ws_b.workspace_id == ws_d.workspace_id
    assert ws_main.git is not None and ws_b.git is not None and ws_d.git is not None
    assert ws_main.git.remote == ws_b.git.remote == ws_d.git.remote == "github.com/example/demo"
    assert ws_main.git.head == ws_b.git.head == ws_d.git.head and ws_b.git.head is not None

    st_main = Store(ws_main.workspace_id, workspace_root=ws_main.root)
    st_b = Store(ws_b.workspace_id, workspace_root=ws_b.root)
    st_d = Store(ws_d.workspace_id, workspace_root=ws_d.root)
    try:
        cap = run_capture(ws_main, [sys.executable, "-c", "print('shared-evidence')"], store=st_main)
        handle = f"run:{cap.manifest_id[:12]}"
        assert "shared-evidence" in get(st_b, ws_b, handle, Selector())
        assert "shared-evidence" in get(st_d, ws_d, handle, Selector())
    finally:
        st_main.close()
        st_b.close()
        st_d.close()


def test_linked_worktrees_without_remote_share_workspace_id_via_commondir(tmp_path, monkeypatch):
    from ctx.workspace import resolve_workspace

    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    repo = _make_git_repo(tmp_path / "repo")
    wt = tmp_path / "wt1"
    _git(repo, "worktree", "add", "-b", "b1", str(wt), "HEAD")

    ws_main = resolve_workspace(cwd=repo)
    ws_wt = resolve_workspace(cwd=wt)
    assert ws_main.git is not None and ws_main.git.remote is None
    assert ws_wt.git is not None and ws_wt.git.remote is None
    assert ws_wt.git.head == ws_main.git.head
    assert ws_main.workspace_id == ws_wt.workspace_id


def test_uncommitted_ancestor_ctx_toml_never_hijacks_nested_worktree(tmp_path, monkeypatch):
    from ctx.hook import _ancestor_workspace
    from ctx.retrieval import Selector, get
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    repo = _make_git_repo(tmp_path / "repo")
    # Uncommitted ctx.toml in main checkout
    (repo / "ctx.toml").write_text('version = 1\nrepo_key = "demo-shared"\n', encoding="utf-8")
    child = repo / ".branchyard" / "worktrees" / "child1"
    child.parent.mkdir(parents=True)
    _git(repo, "worktree", "add", "-b", "child1", str(child), "HEAD")
    (child / "app.py").write_text("def greet():\n    return 'CHILD'\n", encoding="utf-8")
    (child / "child_only.py").write_text("MARKER = 42\n", encoding="utf-8")

    ws_main = resolve_workspace(cwd=repo)
    ws_child = resolve_workspace(cwd=child)
    assert ws_child.root == child.resolve()
    assert Path(_ancestor_workspace(str(child))).resolve() == child.resolve()
    # Inherits uncommitted policy read-only without changing root
    assert ws_child.config.repo_key == "demo-shared"
    assert ws_child.workspace_id == ws_main.workspace_id

    store = Store(ws_child.workspace_id, workspace_root=ws_child.root)
    try:
        assert "CHILD" in get(store, ws_child, "repo:app.py", Selector())
        assert "MARKER = 42" in get(store, ws_child, "repo:child_only.py", Selector())
    finally:
        store.close()


def test_local_store_backend_isolated_per_worktree_in_single_process(tmp_path, monkeypatch):
    from ctx.execution import run_capture
    from ctx.mcp import _WS_CACHE, _resolve_cached
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    repo = _make_git_repo(
        tmp_path / "repo",
        ctx_toml='version = 1\nrepo_key = "local-store-repo"\n[store]\nbackend = "local"\n',
    )
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    _git(repo, "worktree", "add", "-b", "b1", str(wt1), "HEAD")
    _git(repo, "worktree", "add", "-b", "b2", str(wt2), "HEAD")

    ws1 = resolve_workspace(str(wt1))
    st1 = Store(ws1.workspace_id, workspace_root=ws1.root)
    cap = run_capture(ws1, [sys.executable, "-c", "print('wt1-local')"], store=st1)
    st1.close()

    # Resolving wt2 must not misroute wt1's local Store
    ws2 = resolve_workspace(str(wt2))
    assert ws1.workspace_id == ws2.workspace_id
    st1_again = Store(ws1.workspace_id, workspace_root=ws1.root)
    st2 = Store(ws2.workspace_id, workspace_root=ws2.root)
    try:
        assert str(wt1.resolve()) in str(st1_again.root)
        assert str(wt2.resolve()) in str(st2.root)
        assert st1_again.get_manifest(cap.manifest_id)["id"].endswith(cap.manifest_id)
    finally:
        st1_again.close()
        st2.close()

    # And MCP's cached resolver keeps them distinct in one server process
    _WS_CACHE.clear()
    _, mcp_st1 = _resolve_cached(str(wt1))
    _, mcp_st2 = _resolve_cached(str(wt2))
    assert str(wt1.resolve()) in str(mcp_st1.root)
    assert str(wt2.resolve()) in str(mcp_st2.root)
    _WS_CACHE.clear()


# ------------------------------------------------------------------ Unit 2
def test_codeindex_worktree_isolated_and_flock_serialized(tmp_path, monkeypatch):
    from ctx import codeindex
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    state = tmp_path / "state"
    monkeypatch.setenv("CTX_STATE_HOME", str(state))
    repo = _make_git_repo(tmp_path / "repo", ctx_toml='version = 1\nrepo_key = "idx-shared"\n')
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    _git(repo, "worktree", "add", "--detach", str(wt1), "HEAD")
    _git(repo, "worktree", "add", "--detach", str(wt2), "HEAD")

    for i in range(6):
        (wt1 / f"many_{i}.py").write_text(f"def many_{i}():\n    return 'NEEDLE_{i}'\n", encoding="utf-8")

    ws1 = resolve_workspace(str(wt1))
    ws2 = resolve_workspace(str(wt2))
    st1 = Store(ws1.workspace_id, state_root=state)
    st2 = Store(ws2.workspace_id, state_root=state)
    try:
        idx1 = codeindex.Index(st1, ws1)
        idx2 = codeindex.Index(st2, ws2)
        assert idx1.dir != idx2.dir
        idx1.sync()
        idx2.sync()
        idx1.close()
        assert idx1.candidates(codeindex.expr_for_literal("NEEDLE_5")) == ["many_5.py"]
        assert idx1.meta("many_5.py") is not None

        # Concurrent syncs on the SAME worktree stay serialized with zero crashes
        errors: list[Exception] = []

        def worker(n: int) -> None:
            try:
                ix = codeindex.Index(st1, ws1)
                for k in range(5):
                    (wt1 / f"t_{n}_{k}.py").write_text(f"X = 'TOK_{n}_{k}'\n", encoding="utf-8")
                    ix.sync()
                    assert f"t_{n}_{k}.py" in ix.candidates(codeindex.expr_for_literal(f"TOK_{n}_{k}"))
                ix.close()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors
        idx1.close()
        idx2.close()
    finally:
        st1.close()
        st2.close()


def test_facts_connect_never_unlinks_locked_db_and_isolates_worktree_decls(tmp_path, monkeypatch):
    from ctx import facts
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    state = tmp_path / "state"
    monkeypatch.setenv("CTX_STATE_HOME", str(state))
    repo = _make_git_repo(tmp_path / "repo", ctx_toml='version = 1\nrepo_key = "facts-shared"\n')
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    _git(repo, "worktree", "add", "--detach", str(wt1), "HEAD")
    _git(repo, "worktree", "add", "--detach", str(wt2), "HEAD")

    ws1 = resolve_workspace(str(wt1))
    ws2 = resolve_workspace(str(wt2))
    st1 = Store(ws1.workspace_id, state_root=state)
    st2 = Store(ws2.workspace_id, state_root=state)
    try:
        # 1. Per-worktree isolation for decls
        (wt1 / "app.py").write_text("def only_in_wt1():\n    return 1\n", encoding="utf-8")
        (wt2 / "app.py").write_text("def only_in_wt2():\n    return 2\n", encoding="utf-8")
        assert facts.facts_db_path(st1, ws1) != facts.facts_db_path(st2, ws2)
        assert facts.derive_file(st1, ws1, "app.py")["ok"]
        assert facts.derive_file(st2, ws2, "app.py")["ok"]
        assert [r["symbol"] for r in facts.decls_rows(ws1, st1)] == ["only_in_wt1"]
        assert [r["symbol"] for r in facts.decls_rows(ws2, st2)] == ["only_in_wt2"]

        # 2. Transient SQLite lock NEVER unlinks live facts.sqlite
        db_path = facts.facts_db_path(st1, ws1)
        inode_before = db_path.stat().st_ino
        real_connect = facts.sqlite3.connect

        class _LockedConn:
            def execute(self, _sql):
                raise sqlite3.OperationalError("database is locked")

            def close(self):
                pass

        monkeypatch.setattr(facts.sqlite3, "connect", lambda *a, **k: _LockedConn())
        assert facts._connect(st1, ws1) is None
        monkeypatch.setattr(facts.sqlite3, "connect", real_connect)
        assert db_path.exists()
        assert db_path.stat().st_ino == inode_before
        assert [r["symbol"] for r in facts.decls_rows(ws1, st1)] == ["only_in_wt1"]
    finally:
        st1.close()
        st2.close()


def test_scip_index_worktree_scoped_atomic_and_checks_files_sha(tmp_path, monkeypatch):
    from ctx import scip_index, scip_ingest
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    state = tmp_path / "state"
    monkeypatch.setenv("CTX_STATE_HOME", str(state))
    repo = _make_git_repo(tmp_path / "repo", ctx_toml='version = 1\nrepo_key = "scip-shared"\n')
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    _git(repo, "worktree", "add", "--detach", str(wt1), "HEAD")
    _git(repo, "worktree", "add", "--detach", str(wt2), "HEAD")

    (wt1 / "app.py").write_text("def wt1_only():\n    return 1\n", encoding="utf-8")
    old_ts = time.time() - 120
    os.utime(wt1 / "app.py", (old_ts, old_ts))
    (wt2 / "app.py").write_text("def wt2_only():\n    return 2\n", encoding="utf-8")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_scip = fake_bin / "scip-python"
    fake_scip.write_text(
        f"#!{sys.executable}\nimport os, sys\nfrom pathlib import Path\n"
        "if os.environ.get('FAKE_FAIL') == '1':\n    sys.stderr.write('boom\\n')\n    sys.exit(1)\n"
        "Path(sys.argv[-1]).write_bytes(b'VALID_SCIP_BYTES')\n",
        encoding="utf-8",
    )
    fake_scip.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

    ws1 = resolve_workspace(str(wt1))
    ws2 = resolve_workspace(str(wt2))
    st1 = Store(ws1.workspace_id, state_root=state)
    st2 = Store(ws2.workspace_id, state_root=state)
    try:
        p2, _ = scip_index.build(ws2, st2, language="python")
        assert scip_index.index_path(st1, ws1) != scip_index.index_path(st2, ws2)
        assert scip_ingest.find_index(ws1, st1) is None
        assert scip_ingest.index_is_current(ws2, p2) is True
        assert scip_ingest.index_is_current(ws1, p2) is False

        # Failed rebuild must preserve prior valid index
        monkeypatch.setenv("FAKE_FAIL", "1")
        with pytest.raises(scip_index.IndexError_):
            scip_index.build(ws2, st2, language="python")
        assert p2.is_file() and p2.read_bytes() == b"VALID_SCIP_BYTES"
    finally:
        st1.close()
        st2.close()


# ------------------------------------------------------------------ Unit 3
def test_compress_confines_paths_rejects_ignored_and_accepts_handles(tmp_path, monkeypatch, capsys):
    from ctx.cli import main
    from ctx.execution import run_capture

    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE_SECRET=1\n", encoding="utf-8")
    (ws_dir / "doc.txt").write_text("Alpha service documentation.\n", encoding="utf-8")
    (ws_dir / ".env").write_text("DB_PASSWORD=topsecret\n", encoding="utf-8")

    # Outside file rejected
    assert main(["--workspace", str(ws_dir), "compress", str(outside), "--query", "OUTSIDE_SECRET"]) == 2
    assert "outside" in capsys.readouterr().err

    # .env rejected
    assert main(["--workspace", str(ws_dir), "compress", ".env", "--query", "DB_PASSWORD"]) == 2
    assert "excluded" in capsys.readouterr().err

    # --cache-prefix outside / .env rejected
    assert main(["--workspace", str(ws_dir), "compress", "doc.txt", "--query", "Alpha", "--cache-prefix", str(outside)]) == 2
    capsys.readouterr()
    assert main(["--workspace", str(ws_dir), "compress", "doc.txt", "--query", "Alpha", "--cache-prefix", ".env"]) == 2
    capsys.readouterr()

    # Handle support (run: and blob:) with redaction
    ws = make_ws(ws_dir)
    store = make_store(ws)
    try:
        tok = "ghp_1234567890abcdefghijklmnopqrstuvwx"
        cap = run_capture(
            ws,
            [sys.executable, "-c", f"print('RESULT_OK token={tok}')"],
            store=store,
        )
        run_handle = f"run:{cap.manifest_id[:12]}"
        blob_id = store.put_blob(f"BLOB_MATCH token={tok}\n".encode("utf-8"))
        blob_handle = f"blob:{blob_id[:12]}"
    finally:
        store.close()

    assert main(["--workspace", str(ws_dir), "compress", run_handle, "--query", "RESULT_OK"]) == 0
    out_run = capsys.readouterr().out
    assert "RESULT_OK" in out_run and tok not in out_run and "[ctx:redacted:github-token:" in out_run

    assert main(["--workspace", str(ws_dir), "compress", blob_handle, "--query", "BLOB_MATCH"]) == 0
    out_blob = capsys.readouterr().out
    assert "BLOB_MATCH" in out_blob and tok not in out_blob


def test_mcp_workspace_pinning_and_pack_checkpoint_ops(tmp_path, monkeypatch):
    from ctx.mcp import _tool_call

    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    (ws_a / "billing.py").write_text("def reconcile_invoice():\n    return 1\n", encoding="utf-8")
    (ws_b / "secret.txt").write_text("OTHER_SECRET\n", encoding="utf-8")

    # Pinned workspace rejects overriding arguments.workspace
    res_escape = _tool_call(
        {
            "name": "ctx",
            "arguments": {"op": "get", "workspace": str(ws_b), "ref": "repo:secret.txt"},
        },
        pinned_workspace=str(ws_a),
    )
    assert res_escape["isError"] is True
    assert "pinned" in res_escape["content"][0]["text"]

    # Pack op via MCP
    res_pack = _tool_call(
        {
            "name": "ctx",
            "arguments": {"op": "pack", "options": {"task": "fix reconcile_invoice in billing.py"}},
        },
        pinned_workspace=str(ws_a),
    )
    assert res_pack["isError"] is False, res_pack
    assert "billing.py" in res_pack["content"][0]["text"]

    # Checkpoint create + show via MCP
    res_cp = _tool_call(
        {
            "name": "ctx",
            "arguments": {"op": "checkpoint", "options": {"goal": "verify billing reconciliation"}},
        },
        pinned_workspace=str(ws_a),
    )
    assert res_cp["isError"] is False, res_cp
    cp_text = res_cp["content"][0]["text"]
    m = re.search(r"checkpoint:([0-9a-f]{12})", cp_text)
    assert m, cp_text

    res_show = _tool_call(
        {
            "name": "ctx",
            "arguments": {"op": "checkpoint", "ref": f"checkpoint:{m.group(1)}"},
        },
        pinned_workspace=str(ws_a),
    )
    assert res_show["isError"] is False
    assert "verify billing reconciliation" in res_show["content"][0]["text"]


def test_git_dir_denied_and_edit_out_confined(tmp_path, monkeypatch, capsys):
    from ctx import anchors
    from ctx.cli import main
    from ctx.mcp import _tool_call
    from ctx.retrieval import Selector, get

    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    repo = _make_git_repo(tmp_path / "repo")
    (repo / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
    (repo / ".env").write_text("KEEP=1\n", encoding="utf-8")
    ws = make_ws(repo)
    store = make_store(ws)
    try:
        # .git/config is blocked; .gitignore remains readable
        assert ws.is_ignored(".git")
        assert ws.is_ignored(".git/config")
        assert not ws.is_ignored(".gitignore")
        with pytest.raises(Exception):
            get(store, ws, "repo:.git/config", Selector())
        assert "*.pyc" in get(store, ws, "repo:.gitignore", Selector())
    finally:
        store.close()

    # ctx_edit MCP refuses .git/config mutation
    git_cfg = (repo / ".git" / "config").read_text(encoding="utf-8")
    first_line = git_cfg.splitlines()[0]
    span = anchors.format_span(1, 1, anchors.anchor([first_line]))
    res = _tool_call(
        {
            "name": "ctx_edit",
            "arguments": {
                "op": "replace",
                "ref": "repo:.git/config",
                "span": span,
                "replacement": "# pwned\n",
                "apply": True,
            },
        },
        edit_workspace=str(repo),
    )
    assert res["isError"] is True
    assert "# pwned" not in (repo / ".git" / "config").read_text(encoding="utf-8")

    # ctx edit plan --out .env and --out .git/config are refused
    app_span = anchors.format_span(1, 1, anchors.anchor(["def greet():"]))
    req = repo / "req.json"
    req.write_text(
        json.dumps({"schema": "ctx.edit-request/v1", "edits": [{"path": "app.py", "span": app_span, "replacement": "def greet():\n"}]}),
        encoding="utf-8",
    )
    assert main(["--workspace", str(repo), "edit", "plan", "req.json", "--out", ".env"]) == 2
    capsys.readouterr()
    assert (repo / ".env").read_text(encoding="utf-8") == "KEEP=1\n"
    assert main(["--workspace", str(repo), "edit", "plan", "req.json", "--out", ".git/config"]) == 2
    capsys.readouterr()


def test_init_template_includes_all_redaction_patterns_and_pack_json_redacts(tmp_path, monkeypatch, capsys):
    from ctx.cli import main
    from ctx.config import load_config
    from ctx.installer import init_workspace
    from ctx.textutil import REDACTION_PATTERNS

    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    repo = _make_git_repo(tmp_path / "repo")
    init_workspace(repo, quiet=True)
    missing = set(REDACTION_PATTERNS) - set(load_config(repo).redaction.patterns)
    assert not missing

    (repo / "headers.log").write_text(
        "Authorization: Bearer aiplex_live_secret_token_9876543210abcdef\n", encoding="utf-8"
    )
    assert main(["--workspace", str(repo), "get", "repo:headers.log"]) == 0
    out = capsys.readouterr().out
    assert "aiplex_live_secret_token" not in out
    assert "[ctx:redacted:bearer-token:" in out

    # ctx pack @.env refused & ctx pack --json redacts commit history
    (repo / ".env").write_text("DB_PASSWORD=super_secret\n", encoding="utf-8")
    assert main(["--workspace", str(repo), "pack", "@.env", "--json"]) == 2
    capsys.readouterr()

    tok = "ghp_1234567890abcdefghijklmnopqrstuvwx"
    for i in range(6):
        (repo / f"m_{i}.py").write_text(f"X = {i}\n", encoding="utf-8")
    (repo / "ledger.py").write_text("def quantum_reconcile_fn():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", "ledger.py", *[f"m_{i}.py" for i in range(6)])
    _git(repo, "commit", "-m", f"quantum_reconcile_fn secret {tok}")
    assert main(["--workspace", str(repo), "pack", "quantum_reconcile_fn", "--json"]) == 0
    raw_json = capsys.readouterr().out
    assert tok not in raw_json
    assert "[ctx:redacted:github-token:" in raw_json


def test_collab_and_lsp_enforce_confinement_and_ignore_policy(tmp_path, monkeypatch, capsys):
    from ctx.cli import main
    from ctx import lsp_service

    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    (ws_dir / "secrets").mkdir()
    (ws_dir / "secrets" / "cred.py").write_text("API_KEY = 'secret'\n", encoding="utf-8")
    outside = tmp_path / "outside_plan.json"
    outside.write_text(json.dumps([{"goal": "leak", "check": "true"}]), encoding="utf-8")

    # collab plan rejects outside file
    assert main(["--workspace", str(ws_dir), "collab", "new", "--goal", "g"]) == 0
    tid = capsys.readouterr().out.strip()
    assert main(["--workspace", str(ws_dir), "collab", "claim", tid, "--by", "claude"]) == 0
    capsys.readouterr()
    assert main(["--workspace", str(ws_dir), "collab", "plan", tid, "--by", "claude", "--file", str(outside)]) == 2
    capsys.readouterr()

    # cmd_lsp and lsp_service.dispatch reject ignored files
    assert main(["--workspace", str(ws_dir), "lsp", "hover", "secrets/cred.py:1:1"]) == 2
    assert "excluded" in capsys.readouterr().err

    class _DummyClient:
        root = ws_dir
        documents: dict = {}
        diagnostics: dict = {}

    with pytest.raises(lsp_service.LspError, match="excluded"):
        lsp_service.dispatch(_DummyClient(), {"rel": "secrets/cred.py", "operation": "hover", "line": 1, "col": 1})


# ------------------------------------------------------------------ Unit 4
def test_capsule_import_maps_invocation_to_run_and_supports_alias_export(tmp_path, monkeypatch):
    from ctx import capsule, checkpoint
    from ctx.execution import run_capture
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    state_a = tmp_path / "state_a"
    state_b = tmp_path / "state_b"
    ws_a_dir = tmp_path / "ws_a"
    ws_b_dir = tmp_path / "ws_b"
    ws_a_dir.mkdir()
    ws_b_dir.mkdir()
    (ws_a_dir / "ctx.toml").write_text(f'version = 1\n[aliases]\npeer = "{ws_b_dir}"\n', encoding="utf-8")

    monkeypatch.setenv("CTX_STATE_HOME", str(state_a))
    ws_b = resolve_workspace(str(ws_b_dir))
    st_b_src = Store(ws_b.workspace_id, state_root=state_a)
    cap = run_capture(ws_b, [sys.executable, "-c", "print('alias-run')"], store=st_b_src)
    run_id = cap.manifest_id[:12]

    # Export from ws_a using ws:peer/run:<id>
    ws_a = resolve_workspace(str(ws_a_dir))
    st_a = Store(ws_a.workspace_id, state_root=state_a)
    cap_file = tmp_path / "ev.capsule"
    try:
        rep = capsule.export(st_a, [f"ws:peer/run:{run_id}"], cap_file, ws=ws_a)
        assert rep.manifests >= 1
        # Checkpoint evidence also routes ws:peer/run:<id>
        _, cp_doc = checkpoint.create_checkpoint(st_a, ws_a, goal="cross", evidence=[f"ws:peer/run:{run_id}"])
        assert run_id in cp_doc
    finally:
        st_a.close()
        st_b_src.close()

    # Import into fresh store -> kind must be 'run', not 'invocation'
    st_dst = Store("ws_import_dest", state_root=state_b)
    try:
        capsule.import_capsule(st_dst, cap_file)
        assert st_dst.resolve_id(run_id, kinds=("run",)) == cap.manifest_id
    finally:
        st_dst.close()


def test_private_ledgers_all_keeps_worktree_git_clean_and_isolated_capture_works(tmp_path, monkeypatch):
    from ctx import collab, engagement, surface, surface_gateway, surface_launch, surface_reconcile
    from ctx.edit_transactions import replace_span
    from ctx.store import Store
    from ctx.workspace import resolve_workspace
    from ctx.worktree_isolation import IsolatedWorktree, clean_git_root
    from ctx import anchors

    state = tmp_path / "state"
    monkeypatch.setenv("CTX_STATE_HOME", str(state))
    monkeypatch.setenv("CTX_PRIVATE_LEDGERS_ALL", "1")
    repo = _make_git_repo(tmp_path / "repo")

    engagement.note_call(repo)
    surface_reconcile.run_reconcile(repo, intent="open a pull request")
    surface_launch.write_receipt(repo, {"schema": "ctx.surface.wrap/v1"})
    surface_gateway.save_state(repo, {"harness", "testing"})
    ws = resolve_workspace(str(repo))
    collab.ledger_for_workspace(ws).create_task("clean task")

    status = _git(repo, "status", "--porcelain=v1", "--untracked-files=all").stdout.strip()
    assert status == ""
    assert clean_git_root(repo) is True

    # IsolatedWorktree.capture() succeeds even when local .ctx-session-reads has files (no PRIVATE_ALL)
    monkeypatch.delenv("CTX_PRIVATE_LEDGERS_ALL", raising=False)
    with IsolatedWorktree(repo, "node-1", ("app.py",)) as iso:
        assert iso.path is not None
        ws_iso = resolve_workspace(str(iso.path))
        st_iso = Store(ws_iso.workspace_id, state_root=state)
        try:
            span = anchors.format_span(1, 2, anchors.anchor(["def greet():", "    return 'MAIN'"]))
            replace_span(ws_iso, st_iso, "repo:app.py", span, "def greet():\n    return 'UPDATED'\n", apply=True)
        finally:
            st_iso.close()
        patch = iso.capture()
        assert patch.changed_paths == ("app.py",)


def test_lsp_address_reuses_socket_across_branchyard_and_aiplex_env(tmp_path, monkeypatch):
    from ctx import lsp_service

    root = tmp_path / "repo"
    root.mkdir()
    argv = [sys.executable, "fake_lsp.py"]
    base = lsp_service._address(root, argv)

    for key, val in (
        ("BRANCHYARD_BRANCH_ID", "br-001"),
        ("ANTHROPIC_BASE_URL", "http://127.0.0.1:8080/ap/local"),
        ("AIPLEX_TOKEN", "tok-rotated-2"),
        ("PWD", str(root / "nested")),
        ("CTX_WINDOW_FILE", str(tmp_path / "win.json")),
        ("CTX_PRIVATE_LEDGERS_ALL", "1"),
    ):
        monkeypatch.setenv(key, val)
        assert lsp_service._address(root, argv) == base


def test_window_pressure_bridge_via_ctx_window_file(tmp_path, monkeypatch):
    from ctx import engagement, hook, proxywindow

    win_file = tmp_path / "gateway-window.json"
    win_file.write_text(
        json.dumps(
            {
                "window_pct": 88.5,
                "context_tokens": 177000,
                "context_limit": 200000,
                "turn_carriage_tokens": 18000,
                "cache_read_tokens": 120000,
                "model": "claude-haiku-4-5",
                "api": "anthropic",
                "request_id": "req-123",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CTX_WINDOW_FILE", str(win_file))
    doc = proxywindow.read_window_doc(tmp_path)
    assert doc["window_pct"] == 88.5
    assert doc["turn_carriage_tokens"] == 18000
    assert hook._window_pct(str(tmp_path)) == 88.5
    assert engagement.session_model(tmp_path) == "claude-haiku-4-5"

    # Fail-open on corrupt or missing CTX_WINDOW_FILE
    win_file.write_text("{corrupt json", encoding="utf-8")
    assert proxywindow.read_window_doc(tmp_path) == {}
    monkeypatch.setenv("CTX_WINDOW_FILE", str(tmp_path / "does-not-exist.json"))
    assert proxywindow.read_window_doc(tmp_path) == {}


def test_rescue_stores_blob_handle_and_never_leaks_private_host_path(tmp_path, monkeypatch):
    from ctx.rescue import RescueState
    from ctx.sessiondir import session_reads_path
    from ctx.store import Store

    state = tmp_path / "state"
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    monkeypatch.setenv("CTX_STATE_HOME", str(state))
    monkeypatch.setenv("CTX_PRIVATE_LEDGERS_ALL", "1")
    proxy_dir = session_reads_path(ws_dir, "proxy")

    req = {
        "model": "claude-sonnet-4-6",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "A" * 2000},
                    {"type": "tool_result", "tool_use_id": "t2", "content": "B" * 2000},
                ],
            }
        ],
    }

    # Without store: never leaks absolute host path under CTX_PRIVATE_LEDGERS_ALL=1
    rs_no_store = RescueState(proxy_dir, threshold_pct=50.0, keep_recent=1, min_block_bytes=20)
    out1, n1 = rs_no_store.maybe_rescue(json.dumps(req).encode(), window_pct=80.0)
    assert n1 == 1
    stub1 = json.loads(out1)["messages"][0]["content"][0]["content"]
    assert str(state) not in stub1

    # With store: persists as retrievable blob: handle
    store = Store("ws_rescue_blob_test", state_root=state)
    try:
        rs_store = RescueState(proxy_dir / "with_store", threshold_pct=50.0, keep_recent=1, min_block_bytes=20, store=store)
        out2, n2 = rs_store.maybe_rescue(json.dumps(req).encode(), window_pct=80.0)
        assert n2 == 1
        stub2 = json.loads(out2)["messages"][0]["content"][0]["content"]
        assert str(state) not in stub2
        m = re.search(r"blob:([0-9a-f]{12})", stub2)
        assert m, stub2
        assert store.get_blob(m.group(1)).decode("utf-8") == "A" * 2000
    finally:
        store.close()


def test_wrong_kind_manifest_handles_exit_2_and_loopback_deferral_agrees(tmp_path, monkeypatch, capsys):
    from ctx.cli import main
    from ctx.execution import run_capture
    from ctx.surface import claude_deferral_state
    from ctx.wrap import _first_party_upstream

    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    (ws_dir / "b.py").write_text("X = 1\n", encoding="utf-8")

    ws = make_ws(ws_dir)
    store = make_store(ws)
    try:
        cap = run_capture(ws, [sys.executable, "-c", "print('hi')"], store=store)
        run_id = cap.manifest_id[:12]
    finally:
        store.close()

    assert main(["--workspace", str(ws_dir), "get", "repo:b.py"]) == 0
    m_snap = re.search(r"snapshot:([0-9a-f]{12})", capsys.readouterr().out)
    assert m_snap
    snap_id = m_snap.group(1)

    assert main(["--workspace", str(ws_dir), "checkpoint", "--goal", "g"]) == 0
    m_cp = re.search(r"checkpoint:([0-9a-f]{12})", capsys.readouterr().out)
    assert m_cp
    cp_id = m_cp.group(1)

    for argv in (
        ["--workspace", str(ws_dir), "checkpoint", "--show", f"checkpoint:{run_id}"],
        ["--workspace", str(ws_dir), "get", f"run:{snap_id}"],
        ["--workspace", str(ws_dir), "get", f"run:{cp_id}"],
        ["--workspace", str(ws_dir), "get", f"snapshot:{run_id}"],
    ):
        assert main(argv) == 2
        err = capsys.readouterr().err
        assert "expected" in err and "KeyError" not in err

    local_gw = "http://127.0.0.1:8080/ap/local"
    assert _first_party_upstream(local_gw) is False
    state, _ = claude_deferral_state({"ANTHROPIC_BASE_URL": local_gw})
    assert state == "inline"
