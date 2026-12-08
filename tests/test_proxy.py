"""Acceptance: `ctx proxy` — pass-through-only observer for Anthropic-API traffic.

A fake upstream records the exact bytes it receives; every assertion about
the relay is byte-exact. Observation artifacts (window.json / wire.jsonl)
must carry usage ground truth and never a secret or a body.
"""

import gzip
import http.client
import json
import os
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"

JSON_USAGE = {
    "input_tokens": 1200,
    "output_tokens": 40,
    "cache_creation_input_tokens": 300,
    "cache_read_input_tokens": 8500,
}
JSON_RESPONSE = json.dumps(
    {
        "id": "msg_01",
        "model": "claude-sonnet-5",
        "content": [{"type": "text", "text": "ok"}],
        "usage": JSON_USAGE,
    }
).encode()


def _gz(data: bytes) -> bytes:
    """Deterministic gzip.

    `gzip.compress(data)` stamps the CURRENT TIME into bytes 4–7 of the header,
    so compressing the same payload twice yields different bytes whenever the
    two calls straddle a second boundary. The gzip relay test compressed once
    in the fake upstream and again in its own assertion, which made it a
    time-dependent coin flip — green locally, red in CI at
    `At index 4 diff: b' ' != b'!'`, exactly one second apart.

    `mtime=0` removes the only non-deterministic field, so byte-exactness is
    now a property of the relay rather than of the clock. A repository whose
    thesis is deterministic digests should not ship a test that fails on the
    calendar.
    """
    return gzip.compress(data, mtime=0)


SSE_EVENTS = (
    b'event: message_start\n'
    b'data: {"type":"message_start","message":{"id":"msg_02","model":"claude-sonnet-5",'
    b'"usage":{"input_tokens":1200,"cache_creation_input_tokens":300,'
    b'"cache_read_input_tokens":8500,"output_tokens":2}}}\n\n',
    b'event: content_block_delta\n'
    b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"hello"}}\n\n',
    b'event: message_delta\n'
    b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
    b'"usage":{"output_tokens":40}}\n\n',
)

REQ_BODY = json.dumps(
    {
        "model": "claude-sonnet-5",
        "stream": False,
        "messages": [
            {"role": "user", "content": "hello there"},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "hi"},
                    {"type": "tool_use", "id": "t1", "name": "bash", "input": {}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "X" * 500},
                    {"type": "tool_result", "tool_use_id": "t2", "content": "Y" * 100},
                ],
            },
        ],
    }
).encode()


