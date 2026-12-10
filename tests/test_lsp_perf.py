"""Tests for Unit L1: event-driven LSP transport and ChangeJournal incremental refresh."""

from __future__ import annotations

import json
import os
import statistics
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ctx import lsp, lsp_service

FAKE = Path(__file__).with_name("fake_lsp_server.py")


def test_event_driven_client_request_and_wait_settle_avoid_polling_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv = tmp_path / "fast_mock_lsp.py"
    srv.write_text(
        "import json, sys\n"
        "def read_msg():\n"
        "    length = None\n"
        "    while True:\n"
        "        ln = sys.stdin.buffer.readline()\n"
        "        if not ln: return None\n"
        "        if ln in (b'\\r\\n', b'\\n'): break\n"
        "        if ln.lower().startswith(b'content-length:'):\n"
        "            length = int(ln.split(b':', 1)[1].strip())\n"
        "    return json.loads(sys.stdin.buffer.read(length).decode('utf-8')) if length else None\n"
        "def send_msg(obj):\n"
        "    b = json.dumps(obj).encode('utf-8')\n"
        "    sys.stdout.buffer.write(b'Content-Length: %d\\r\\n\\r\\n' % len(b) + b)\n"
        "    sys.stdout.buffer.flush()\n"
        "while True:\n"
        "    m = read_msg()\n"
        "    if m is None: break\n"
        "    meth = m.get('method')\n"
        "    if meth == 'initialize':\n"
        "        send_msg({'jsonrpc':'2.0','id':m['id'],'result':{'capabilities':{'definitionProvider':True,'textDocumentSync':1}}})\n"
        "    elif meth == 'textDocument/didOpen':\n"
        "        p = m['params']['textDocument']\n"
        "        send_msg({'jsonrpc':'2.0','method':'textDocument/publishDiagnostics','params':{'uri':p['uri'],'version':p['version'],'diagnostics':[]}})\n"
        "    elif meth == 'textDocument/definition':\n"
        "        send_msg({'jsonrpc':'2.0','id':m['id'],'result':[{'uri':m['params']['textDocument']['uri'],'range':{'start':{'line':0,'character':0},'end':{'line':0,'character':1}}}]})\n"
        "    elif meth == 'shutdown':\n"
        "        send_msg({'jsonrpc':'2.0','id':m['id'],'result':None})\n"
        "    elif meth == 'exit':\n"
        "        break\n",
        encoding="utf-8",
    )
    ws = tmp_path / "repo"
    ws.mkdir()
    mod = ws / "mod.py"
    mod.write_text("x = 1\n", encoding="utf-8")

    monkeypatch.setenv("CTX_LSP_SETTLE_S", "2")
    with lsp.Client([sys.executable, str(srv)], ws, timeout=5.0) as client:
        t_open = time.perf_counter()
        uri = client.open("mod.py", "python", wait_settle=True)
        open_ms = (time.perf_counter() - t_open) * 1000
        assert open_ms < 500.0

        samples_ms: list[float] = []
        for i in range(12):
            t0 = time.perf_counter()
            ans = client.request(
                "textDocument/definition",
                {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 0}},
            )
            dt = (time.perf_counter() - t0) * 1000
            assert ans
            if i >= 2:
                samples_ms.append(dt)
        # Polling every 10ms forced p50 >= 10ms; condition/event wakeup is sub-5ms.
        assert statistics.median(samples_ms) < 5.0, samples_ms


