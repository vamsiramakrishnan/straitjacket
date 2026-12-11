"""Tests for speculative edit previews and atomic shadow LSP overlays."""

from __future__ import annotations

from argparse import Namespace
import hashlib
import json
import os
from pathlib import Path
import sys
import textwrap
import time

import pytest

from conftest import make_store, make_ws
from ctx import anchors, lsp, lsp_service
from ctx.commands.edit import cmd_edit
from ctx.edit_outcomes import edit_summary
from ctx.edit_transactions import (
    EditTransactionError,
    RECEIPT_SCHEMA,
    REQUEST_SCHEMA,
    create_edit_plan,
    preview_edit_plan,
    replace_span,
)
from ctx.edit_verification import VerificationError, applied_files
from ctx.post_edit_diagnostics import _receipt_dir
from ctx.read_delta import SessionReadLedger

FAKE = Path(__file__).with_name("fake_lsp_server.py")


def _edit(path: str, lines: list[str], start: int, end: int, replacement: str) -> dict:
    span_anchor = anchors.anchor(lines[start - 1 : end])
    return {
        "path": path,
        "span": anchors.format_span(start, end, span_anchor),
        "replacement": replacement,
    }


def _plan(ws, store, *edits: dict) -> dict:
    return create_edit_plan(ws, store, {"schema": REQUEST_SCHEMA, "edits": list(edits)})


@pytest.fixture
def project(state_home, workspace_dir, monkeypatch, tmp_path):
    monkeypatch.setenv("CTX_LSP_SERVERS", json.dumps({"python": [[sys.executable, str(FAKE)]]}))
    monkeypatch.setenv("CTX_LSP_SETTLE_S", "0")
    monkeypatch.setenv("CTX_LSP_IDLE_S", "1.0")
    monkeypatch.setenv("CTX_TEST_LSP_LOG", str(tmp_path / "lsp.jsonl"))
    monkeypatch.delenv("CTX_LSP", raising=False)
    monkeypatch.delenv("CTX_LSP_REUSE", raising=False)
    (workspace_dir / "mod.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    (workspace_dir / "other.py").write_text(
        "from mod import hello\nprint(hello())\n", encoding="utf-8"
    )
    ws = make_ws(workspace_dir)
    return ws, make_store(ws)


def _read_lsp_log() -> list[dict]:
    log_path = Path(os.environ["CTX_TEST_LSP_LOG"])
    if not log_path.is_file():
        return []
    return [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]


# ------------------------------------------------------------------ 1. Zero disk writes & non-speculative parity
def test_non_speculative_preview_unchanged_and_speculative_zero_disk_writes(project, monkeypatch):
    ws, store = project
    mod = ws.root / "mod.py"
    orig_bytes = mod.read_bytes()
    orig_stat = mod.stat()
    lines = orig_bytes.decode("utf-8").splitlines()
    plan = _plan(ws, store, _edit("mod.py", lines, 2, 2, "    return 2\n"))

    # Default (speculative=False) preserves exact existing receipt schema & keys.
    plain = preview_edit_plan(ws, store, plan)
    assert set(plain.keys()) == {"schema", "operation", "planId", "outcome", "patch", "files"}
    assert plain["schema"] == RECEIPT_SCHEMA
    assert plain["operation"] == "preview"
    assert plain["outcome"] == "ready"
    assert "speculative" not in plain

    # Record a session read to confirm speculative preview never calls SessionReadLedger.note_edit.
    monkeypatch.setenv("CTX_SESSION_ID", "spec-test")
    ledger = SessionReadLedger(ws.root, session_id="spec-test", ws=ws)
    ledger.record_read(
        "mod.py",
        sha256=hashlib.sha256(orig_bytes).hexdigest(),
        blob_ref=None,
        total_lines=2,
    )
    before_ledger = ledger.get_entry("mod.py")

    spec = preview_edit_plan(ws, store, plan, speculative=True, timeout=3.0)
    assert spec["schema"] == RECEIPT_SCHEMA
    assert spec["operation"] == "preview"
    assert spec["outcome"] == "ready"
    assert spec["speculative"] is True
    assert spec["onDisk"] is False
    assert spec["speculativeStatus"] == "clean"
    assert spec["diffSummary"] == {"files": 1, "linesAdded": 1, "linesRemoved": 1, "hunks": 1}
    assert spec["callerImpact"] == []
    assert spec["signatureChanges"] == []
    assert spec["limitations"] == []
    assert spec["files"][0]["diagnostics"]["receiptId"] is None
    assert spec["files"][0]["diagnostics"]["outcome"] == "clean"

    # Zero disk writes: exact bytes and mtime untouched.
    assert mod.read_bytes() == orig_bytes
    after_stat = mod.stat()
    assert after_stat.st_mtime_ns == orig_stat.st_mtime_ns

    # No post-edit diagnostic receipt persisted, no ledger edit recorded, no "applied" logged.
    diag_dir = _receipt_dir(ws.root)
    assert not diag_dir.exists() or list(diag_dir.glob("*.json")) == []
    assert ledger.get_entry("mod.py") == before_ledger
    assert edit_summary(ws.root)["total"] == 0