class _Upstream(BaseHTTPRequestHandler):
    """Fake Anthropic API: records exact request bytes+headers; replies with
    a JSON usage body, or SSE (split across writes) when "stream" is true."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        body = b"teapot"
        self.send_response(418)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        self.server.captured.append(
            {
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": body,
            }
        )
        stream = False
        try:
            stream = bool(json.loads(body).get("stream"))
        except Exception:
            pass
        # Honor the client's negotiation, like the real API: gzip when the
        # forwarded Accept-Encoding offers it. "br" replies with opaque bytes
        # the observer cannot decode (fail-open path).
        enc = self.headers.get("Accept-Encoding") or ""
        if "br" in enc and not stream:
            payload = b"\x00\x01OPAQUE-BROTLI-ISH"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Encoding", "br")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        gz = "gzip" in enc
        if stream:
            payload = b"".join(SSE_EVENTS)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            if gz:
                payload = _gz(payload)
                self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            for i in range(0, len(payload), 40):  # dribble in small pieces
                self.wfile.write(payload[i : i + 40])
                self.wfile.flush()
                time.sleep(0.005)
        else:
            payload = _gz(JSON_RESPONSE) if gz else JSON_RESPONSE
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            if gz:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)


@pytest.fixture()
def upstream():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    srv.captured = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture()
def proxy(upstream, tmp_path):
    from ctx.proxy import _make_server

    state = tmp_path / "proxy-state"
    srv = _make_server(
        0, f"http://127.0.0.1:{upstream.server_address[1]}", state, "ws-test"
    )
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv, state
    srv.shutdown()
    srv.server_close()


def _post(port: int, path: str, body: bytes, extra_headers: dict | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
        "Authorization": "Bearer sk-ant-SECRET-TOKEN",
        "x-api-key": "sk-ant-api-KEY",
    }
    headers.update(extra_headers or {})
    conn.request("POST", path, body=body, headers=headers)
    resp = conn.getresponse()
    data = resp.read()
    status = resp.status
    conn.close()
    return status, data


def _wait_window(state: Path, requests: int, timeout: float = 5.0) -> dict:
    """Observation lands just after the last relayed byte; poll briefly."""
    path = state / "window.json"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            doc = json.loads(path.read_text(encoding="utf-8"))
            if doc.get("requests") == requests:
                return doc
        time.sleep(0.02)
    raise AssertionError(f"window.json did not reach requests={requests}")


def _wait_wire(state: Path, count: int, timeout: float = 5.0) -> list[dict]:
    path = state / "wire.jsonl"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            lines = path.read_text(encoding="utf-8").splitlines()
            if len(lines) >= count:
                return [json.loads(line) for line in lines]
        time.sleep(0.02)
    raise AssertionError(f"wire.jsonl did not reach {count} records")


def test_json_passthrough_byte_exact_and_window(proxy, upstream):
    srv, state = proxy
    port = srv.server_address[1]

    status, data = _post(port, "/v1/messages", REQ_BODY)
    assert status == 200
    assert data == JSON_RESPONSE  # byte-exact response pass-through

    captured = upstream.captured[0]
    assert captured["body"] == REQ_BODY  # byte-exact request pass-through
    assert captured["path"] == "/v1/messages"
    # Auth headers are forwarded to upstream (relay does not strip them) ...
    assert captured["headers"]["authorization"] == "Bearer sk-ant-SECRET-TOKEN"
    assert captured["headers"]["x-api-key"] == "sk-ant-api-KEY"
    # ... and Host is rewritten to the upstream authority.
    assert captured["headers"]["host"] == f"127.0.0.1:{upstream.server_address[1]}"

    window = _wait_window(state, requests=1)
    assert window["model"] == "claude-sonnet-5"
    assert window["last_input_tokens"] == 1200 + 8500 + 300
    assert window["context_limit"] == 1_000_000  # sonnet-5: 1M, no opt-in
    assert window["window_pct"] == 1.0  # 10000 / 1000000
    assert window["window_known"] is True
    assert window["cum_cache_read"] == 8500
    assert window["cum_cache_creation"] == 300
    assert window["cum_output"] == 40
    assert window["workspace_id"] == "ws-test"

    lines = (state / "wire.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["seq"] == 1
    assert rec["path"] == "/v1/messages"
    assert rec["status"] == 200
    assert rec["req_bytes"] == len(REQ_BODY)
    assert rec["messages"] == 3
    assert rec["blocks"] == {"text": 2, "tool_use": 1, "tool_result": 2}
    assert rec["tool_result_top"][0] > rec["tool_result_top"][1]  # sorted desc
    assert rec["usage"] == JSON_USAGE


def test_no_secrets_or_bodies_persisted(proxy):
    srv, state = proxy
    _post(srv.server_address[1], "/v1/messages", REQ_BODY)
    _wait_window(state, requests=1)
    for name in ("wire.jsonl", "window.json"):
        text = (state / name).read_text(encoding="utf-8")
        assert "authorization" not in text.lower()
        assert "x-api-key" not in text.lower()
        assert "sk-ant" not in text
        assert "hello there" not in text  # no request body content
        assert "XXXX" not in text  # no tool_result content


def test_sse_stream_relayed_completely(proxy, upstream):
    srv, state = proxy
    body = json.dumps(
        {
            "model": "claude-sonnet-5",
            "stream": True,
            "messages": [{"role": "user", "content": "go"}],
        }
    ).encode()
    status, data = _post(
        srv.server_address[1],
        "/v1/messages",
        body,
        {"anthropic-beta": "context-1m-2025-08-07"},
    )
    assert status == 200
    assert data == b"".join(SSE_EVENTS)  # every event byte reached the client
    assert upstream.captured[0]["body"] == body

    window = _wait_window(state, requests=1)
    assert window["last_input_tokens"] == 1200 + 8500 + 300
    assert window["context_limit"] == 1000000  # 1m beta header seen
    assert window["window_pct"] == 1.0
    assert window["cum_output"] == 40  # message_delta wins over message_start

    rec = json.loads((state / "wire.jsonl").read_text(encoding="utf-8"))
    assert rec["usage"] == JSON_USAGE


def test_corrupt_request_body_still_relays(proxy, upstream):
    srv, state = proxy
    corrupt = b'{"broken json'
    status, data = _post(srv.server_address[1], "/v1/messages", corrupt)
    assert status == 200
    assert data == JSON_RESPONSE  # observation failure never breaks the relay
    assert upstream.captured[0]["body"] == corrupt
    rec = _wait_wire(state, 1)[0]
    assert rec["messages"] == 0
    assert rec["req_bytes"] == len(corrupt)
    assert rec["usage"] == JSON_USAGE  # response usage still observed


def test_non_messages_path_passthrough_and_status(proxy):
    srv, state = proxy
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
    conn.request("GET", "/health")
    resp = conn.getresponse()
    assert resp.status == 418  # arbitrary status preserved
    assert resp.read() == b"teapot"
    conn.close()
    rec = _wait_wire(state, 1)[0]
    ms = rec.pop("ms")
    assert set(ms) == {"connect", "ttfb", "total"}
    assert ms["total"] >= 0
    assert rec == {
        "seq": 1,
        "path": "/health",
        "prefix": {},
        "status": 418,
        "req_bytes": 0,
        "messages": 0,
        "model": "",
        "blocks": {},
        "tools": {},
        "tool_result_top": [],
        "usage": {},
        "reused_conn": False,
    }


def test_chunked_request_body_forwarded(proxy, upstream):
    srv, _ = proxy
    payload = json.dumps({"model": "claude-sonnet-5", "messages": []}).encode()
    sock = socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=10)
    sock.sendall(
        b"POST /v1/messages HTTP/1.1\r\nHost: 127.0.0.1\r\n"
        b"Content-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n"
    )
    for i in range(0, len(payload), 10):
        chunk = payload[i : i + 10]
        sock.sendall(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
    sock.sendall(b"0\r\n\r\n")
    raw = b""
    while True:
        piece = sock.recv(65536)
        if not piece:
            break
        raw += piece
    sock.close()
    assert raw.split(b"\r\n", 1)[0].endswith(b"200 OK")
    assert raw.endswith(JSON_RESPONSE)
    assert upstream.captured[0]["body"] == payload  # de-chunked, byte-identical


def test_gzip_json_relayed_compressed_and_observed(proxy, upstream):
    """Compression negotiation passes through; the relay carries the gzip
    bytes untouched while the observer decodes its own copy for usage."""
    srv, state = proxy
    status, data = _post(
        srv.server_address[1], "/v1/messages", REQ_BODY, {"Accept-Encoding": "gzip"}
    )
    assert status == 200
    assert data == _gz(JSON_RESPONSE)  # compressed bytes, byte-exact
    # The client's Accept-Encoding reached the upstream unmodified.
    assert upstream.captured[0]["headers"]["accept-encoding"] == "gzip"
    window = _wait_window(state, requests=1)
    assert window["last_input_tokens"] == 1200 + 8500 + 300  # decoded observation
    assert _wait_wire(state, 1)[0]["usage"] == JSON_USAGE


def test_gzip_sse_relayed_and_observed(proxy, upstream):
    srv, state = proxy
    body = json.dumps(
        {"model": "claude-sonnet-5", "stream": True,
         "messages": [{"role": "user", "content": "go"}]}
    ).encode()
    status, data = _post(
        srv.server_address[1], "/v1/messages", body, {"Accept-Encoding": "gzip"}
    )
    assert status == 200
    assert gzip.decompress(data) == b"".join(SSE_EVENTS)  # stream intact
    window = _wait_window(state, requests=1)
    assert window["cum_output"] == 40  # usage scanned through incremental gunzip


def test_unknown_encoding_fails_open(proxy, upstream):
    """An encoding the observer cannot decode (br/zstd) must not affect the
    relay: bytes pass through byte-exact, usage is simply absent."""
    srv, state = proxy
    status, data = _post(
        srv.server_address[1], "/v1/messages", REQ_BODY, {"Accept-Encoding": "br"}
    )
    assert status == 200
    assert data == b"\x00\x01OPAQUE-BROTLI-ISH"
    rec = _wait_wire(state, 1)[0]
    assert rec["usage"] == {}  # observation degraded, relay unharmed
    assert rec["req_bytes"] == len(REQ_BODY)  # request-side facts still land


class _CutUpstream(BaseHTTPRequestHandler):
    """Streams message_start, then drops the connection partway through the
    response: mid-chunk under chunked framing, or short of its
    Content-Length."""

    protocol_version = "HTTP/1.1"
    framing = "chunked"

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        start, rest = SSE_EVENTS[0], SSE_EVENTS[1] + SSE_EVENTS[2]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        if self.framing == "chunked":
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(f"{len(start):x}\r\n".encode() + start + b"\r\n")
            self.wfile.write(f"{len(rest):x}\r\n".encode() + rest[: len(rest) // 2])
        else:
            self.send_header("Content-Length", str(len(start) + len(rest)))
            self.end_headers()
            self.wfile.write(start + rest[: len(rest) // 2])
        self.wfile.flush()
        time.sleep(0.05)
        self.connection.shutdown(socket.SHUT_RDWR)
        self.close_connection = True


@pytest.mark.parametrize("framing", ["chunked", "length"])
def test_an_upstream_cut_short_is_recorded_and_fails_the_client(tmp_path, capfd, framing):
    """Upstream drops the stream partway: the relay neither raises (no
    traceback in the terminal ``ctx wrap`` shares) nor ends the client's
    response as if it were whole; the usage relayed before the cut is
    recorded."""
    from ctx.proxy import _make_server

    handler = type("_Cut", (_CutUpstream,), {"framing": framing})
    up = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    state = tmp_path / "proxy-state"
    srv = _make_server(0, f"http://127.0.0.1:{up.server_address[1]}", state, "ws-test")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        body = json.dumps({"model": "claude-sonnet-5", "stream": True,
                           "messages": [{"role": "user", "content": "go"}]}).encode()
        with pytest.raises((OSError, http.client.HTTPException)):
            _post(srv.server_address[1], "/v1/messages", body)
        rec = _wait_wire(state, 1)[0]
        assert rec["status"] == 200
        assert rec["usage"] == dict(JSON_USAGE, output_tokens=2)  # message_start's
        assert _wait_window(state, requests=1)["last_input_tokens"] == 1200 + 8500 + 300
    finally:
        srv.shutdown()
        srv.server_close()
        up.shutdown()
        up.server_close()
    assert "Traceback" not in capfd.readouterr().err


#: A long stream: message_start, 200 padded pings, message_delta.
_LONG_SSE = SSE_EVENTS[0] + b"".join(
    b'event: ping\ndata: {"type":"ping","pad":"%b"}\n\n' % (b"x" * 4000) for _ in range(200)
) + SSE_EVENTS[2]


class _LongUpstream(BaseHTTPRequestHandler):
    """Sends _LONG_SSE chunked, then its last chunk (whole) or a hang-up in
    its place (cut)."""

    protocol_version = "HTTP/1.1"
    whole = True

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for i in range(0, len(_LONG_SSE), 16384):
            part = _LONG_SSE[i : i + 16384]
            self.wfile.write(b"%x\r\n%b\r\n" % (len(part), part))
        if self.whole:
            self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()
        if not self.whole:
            self.connection.shutdown(socket.SHUT_RDWR)
        self.close_connection = True


def _raw_exchange(port: int, body: bytes, version: str, delay: float) -> tuple[bytes, str]:
    """POST ``body`` over a raw socket, wait ``delay`` seconds before reading
    the answer, then read until the proxy closes: (bytes, "eof" or "reset")."""
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    try:
        s.sendall(
            f"POST /v1/messages {version}\r\nHost: 127.0.0.1:{port}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n\r\n".encode() + body
        )
        time.sleep(delay)
        data = bytearray()
        try:
            while chunk := s.recv(65536):
                data += chunk
        except ConnectionResetError:
            return bytes(data), "reset"
        return bytes(data), "eof"
    finally:
        s.close()


def _dechunk(raw: bytes) -> tuple[bytes, bool]:
    """The body of a chunked message, and whether its last chunk came."""
    out, pos = bytearray(), 0
    while True:
        eol = raw.find(b"\r\n", pos)
        if eol < 0:
            return bytes(out), False
        size = int(raw[pos:eol].split(b";")[0], 16)
        if size == 0:
            return bytes(out), raw[eol : eol + 4] == b"\r\n\r\n"
        if len(raw) < eol + 2 + size + 2:
            return bytes(out + raw[eol + 2 : eol + 2 + size]), False
        out += raw[eol + 2 : eol + 2 + size]
        pos = eol + 2 + size + 2


@pytest.mark.parametrize(
    ("version", "whole"), [("HTTP/1.1", True), ("HTTP/1.1", False), ("HTTP/1.0", True), ("HTTP/1.0", False)]
)
def test_a_stream_without_a_length_is_relayed_chunked_and_a_cut_one_loses_no_byte(tmp_path, version, whole):
    """A body upstream did not frame by length goes on chunked to an HTTP/1.1
    client, its last chunk only if upstream's body ended whole: a cut one
    fails the client as a direct connection would (undici and Bun read a
    reset as the end of a close-delimited body), and a client that reads
    late still gets every byte relayed before the cut. An HTTP/1.0 client
    gets the body close-delimited, and a reset at a cut."""
    from ctx.proxy import _make_server

    up = ThreadingHTTPServer(("127.0.0.1", 0), type("_Long", (_LongUpstream,), {"whole": whole}))
    threading.Thread(target=up.serve_forever, daemon=True).start()
    state = tmp_path / "proxy-state"
    srv = _make_server(0, f"http://127.0.0.1:{up.server_address[1]}", state, "ws-test")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        body = json.dumps({"model": "claude-sonnet-5", "stream": True,
                           "messages": [{"role": "user", "content": "go"}]}).encode()
        delay = 1.0 if version == "HTTP/1.1" else 0.0
        raw, how = _raw_exchange(srv.server_address[1], body, version, delay)
        if version == "HTTP/1.0" and not whole:
            assert how == "reset"
            return
        head, _, rest = raw.partition(b"\r\n\r\n")
        headers = head.lower().split(b"\r\n")
        assert how == "eof" and headers[0].endswith(b" 200 ok")
        if version == "HTTP/1.1":
            assert b"transfer-encoding: chunked" in headers
            assert not any(h.startswith(b"content-length:") for h in headers)
            assert _dechunk(rest) == (_LONG_SSE, whole)
        else:
            assert b"transfer-encoding: chunked" not in headers and rest == _LONG_SSE
        rec = _wait_wire(state, 1)[0]
        assert rec["usage"]["input_tokens"] == 1200
    finally:
        srv.shutdown()
        srv.server_close()
        up.shutdown()
        up.server_close()


def _listener() -> socket.socket:
    """A listening socket for a raw upstream whose accept loop runs in a
    thread. The loop wakes every 0.2 s: a thread blocked in accept() keeps a
    closed socket listening (on Linux close() does not wake it) until one more
    connection comes, which the upstream then answers, a later test's, for as
    long as that connection stays open; awake, it finds the socket closed and
    ends."""
    ls = socket.socket()
    ls.bind(("127.0.0.1", 0))
    ls.listen()
    ls.settimeout(0.2)
    return ls


def test_interim_responses_are_skipped_and_the_connection_stays_in_step(tmp_path):
    """Upstream answers the first request with 103 Early Hints before its 200
    (a 1xx other than 100, which http.client returns as the response). The
    relay answers with the 200 and pools the connection with nothing left
    unread, so each later request gets its own answer."""
    from ctx.proxy import _make_server

    ls = _listener()

    def serve(c: socket.socket) -> None:
        f = c.makefile("rb")
        first = True
        while f.readline():
            headers = {}
            while (line := f.readline()) not in (b"\r\n", b""):
                k, _, v = line.decode().partition(":")
                headers[k.strip().lower()] = v.strip()
            tag = json.loads(f.read(int(headers.get("content-length", 0))))["messages"][0]["content"]
            out = json.dumps({"answer_for": tag, "usage": JSON_USAGE}).encode()
            if first:
                c.sendall(b"HTTP/1.1 103 Early Hints\r\nLink: </x>; rel=preload\r\n\r\n")
                first = False
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                      b"Content-Length: %d\r\n\r\n%b" % (len(out), out))
        c.close()

    def accept() -> None:
        while True:
            try:
                c, _ = ls.accept()
            except TimeoutError:
                continue  # see _listener
            except OSError:
                return
            threading.Thread(target=serve, args=(c,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    state = tmp_path / "proxy-state"
    srv = _make_server(0, f"http://127.0.0.1:{ls.getsockname()[1]}", state, "ws-test")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        for tag in ("request-A", "request-B", "request-C"):
            body = json.dumps({"model": "claude-sonnet-5", "messages": [{"role": "user", "content": tag}]}).encode()
            status, data = _post(srv.server_address[1], "/v1/messages", body)
            assert (status, json.loads(data)["answer_for"]) == (200, tag)
            time.sleep(0.05)  # pooled before the next one asks for a connection
        assert [r["status"] for r in _wait_wire(state, 3)] == [200, 200, 200]
    finally:
        srv.shutdown()
        srv.server_close()
        ls.close()


def _scripted_upstream(
    answers: list, tls: ssl.SSLContext | None = None
) -> tuple[socket.socket, list[int]]:
    """A raw-socket upstream that answers each request, on any connection,
    with the next of ``answers`` (bytes, or a list of parts sent 0.1 s
    apart), and records the number of the connection each request came on.
    With ``tls``, each connection is served over TLS with that context."""
    ls = _listener()
    seen: list[int] = []
    left = iter(answers)

    def serve(c: socket.socket, k: int) -> None:
        try:
            if tls is not None:
                c = tls.wrap_socket(c, server_side=True)
            f = c.makefile("rb")
            while f.readline():
                headers = {}
                while (line := f.readline()) not in (b"\r\n", b""):
                    name, _, value = line.decode().partition(":")
                    headers[name.strip().lower()] = value.strip()
                f.read(int(headers.get("content-length", 0)))
                seen.append(k)
                parts = next(left, None)
                if parts is None:
                    break
                for i, part in enumerate(parts if isinstance(parts, list) else [parts]):
                    if i:
                        time.sleep(0.1)
                    c.sendall(part)
        except OSError:
            pass  # the relay closed a connection with bytes it had not read: a reset
        finally:
            c.close()

    def accept() -> None:
        k = 0
        while True:
            try:
                c, _ = ls.accept()
            except TimeoutError:
                continue  # see _listener
            except OSError:
                return
            k += 1
            threading.Thread(target=serve, args=(c, k), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    return ls, seen


def _proxy_to(tmp_path: Path, ls: socket.socket):
    from ctx.proxy import _make_server

    state = tmp_path / "proxy-state"
    srv = _make_server(0, f"http://127.0.0.1:{ls.getsockname()[1]}", state, "ws-test")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, state


_GO = json.dumps({"model": "claude-sonnet-5", "messages": [{"role": "user", "content": "go"}]}).encode()


@pytest.mark.parametrize("version", ["HTTP/1.1", "HTTP/1.0"])
def test_a_content_length_beside_chunked_framing_is_not_relayed(tmp_path, version):
    """Upstream sends Transfer-Encoding: chunked and a Content-Length too
    (RFC 9112 says the length is ignored then, and an intermediary removes
    it): the client gets the whole body, chunked or close-delimited, with no
    Content-Length that would end it early."""
    ls, _ = _scripted_upstream([
        (
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n"
            b"Content-Length: 5\r\n\r\nb\r\nhello world\r\n0\r\n\r\n"
        )
    ])
    srv, _ = _proxy_to(tmp_path, ls)
    try:
        raw, how = _raw_exchange(srv.server_address[1], _GO, version, 0.0)
        head, _, rest = raw.partition(b"\r\n\r\n")
        headers = head.lower().split(b"\r\n")
        assert how == "eof" and headers[0].endswith(b" 200 ok")
        assert not any(h.startswith(b"content-length:") for h in headers)
        if version == "HTTP/1.1":
            assert _dechunk(rest) == (b"hello world", True)
        else:
            assert rest == b"hello world"
    finally:
        srv.shutdown()
        srv.server_close()
        ls.close()


@pytest.mark.parametrize(("interim", "status"), [(32, 200), (33, 502)])
def test_up_to_32_interim_responses_are_skipped(tmp_path, interim, status):
    ok = b'{"usage": {"input_tokens": 1, "output_tokens": 1}}'
    ls, _ = _scripted_upstream([
        b"HTTP/1.1 103 Early Hints\r\n\r\n" * interim
        + b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%b" % (len(ok), ok)
    ])
    srv, _ = _proxy_to(tmp_path, ls)
    try:
        assert _post(srv.server_address[1], "/v1/messages", _GO)[0] == status
    finally:
        srv.shutdown()
        srv.server_close()
        ls.close()


@pytest.mark.parametrize("stray", [False, True])
@pytest.mark.parametrize("status", [b"204 No Content", b"304 Not Modified"])
def test_a_response_with_no_body_ends_at_once_though_its_headers_say_chunked(tmp_path, status, stray):
    """A 204 or 304 has no body, whatever its headers say. One whose headers
    say Transfer-Encoding: chunked is answered and recorded at once, not when
    the upstream read times out waiting for a chunk, and its connection is
    not pooled: a stray last chunk sent after it is never read as the next
    request's answer."""
    ok = b'{"usage": {"input_tokens": 1, "output_tokens": 1}}'
    head = b"HTTP/1.1 " + status + b"\r\nTransfer-Encoding: chunked\r\n\r\n"
    ls, seen = _scripted_upstream([
        [head, b"0\r\n\r\n"] if stray else head,
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%b" % (len(ok), ok),
    ])
    srv, state = _proxy_to(tmp_path, ls)
    try:
        start = time.monotonic()
        raw, how = _raw_exchange(srv.server_address[1], _GO, "HTTP/1.1", 0.0)
        assert raw.split(b"\r\n")[0].endswith(status) and how == "eof"
        assert time.monotonic() - start < 5
        assert _wait_wire(state, 1)[0]["status"] == int(status[:3])
        time.sleep(0.3)  # the stray last chunk has come
        assert _post(srv.server_address[1], "/v1/messages", _GO) == (200, ok)
        assert seen == [1, 2]  # the next request went on a new connection
    finally:
        srv.shutdown()
        srv.server_close()
        ls.close()