def test_client_open_skips_redundant_disk_reads_when_settled_and_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    mod = ws / "mod.py"
    mod.write_text("def hello():\n    return 1\n", encoding="utf-8")
    # Backdate mtime past 50ms jiffy window.
    old = time.time() - 5.0
    os.utime(mod, (old, old))

    client = lsp.Client(["fake"], ws, timeout=1.0)
    client.capabilities = {"textDocumentSync": 1}
    client.notify = lambda *_a, **_kw: None  # type: ignore[method-assign]

    reads = 0
    orig_read_bytes = Path.read_bytes

    def counting_read_bytes(self: Path) -> bytes:
        nonlocal reads
        if self.resolve() == mod.resolve():
            reads += 1
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", counting_read_bytes)

    client.open("mod.py", "python", wait_settle=False)
    for _ in range(5):
        client.open("mod.py", "python", wait_settle=False)
    assert reads == 1

    # Fresh write updates mtime/content -> must reread even without force_reopen.
    mod.write_text("def hello():\n    return 2\n", encoding="utf-8")
    client.open("mod.py", "python", wait_settle=False)
    assert reads == 2
    assert "return 2" in client.documents[mod.resolve().as_uri()][1]

    # Recent rapid write with identical size/within 50ms also stays verified.
    mod.write_text("def hello():\n    return 3\n", encoding="utf-8")
    client.open("mod.py", "python", wait_settle=False)
    assert reads == 3
    assert "return 3" in client.documents[mod.resolve().as_uri()][1]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="inotify is Linux-only")
def test_change_journal_tracks_dirty_files_and_invalidates_on_config_or_dir(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    pkg = ws / "pkg"
    pkg.mkdir(parents=True)
    target = pkg / "a.py"
    target.write_text("x = 1\n", encoding="utf-8")

    journal = lsp_service.ChangeJournal(ws)
    try:
        assert journal.watching is True
        journal.seed_and_reset({ws.resolve(), pkg.resolve()})
        assert journal.drain() == (set(), False)

        # File modification marks only the relative file path dirty.
        target.write_text("x = 2\n", encoding="utf-8")
        dirty, full = journal.drain()
        assert full is False
        assert "pkg/a.py" in dirty
        assert journal.drain() == (set(), False)

        # Config/ignore edits force full reconciliation.
        (ws / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
        _dirty2, full2 = journal.drain()
        assert full2 is True

        journal.seed_and_reset({ws.resolve(), pkg.resolve()})
        assert journal.drain() == (set(), False)

        # Ignored internal/scratch directories must not force full reconciliation.
        (ws / ".ctx-session-reads").mkdir()
        (ws / "__pycache__").mkdir()
        _dirty_ign, full_ign = journal.drain()
        assert full_ign is False

        # Creating a source subdirectory forces full reconciliation so new dirs get watched.
        (pkg / "nested").mkdir()
        _dirty3, full3 = journal.drain()
        assert full3 is True
    finally:
        journal.close()


def test_broker_incremental_journal_detects_disk_edits_without_full_rescan(
    state_home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    mod = ws / "mod.py"
    other = ws / "other.py"
    mod.write_text("def hello():\n    return 1\n", encoding="utf-8")
    other.write_text("def world():\n    return 2\n", encoding="utf-8")

    monkeypatch.setenv("CTX_LSP_SERVERS", json.dumps({"python": [[sys.executable, str(FAKE)]]}))
    monkeypatch.setenv("CTX_LSP_SETTLE_S", "0")
    monkeypatch.setenv("CTX_LSP_IDLE_S", "1.0")
    monkeypatch.setenv("CTX_TEST_LSP_LOG", str(tmp_path / "lsp.jsonl"))
    monkeypatch.delenv("CTX_LSP", raising=False)
    monkeypatch.delenv("CTX_LSP_REUSE", raising=False)

    r1 = lsp.semantic_request(ws, "mod.py", "diagnostics", timeout=3.0)
    r2 = lsp.semantic_request(ws, "other.py", "diagnostics", timeout=3.0)
    assert r1["pid"] == r2["pid"]
    other_ver_before = r2["answer"]["version"]

    # Mutate ONLY mod.py on disk without passing changed_paths!
    mod.write_text("BROKEN\n", encoding="utf-8")
    r3 = lsp.semantic_request(ws, "mod.py", "diagnostics", timeout=3.0)
    assert r3["pid"] == r1["pid"]
    assert r3["answer"]["items"] and r3["answer"]["items"][0]["severity"] == 1

    # Untouched other.py kept its warm cached diagnostics (was not re-invalidated).
    snap = lsp.cached_diagnostic_snapshot(ws, "other.py")
    assert snap is not None
    assert snap.version == other_ver_before