# ------------------------------------------------------------------ 2. Builtin syntax without LSP & unavailable status
def test_builtin_python_syntax_error_caught_speculatively_without_lsp(
    state_home, workspace_dir, monkeypatch
):
    monkeypatch.setenv("CTX_LSP", "off")
    mod = workspace_dir / "mod.py"
    orig_text = "def ok():\n    return 1\n"
    mod.write_text(orig_text, encoding="utf-8")
    orig_mtime = mod.stat().st_mtime_ns
    ws = make_ws(workspace_dir)
    store = make_store(ws)

    bad_plan = _plan(ws, store, _edit("mod.py", orig_text.splitlines(), 1, 1, "def ok(:\n"))
    receipt = preview_edit_plan(ws, store, bad_plan, speculative=True)

    assert receipt["operation"] == "preview"
    assert receipt["outcome"] == "ready"
    assert receipt["speculative"] is True
    assert receipt["onDisk"] is False
    assert receipt["speculativeStatus"] == "issues"
    assert receipt["delta"]["baselineAvailable"] is True
    assert receipt["delta"]["introducedCount"] == 1
    assert receipt["delta"]["introduced"][0]["code"] == "syntax-error"
    assert any("CTX_LSP" in item for item in receipt["limitations"])
    assert mod.read_text(encoding="utf-8") == orig_text
    assert mod.stat().st_mtime_ns == orig_mtime

    # Unsupported file type with LSP off yields speculativeStatus == "unavailable".
    notes = workspace_dir / "notes.txt"
    notes.write_text("hello\n", encoding="utf-8")
    txt_plan = _plan(ws, store, _edit("notes.txt", ["hello"], 1, 1, "world\n"))
    txt_receipt = preview_edit_plan(ws, store, txt_plan, speculative=True)
    assert txt_receipt["speculativeStatus"] == "unavailable"
    assert notes.read_text(encoding="utf-8") == "hello\n"


# ------------------------------------------------------------------ 3. Multi-file shadow LSP & caller impact
def test_multifile_shadow_lsp_detects_error_caller_breakage_and_clean_fix(project, monkeypatch):
    ws, store = project
    monkeypatch.setenv("CTX_TEST_LSP_BREAK_CALLERS", "1")
    monkeypatch.setenv(
        "CTX_TEST_LSP_REFS_JSON",
        json.dumps([
            {"rel": "mod.py", "line": 0, "col": 4},
            {"rel": "other.py", "line": 1, "col": 6},
        ]),
    )

    mod = ws.root / "mod.py"
    other = ws.root / "other.py"
    mod_orig = mod.read_bytes()
    other_orig = other.read_bytes()

    # Pre-warm mod.py and other.py so baselines are available.
    r_mod = lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2)
    r_other = lsp.semantic_request(ws.root, "other.py", "diagnostics", timeout=2)
    assert r_mod["answer"]["fresh"] and r_mod["answer"]["items"] == []
    assert r_other["answer"]["fresh"] and r_other["answer"]["items"] == []

    # 3a. Direct introduced LSP diagnostic in mod.py (syntactically valid Python).
    broken_plan = _plan(
        ws, store, _edit("mod.py", mod_orig.decode().splitlines(), 2, 2, "    return BROKEN\n")
    )
    broken_res = preview_edit_plan(ws, store, broken_plan, speculative=True, timeout=3.0)
    assert broken_res["speculativeStatus"] == "issues"
    assert broken_res["delta"]["baselineAvailable"] is True
    assert broken_res["delta"]["introducedCount"] == 1
    assert "BROKEN" in broken_res["delta"]["introduced"][0]["message"]
    assert mod.read_bytes() == mod_orig

    # 3b. Signature change breaking external caller other.py (not in plan).
    break_caller_plan = _plan(
        ws,
        store,
        _edit(
            "mod.py",
            mod_orig.decode().splitlines(),
            1,
            2,
            "def hello(required_arg):  # BREAK_CALLERS\n    return required_arg\n",
        ),
    )
    impact_res = preview_edit_plan(ws, store, break_caller_plan, speculative=True, timeout=3.0)
    assert impact_res["speculativeStatus"] == "issues"
    assert len(impact_res["signatureChanges"]) == 1
    assert impact_res["signatureChanges"][0]["path"] == "mod.py"
    assert impact_res["signatureChanges"][0]["change"] == "signature_changed"
    assert len(impact_res["callerImpact"]) == 1
    assert impact_res["callerImpact"][0]["path"] == "other.py"
    assert "missing required_arg" in impact_res["callerImpact"][0]["diagnostics"][0]["message"]
    assert mod.read_bytes() == mod_orig
    assert other.read_bytes() == other_orig

    # 3c. Multi-file plan fixing BOTH mod.py and other.py together -> clean!
    fixed_plan = _plan(
        ws,
        store,
        _edit(
            "mod.py",
            mod_orig.decode().splitlines(),
            1,
            2,
            "def hello_v2(required_arg):  # BREAK_CALLERS\n    return required_arg\n",
        ),
        _edit(
            "other.py",
            other_orig.decode().splitlines(),
            1,
            2,
            "from mod import hello_v2\nprint(hello_v2(1))\n",
        ),
    )
    clean_res = preview_edit_plan(ws, store, fixed_plan, speculative=True, timeout=3.0)
    assert clean_res["speculativeStatus"] == "clean"
    assert clean_res["callerImpact"] == []
    assert clean_res["delta"]["introducedCount"] == 0
    assert clean_res["delta"].get("reportedCount", 0) == 0
    assert mod.read_bytes() == mod_orig
    assert other.read_bytes() == other_orig