@pytest.mark.parametrize(
    "method, head",
    [
        ("HEAD", b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\n"),
        ("POST", b"HTTP/1.1 204 No Content\r\nContent-Length: 5\r\n\r\n"),
        ("GET", b'HTTP/1.1 304 Not Modified\r\nETag: "x"\r\nContent-Length: 5\r\n\r\n'),
        ("POST", b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"),
    ],
    ids=["head", "204", "304", "length-0"],
)
def test_a_pooled_connection_with_bytes_to_read_is_not_reused(tmp_path, method, head):
    """Bytes the upstream sends past the end of an answer with nothing to
    read (a body after a HEAD, 204 or 304, or past a Content-Length of 0,
    which RFC 9112 section 6.3 forbids) would be read as the next request's
    answer, and that request sent again on a new connection: the upstream
    would get it twice. A pooled connection with anything to read is closed,
    and the next request goes on a new one, once."""
    ok = b'{"usage": {"input_tokens": 1, "output_tokens": 1}}'
    ls, seen = _scripted_upstream([
        [head, b"hello"],
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%b" % (len(ok), ok),
    ])
    srv, state = _proxy_to(tmp_path, ls)
    try:
        port = srv.server_address[1]
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request(method, "/v1/other", body=b"{}" if method == "POST" else None)
        r = c.getresponse()
        assert r.read() == b"" and r.status == int(head.split()[1])
        c.close()
        _wait_wire(state, 1)
        time.sleep(0.3)  # the stray bytes have come
        assert _post(port, "/v1/messages", _GO) == (200, ok)
        assert seen == [1, 2]  # once, on a new connection
    finally:
        srv.shutdown()
        srv.server_close()
        ls.close()


def _tls_pair(tmp_path: Path) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """A server context with a new self-signed certificate for 127.0.0.1,
    and a client context that trusts it."""
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("no openssl on PATH to make a certificate for a TLS upstream")
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-keyout", str(key), "-out", str(cert), "-subj", "/CN=127.0.0.1",
         "-addext", "subjectAltName=IP:127.0.0.1"],
        check=True, capture_output=True,
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert, key)
    return server, ssl.create_default_context(cafile=str(cert))


