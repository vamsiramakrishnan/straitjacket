from __future__ import annotations

import hashlib
import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from conftest import make_store, make_ws
from ctx import rescue
from ctx.digest.base import StreamView
from ctx.execution import _count_lines


def test_stream_view_text_lines_caches_and_invalidates():
    v = StreamView(
        name="stdout",
        bytes=12,
        lines=2,
        media_type="text/plain",
        text="alpha\nbeta\n",
        parsed_fully=True,
    )
    first = v.text_lines
    second = v.text_lines
    assert first is second
    assert first == ["alpha", "beta"]

    v.text = "gamma\ndelta\nepsilon"
    third = v.text_lines
    assert third is not first
    assert third == ["gamma", "delta", "epsilon"]
    assert v.text_lines is third


def test_put_blob_from_file_with_meta_matches_legacy(tmp_path):
    ws = make_ws(tmp_path)
    store = make_store(ws)
    try:
        payloads = [
            b"",
            b"single line no newline",
            b"line1\nline2\nline3\n",
            (b"abcdef0123456789\n" * 70_600),  # ~1.2 MB (> 1 MiB chunk size)
        ]
        for idx, raw in enumerate(payloads):
            p = tmp_path / f"sample_{idx}.bin"
            p.write_bytes(raw)
            h_meta, size_meta, lines_meta, head_meta = store.put_blob_from_file_with_meta(p)
            h_old, size_old = store.put_blob_from_file(p)
            assert h_meta == h_old == hashlib.sha256(raw).hexdigest()
            assert size_meta == size_old == len(raw)
            assert lines_meta == _count_lines(p)
            assert head_meta == raw[:8192]
    finally:
        store.close()


def test_stub_for_cache_reuses_result_and_respects_keys(monkeypatch):
    with rescue._STUB_CACHE_LOCK:
        rescue._STUB_CACHE.clear()

    calls = 0
    orig_head_line = rescue.head_line

    def counting_head_line(text: str) -> str:
        nonlocal calls
        calls += 1
        return orig_head_line(text)

    monkeypatch.setattr(rescue, "head_line", counting_head_line)

    text = "pytest -q\n2 passed\n" + ("detail\n" * 50)
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()

    s1 = rescue.stub_for(text, sha, "prefixA")
    s2 = rescue.stub_for(text, sha, "prefixA")
    assert s1 == s2
    assert calls == 1

    # Different parameters must produce distinct results without false cache hits.
    s_prefix = rescue.stub_for(text, sha, "prefixB")
    s_blob = rescue.stub_for(text, sha, "prefixA", blob_ref=f"blob:{sha[:12]}")
    s_priv = rescue.stub_for(text, sha, "prefixA", private=True)
    s_note = rescue.stub_for(text, sha, "prefixA", note="superseded_edit:foo.py")
    assert len({s1, s_prefix, s_blob, s_priv, s_note}) == 5

    # _SIZING_SHA must never be cached.
    before = calls
    rescue.stub_for("first sizing sample", rescue._SIZING_SHA, "prefixA")
    rescue.stub_for("first sizing sample", rescue._SIZING_SHA, "prefixA")
    assert calls == before + 2


def test_proxy_records_rescue_ms_only_when_rescue_active(tmp_path):
    from ctx.proxy import _make_server

    reply = json.dumps(
        {
            "id": "msg_l4",
            "model": "claude-sonnet-5",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {
                "input_tokens": 100,
                "output_tokens": 20,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
        }
    ).encode()

    class _Up(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or "0")
            if n:
                self.rfile.read(n)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

    up = ThreadingHTTPServer(("127.0.0.1", 0), _Up)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    try:
        req = json.dumps(
            {
                "model": "claude-sonnet-5",
                "messages": [{"role": "user", "content": "hi"}],
            }
        ).encode()

        def _send_and_read_wire(state_dir: Path, rescue_pct: float) -> dict:
            srv = _make_server(
                0,
                f"http://127.0.0.1:{up.server_address[1]}",
                state_dir,
                "ws-l4",
                rescue_pct=rescue_pct,
            )
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
                conn.request(
                    "POST",
                    "/v1/messages",
                    body=req,
                    headers={"Content-Type": "application/json", "Content-Length": str(len(req))},
                )
                resp = conn.getresponse()
                assert resp.status == 200
                resp.read()
                conn.close()
                wire = state_dir / "wire.jsonl"
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if wire.is_file() and wire.read_text(encoding="utf-8").strip():
                        return json.loads(wire.read_text(encoding="utf-8").splitlines()[-1])
                    time.sleep(0.01)
                raise AssertionError("wire.jsonl record missing")
            finally:
                srv.shutdown()
                srv.server_close()

        rec_plain = _send_and_read_wire(tmp_path / "plain", rescue_pct=0.0)
        assert set(rec_plain["ms"]) == {"connect", "ttfb", "total"}

        rec_rescue = _send_and_read_wire(tmp_path / "rescue", rescue_pct=1.0)
        assert set(rec_rescue["ms"]) == {"connect", "rescue", "ttfb", "total"}
        assert isinstance(rec_rescue["ms"]["rescue"], float)
        assert rec_rescue["ms"]["rescue"] >= 0.0
    finally:
        up.shutdown()
        up.server_close()