def test_removed_symbol_collects_pre_shadow_callers(project, monkeypatch):
    ws, store = project
    monkeypatch.setenv("CTX_TEST_LSP_BREAK_CALLERS", "1")
    monkeypatch.setenv(
        "CTX_TEST_LSP_REFS_JSON",
        json.dumps([
            {"rel": "mod.py", "line": 0, "col": 4},
            {"rel": "other.py", "line": 1, "col": 6},
        ]),
    )
    # Warm mod.py so collect_pre_edit_lsp_callers can query references before removal.
    lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2)

    mod_lines = (ws.root / "mod.py").read_text(encoding="utf-8").splitlines()
    remove_plan = _plan(
        ws,
        store,
        _edit("mod.py", mod_lines, 1, 2, "def goodbye():  # BREAK_CALLERS\n    return 2\n"),
    )
    res = preview_edit_plan(ws, store, remove_plan, speculative=True, timeout=3.0)
    assert res["speculativeStatus"] == "issues"
    assert any(ch["change"] == "removed" and ch["id"] == "hello" for ch in res["signatureChanges"])
    assert len(res["callerImpact"]) == 1
    assert res["callerImpact"][0]["path"] == "other.py"


# ------------------------------------------------------------------ 4. Exact LSP buffer restoration & zero leaked diagnostics
def test_shadow_lsp_buffer_restoration_and_zero_leaked_diagnostics(project, monkeypatch):
    ws, store = project
    monkeypatch.setenv("CTX_TEST_LSP_BREAK_CALLERS", "1")
    monkeypatch.setenv("CTX_TEST_LSP_CALLER_DELAY_MS", "30")
    monkeypatch.setenv(
        "CTX_TEST_LSP_REFS_JSON",
        json.dumps([
            {"rel": "mod.py", "line": 0, "col": 4},
            {"rel": "other.py", "line": 1, "col": 6},
        ]),
    )

    shadow_only = ws.root / "shadow_only.py"
    shadow_only.write_text("def aux():\n    return 10\n", encoding="utf-8")

    mod = ws.root / "mod.py"
    other = ws.root / "other.py"
    mod_orig_text = mod.read_text(encoding="utf-8")
    mod_orig_sha = hashlib.sha256(mod_orig_text.encode("utf-8")).hexdigest()
    mod_uri = mod.resolve().as_uri()
    shadow_only_uri = shadow_only.resolve().as_uri()

    # Pre-warm mod.py and other.py, leaving shadow_only.py unopened.
    warm_mod = lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2)
    warm_other = lsp.semantic_request(ws.root, "other.py", "diagnostics", timeout=2)
    assert warm_mod["pid"] == warm_other["pid"]
    v_mod_before = warm_mod["answer"]["version"]

    log_before_count = len(_read_lsp_log())

    # Run shadow_diagnostics touching both previously-open mod.py and unopened shadow_only.py.
    shadow_mod_text = "def hello(req):  # BREAK_CALLERS\n    return BROKEN\n"
    shadow_only_text = "def aux():\n    return BROKEN\n"
    res = lsp.semantic_request(
        ws.root,
        "mod.py",
        "shadow_diagnostics",
        timeout=3.0,
        files=[
            {"path": "mod.py", "text": shadow_mod_text},
            {"path": "shadow_only.py", "text": shadow_only_text},
        ],
        caller_positions=[{"path": "mod.py", "line": 1, "col": 5}],
    )
    assert res["pid"] == warm_mod["pid"]
    assert res["answer"]["files"]["mod.py"]["after"]["fresh"] is True
    assert len(res["answer"]["files"]["mod.py"]["after"]["items"]) == 1
    assert res["answer"]["files"]["shadow_only.py"]["after"]["fresh"] is True
    assert len(res["answer"]["files"]["shadow_only.py"]["after"]["items"]) == 1
    assert len(res["answer"]["callers"]) == 1
    assert res["answer"]["callers"][0]["path"] == "other.py"
    assert len(res["answer"]["callers"][0]["after"]["items"]) == 1

    # Post-shadow client state: shadow_only.py must NOT remain open; mod.py must be at monotone version.
    assert shadow_only_uri not in res["versions"]
    assert mod_uri in res["versions"]
    assert res["versions"][mod_uri] > v_mod_before

    # Zero leaked shadow diagnostics in subsequent cached_diagnostics (even before/after delayed publish)!
    for rel in ("mod.py", "shadow_only.py", "other.py"):
        cached = lsp.semantic_request(ws.root, rel, "cached_diagnostics", timeout=2)
        assert cached["answer"]["items"] == []

    # Synchronous hover round-trip guarantees fake_lsp_server has processed & logged all prior restore notifications.
    hover_sync = lsp.semantic_request(ws.root, "mod.py", "hover", line=1, col=5, timeout=2)
    assert hover_sync["pid"] == warm_mod["pid"]

    # Verify exact LSP protocol messages in CTX_TEST_LSP_LOG during shadow_diagnostics (before hover).
    new_events = _read_lsp_log()[log_before_count:]
    shadow_events = []
    for ev in new_events:
        if ev.get("method") == "textDocument/hover":
            break
        shadow_events.append(ev)
    methods = [e["method"] for e in shadow_events]
    assert "textDocument/didSave" not in methods
    assert "workspace/didChangeWatchedFiles" not in methods

    # Previously-open mod.py: shadow didChange + monotone-version revert didChange back to original bytes!
    mod_changes = [e for e in shadow_events if e["method"] == "textDocument/didChange" and e["uri"] == mod_uri]
    assert len(mod_changes) == 2
    assert mod_changes[0]["version"] > v_mod_before
    assert mod_changes[0]["text_sha256"] == hashlib.sha256(shadow_mod_text.encode("utf-8")).hexdigest()
    assert mod_changes[1]["version"] > mod_changes[0]["version"]
    assert mod_changes[1]["text_sha256"] == mod_orig_sha

    # Shadow-only doc: didOpen during shadow, then didClose on restore!
    shadow_opens = [e for e in shadow_events if e["method"] == "textDocument/didOpen" and e["uri"] == shadow_only_uri]
    assert len(shadow_opens) == 1
    assert "textDocument/didClose" in methods

    # Cached diagnostics remain clean even after async delayed publish has fired!
    for rel in ("mod.py", "shadow_only.py", "other.py"):
        cached = lsp.semantic_request(ws.root, rel, "cached_diagnostics", timeout=2)
        assert cached["answer"]["items"] == []

    # Subsequent fresh diagnostics on previously-tainted other.py and mod.py succeed cleanly!
    post_mod = lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2)
    post_other = lsp.semantic_request(ws.root, "other.py", "diagnostics", timeout=2)
    assert post_mod["answer"]["fresh"] is True and post_mod["answer"]["items"] == []
    assert post_other["answer"]["fresh"] is True and post_other["answer"]["items"] == []