def test_a_pooled_tls_connection_with_bytes_decrypted_but_not_read_is_not_reused(tmp_path):
    """Bytes past the end of an answer that came in the same TLS record as
    its headers are decrypted with them and wait in the TLS connection, not
    in the socket: the socket has nothing to read. They would be read as the
    next request's answer, and that request sent again on a new connection.
    A pooled TLS connection with such bytes is closed, and the next request
    goes on a new one, once."""
    from ctx.proxy import _make_server

    server_tls, client_tls = _tls_pair(tmp_path)
    ok = b'{"usage": {"input_tokens": 1, "output_tokens": 1}}'
    # One write, one TLS record (at most 16 KiB), longer than the 8 KiB
    # http.client reads at once.
    stray = b"x" * 16000
    ls, seen = _scripted_upstream(
        [
            b"HTTP/1.1 204 No Content\r\nContent-Length: %d\r\n\r\n%b" % (len(stray), stray),
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%b" % (len(ok), ok),
        ],
        tls=server_tls,
    )
    state = tmp_path / "proxy-state"
    srv = _make_server(0, f"https://127.0.0.1:{ls.getsockname()[1]}", state, "ws-test")
    srv.ctx_ssl = client_tls
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_address[1]
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("POST", "/v1/other", body=b"{}")
        r = c.getresponse()
        assert r.read() == b"" and r.status == 204
        c.close()
        _wait_wire(state, 1)
        assert _post(port, "/v1/messages", _GO) == (200, ok)
        assert seen == [1, 2]  # once, on a new connection
    finally:
        srv.shutdown()
        srv.server_close()
        ls.close()


