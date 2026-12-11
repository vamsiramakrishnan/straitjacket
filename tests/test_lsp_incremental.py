"""Tests for Slice 1: incremental LSP sync, targeted refresh, warm-only probes,
caller diagnostics, and minimal-hunk refactor/expansion plans.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import random
import sys
import time
from pathlib import Path

import pytest

from conftest import make_store, make_ws
from ctx import astgrep, lsp, lsp_service
from ctx.edit_expansion import plan_expansion
from ctx.edit_transactions import (
    MAX_EDITS,
    EditTransactionError,
    apply_edit_plan,
    create_edit_plan,
    preview_edit_plan,
)
from ctx.edit_verification import Check, read_evidence, verify_edit
from ctx.lsp_edits import propose, workspace_edit_plan
from ctx.post_edit_diagnostics import capture_baseline
from test_edit_verification import edited


FAKE = Path(__file__).with_name("fake_lsp_server.py")


@pytest.fixture
def project(state_home, workspace_dir, monkeypatch, tmp_path):
    monkeypatch.setenv("CTX_LSP_SERVERS", json.dumps({"python": [[sys.executable, str(FAKE)]]}))
    monkeypatch.setenv("CTX_LSP_SETTLE_S", "0")
    monkeypatch.setenv("CTX_LSP_IDLE_S", ".5")
    monkeypatch.setenv("CTX_TEST_LSP_LOG", str(tmp_path / "lsp.jsonl"))
    monkeypatch.delenv("CTX_LSP", raising=False)
    monkeypatch.delenv("CTX_LSP_REUSE", raising=False)
    (workspace_dir / "mod.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    (workspace_dir / "other.py").write_text("from mod import hello\nprint(hello())\n", encoding="utf-8")
    ws = make_ws(workspace_dir)
    return ws, make_store(ws)


# ------------------------------------------------------------------ 1. Incremental diff & apply
@pytest.mark.parametrize(
    "old,new",
    [
        ("", ""),
        ("", "hello\n"),
        ("", "hello"),
        ("", "\r\n"),
        ("hello\n", ""),
        ("hello", ""),
        ("\r\n", ""),
        ("a\nb", "a\nb\nc"),
        ("a\nb", "a\nb\n"),
        ("a\nb\n", "a\nb"),
        ("a\r\nb\r\n", "a\r\nb"),
        ("a\r\nb", "a\r\nb\r\nc"),
        ("a\rb", "a\rc"),
        ("a\r", "a\r\n"),
        ("a😀b", "a😀b\nc"),
        ("a😀b\n", "a😀b"),
        ("line1\n😀end", "line1\n"),
        ("line1\n👨‍👩‍👧‍👦🚀\nline3", "line1\nupdated\nline3"),
        ("café\nnaïve", "café\nnaïve\nüber😀"),
    ],
)
def test_compute_and_apply_incremental_edge_cases(old, new):
    changes = lsp.compute_incremental_changes(old, new)
    if old == new:
        assert changes == []
    else:
        assert changes
        # Reverse order: earlier entries in list have start >= later entries' end
        for first, second in zip(changes, changes[1:]):
            f_start = (first["range"]["start"]["line"], first["range"]["start"]["character"])
            s_end = (second["range"]["end"]["line"], second["range"]["end"]["character"])
            assert f_start >= s_end
    assert lsp.apply_incremental_changes(old, changes) == new


def test_compute_incremental_utf16_surrogate_column_at_eof():
    # '😀' is 2 UTF-16 code units, 'a' is 1, 'b' is 1 => total 4 UTF-16 units
    old = "a😀b"
    new = "a😀b\nc"
    changes = lsp.compute_incremental_changes(old, new)
    assert len(changes) == 1
    assert changes[0]["range"] == {
        "start": {"line": 0, "character": 0},
        "end": {"line": 0, "character": 4},
    }
    assert lsp.apply_incremental_changes(old, changes) == new


def test_compute_incremental_randomized_property_roundtrip():
    rng = random.Random(20261130)
    alphabet = [
        "x = 1",
        "def hello(name):",
        "    return '😀' + name",
        "café = '🚀'",
        "👨‍👩‍👧‍👦",
        "",
        "print(42)",
        "# comment",
    ]
    eols = ["\n", "\r\n", "\r"]

    def make_doc() -> str:
        n = rng.randint(0, 12)
        if n == 0:
            return ""
        parts = [rng.choice(alphabet) + rng.choice(eols) for _ in range(n)]
        if rng.random() < 0.4:
            parts[-1] = parts[-1].rstrip("\r\n")
        return "".join(parts)

    for _ in range(250):
        old = make_doc()
        # Either completely fresh doc or mutated version of old
        if rng.random() < 0.35:
            new = make_doc()
        else:
            lines = old.splitlines(keepends=True)
            for _ in range(rng.randint(1, 4)):
                op = rng.choice(["insert", "delete", "replace", "toggle_eof_nl"])
                if op == "insert":
                    pos = rng.randint(0, len(lines))
                    eol = rng.choice(eols) if rng.random() < 0.8 else ""
                    lines.insert(pos, rng.choice(alphabet) + eol)
                elif op == "delete" and lines:
                    del lines[rng.randint(0, len(lines) - 1)]
                elif op == "replace" and lines:
                    idx = rng.randint(0, len(lines) - 1)
                    eol = rng.choice(eols) if rng.random() < 0.8 else ""
                    lines[idx] = rng.choice(alphabet) + eol
                elif op == "toggle_eof_nl" and lines:
                    if lines[-1].endswith(("\n", "\r")):
                        lines[-1] = lines[-1].rstrip("\r\n")
                    else:
                        lines[-1] = lines[-1] + rng.choice(eols)
            new = "".join(lines)
        changes = lsp.compute_incremental_changes(old, new)
        assert lsp.apply_incremental_changes(old, changes) == new
        for first, second in zip(changes, changes[1:]):
            f_start = (first["range"]["start"]["line"], first["range"]["start"]["character"])
            s_end = (second["range"]["end"]["line"], second["range"]["end"]["character"])
            assert f_start >= s_end


def test_apply_incremental_changes_validation_and_full_replace():
    assert lsp.apply_incremental_changes("abc", [{"text": "xyz"}]) == "xyz"
    with pytest.raises(ValueError, match="surrogate"):
        lsp.apply_incremental_changes(
            "😀x",
            [{"range": {"start": {"line": 0, "character": 1}, "end": {"line": 0, "character": 2}}, "text": "y"}],
        )
    with pytest.raises(ValueError, match="reversed"):
        lsp.apply_incremental_changes(
            "abc",
            [{"range": {"start": {"line": 0, "character": 2}, "end": {"line": 0, "character": 1}}, "text": "y"}],
        )


# ------------------------------------------------------------------ 2. Client incremental didChange & cache
def test_client_sends_incremental_hunk_not_whole_file(project):
    ws, _ = project
    path = ws.root / "big.py"
    lines = [f"v_{i} = {i}\n" for i in range(120)]
    path.write_text("".join(lines), encoding="utf-8")

    first = lsp.semantic_request(ws.root, "big.py", "diagnostics", timeout=2)
    assert first["answer"]["fresh"] and not first["answer"]["items"]

    # Mutate only line 60 (0-based 59) to introduce BROKEN
    lines[59] = "v_59 = BROKEN\n"
    new_text = "".join(lines)
    path.write_text(new_text, encoding="utf-8")

    second = lsp.semantic_request(ws.root, "big.py", "diagnostics", timeout=2, changed_paths=["big.py"])
    assert second["pid"] == first["pid"]
    assert second["answer"]["fresh"] is True
    assert second["answer"]["items"][0]["severity"] == 1

    # Inspect logged didChange: must be incremental (1 line, not whole 120-line doc!)
    log_rows = [json.loads(ln) for ln in Path(os.environ["CTX_TEST_LSP_LOG"]).read_text().splitlines()]
    did_changes = [r for r in log_rows if r["method"] == "textDocument/didChange"]
    assert len(did_changes) == 1
    content_changes = did_changes[0]["contentChanges"]
    assert len(content_changes) == 1
    assert content_changes[0]["range"] == {
        "start": {"line": 59, "character": 0},
        "end": {"line": 60, "character": 0},
    }
    assert content_changes[0]["text"] == "v_59 = BROKEN\n"
    assert did_changes[0]["text_sha256"] == hashlib.sha256(new_text.encode()).hexdigest()

    # Now fix line 60 and ensure BROKEN clears via another incremental didChange
    lines[59] = "v_59 = 590\n"
    path.write_text("".join(lines), encoding="utf-8")
    third = lsp.semantic_request(ws.root, "big.py", "diagnostics", timeout=2, changed_paths=["big.py"])
    assert third["answer"]["fresh"] is True
    assert third["answer"]["items"] == []


def test_client_open_preserves_previous_diagnostics_and_wait_settle_false(project, monkeypatch):
    ws, _ = project
    monkeypatch.setenv("CTX_LSP_SETTLE_S", "5")
    argv = lsp.server_for("python")
    with lsp.Client(argv, ws.root, timeout=5) as client:
        t0 = time.monotonic()
        uri = client.open("mod.py", "python", wait_settle=False)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0
        # Wait briefly for fake server to push diagnostics
        report = client.diagnostic_report(uri)
        assert report["fresh"] is True
        cached = client.cached_diagnostic_report(uri)
        assert cached is not None and cached["cached"] is True
        assert cached["version"] == report["version"]
        assert cached["digest"] == report["digest"]

        # Edit mod.py -> previous diagnostics recorded in _previous_diagnostics
        (ws.root / "mod.py").write_text("BROKEN\n", encoding="utf-8")
        client.open("mod.py", "python", wait_settle=False)
        assert uri in client._previous_diagnostics
        assert client._previous_diagnostics[uri]["version"] == report["version"]


def test_client_cached_diagnostic_report_version_mismatch_returns_none(project):
    ws, _ = project
    client = lsp.Client(["fake"], ws.root)
    uri = (ws.root / "mod.py").as_uri()
    assert client.cached_diagnostic_report(uri) is None
    client.documents[uri] = (2, "x = 1\n")
    client.diagnostics[uri] = {"version": 1, "diagnostics": []}
    assert client.cached_diagnostic_report(uri) is None
    client.diagnostics[uri] = {"version": 2, "diagnostics": [{"message": "ok", "severity": 2}]}
    report = client.cached_diagnostic_report(uri)
    assert report is not None
    assert report["cached"] is True
    assert report["version"] == 2
    assert len(report["items"]) == 1


# ------------------------------------------------------------------ 3. Targeted refresh & warm-only probes
def test_targeted_refresh_preserves_untouched_cached_diagnostics(project):
    ws, _ = project
    # Warm both mod.py and other.py
    r1 = lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2)
    r2 = lsp.semantic_request(ws.root, "other.py", "diagnostics", timeout=2)
    assert r1["pid"] == r2["pid"]

    # Confirm other.py is cached
    snap_before = lsp.cached_diagnostic_snapshot(ws.root, "other.py")
    assert snap_before is not None
    assert snap_before.source.startswith("lsp:")
    assert snap_before.version == r2["answer"]["version"]

    # Modify ONLY mod.py and request diagnostics with changed_paths=["mod.py"]
    (ws.root / "mod.py").write_text("BROKEN\n", encoding="utf-8")
    r3 = lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2, changed_paths=["mod.py"])
    assert r3["pid"] == r1["pid"]
    assert r3["answer"]["items"][0]["severity"] == 1

    # Untouched other.py must STILL have its warm cached diagnostics!
    snap_after = lsp.cached_diagnostic_snapshot(ws.root, "other.py")
    assert snap_after is not None
    assert snap_after.version == snap_before.version
    assert snap_after.document_digest == snap_before.document_digest

    # Verify watched-files event ONLY named mod.py (not other.py)
    log_rows = [json.loads(ln) for ln in Path(os.environ["CTX_TEST_LSP_LOG"]).read_text().splitlines()]
    watched = [r for r in log_rows if r["method"] == "workspace/didChangeWatchedFiles"]
    assert watched
    last_uris = {c["uri"] for c in watched[-1]["changes"]}
    assert (ws.root / "mod.py").resolve().as_uri() in last_uris
    assert (ws.root / "other.py").resolve().as_uri() not in last_uris


def test_cached_diagnostics_does_not_reopen_or_invalidate_on_disk_edit(project):
    ws, _ = project
    first = lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2)
    first_digest = first["answer"]["digest"]
    first_version = first["answer"]["version"]

    # Modify mod.py on disk WITHOUT notifying LSP
    (ws.root / "mod.py").write_text("BROKEN\n", encoding="utf-8")

    # cached_diagnostics must NOT re-open or clear cache!
    snap = lsp.cached_diagnostic_snapshot(ws.root, "mod.py")
    assert snap is not None
    assert snap.version == first_version
    assert snap.document_digest == first_digest
    assert snap.diagnostics == ()


def test_warm_only_returns_none_when_cold_and_background_warms(project):
    ws, _ = project
    # Cold broker: warm_only without background returns None immediately
    t0 = time.monotonic()
    res = lsp.semantic_request(ws.root, "mod.py", "hover", timeout=2, warm_only=True, warm_background=False)
    assert res is None
    assert time.monotonic() - t0 < 0.5

    # diagnostic_provider with warm_only=True reports lsp_cold_warming
    provider = lsp.diagnostic_provider(ws.root, timeout=1, warm_only=True, warm_background=False)
    snap = provider(ws.root / "mod.py", capture_baseline(ws.root, "mod.py"))
    assert snap.available is False
    assert snap.reason == "lsp_cold_warming"

    # cached_diagnostic_snapshot never raises on cold broker or unsupported file
    assert lsp.cached_diagnostic_snapshot(ws.root, "mod.py") is None
    (ws.root / "notes.txt").write_text("plain\n", encoding="utf-8")
    assert lsp.cached_diagnostic_snapshot(ws.root, "notes.txt") is None

    # warm_background=True returns None immediately AND kicks off daemon in background
    t1 = time.monotonic()
    res2 = lsp.semantic_request(ws.root, "mod.py", "hover", timeout=2, warm_only=True, warm_background=True)
    assert res2 is None
    assert time.monotonic() - t1 < 0.5

    # Poll until background daemon finishes binding (should take < 2s)
    deadline = time.monotonic() + 5.0
    warm_res = None
    while time.monotonic() < deadline:
        warm_res = lsp.semantic_request(ws.root, "mod.py", "hover", timeout=2, warm_only=True)
        if warm_res is not None:
            break
        time.sleep(0.05)
    assert warm_res is not None
    assert "def hello" in warm_res["answer"]


def test_ensure_warm_background_never_blocks_when_lock_held(project):
    ws, _ = project
    argv = lsp.server_for("python")
    address = lsp_service._address(ws.root, argv)
    with address.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        t0 = time.monotonic()
        lsp_service.ensure_warm_background(ws.root, argv)
        elapsed = time.monotonic() - t0
    assert elapsed < 0.25


def test_warm_only_returns_none_when_reuse_disabled(project, monkeypatch):
    ws, _ = project
    monkeypatch.setenv("CTX_LSP_REUSE", "off")
    assert lsp.semantic_request(ws.root, "mod.py", "hover", timeout=2, warm_only=True) is None
    assert lsp.cached_diagnostic_snapshot(ws.root, "mod.py") is None


# ------------------------------------------------------------------ 4. caller_diagnostics
def test_caller_diagnostics_captures_before_and_after_and_enforces_bounds(project, monkeypatch):
    ws, _ = project
    # Create an ignored file and a symlink caller to verify filtering
    (ws.root / "secrets").mkdir()
    (ws.root / "secrets" / "cred.py").write_text("from mod import hello\n", encoding="utf-8")
    (ws.root / "link.py").symlink_to(ws.root / "other.py")
    (ws.root / "caller2.py").write_text("from mod import hello\nhello()\n", encoding="utf-8")
    (ws.root / "caller3.py").write_text("from mod import hello\nhello()\n", encoding="utf-8")

    monkeypatch.setenv(
        "CTX_TEST_LSP_REFS_JSON",
        json.dumps([
            {"rel": "mod.py", "line": 0, "col": 4},
            {"rel": "other.py", "line": 1, "col": 6},
            {"rel": "other.py", "line": 0, "col": 16},
            {"rel": "secrets/cred.py", "line": 0, "col": 16},
            {"rel": "link.py", "line": 0, "col": 16},
            {"rel": "caller2.py", "line": 1, "col": 0},
            {"rel": "caller3.py", "line": 1, "col": 0},
        ]),
    )
    monkeypatch.setenv("CTX_TEST_LSP_BREAK_CALLERS", "1")

    # Pre-warm other.py (clean), leave caller2.py unopened
    lsp.semantic_request(ws.root, "other.py", "diagnostics", timeout=2)
    lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2)

    # Break mod.py so fake server flags callers on next refresh/push
    (ws.root / "mod.py").write_text("def hello(required_arg):  # BREAK_CALLERS\n    return required_arg\n", encoding="utf-8")

    res = lsp.semantic_request(
        ws.root,
        "mod.py",
        "caller_diagnostics",
        positions=[[1, 5]],
        max_files=2,
        changed_paths=["mod.py"],
        timeout=3,
    )
    callers = res["answer"]["callers"]
    paths = [c["path"] for c in callers]
    # Bounded by max_files=2; excludes mod.py, secrets/cred.py, link.py, outside URI
    assert len(callers) == 2
    assert "mod.py" not in paths
    assert "secrets/cred.py" not in paths
    assert "link.py" not in paths
    assert "other.py" in paths

    other_entry = next(c for c in callers if c["path"] == "other.py")
    assert other_entry["sites"] == [1, 2]
    assert other_entry["before"] is not None
    assert other_entry["before"]["cached"] is True
    assert other_entry["before"]["items"] == []
    assert other_entry["after"]["fresh"] is True
    assert len(other_entry["after"]["items"]) == 1

    caller2_entry = next(c for c in callers if c["path"] == "caller2.py")
    assert caller2_entry["before"] is None
    assert caller2_entry["after"]["fresh"] is True


# ------------------------------------------------------------------ 5. minimal_hunk_requests, lsp_edits, edit_expansion
def test_minimal_hunk_requests_emits_disjoint_and_merged_hunks():
    from ctx.lsp_edits import minimal_hunk_requests

    lines = [f"line_{i} = {i}\n" for i in range(1, 201)]
    text = "".join(lines)

    # Edit line 10 and line 150 (two disjoint hunks)
    s1 = text.index("line_10")
    s2 = text.index("line_150")
    spans = [
        (s1, s1 + len("line_10"), "renamed_10"),
        (s2, s2 + len("line_150"), "renamed_150"),
    ]
    reqs = minimal_hunk_requests("big.py", text, spans)
    assert len(reqs) == 2
    assert reqs[0]["span"].startswith("10:10@")
    assert reqs[0]["replacement"] == "renamed_10 = 10\n"
    assert reqs[1]["span"].startswith("150:150@")
    assert reqs[1]["replacement"] == "renamed_150 = 150\n"

    # Adjacent edits (lines 10 and 11) merge into one hunk 10:11
    s11 = text.index("line_11")
    reqs_adj = minimal_hunk_requests(
        "big.py",
        text,
        [(s1, s1 + len("line_10"), "r10"), (s11, s11 + len("line_11"), "r11")],
    )
    assert len(reqs_adj) == 1
    assert reqs_adj[0]["span"].startswith("10:11@")
    assert reqs_adj[0]["replacement"] == "r10 = 10\nr11 = 11\n"


def test_minimal_hunk_requests_preserves_crlf_utf16_and_eof_no_newline(project):
    from ctx.lsp_edits import minimal_hunk_requests

    ws, store = project
    path = ws.root / "crlf.py"
    before = 'a = 1\r\nx = "😀hello"\r\ny = 2'  # CRLF + emoji + no trailing newline
    path.write_bytes(before.encode("utf-8"))

    # Replace "hello" on line 2 AND insert at EOF on line 3
    h_start = before.index("hello")
    spans = [
        (h_start, h_start + 5, "greet"),
        (len(before), len(before), " + 1"),
    ]
    reqs = minimal_hunk_requests("crlf.py", before, spans)
    # Lines 2 and 3 are adjacent -> merged into 2:3
    assert len(reqs) == 1
    assert reqs[0]["span"].startswith("2:3@")
    plan = create_edit_plan(ws, store, {"schema": "ctx.edit-request/v1", "edits": reqs}, exact_files=True)
    apply_edit_plan(ws, plan)
    assert path.read_bytes() == 'a = 1\r\nx = "😀greet"\r\ny = 2 + 1'.encode("utf-8")


def test_minimal_hunk_requests_merges_closest_when_exceeding_max_hunks(project):
    from ctx.lsp_edits import minimal_hunk_requests

    ws, store = project
    path = ws.root / "many.py"
    # 320 lines, 150 disjoint edits on every 2nd line (> MAX_EDITS=128)
    lines = [f"v_{i} = hello\n" if i % 2 == 0 and i < 300 else f"keep_{i} = {i}\n" for i in range(320)]
    before = "".join(lines)
    path.write_text(before, encoding="utf-8")

    spans = []
    pos = 0
    for ln in lines:
        idx = ln.find("hello")
        if idx >= 0:
            spans.append((pos + idx, pos + idx + 5, "greet"))
        pos += len(ln)
    assert len(spans) == 150

    reqs = minimal_hunk_requests("many.py", before, spans, max_hunks=32)
    assert len(reqs) <= 32
    plan = create_edit_plan(ws, store, {"schema": "ctx.edit-request/v1", "edits": reqs}, exact_files=True)
    apply_edit_plan(ws, plan)
    assert path.read_text(encoding="utf-8") == before.replace("hello", "greet")


def test_lsp_rename_plan_uses_minimal_hunks_and_reduces_plan_size(project):
    ws, store = project
    path = ws.root / "mod.py"
    lines = [f"# padding line {i:03d} with plenty of filler text for size comparison\n" for i in range(120)]
    lines[9] = "def hello():\n"
    lines[10] = "    return 1\n"
    lines[109] = "result = hello()\n"
    before = "".join(lines)
    path.write_text(before, encoding="utf-8")
    (ws.root / "other.py").write_text("# unrelated file\n", encoding="utf-8")

    plan = propose(ws, store, "mod.py", "rename", line=10, col=5, new_name="greet")["plan"]
    assert plan["exactFiles"] is True
    assert len(plan["edits"]) == 2
    assert plan["edits"][0]["plannedSpan"].startswith("10:10@")
    assert plan["edits"][1]["plannedSpan"].startswith("110:110@")

    # Replacement payload should be drastically smaller than whole-file replacement
    total_repl_bytes = sum(len(e["replacement"].encode("utf-8")) for e in plan["edits"])
    assert total_repl_bytes < len(before.encode("utf-8")) * 0.05

    # exact_files=True drift refusal still refuses if an untouched middle line changes
    drifted = list(lines)
    drifted[50] = "# drifted mid-file\n"
    path.write_text("".join(drifted), encoding="utf-8")
    with pytest.raises(EditTransactionError, match="source file changed"):
        apply_edit_plan(ws, plan)

    # Restore and apply cleanly
    path.write_text(before, encoding="utf-8")
    assert preview_edit_plan(ws, store, plan)["outcome"] == "ready"
    receipt = apply_edit_plan(ws, plan)
    assert receipt["outcome"] == "applied"
    assert path.read_text(encoding="utf-8") == before.replace("hello", "greet")


def test_edit_expansion_emits_minimal_hunks_with_multibyte_utf8(state_home, workspace_dir, monkeypatch):
    def fake_multi_engine(ws, argv):
        pattern = argv[argv.index("--pattern") + 1].encode("utf-8")
        replacement = argv[argv.index("--rewrite") + 1]
        rows = []
        for p in sorted(ws.root.rglob("*.py")):
            data = p.read_bytes()
            start = 0
            while True:
                idx = data.find(pattern, start)
                if idx < 0:
                    break
                rows.append({
                    "file": p.relative_to(ws.root).as_posix(),
                    "replacement": replacement,
                    "range": {"byteOffset": {"start": idx, "end": idx + len(pattern)}},
                })
                start = idx + len(pattern)
        return json.dumps(rows).encode("utf-8")

    monkeypatch.setattr(astgrep, "_run_astgrep", fake_multi_engine)
    ws, store, ref = edited(workspace_dir)
    proof = verify_edit(
        ws,
        store,
        ref,
        [Check("behavior", (sys.executable, "-c", "exec(open('m.py').read()); assert x == 2"))],
    )

    # Build a 100-line file with multi-byte UTF-8 emojis before matches on lines 10 and 90
    lines = [f"# pad {i:03d} 😀 café\n" for i in range(100)]
    lines[9] = "x = 1  # 😀 first\n"
    lines[89] = "x = 1  # 🚀 second\n"
    before = "".join(lines)
    (workspace_dir / "big_target.py").write_text(before, encoding="utf-8")

    result = plan_expansion(
        ws, store, proof["verificationRef"],
        pattern="x = 1", replacement="x = 2", language="python", glob="big_*.py",
    )
    plan = read_evidence(store, result["planRef"], "ctx.edit-plan/v1")
    assert len(plan["edits"]) == 2
    assert plan["edits"][0]["plannedSpan"].startswith("10:10@")
    assert plan["edits"][1]["plannedSpan"].startswith("90:90@")
    total_repl = sum(len(e["replacement"].encode("utf-8")) for e in plan["edits"])
    assert total_repl < len(before.encode("utf-8")) * 0.05

    receipt = apply_edit_plan(ws, plan)
    assert receipt["outcome"] == "applied"
    assert (workspace_dir / "big_target.py").read_text(encoding="utf-8") == before.replace("x = 1", "x = 2")


def test_full_sync_server_kind_1_still_sends_full_text_without_range(project, monkeypatch):
    ws, _ = project
    monkeypatch.setenv("CTX_TEST_LSP_SYNC_KIND", "1")
    first = lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2)
    assert first["answer"]["fresh"] and not first["answer"]["items"]
    (ws.root / "mod.py").write_text("BROKEN\n", encoding="utf-8")
    second = lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2, changed_paths=["mod.py"])
    assert second["pid"] == first["pid"]
    assert second["answer"]["items"][0]["severity"] == 1
    log_rows = [json.loads(ln) for ln in Path(os.environ["CTX_TEST_LSP_LOG"]).read_text().splitlines()]
    did_changes = [r for r in log_rows if r["method"] == "textDocument/didChange"]
    assert len(did_changes) == 1
    assert did_changes[0]["contentChanges"] == [{"text": "BROKEN\n"}]


def test_ensure_warm_background_probe_does_not_kill_warm_broker(project):
    ws, _ = project
    first = lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2)
    argv = lsp.server_for("python")
    # Probing an already-warm broker must return True and leave the LSP client PID intact
    assert lsp_service.ensure_warm_background(ws.root, argv) is True
    snap = lsp.cached_diagnostic_snapshot(ws.root, "mod.py")
    assert snap is not None
    assert snap.version == first["answer"]["version"]
    second = lsp.semantic_request(ws.root, "mod.py", "hover", timeout=2, warm_only=True)
    assert second is not None and second["pid"] == first["pid"]


def test_caller_diagnostics_caps_positions_at_eight(project):
    ws, _ = project
    positions = [[1, c] for c in range(1, 13)]  # 12 positions -> capped at 8
    lsp.semantic_request(ws.root, "mod.py", "caller_diagnostics", positions=positions, timeout=2)
    log_rows = [json.loads(ln) for ln in Path(os.environ["CTX_TEST_LSP_LOG"]).read_text().splitlines()]
    ref_calls = [r for r in log_rows if r["method"] == "textDocument/references"]
    assert len(ref_calls) == 8


def test_multifile_workspace_edit_fits_within_max_edits_cap(project):
    ws, store = project
    observed = {}
    changes = {}
    # 90 files x 2 disjoint hunks = 180 unmerged hunks > MAX_EDITS (128)
    for idx in range(90):
        name = f"f_{idx:03d}.py"
        text = "a = hello\n" + "".join(f"# pad {k}\n" for k in range(10)) + "b = hello\n"
        path = ws.root / name
        path.write_text(text, encoding="utf-8")
        observed[name] = text.encode("utf-8")
        changes[path.as_uri()] = [
            {"range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 9}}, "newText": "greet"},
            {"range": {"start": {"line": 11, "character": 4}, "end": {"line": 11, "character": 9}}, "newText": "greet"},
        ]
    plan = workspace_edit_plan(ws, store, {"changes": changes}, observed, {})
    assert len(plan["edits"]) <= MAX_EDITS
    receipt = apply_edit_plan(ws, plan)
    assert receipt["outcome"] == "applied"
    for idx in range(90):
        got = (ws.root / f"f_{idx:03d}.py").read_text(encoding="utf-8")
        assert "a = greet\n" in got and "b = greet\n" in got and "hello" not in got


def test_minimal_hunk_requests_line_deletion_and_multiline_insertion(project):
    from ctx.lsp_edits import minimal_hunk_requests

    ws, store = project
    path = ws.root / "delins.py"
    lines = [f"L{i}\n" for i in range(1, 21)]
    before = "".join(lines)
    path.write_text(before, encoding="utf-8")

    # Delete line 3 completely AND insert 2 new lines before line 18
    l3_start = before.index("L3\n")
    l18_start = before.index("L18\n")
    spans = [
        (l3_start, l3_start + len("L3\n"), ""),
        (l18_start, l18_start, "NEW_A\nNEW_B\n"),
    ]
    reqs = minimal_hunk_requests("delins.py", before, spans)
    assert len(reqs) == 2
    assert reqs[0]["span"].startswith("3:3@") and reqs[0]["replacement"] == ""
    assert reqs[1]["span"].startswith("18:18@") and reqs[1]["replacement"] == "NEW_A\nNEW_B\nL18\n"

    plan = create_edit_plan(ws, store, {"schema": "ctx.edit-request/v1", "edits": reqs}, exact_files=True)
    apply_edit_plan(ws, plan)
    expected = before[:l3_start] + before[l3_start + 3 : l18_start] + "NEW_A\nNEW_B\n" + before[l18_start:]
    assert path.read_text(encoding="utf-8") == expected


# ------------------------------------------------------------------ 6. Adversary finding regressions
def test_caller_diagnostics_force_reopens_already_open_caller_with_async_delay(project, monkeypatch):
    """Finding #4: already-open caller at v2 must be force-reopened so async errors aren't masked by stale v2 cache."""
    ws, _ = project
    (ws.root / "api.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    (ws.root / "caller.py").write_text("from api import hello\nprint(hello())\n", encoding="utf-8")
    monkeypatch.setenv("CTX_TEST_LSP_BREAK_CALLERS", "1")
    monkeypatch.setenv("CTX_TEST_LSP_CALLER_DELAY_MS", "60")
    monkeypatch.setenv(
        "CTX_TEST_LSP_REFS_JSON",
        json.dumps([{"rel": "caller.py", "line": 1, "col": 6}]),
    )

    # Open api.py (v1) and caller.py (v2) cleanly
    r_api = lsp.semantic_request(ws.root, "api.py", "diagnostics", timeout=2)
    r_caller = lsp.semantic_request(ws.root, "caller.py", "diagnostics", timeout=2)
    assert r_api["answer"]["fresh"] and r_api["answer"]["items"] == []
    assert r_caller["answer"]["fresh"] and r_caller["answer"]["items"] == []
    caller_v_before = r_caller["answer"]["version"]

    # Edit api.py so caller.py will break ~60ms later; caller.py bytes on disk do NOT change!
    (ws.root / "api.py").write_text(
        "def hello(required_arg):  # BREAK_CALLERS\n    return required_arg\n", encoding="utf-8"
    )

    res = lsp.semantic_request(
        ws.root,
        "api.py",
        "caller_diagnostics",
        positions=[[1, 5]],
        changed_paths=["api.py"],
        timeout=3,
    )
    callers = res["answer"]["callers"]
    assert len(callers) == 1
    entry = callers[0]
    assert entry["path"] == "caller.py"
    assert entry["before"] is not None
    assert entry["before"]["cached"] is True
    assert entry["before"]["version"] == caller_v_before
    assert entry["before"]["items"] == []
    # Must reflect the post-edit broken diagnostic at a strictly newer version, NOT stale v2!
    assert entry["after"]["fresh"] is True
    assert entry["after"]["version"] > caller_v_before
    assert len(entry["after"]["items"]) == 1
    assert "missing required_arg" in entry["after"]["items"][0]["message"]

    # Verify didClose + new didOpen were actually sent for caller.py
    log_rows = [json.loads(ln) for ln in Path(os.environ["CTX_TEST_LSP_LOG"]).read_text().splitlines()]
    methods = [r["method"] for r in log_rows]
    assert "textDocument/didClose" in methods


def test_lsp_317_line_indexing_with_form_feed_and_unicode_line_seps(project):
    """Finding #5: LSP 3.17 §3.16.1 splits strictly on CRLF/CR/LF, never \\x0c, \\u2028, or \\u2029."""
    ws, store = project
    doc = "a = 1\x0cb = 2\nc = 3\n"
    assert lsp.lsp_splitlines(doc) == ["a = 1\x0cb = 2\n", "c = 3\n"]
    assert lsp.lsp_splitlines(doc, keepends=False) == ["a = 1\x0cb = 2", "c = 3"]
    assert lsp.lsp_splitlines("x\u2028y\u2029z\r\nw\rv") == ["x\u2028y\u2029z\r\n", "w\r", "v"]

    # Incremental diff/apply must index LSP line 1 as "c = 3\n" (not line 2)
    updated = "a = 1\x0cb = 2\nC = 3\n"
    changes = lsp.compute_incremental_changes(doc, updated)
    assert len(changes) == 1
    assert changes[0]["range"] == {
        "start": {"line": 1, "character": 0},
        "end": {"line": 2, "character": 0},
    }
    assert lsp.apply_incremental_changes(doc, changes) == updated

    # Verify fake_lsp_server reconstructs exact bytes over incremental didChange with \x0c/\u2028/\u2029
    ff_path = ws.root / "ff_inc.py"
    ff_before = "x = 'a\x0cb\u2028c\u2029d'\ny = 1\n"
    ff_after = "x = 'a\x0cb\u2028c\u2029d'\ny = BROKEN\n"
    ff_path.write_text(ff_before, encoding="utf-8")
    r1 = lsp.semantic_request(ws.root, "ff_inc.py", "diagnostics", timeout=2)
    assert r1["answer"]["items"] == []
    ff_path.write_text(ff_after, encoding="utf-8")
    r2 = lsp.semantic_request(ws.root, "ff_inc.py", "diagnostics", timeout=2, changed_paths=["ff_inc.py"])
    assert len(r2["answer"]["items"]) == 1
    log_rows = [json.loads(ln) for ln in Path(os.environ["CTX_TEST_LSP_LOG"]).read_text().splitlines()]
    did_changes = [r for r in log_rows if r["method"] == "textDocument/didChange"]
    assert did_changes[-1]["contentChanges"][0]["range"] == {
        "start": {"line": 1, "character": 0},
        "end": {"line": 2, "character": 0},
    }
    assert did_changes[-1]["text_sha256"] == hashlib.sha256(ff_after.encode("utf-8")).hexdigest()

    # workspace_edit_plan + apply_edit_plan: LSP line 1 char 0..1 -> "C" on "a = 1\x0cb = 2\nc = 3\n"
    target = ws.root / "ff_edit.py"
    target.write_bytes(doc.encode("utf-8"))
    edit_c = {
        "changes": {
            target.as_uri(): [
                {"range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 1}}, "newText": "C"}
            ]
        }
    }
    plan = workspace_edit_plan(ws, store, edit_c, {"ff_edit.py": doc.encode("utf-8")}, {})
    apply_edit_plan(ws, plan)
    assert target.read_bytes() == updated.encode("utf-8")

    # Edit on LSP line 0 AFTER \x0c (char 6..7 -> "B")
    target.write_bytes(doc.encode("utf-8"))
    edit_b = {
        "changes": {
            target.as_uri(): [
                {"range": {"start": {"line": 0, "character": 6}, "end": {"line": 0, "character": 7}}, "newText": "B"}
            ]
        }
    }
    plan_b = workspace_edit_plan(ws, store, edit_b, {"ff_edit.py": doc.encode("utf-8")}, {})
    apply_edit_plan(ws, plan_b)
    assert target.read_bytes() == "a = 1\x0cB = 2\nc = 3\n".encode("utf-8")

    # Edit LSP line 1 after \u2028 / \u2029 on line 0
    uni_doc = "u = '\u2028\u2029'\nv = 1\n"
    target.write_bytes(uni_doc.encode("utf-8"))
    edit_v = {
        "changes": {
            target.as_uri(): [
                {"range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 1}}, "newText": "V"}
            ]
        }
    }
    plan_v = workspace_edit_plan(ws, store, edit_v, {"ff_edit.py": uni_doc.encode("utf-8")}, {})
    apply_edit_plan(ws, plan_v)
    assert target.read_bytes() == "u = '\u2028\u2029'\nV = 1\n".encode("utf-8")


def test_lsp_service_refuses_secret_named_files_and_symlinks(project, monkeypatch):
    """Finding #6: lsp_service must refuse secrets.py, credentials.py, and symlinks to them everywhere."""
    ws, store = project
    secret_file = ws.root / "secrets.py"
    secret_file.write_text("hello = 'super-secret-value'\n", encoding="utf-8")
    cred_file = ws.root / "credentials.py"
    cred_file.write_text("TOKEN = 'tok'\n", encoding="utf-8")
    link_secret = ws.root / "link_secrets.py"
    link_secret.symlink_to(secret_file)

    # Direct operations on secrets.py, credentials.py, and link_secrets.py -> refused
    for bad in ("secrets.py", "credentials.py", "link_secrets.py"):
        for op in ("hover", "diagnostics", "cached_diagnostics"):
            with pytest.raises(lsp.LspError, match="excluded"):
                lsp.semantic_request(ws.root, bad, op, timeout=2)

    # caller_diagnostics must exclude secrets.py and link_secrets.py
    monkeypatch.setenv(
        "CTX_TEST_LSP_REFS_JSON",
        json.dumps([
            {"rel": "secrets.py", "line": 0, "col": 0},
            {"rel": "link_secrets.py", "line": 0, "col": 0},
            {"rel": "other.py", "line": 0, "col": 0},
        ]),
    )
    res = lsp.semantic_request(ws.root, "mod.py", "caller_diagnostics", positions=[[1, 5]], timeout=2)
    caller_paths = [c["path"] for c in res["answer"]["callers"]]
    assert caller_paths == ["other.py"]

    # _refresh_project_targeted must never emit watched-file events for secrets.py or link_secrets.py
    (ws.root / "mod.py").write_text("def hello():\n    return 2\n", encoding="utf-8")
    secret_file.write_text("hello = 'rotated-secret'\n", encoding="utf-8")
    lsp.semantic_request(
        ws.root, "mod.py", "diagnostics", timeout=2,
        changed_paths=["secrets.py", "link_secrets.py", "mod.py"],
    )
    log_rows = [json.loads(ln) for ln in Path(os.environ["CTX_TEST_LSP_LOG"]).read_text().splitlines()]
    watched = [r for r in log_rows if r["method"] == "workspace/didChangeWatchedFiles"]
    assert watched
    for event in watched:
        uris = {c["uri"] for c in event["changes"]}
        assert secret_file.resolve().as_uri() not in uris
        assert link_secret.as_uri() not in uris

    # lsp_edits.propose must refuse any server workspace edit targeting secrets.py
    item = {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}}, "newText": "greet"}
    monkeypatch.setattr(lsp, "semantic_request", lambda *a, **kw: {
        "server": "fake", "versions": {}, "answer": {"changes": {secret_file.as_uri(): [item]}},
    })
    with pytest.raises(EditTransactionError, match="unobserved|excluded"):
        propose(ws, store, "mod.py", "rename", new_name="greet")


def test_ensure_warm_background_reaps_exited_brokers_no_zombies(state_home, tmp_path, monkeypatch):
    """Finding #7: spawned warm brokers must be reaped after idle exit with zero <defunct> zombies."""
    import gc

    monkeypatch.setenv("CTX_LSP_SERVERS", json.dumps({"python": [[sys.executable, str(FAKE)]]}))
    monkeypatch.setenv("CTX_LSP_SETTLE_S", "0")
    monkeypatch.setenv("CTX_LSP_IDLE_S", "0.25")
    monkeypatch.delenv("CTX_LSP_REUSE", raising=False)
    argv = lsp.server_for("python")
    assert argv is not None

    addresses: list[Path] = []
    spawned_pids: set[int] = set()
    for i in range(3):
        root = tmp_path / f"zombie_ws_{i}"
        root.mkdir()
        (root / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
        (root / "mod.py").write_text("x = 1\n", encoding="utf-8")
        addr = lsp_service._address(root, argv)
        addresses.append(addr)
        assert lsp_service.ensure_warm_background(root, argv) is True
        pid_file = addr.with_suffix(".warm.pid")
        if pid_file.exists():
            try:
                spawned_pids.add(int(pid_file.read_text(encoding="utf-8").strip()))
            except (OSError, ValueError):
                pass
        # Wait until broker binds its socket
        bind_deadline = time.monotonic() + 5.0
        while time.monotonic() < bind_deadline and not addr.exists():
            time.sleep(0.02)
        assert addr.exists()

    # Wait until all 3 brokers idle-exit and unlink their sockets
    exit_deadline = time.monotonic() + 5.0
    while time.monotonic() < exit_deadline and any(a.exists() for a in addresses):
        time.sleep(0.05)
    assert all(not a.exists() for a in addresses)

    # Give daemon reaper threads a moment to finish proc.wait(), then collect garbage
    time.sleep(0.15)
    gc.collect()

    # Assert zero zombie children of this process in /proc
    my_pid = str(os.getpid())
    zombies: list[str] = []
    proc_root = Path("/proc")
    if proc_root.is_dir():
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                stat_txt = (entry / "stat").read_text(encoding="utf-8")
            except OSError:
                continue
            rparen = stat_txt.rfind(")")
            if rparen == -1:
                continue
            fields = stat_txt[rparen + 2 :].split()
            if len(fields) >= 2 and fields[0] == "Z" and fields[1] == my_pid:
                zombies.append(entry.name)
    assert zombies == [], f"leaked zombie child PIDs: {zombies} (spawned={spawned_pids})"


def test_compute_incremental_changes_is_bounded_on_repetitive_large_documents():
    """Regression (Codex #3): repetitive 10k-line documents must diff in linear time
    rather than O(N^2) inside the serialized LSP broker."""
    base_lines = ["x = 1\n"] * 10_000
    old_text = "".join(base_lines)

    # Case A: single edited line in the middle (trimmed to 1x1 by prefix/suffix strip)
    mid_lines = list(base_lines)
    mid_lines[5_000] = "x = 2\n"
    new_mid = "".join(mid_lines)
    t0 = time.monotonic()
    changes_mid = lsp.compute_incremental_changes(old_text, new_mid)
    dt_mid = time.monotonic() - t0
    assert dt_mid < 0.5, f"repetitive 1-line edit took {dt_mid:.3f}s"
    assert len(changes_mid) == 1
    assert lsp.apply_incremental_changes(old_text, changes_mid) == new_mid

    # Case B: two distant edits spanning > _INCREMENTAL_DIFF_CELL_CAP (falls back to 1 ranged edit)
    wide_lines = list(base_lines)
    wide_lines[10] = "x = 10\n"
    wide_lines[9_990] = "x = 9990\n"
    new_wide = "".join(wide_lines)
    t1 = time.monotonic()
    changes_wide = lsp.compute_incremental_changes(old_text, new_wide)
    dt_wide = time.monotonic() - t1
    assert dt_wide < 0.5, f"repetitive distant 2-line edit took {dt_wide:.3f}s"
    assert len(changes_wide) == 1
    assert lsp.apply_incremental_changes(old_text, changes_wide) == new_wide


def test_caller_diagnostics_preserves_pre_edit_baseline_across_didchange_push(project, monkeypatch):
    """Regression (Codex #2): when diagnostics on mod.py sends didChange and the
    warm server immediately pushes broken diagnostics to open other.py, a follow-up
    caller_diagnostics call must still see other.py's clean pre-edit baseline."""
    ws, _ = project
    monkeypatch.setenv("CTX_TEST_LSP_BREAK_CALLERS", "1")
    monkeypatch.setenv("CTX_TEST_LSP_CALLER_DELAY_MS", "0")

    # Warm BOTH mod.py and other.py cleanly before edit.
    r_mod = lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2)
    r_other = lsp.semantic_request(ws.root, "other.py", "diagnostics", timeout=2)
    assert r_mod["answer"]["items"] == []
    assert r_other["answer"]["items"] == []

    # Edit mod.py so didChange immediately triggers a cross-file error push on other.py.
    (ws.root / "mod.py").write_text("def hello(required_arg):\n    return required_arg  # BREAK_CALLERS\n")

    # Step 2 (as in consume_post_edit): refresh diagnostics on mod.py first.
    diag_after = lsp.semantic_request(
        ws.root, "mod.py", "diagnostics", timeout=2, changed_paths=["mod.py"]
    )
    assert diag_after["answer"]["fresh"] is True

    # Step 3: caller_diagnostics must STILL report clean `before` and broken `after`!
    caller_res = lsp.semantic_request(
        ws.root,
        "mod.py",
        "caller_diagnostics",
        positions=[[1, 5]],
        changed_paths=["mod.py"],
        timeout=2,
    )
    callers = caller_res["answer"]["callers"]
    assert len(callers) == 1
    assert callers[0]["path"] == "other.py"
    assert callers[0]["before"] is not None
    assert callers[0]["before"]["items"] == []
    assert len(callers[0]["after"]["items"]) == 1
    assert "required_arg" in callers[0]["after"]["items"][0]["message"]


def test_caller_diagnostics_extra_callers_checks_valid_and_drops_unsafe(project, monkeypatch):
    """Regression (Codex #4): caller_diagnostics with empty positions + extra_callers
    checks valid caller files while filtering out secrets, symlinks, and escapes."""
    ws, _ = project
    monkeypatch.setenv("CTX_TEST_LSP_BREAK_CALLERS", "1")
    (ws.root / "secrets.py").write_text("hello()\n", encoding="utf-8")
    link_other = ws.root / "link_other.py"
    link_other.symlink_to(ws.root / "other.py")

    lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2)
    lsp.semantic_request(ws.root, "other.py", "diagnostics", timeout=2)
    (ws.root / "mod.py").write_text("def greet():\n    return 1  # BREAK_CALLERS\n")
    lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2, changed_paths=["mod.py"])

    res = lsp.semantic_request(
        ws.root,
        "mod.py",
        "caller_diagnostics",
        positions=[],
        extra_callers=[
            {"path": "other.py", "sites": [2]},
            {"path": "secrets.py", "sites": [1]},
            {"path": "link_other.py", "sites": [2]},
            {"path": "../outside.py", "sites": [1]},
        ],
        changed_paths=["mod.py"],
        timeout=2,
    )
    callers = res["answer"]["callers"]
    assert [c["path"] for c in callers] == ["other.py"]
    assert callers[0]["sites"] == [2]
    assert callers[0]["before"]["items"] == []
    assert len(callers[0]["after"]["items"]) == 1


def test_broker_survives_early_client_disconnect(project):
    """Regression: closing the client socket before reading the reply must not close the warm LSP server."""
    import socket as _socket

    ws, _ = project
    argv = [sys.executable, str(FAKE)]
    first = lsp.semantic_request(ws.root, "mod.py", "explore_symbol", line=1, col=5, timeout=2.0)
    first_pid = first["pid"]
    assert isinstance(first_pid, int) and first_pid > 0

    address = lsp_service._address(ws.root, argv)
    with _socket.socket(_socket.AF_UNIX) as cli:
        cli.connect(str(address))
        lsp_service._send(cli, {"operation": "explore_symbol", "rel": "mod.py", "line": 1, "col": 5, "timeout": 1.0})
    # Socket is now closed immediately while/before the broker replies.
    time.sleep(0.1)

    second = lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2.0)
    assert second["pid"] == first_pid