def test_open_text_evict_false_preserves_64_open_documents(project):
    ws, _ = project
    argv = lsp.server_for("python")
    assert argv is not None
    with lsp.Client(argv, ws.root, timeout=3.0) as client:
        uris = []
        for idx in range(64):
            p = ws.root / f"u_{idx:02d}.py"
            p.write_text(f"x = {idx}\n", encoding="utf-8")
            uri, _ = client.open_text(p, f"x = {idx}\n", wait_settle=False, evict=True)
            uris.append(uri)
        assert len(client.documents) == 64

        shadow = ws.root / "shadow_65.py"
        shadow.write_text("y = 0\n", encoding="utf-8")
        shadow_uri, _ = client.open_text(shadow, "y = 1\n", wait_settle=False, evict=False)
        assert len(client.documents) == 65
        assert all(u in client.documents for u in uris)

        client.close_uri(shadow_uri)
        assert len(client.documents) == 64
        assert shadow_uri not in client.documents
        assert all(u in client.documents for u in uris)


# ------------------------------------------------------------------ 5. Restore failure tears down broker & recovers
def test_shadow_restore_failure_raises_lsp_error_directly(project, monkeypatch):
    ws, _ = project
    argv = lsp.server_for("python")
    assert argv is not None
    with lsp.Client(argv, ws.root, timeout=3.0) as client:
        client.open("mod.py", "python", wait_settle=False)
        real_open_text = client.open_text
        calls = 0

        def fail_on_restore(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("simulated restore write failure")
            return real_open_text(*args, **kwargs)

        monkeypatch.setattr(client, "open_text", fail_on_restore)
        with pytest.raises(lsp.LspError, match="shadow overlay restore failed"):
            lsp_service.dispatch(
                client,
                {
                    "rel": "mod.py",
                    "operation": "shadow_diagnostics",
                    "files": [{"path": "mod.py", "text": "BROKEN\n"}],
                    "timeout": 2.0,
                },
            )


def test_shadow_restore_failure_tears_down_broker_client_and_recovers(
    state_home, workspace_dir, monkeypatch, tmp_path
):
    # Wrapper LSP server that exits immediately upon receiving "CRASH_ON_SHADOW", so diagnostic_report
    # wakes on EOF and finally: deterministically observes a dead server without publishDiagnostics race.
    crash_server = tmp_path / "crash_lsp.py"
    crash_server.write_text(
        textwrap.dedent(
            """\
            import json, os, sys

            opened = {}
            versions = {}

            def read():
                length = None
                while True:
                    line = sys.stdin.buffer.readline()
                    if not line:
                        return None
                    if line in (b"\\r\\n", b"\\n"):
                        break
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":", 1)[1])
                if length is None:
                    return None
                return json.loads(sys.stdin.buffer.read(length).decode("utf-8"))

            def write(msg):
                body = json.dumps(msg).encode("utf-8")
                sys.stdout.buffer.write(b"Content-Length: %d\\r\\n\\r\\n" % len(body) + body)
                sys.stdout.buffer.flush()

            while True:
                msg = read()
                if msg is None:
                    sys.exit(0)
                method = msg.get("method")
                rid = msg.get("id")
                params = msg.get("params") or {}
                if method == "initialize":
                    write({"jsonrpc": "2.0", "id": rid, "result": {
                        "serverInfo": {"name": "crash-fake"},
                        "capabilities": {"textDocumentSync": 1},
                    }})
                elif method == "textDocument/didOpen":
                    td = params["textDocument"]
                    opened[td["uri"]] = td.get("text", "")
                    versions[td["uri"]] = td["version"]
                    write({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
                           "params": {"uri": td["uri"], "version": td["version"], "diagnostics": []}})
                elif method == "textDocument/didChange":
                    td = params["textDocument"]
                    text = params["contentChanges"][-1]["text"]
                    opened[td["uri"]] = text
                    versions[td["uri"]] = td["version"]
                    if "CRASH_ON_SHADOW" in text:
                        os._exit(1)
                    write({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
                           "params": {"uri": td["uri"], "version": td["version"], "diagnostics": []}})
                elif method == "shutdown":
                    write({"jsonrpc": "2.0", "id": rid, "result": None})
                elif method == "exit":
                    sys.exit(0)
                elif rid is not None:
                    write({"jsonrpc": "2.0", "id": rid, "result": None})
            """
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("CTX_LSP_SERVERS", json.dumps({"python": [[sys.executable, str(crash_server)]]}))
    monkeypatch.setenv("CTX_LSP_SETTLE_S", "0")
    monkeypatch.setenv("CTX_LSP_IDLE_S", "2.0")
    monkeypatch.delenv("CTX_LSP", raising=False)
    monkeypatch.delenv("CTX_LSP_REUSE", raising=False)

    (workspace_dir / "mod.py").write_text("x = 1\n", encoding="utf-8")
    ws = make_ws(workspace_dir)

    first = lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2.0)
    assert first["answer"]["fresh"] is True
    pid_before = first["pid"]
    assert pid_before is not None

    with pytest.raises(lsp.LspError, match="shadow overlay restore failed"):
        lsp.semantic_request(
            ws.root,
            "mod.py",
            "shadow_diagnostics",
            timeout=2.0,
            files=[{"path": "mod.py", "text": "x = 2  # CRASH_ON_SHADOW\n"}],
        )

    # Next request to the same broker must recover cleanly with a fresh LSP server process.
    recovered = lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2.0)
    assert recovered["answer"]["fresh"] is True
    assert recovered["answer"]["items"] == []
    assert recovered["pid"] is not None
    assert recovered["pid"] != pid_before


# ------------------------------------------------------------------ 6. Concurrent disk-drift yields stale
def test_concurrent_disk_drift_during_speculative_preview_yields_stale(project, monkeypatch):
    ws, store = project
    mod = ws.root / "mod.py"
    orig_text = mod.read_text(encoding="utf-8")
    plan = _plan(ws, store, _edit("mod.py", orig_text.splitlines(), 2, 2, "    return 2\n"))

    real_sr = lsp.semantic_request

    def racing_sr(root, rel, operation, **kwargs):
        res = real_sr(root, rel, operation, **kwargs)
        if operation == "shadow_diagnostics":
            # Simulate an external writer modifying mod.py mid-preview.
            mod.write_text("def hello():\n    return 999\n", encoding="utf-8")
        return res

    monkeypatch.setattr(lsp, "semantic_request", racing_sr)
    receipt = preview_edit_plan(ws, store, plan, speculative=True, timeout=3.0)
    assert receipt["operation"] == "preview"
    assert receipt["outcome"] == "ready"
    assert receipt["speculative"] is True
    assert receipt["onDisk"] is False
    assert receipt["speculativeStatus"] == "stale"
    assert receipt["files"][0]["diagnostics"]["outcome"] == "stale"


# ------------------------------------------------------------------ 7. edit_verification rejects speculative receipts
def test_edit_verification_applied_files_rejects_speculative_preview(project):
    ws, store = project
    lines = (ws.root / "mod.py").read_text(encoding="utf-8").splitlines()
    plan = _plan(ws, store, _edit("mod.py", lines, 2, 2, "    return 2\n"))
    spec_receipt = preview_edit_plan(ws, store, plan, speculative=True, timeout=3.0)
    assert spec_receipt["speculativeStatus"] == "clean"
    with pytest.raises(VerificationError):
        applied_files(ws, spec_receipt)


# ------------------------------------------------------------------ 8. Validation, warm_only, rust limitation, replace_span & cmd_edit
def test_shadow_diagnostics_validation_bounds_and_symlinks(project, tmp_path):
    ws, _ = project
    (ws.root / "link.py").symlink_to(ws.root / "mod.py")
    (ws.root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    argv = lsp.server_for("python")
    assert argv is not None
    with lsp.Client(argv, ws.root, timeout=2.0) as client:
        with pytest.raises(lsp.LspError, match="symlink"):
            lsp_service.dispatch(
                client,
                {"operation": "shadow_diagnostics", "files": [{"path": "link.py", "text": "x=1\n"}]},
            )
        with pytest.raises(lsp.LspError, match="excluded"):
            lsp_service.dispatch(
                client,
                {"operation": "shadow_diagnostics", "files": [{"path": ".env", "text": "SECRET=2\n"}]},
            )
        with pytest.raises(lsp.LspError, match="32-file limit"):
            lsp_service.dispatch(
                client,
                {
                    "operation": "shadow_diagnostics",
                    "files": [{"path": "mod.py", "text": "x=1\n"}] * 33,
                },
            )
        with pytest.raises(lsp.LspError, match="2 MiB"):
            lsp_service.dispatch(
                client,
                {
                    "operation": "shadow_diagnostics",
                    "files": [{"path": "mod.py", "text": "a" * (2 * 1024 * 1024 + 1)}],
                },
            )
        # 3 files x 1.5 MiB = 4.5 MiB > 4 MiB total shadow limit.
        big_files = []
        for idx in range(3):
            p = ws.root / f"big_{idx}.py"
            p.write_text("x = 1\n", encoding="utf-8")
            big_files.append({"path": f"big_{idx}.py", "text": "a" * (1500 * 1024)})
        with pytest.raises(lsp.LspError, match="4 MiB total"):
            lsp_service.dispatch(client, {"operation": "shadow_diagnostics", "files": big_files})


def test_warm_only_cold_broker_and_rust_disk_checker_limitation(project, monkeypatch):
    ws, store = project
    lines = (ws.root / "mod.py").read_text(encoding="utf-8").splitlines()
    plan = _plan(ws, store, _edit("mod.py", lines, 2, 2, "    return 2\n"))

    # Cold broker + warm_only=True: Tier 1 Python syntax still marks clean, limitation discloses cold LSP.
    receipt = preview_edit_plan(ws, store, plan, speculative=True, warm_only=True, timeout=2.0)
    assert receipt["speculativeStatus"] == "clean"
    assert any("cold" in item for item in receipt["limitations"])
    assert _read_lsp_log() == []

    # Rust file discloses rust-analyzer disk-only cargo check limitation.
    rs = ws.root / "lib.rs"
    rs.write_text("pub fn add(a: i32, b: i32) -> i32 { a + b }\n", encoding="utf-8")
    monkeypatch.setattr(lsp, "server_for", lambda lang: ["/usr/bin/rust-analyzer"] if lang == "rust" else None)
    monkeypatch.setattr(lsp, "semantic_request", lambda *a, **kw: None)
    rs_plan = _plan(ws, store, _edit("lib.rs", rs.read_text().splitlines(), 1, 1, "pub fn add(a: i32, b: i32) -> i32 { a - b }\n"))
    rs_receipt = preview_edit_plan(ws, store, rs_plan, speculative=True, warm_only=True)
    assert any("rust-analyzer" in item and "cargo check" in item for item in rs_receipt["limitations"])


def test_replace_span_and_cmd_edit_forward_speculative_flags(project, capsys):
    ws, store = project
    mod = ws.root / "mod.py"
    orig = mod.read_text(encoding="utf-8")
    span = _edit("mod.py", orig.splitlines(), 2, 2, "")["span"]

    # replace_span(..., speculative=True)
    spec = replace_span(ws, store, "repo:mod.py", span, "    return BROKEN\n", speculative=True, timeout=3.0)
    assert spec["speculative"] is True
    assert spec["onDisk"] is False
    assert spec["speculativeStatus"] == "issues"
    assert spec["planRef"].startswith("blob:")
    assert mod.read_text(encoding="utf-8") == orig

    # cmd_edit("preview") with Namespace(speculative=True, warm_only=False, timeout=3.0)
    plan_file = ws.root / "plan.json"
    plan = _plan(ws, store, _edit("mod.py", orig.splitlines(), 2, 2, "    return 3\n"))
    plan_file.write_text(json.dumps(plan), encoding="utf-8")
    ns_preview = Namespace(
        edit_cmd="preview",
        file="plan.json",
        receipt=None,
        speculative=True,
        warm_only=False,
        timeout=3.0,
    )
    assert cmd_edit(ws, ns_preview) == 0
    out_preview = json.loads(capsys.readouterr().out)
    assert out_preview["speculative"] is True
    assert out_preview["speculativeStatus"] == "clean"
    assert mod.read_text(encoding="utf-8") == orig

    # cmd_edit("replace") with speculative=True, apply=False
    repl_file = ws.root / "repl.txt"
    repl_file.write_text("    return BROKEN\n", encoding="utf-8")
    ns_replace = Namespace(
        edit_cmd="replace",
        ref="repo:mod.py",
        lines=span,
        replacement_file="repl.txt",
        apply=False,
        receipt=None,
        speculative=True,
        warm_only=False,
        timeout=3.0,
    )
    assert cmd_edit(ws, ns_replace) == 0
    out_replace = json.loads(capsys.readouterr().out)
    assert out_replace["speculative"] is True
    assert out_replace["speculativeStatus"] == "issues"
    assert mod.read_text(encoding="utf-8") == orig


def test_open_text_sync_kinds_and_close_uri_cleanup(project, monkeypatch):
    ws, _ = project
    argv = lsp.server_for("python")
    assert argv is not None

    # Sync kind 0 raises LspError without mutating client.documents.
    monkeypatch.setenv("CTX_TEST_LSP_SYNC_KIND", "0")
    with lsp.Client(argv, ws.root, timeout=2.0) as client:
        uri, v1 = client.open_text(ws.root / "mod.py", "def hello():\n    return 1\n", wait_settle=False)
        with pytest.raises(lsp.LspError, match="does not support document changes"):
            client.open_text(ws.root / "mod.py", "def hello():\n    return 2\n", wait_settle=False)
        assert client.documents[uri] == (v1, "def hello():\n    return 1\n")

        # close_uri removes all tracking maps & snapshots cleanly.
        other_uri = (ws.root / "other.py").resolve().as_uri()
        client._previous_diagnostics[uri] = {"version": v1, "diagnostics": []}
        client._pre_change_caller_diagnostics[uri] = {other_uri: {"items": []}}
        client._pre_change_caller_diagnostics[other_uri] = {uri: {"items": []}}
        client.close_uri(uri)
        assert uri not in client.documents
        assert uri not in client.diagnostics
        assert uri not in client._previous_diagnostics
        assert uri not in client._diagnosed
        assert uri not in client._pre_change_caller_diagnostics
        assert uri not in client._pre_change_caller_diagnostics.get(other_uri, {})
        # Idempotent on already-closed URI.
        client.close_uri(uri)

    # Sync kind 1 sends full-text contentChanges on shadow & restore.
    monkeypatch.setenv("CTX_TEST_LSP_SYNC_KIND", "1")
    with lsp.Client(argv, ws.root, timeout=2.0) as client:
        mod_path = ws.root / "mod.py"
        orig_text = mod_path.read_text(encoding="utf-8")
        mod_uri, _ = client.open_text(mod_path, orig_text, wait_settle=False)
        log_before = len(_read_lsp_log())
        lsp_service.dispatch(
            client,
            {
                "rel": "mod.py",
                "operation": "shadow_diagnostics",
                "files": [{"path": "mod.py", "text": "BROKEN\n"}],
                "timeout": 2.0,
            },
        )
    # Client __exit__ completed shutdown round-trip, so server has flushed all notification logs.
    events = _read_lsp_log()[log_before:]
    changes = [e for e in events if e["method"] == "textDocument/didChange" and e["uri"] == mod_uri]
    assert len(changes) == 2
    assert changes[0]["contentChanges"] == [{"text": "BROKEN\n"}]
    assert changes[1]["contentChanges"] == [{"text": orig_text}]


def test_shadow_closes_newly_opened_caller_and_works_with_reuse_off(project, monkeypatch):
    ws, store = project
    monkeypatch.setenv("CTX_TEST_LSP_BREAK_CALLERS", "1")
    monkeypatch.setenv(
        "CTX_TEST_LSP_REFS_JSON",
        json.dumps([{"rel": "other.py", "line": 1, "col": 6}]),
    )
    # Warm ONLY mod.py; leave other.py unopened!
    lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2.0)
    other_uri = (ws.root / "other.py").resolve().as_uri()

    res = lsp.semantic_request(
        ws.root,
        "mod.py",
        "shadow_diagnostics",
        timeout=3.0,
        files=[{"path": "mod.py", "text": "def hello(x):  # BREAK_CALLERS\n    return x\n"}],
        caller_positions=[{"path": "mod.py", "line": 1, "col": 5}],
    )
    assert len(res["answer"]["callers"]) == 1
    assert res["answer"]["callers"][0]["path"] == "other.py"
    assert res["answer"]["callers"][0]["before"] is None
    assert len(res["answer"]["callers"][0]["after"]["items"]) == 1
    # Caller opened solely during shadow must be closed in finally!
    assert other_uri not in res["versions"]
    cached_other = lsp.semantic_request(ws.root, "other.py", "cached_diagnostics", timeout=2.0)
    assert cached_other["answer"] == {"items": [], "cached": False}

    # Verify speculative preview also works with CTX_LSP_REUSE=off (in-process Client).
    monkeypatch.setenv("CTX_LSP_REUSE", "off")
    lines = (ws.root / "mod.py").read_text(encoding="utf-8").splitlines()
    plan = _plan(ws, store, _edit("mod.py", lines, 2, 2, "    return BROKEN\n"))
    spec = preview_edit_plan(ws, store, plan, speculative=True, timeout=3.0)
    assert spec["speculativeStatus"] == "issues"
    assert spec["delta"]["reportedCount"] == 1


# ------------------------------------------------------------------ 9. Post-restore stall & timeout validation regressions
def test_shadow_diagnostics_post_restore_immediate_diagnostics_and_actions_fast(project, monkeypatch):
    ws, _ = project
    mod = ws.root / "mod.py"
    mod_uri = mod.resolve().as_uri()
    argv = lsp.server_for("python")
    assert argv is not None

    # 9a. Direct dispatch: deterministically land the fast server's restore
    #     publishDiagnostics BEFORE finally: pops client.diagnostics[mod_uri].
    with lsp.Client(argv, ws.root, timeout=1.5) as client:
        first = lsp_service.dispatch(client, {"rel": "mod.py", "operation": "diagnostics"})
        assert first["answer"]["fresh"] is True
        assert first["answer"]["items"] == []

        real_open_text = client.open_text
        orig_text = mod.read_text(encoding="utf-8")

        def open_text_wait_on_restore(path, text, *args, **kwargs):
            prev_ver = client.documents.get(mod_uri, (0, ""))[0]
            uri, ver = real_open_text(path, text, *args, **kwargs)
            if (
                uri == mod_uri
                and text == orig_text
                and ver > prev_ver
                and kwargs.get("record_snapshots") is False
            ):
                deadline = time.monotonic() + 0.5
                while time.monotonic() < deadline:
                    with client._state_lock:
                        diag = client.diagnostics.get(uri)
                    if diag is not None and diag.get("version") == ver:
                        break
                    time.sleep(0.005)
            return uri, ver

        monkeypatch.setattr(client, "open_text", open_text_wait_on_restore)

        shadow = lsp_service.dispatch(
            client,
            {
                "rel": "mod.py",
                "operation": "shadow_diagnostics",
                "files": [{"path": "mod.py", "text": "def hello():\n    return BROKEN\n"}],
                "timeout": 1.5,
            },
        )
        assert shadow["answer"]["files"]["mod.py"]["after"]["fresh"] is True
        assert len(shadow["answer"]["files"]["mod.py"]["after"]["items"]) == 1
        v_restored = shadow["versions"][mod_uri]
        assert client._tainted_versions.get(mod_uri) == v_restored

        # cached_diagnostics stays clean (zero leaked shadow errors).
        cached = lsp_service.dispatch(client, {"rel": "mod.py", "operation": "cached_diagnostics"})
        assert cached["answer"] == {"items": [], "cached": False}

        # Immediate next diagnostics forces reopen and returns fresh=True in < 0.5s (no timeout stall).
        t0 = time.monotonic()
        after = lsp_service.dispatch(client, {"rel": "mod.py", "operation": "diagnostics"})
        elapsed = time.monotonic() - t0
        assert after["answer"]["fresh"] is True
        assert after["answer"]["items"] == []
        assert after["versions"][mod_uri] > v_restored
        assert elapsed < 0.5

        # Immediate next actions after shadow_diagnostics also triggers force_reopen and clears taint.
        shadow2 = lsp_service.dispatch(
            client,
            {
                "rel": "mod.py",
                "operation": "shadow_diagnostics",
                "files": [{"path": "mod.py", "text": "def hello():\n    return BROKEN\n"}],
                "timeout": 1.5,
            },
        )
        v_restored2 = shadow2["versions"][mod_uri]
        assert client._tainted_versions.get(mod_uri) == v_restored2
        t0 = time.monotonic()
        act = lsp_service.dispatch(
            client,
            {"rel": "mod.py", "operation": "actions", "line": 1, "col": 5},
        )
        elapsed_act = time.monotonic() - t0
        assert elapsed_act < 0.5
        assert act["versions"][mod_uri] > v_restored2
        assert mod_uri not in client._tainted_versions
        assert isinstance(act["answer"], list) and len(act["answer"]) >= 1

    # 9b. Warm broker: diagnostics -> shadow_diagnostics -> cached_diagnostics -> immediate diagnostics & actions.
    warm = lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2.0)
    assert warm["answer"]["fresh"] is True
    assert warm["answer"]["items"] == []

    shadow_broker = lsp.semantic_request(
        ws.root,
        "mod.py",
        "shadow_diagnostics",
        timeout=2.0,
        files=[{"path": "mod.py", "text": "def hello():\n    return BROKEN\n"}],
    )
    assert shadow_broker["pid"] == warm["pid"]
    assert shadow_broker["answer"]["files"]["mod.py"]["after"]["fresh"] is True
    assert len(shadow_broker["answer"]["files"]["mod.py"]["after"]["items"]) == 1
    v_after_shadow = shadow_broker["versions"][mod_uri]

    cached_broker = lsp.semantic_request(ws.root, "mod.py", "cached_diagnostics", timeout=2.0)
    assert cached_broker["pid"] == warm["pid"]
    assert cached_broker["answer"]["items"] == []

    t0 = time.monotonic()
    post_broker = lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2.0)
    elapsed_broker = time.monotonic() - t0
    assert post_broker["pid"] == warm["pid"]
    assert post_broker["answer"]["fresh"] is True
    assert post_broker["answer"]["items"] == []
    assert post_broker["versions"][mod_uri] > v_after_shadow
    assert elapsed_broker < 0.5

    # Warm broker: actions right after shadow_diagnostics also forces reopen.
    shadow_broker2 = lsp.semantic_request(
        ws.root,
        "mod.py",
        "shadow_diagnostics",
        timeout=2.0,
        files=[{"path": "mod.py", "text": "def hello():\n    return BROKEN\n"}],
    )
    assert shadow_broker2["pid"] == warm["pid"]
    v_after_shadow2 = shadow_broker2["versions"][mod_uri]
    t0 = time.monotonic()
    act_broker = lsp.semantic_request(ws.root, "mod.py", "actions", line=1, col=5, timeout=2.0)
    elapsed_act_broker = time.monotonic() - t0
    assert act_broker["pid"] == warm["pid"]
    assert act_broker["versions"][mod_uri] > v_after_shadow2
    assert elapsed_act_broker < 0.5