class _Upstream11(_Upstream):
    protocol_version = "HTTP/1.1"  # keep-alive capable → poolable by the relay


@pytest.fixture()
def upstream11():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream11)
    srv.captured = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture()
def proxy11(upstream11, tmp_path):
    from ctx.proxy import _make_server

    state = tmp_path / "proxy-state"
    srv = _make_server(
        0, f"http://127.0.0.1:{upstream11.server_address[1]}", state, "ws-test"
    )
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv, state
    srv.shutdown()
    srv.server_close()


def test_upstream_connection_pooled_and_timed(proxy11):
    srv, state = proxy11
    port = srv.server_address[1]
    _post(port, "/v1/messages", REQ_BODY)
    recs = _wait_wire(state, 1)
    assert recs[0]["reused_conn"] is False
    assert recs[0]["ms"]["connect"] >= 0  # fresh connection paid the handshake

    _post(port, "/v1/messages", REQ_BODY)
    recs = _wait_wire(state, 2)
    by_seq = {r["seq"]: r for r in recs}
    assert by_seq[2]["reused_conn"] is True  # second exchange rode the pool
    assert by_seq[2]["ms"]["connect"] == 0
    assert by_seq[2]["ms"]["total"] >= by_seq[2]["ms"]["ttfb"]