@pytest.mark.parametrize(
    "bad_timeout",
    [float("nan"), float("inf"), float("-inf"), -1.0, True, False, "3.0", None],
)
def test_preview_edit_plan_rejects_invalid_timeout(project, bad_timeout):
    ws, store = project
    lines = (ws.root / "mod.py").read_text(encoding="utf-8").splitlines()
    plan = _plan(ws, store, _edit("mod.py", lines, 2, 2, "    return 2\n"))

    with pytest.raises(EditTransactionError, match="timeout must be a finite non-negative number"):
        preview_edit_plan(ws, store, plan, speculative=True, timeout=bad_timeout)

    with pytest.raises(EditTransactionError, match="timeout must be a finite non-negative number"):
        preview_edit_plan(ws, store, plan, speculative=False, timeout=bad_timeout)


def test_preview_edit_plan_allows_zero_timeout_and_replace_span_rejects_nan(project):
    ws, store = project
    orig_lines = (ws.root / "mod.py").read_text(encoding="utf-8").splitlines()
    edit = _edit("mod.py", orig_lines, 2, 2, "    return 2\n")
    plan = _plan(ws, store, edit)

    receipt = preview_edit_plan(ws, store, plan, speculative=True, timeout=0.0)
    assert receipt["speculative"] is True
    assert receipt["speculativeStatus"] == "clean"
    assert any("timeout budget exhausted" in item for item in receipt["limitations"])

    with pytest.raises(EditTransactionError, match="timeout must be a finite non-negative number"):
        replace_span(
            ws,
            store,
            "repo:mod.py",
            edit["span"],
            "    return 2\n",
            speculative=True,
            timeout=float("nan"),
        )