@pytest.mark.parametrize("model,beta,limit,known", [
    # 1M with no opt-in: the marker and the beta header change nothing
    ("claude-sonnet-5", False, 1_000_000, True),
    ("claude-sonnet-5[1m]", False, 1_000_000, True),
    ("claude-sonnet-5", True, 1_000_000, True),
    ("claude-sonnet-5-20261101", False, 1_000_000, True),
    ("anthropic/claude-sonnet-5", False, 1_000_000, True),
    ("claude-sonnet-5-5", False, 1_000_000, True),
    ("claude-sonnet-5-5[1m]", False, 1_000_000, True),
    ("claude-sonnet-4-6", False, 1_000_000, True),
    ("claude-sonnet-4-6", True, 1_000_000, True),
    ("claude-haiku-5-5", False, 1_000_000, True),
    ("claude-opus-5-5", False, 1_000_000, True),
    ("claude-opus-5-5-20261101", False, 1_000_000, True),
    ("claude-opus-4-8", False, 1_000_000, True),
    ("claude-opus-4-6", False, 1_000_000, True),
    ("claude-opus-4-6", True, 1_000_000, True),
    ("claude-opus-4-6-20260101", False, 1_000_000, True),
    ("anthropic/claude-opus-4-6[1m]", False, 1_000_000, True),
    ("claude-fable-5-2", False, 1_000_000, True),
    # 200K models, no 1M opt-in for any of them
    ("claude-haiku-4-5", False, 200_000, True),
    ("claude-haiku-4-5", True, 200_000, True),
    ("claude-opus-4-5", False, 200_000, True),
    ("claude-opus-4-5-20251101", True, 200_000, True),
    ("claude-opus-4-1", False, 200_000, True),
    ("claude-opus-4-1-20250805", False, 200_000, True),
    ("claude-opus-4", False, 200_000, True),
    ("claude-opus-4-20250514", False, 200_000, True),
    ("claude-sonnet-4-5", False, 200_000, True),
    ("claude-sonnet-4-5-20250929", True, 200_000, True),
    ("claude-sonnet-4", False, 200_000, True),
    ("claude-sonnet-4-20250514", False, 200_000, True),
    ("mystery-model", False, 200_000, False),
    ("mystery-model", True, 200_000, False),
    ("", False, 200_000, False),
])
def test_context_window_table(model, beta, limit, known):
    from ctx.proxy import _context_limit, _context_window

    assert _context_window(model, beta) == (limit, known)
    assert _context_limit(model, beta) == limit  # thin wrapper, signature unchanged



def test_binds_loopback_only(proxy):
    srv, _ = proxy
    assert srv.server_address[0] == "127.0.0.1"


# ------------------------------------------------------- wrap integration
def test_wrap_claude_proxy_integration(tmp_path, monkeypatch, upstream):
    from ctx.wrap import wrap_claude

    ws = tmp_path / "proj"
    ws.mkdir()
    out_file = tmp_path / "resp.bin"
    base_url_file = tmp_path / "base_url.txt"

    fetch_py = tmp_path / "fetch.py"
    fetch_py.write_text(
        "import json, os, time, urllib.request\n"
        "body = json.dumps({'model': 'claude-sonnet-5', 'stream': False,\n"
        "                   'messages': [{'role': 'user', 'content': 'hi'}]}).encode()\n"
        "req = urllib.request.Request(os.environ['ANTHROPIC_BASE_URL'] + '/v1/messages',\n"
        "    data=body, headers={'Content-Type': 'application/json',\n"
        "                        'Authorization': 'Bearer sk-wrap-secret'})\n"
        f"open({str(out_file)!r}, 'wb').write(urllib.request.urlopen(req, timeout=10).read())\n"
        f"open({str(base_url_file)!r}, 'w').write(os.environ['ANTHROPIC_BASE_URL'])\n"
        "time.sleep(0.3)\n",  # let the proxy's observation record land
        encoding="utf-8",
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "claude"
    script.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--help" ]; then echo "usage: claude [--settings <file>]"; exit 0; fi\n'
        f"exec {sys.executable} {fetch_py}\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    upstream_url = f"http://127.0.0.1:{upstream.server_address[1]}"
    monkeypatch.setenv("ANTHROPIC_BASE_URL", upstream_url)
    monkeypatch.setenv("PYTHONPATH", str(SRC))  # so `python -m ctx proxy` imports

    rc = wrap_claude(ws, [], ctx_exe=f"{sys.executable} -m ctx", use_proxy=True)
    assert rc == 0

    # The fake claude reached the fake upstream *through* the proxy.
    assert out_file.read_bytes() == JSON_RESPONSE
    base_url = base_url_file.read_text(encoding="utf-8").strip()
    assert base_url.startswith("http://127.0.0.1:")
    assert base_url != upstream_url  # child env pointed at the proxy ...
    assert os.environ["ANTHROPIC_BASE_URL"] == upstream_url  # ... parent untouched
    assert upstream.captured[0]["headers"]["authorization"] == "Bearer sk-wrap-secret"

    window = ws / ".ctx-session-reads" / "proxy" / "window.json"
    assert window.is_file()
    doc = json.loads(window.read_text(encoding="utf-8"))
    assert doc["requests"] == 1
    assert doc["last_input_tokens"] == 1200 + 8500 + 300

    # The proxy subprocess is gone: its port must refuse connections.
    port = int(base_url.rsplit(":", 1)[1])
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                time.sleep(0.05)
        except OSError:
            break
    else:
        raise AssertionError("proxy still accepting connections after wrap exit")


# ------------------------------------------------------------ prefix audit
def test_observe_request_records_prefix_shape():
    from ctx.proxy import _observe_request

    body = json.dumps({
        "model": "claude-haiku-4-5",
        "system": [{"type": "text", "text": "x" * 1000}, {"type": "text", "text": "y" * 500}],
        "tools": [
            {"name": "Bash", "description": "d" * 100, "input_schema": {}},
            {"name": "ToolSearch", "description": "deferred loader", "input_schema": {}},
        ],
        "messages": [{"role": "user", "content": "hi"}],
    }).encode()
    pf = _observe_request("/v1/messages", body)["prefix"]
    assert pf["system_bytes"] == 1500 and pf["tools"] == 2 and pf["deferral"] is True
    assert pf["tools_bytes"] > 100


def test_observe_request_prefix_without_deferral_marker():
    from ctx.proxy import _observe_request

    body = json.dumps({
        "model": "m", "system": "s" * 10,
        "tools": [{"name": f"T{i}", "input_schema": {}} for i in range(30)],
        "messages": [{"role": "user", "content": "hi"}],
    }).encode()
    pf = _observe_request("/v1/messages", body)["prefix"]
    assert pf == {"system_bytes": 10, "tools": 30, "tools_bytes": pf["tools_bytes"], "deferral": False}
    # A `defer_loading` flag on any tool is the host-neutral marker.
    body2 = json.dumps({"model": "m", "tools": [{"name": "A", "defer_loading": True}], "messages": []}).encode()
    assert _observe_request("/v1/messages", body2)["prefix"]["deferral"] is True
    # Non-/messages traffic carries no prefix.
    assert _observe_request("/v1/other", body)["prefix"] == {}


@pytest.mark.parametrize("model,limit,known", [
    ("claude-opus-5-5", 1_000_000, True),   # 1M window: a small pct, not an inflated 200k one
    ("mystery-model", 200_000, False),      # assumed 200k base, flagged as such
])
def test_window_json_records_whether_the_window_is_known(tmp_path, model, limit, known):
    from ctx.proxy import _Observer

    obs = _Observer(tmp_path, "ws-test")
    usage = {"input_tokens": 1_000, "cache_read_input_tokens": 99_000,
             "cache_creation_input_tokens": 0, "output_tokens": 10}
    obs.record(path="/v1/messages", status=200, req_obs={"model": model},
               usage=usage, beta_1m_header=False)
    doc = json.loads((tmp_path / "window.json").read_text(encoding="utf-8"))
    assert doc["context_limit"] == limit
    assert doc["window_known"] is known
    assert doc["window_pct"] == round(100 * 100_000 / limit, 1)
    assert obs.last_window_pct == doc["window_pct"]


def _start_counting_proxy(tmp_path):
    import http.server
    import threading
    from ctx import proxy as proxy_mod

    hits: list[str] = []

    class _Upstream(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(f"GET {self.path}")
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            if length:
                self.rfile.read(length)
            hits.append(f"POST {self.path}")
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    up_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    up_thread = threading.Thread(target=up_srv.serve_forever, daemon=True)
    up_thread.start()
    state_dir = tmp_path / "proxy-loopback-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    proxy_srv = proxy_mod._make_server(
        0,
        f"http://127.0.0.1:{up_srv.server_address[1]}",
        state_dir,
    )
    proxy_thread = threading.Thread(target=proxy_srv.serve_forever, daemon=True)
    proxy_thread.start()
    return up_srv, up_thread, proxy_srv, proxy_thread, hits, state_dir


def _send_raw_http(port: int, raw: bytes) -> tuple[bytes, dict[str, str], bytes]:
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        sock.sendall(raw)
        chunks: list[bytes] = []
        while True:
            piece = sock.recv(65536)
            if not piece:
                break
            chunks.append(piece)
    finally:
        sock.close()
    data = b"".join(chunks)
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status_line = lines[0]
    headers: dict[str, str] = {}
    for line in lines[1:]:
        k, _, v = line.decode("latin-1").partition(":")
        headers[k.strip().lower()] = v.strip()
    return status_line, headers, body


@pytest.mark.parametrize(
    "host_fmt",
    [
        "127.0.0.1",
        "127.0.0.1:{port}",
        "localhost",
        "LocalHost:{port}",
        "[::1]",
        "[::1]:{port}",
    ],
)
def test_proxy_allows_loopback_hosts_without_origin(tmp_path, host_fmt: str) -> None:
    up_srv, up_t, p_srv, p_t, hits, _ = _start_counting_proxy(tmp_path)
    try:
        port = p_srv.server_address[1]
        host = host_fmt.format(port=port)
        raw = (
            f"GET /v1/models HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        status_line, _, body = _send_raw_http(port, raw)
        assert status_line.endswith(b"200 OK"), status_line
        assert json.loads(body) == {"ok": True}
        assert len(hits) == 1
    finally:
        p_srv.shutdown()
        p_srv.server_close()
        p_t.join(timeout=2)
        up_srv.shutdown()
        up_srv.server_close()
        up_t.join(timeout=2)


def test_proxy_allows_missing_host_http10_and_binds_loopback(tmp_path) -> None:
    up_srv, up_t, p_srv, p_t, hits, _ = _start_counting_proxy(tmp_path)
    try:
        bind_host, port = p_srv.server_address
        assert bind_host == "127.0.0.1"
        raw = b"GET /v1/models HTTP/1.0\r\nConnection: close\r\n\r\n"
        status_line, _, body = _send_raw_http(port, raw)
        assert status_line.endswith(b"200 OK"), status_line
        assert json.loads(body) == {"ok": True}
        assert len(hits) == 1
    finally:
        p_srv.shutdown()
        p_srv.server_close()
        p_t.join(timeout=2)
        up_srv.shutdown()
        up_srv.server_close()
        up_t.join(timeout=2)


@pytest.mark.parametrize(
    "header_block",
    [
        "Host: \r\n",
        "Host: evil.example\r\n",
        "Host: evil.example:8080\r\n",
        "Host: localhost.evil.example\r\n",
        "Host: 127.0.0.2\r\n",
        "Host: 169.254.169.254\r\n",
        "Host: 127.0.0.1@evil.example\r\n",
        "Host: ::1\r\n",
        "Host: 127.0.0.1:\r\n",
        "Host: 127.0.0.1:0\r\n",
        "Host: 127.0.0.1:65536\r\n",
        "Host: 127.0.0.1:abc\r\n",
        "Host: [::1]:0\r\n",
        "Host: [::1]:65536\r\n",
        "Host: [::1]extra\r\n",
        "Host: 127.0.0.1\r\nHost: evil.example\r\n",
    ],
)
def test_proxy_rejects_duplicate_or_non_loopback_host(
    tmp_path, header_block: str
) -> None:
    up_srv, up_t, p_srv, p_t, hits, state_dir = _start_counting_proxy(tmp_path)
    try:
        port = p_srv.server_address[1]
        raw = f"GET /v1/models HTTP/1.1\r\n{header_block}\r\n".encode("ascii")
        status_line, headers, body = _send_raw_http(port, raw)
        assert b"403 Forbidden" in status_line, status_line
        assert headers.get("connection", "").lower() == "close"
        parsed = json.loads(body)
        assert parsed == {"error": "ctx proxy: non-loopback Host header"}
        assert "evil" not in body.decode("utf-8")
        assert hits == []
        assert not (state_dir / "wire.jsonl").exists()
        assert not (state_dir / "window.json").exists()
        assert not (state_dir / "rescue.json").exists()
    finally:
        p_srv.shutdown()
        p_srv.server_close()
        p_t.join(timeout=2)
        up_srv.shutdown()
        up_srv.server_close()
        up_t.join(timeout=2)


@pytest.mark.parametrize(
    "origin_header",
    [
        "Origin: https://evil.example\r\n",
        "Origin: http://localhost:3000\r\n",
        "Origin: http://127.0.0.1\r\n",
        "Origin: null\r\n",
        "Origin: \r\n",
    ],
)
def test_proxy_rejects_any_origin_header(tmp_path, origin_header: str) -> None:
    up_srv, up_t, p_srv, p_t, hits, state_dir = _start_counting_proxy(tmp_path)
    try:
        port = p_srv.server_address[1]
        raw = (
            f"POST /v1/messages HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"{origin_header}"
            f"Content-Length: 10000000\r\n\r\n"
        ).encode("ascii")
        # Intentionally send no body bytes: proxy must reject before reading body.
        status_line, headers, body = _send_raw_http(port, raw)
        assert b"403 Forbidden" in status_line
        assert headers.get("connection", "").lower() == "close"
        assert json.loads(body) == {"error": "ctx proxy: Origin header not allowed"}
        assert "evil" not in body.decode("utf-8")
        assert hits == []
        assert not (state_dir / "wire.jsonl").exists()
        assert not (state_dir / "window.json").exists()
        assert not (state_dir / "rescue.json").exists()
        # Deterministic identical rejection on replay.
        status2, _, body2 = _send_raw_http(port, raw)
        assert status2 == status_line
        assert body2 == body
    finally:
        p_srv.shutdown()
        p_srv.server_close()
        p_t.join(timeout=2)
        up_srv.shutdown()
        up_srv.server_close()
        up_t.join(timeout=2)
