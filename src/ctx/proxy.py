"""Tier-0 observer proxy: pass-through-only relay for Anthropic-API traffic.

``ctx proxy`` binds 127.0.0.1 and forwards every request verbatim to one
upstream, streaming the response back unbuffered. Along the way it observes
ground truth the hook tier cannot see — true token usage and window
fullness — and writes it to ``<state_dir>/window.json`` (atomic snapshot)
and ``<state_dir>/wire.jsonl`` (one line per exchange).

Invariants: not a single byte of any request or response body is mutated
(compressed upstream responses are relayed compressed; decompression happens
only on the observer's private copy); observation is fail-open (an
observation error never breaks the relay); Authorization/x-api-key headers
and bodies are never logged or persisted.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import select
import socket
import ssl
import struct
import sys
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ctx.proxywindow import WINDOW_FILENAME, working_budget_cap, working_budget_tokens

_CHUNK = 8192  # relay granularity: small enough to preserve SSE latency
_MAX_INTERIM = 32  # 1xx responses skipped before a final one, at most
_OBSERVE_CAP = 8 * 1024 * 1024  # stop accumulating response bytes for observation
_POOL_MAX = 4  # idle upstream connections kept warm (TLS handshake amortization)

# Hop-by-hop headers are owned by each connection leg, never forwarded.
# Accept-Encoding passes through untouched: the client negotiates compression
# with the upstream as if the relay were not there, and observation
# decompresses its own copy of the stream (see _Decoder).
_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
}

_USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)
_PROMPT_KEYS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
# Sampling iterations that are not the request's model answering it: the
# advisor tool's sub-inference and a compaction summary.
_SIDE_ITERATIONS = frozenset({"advisor_message", "compaction"})
# An SSE line longer than this carries no usage (those are small): it is
# dropped rather than buffered whole.
_MAX_SSE_LINE = 1 << 20
_SSE_EOL = re.compile(rb"\r\n|\r|\n")


def _quiet(conn: http.client.HTTPConnection) -> bool:
    """True if a pooled upstream connection has nothing to read. It should
    have nothing until it is sent the next request: bytes there were sent
    past the end of the last answer, or the upstream closed it."""
    sock = getattr(conn, "sock", None)
    if sock is None:
        return True  # no socket to read from: the next request opens one
    try:
        if isinstance(sock, ssl.SSLSocket) and sock.pending():
            return False
        if hasattr(select, "poll"):
            poller = select.poll()
            poller.register(sock, select.POLLIN)
            return not poller.poll(0)
        return not select.select([sock], [], [], 0)[0]
    except (OSError, ValueError):
        return False


def _int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _usage_parts(u: dict) -> tuple[dict[str, int], int | None, int | None]:
    """A response's top-level usage counters, the hour-long part of its cache
    write (``cache_creation.ephemeral_1h_input_tokens``) if given, and, when
    ``usage.iterations`` itemizes its sampling iterations, the prompt of the
    last one that sent the conversation (a ``fallback_message`` one too).
    Top-level counters sum over those (each re-sends the growing
    conversation: the advisor tool, a server tool's loop), so only that one
    gives the prompt's size; the advisor's own and a compaction's are not the
    conversation's."""
    flat = {k: v for k in _USAGE_KEYS if (v := _int(u.get(k))) is not None}
    created = u.get("cache_creation")
    hour = _int(created.get("ephemeral_1h_input_tokens")) if isinstance(created, dict) else None
    prompt = None
    iterations = u.get("iterations")
    if isinstance(iterations, list):
        for it in reversed(iterations):
            if isinstance(it, dict) and it.get("type") not in _SIDE_ITERATIONS:
                prompt = sum(_int(it.get(k)) or 0 for k in _PROMPT_KEYS) or None
                break
    return flat, hour, prompt


_DEFAULT_CONTEXT_LIMIT = 200_000


def _context_window(model: str, beta_1m_header: bool) -> tuple[int, bool]:
    """``(limit, known)`` from the per-model table in data/model-catalog.json.

    ``known`` is False when the model has no sourced row and the 200k default is
    only an assumption; window_pct stays numeric either way."""
    # Imported here so a packaging fault in the data table degrades to the
    # default window instead of stopping the relay at import time.
    try:
        from ctx.catalog import context_window_for

        return context_window_for(model, long_context=beta_1m_header)
    except Exception:
        return _DEFAULT_CONTEXT_LIMIT, False


def _context_limit(model: str, beta_1m_header: bool) -> int:
    return _context_window(model, beta_1m_header)[0]


def _budget_pct(
    model: str, usage: dict[str, int], beta_1m_header: bool, prompt: int | None = None
) -> float | None:
    """One response's prompt (``prompt``, its last sampling iteration's when
    the response itemizes them, else the top-level counters') as a percentage
    of the working budget, the same figure the observer writes as budget_pct;
    None when usage has no prompt tokens (an error, a truncated stream)."""
    if not prompt:
        prompt = sum(_int(usage.get(k, 0)) or 0 for k in _PROMPT_KEYS)
    if prompt <= 0:
        return None
    return round(100 * prompt / working_budget_tokens(_context_limit(model, beta_1m_header)), 1)


# ------------------------------------------------------------- observation
#: The tool a host declares when it loads tool schemas on demand instead of
#: inlining the whole catalogue (Claude Code's `ToolSearch`). Its presence, or
#: a `defer_loading` flag on any tool, is the wire-visible proof that deferral
#: is on. A generic marker, not a host hardcode: any host that defers this way
#: is read the same.
_DEFERRAL_TOOL_NAMES = frozenset({"ToolSearch"})


def _observe_prefix(doc: dict) -> dict:
    """Byte facts about the prompt prefix of one /messages request: system
    prompt bytes, tool count, tool-catalogue bytes, and whether the host is
    deferring tool schemas.

    The prefix-budget manifest (ctx.prefixassets) locks every byte the harness
    injects, but the bytes that matter most are the host's own: a wrapper that
    flips a host setting can add tens of KB per request without touching a
    single prefix asset. Measured on DeepSWE (evals/agentbench): the observer
    proxy's loopback base URL made Claude Code turn deferred tool loading off,
    41 inline tool schemas instead of 16, ~15k cached tokens on every request,
    and nothing in the harness's own accounting could see it. This is the
    wire-level audit that would have. Counts only; never text."""
    sysb = doc.get("system")
    if isinstance(sysb, str):
        system_bytes = len(sysb.encode("utf-8", "replace"))
    elif isinstance(sysb, list):
        system_bytes = sum(
            len(str(b.get("text", "")).encode("utf-8", "replace"))
            for b in sysb if isinstance(b, dict)
        )
    else:
        system_bytes = 0
    tools = doc.get("tools") or []
    if not isinstance(tools, list):
        tools = []
    names = {str(t.get("name") or "") for t in tools if isinstance(t, dict)}
    deferral = bool(names & _DEFERRAL_TOOL_NAMES) or any(
        isinstance(t, dict) and t.get("defer_loading") for t in tools
    )
    return {
        "system_bytes": system_bytes,
        "tools": len(tools),
        "tools_bytes": len(json.dumps(tools, ensure_ascii=False).encode("utf-8", "replace")),
        "deferral": deferral,
    }


def _observe_request(path: str, body: bytes) -> dict:
    """Shape facts about a /messages request body. Fail-open: any parse
    problem degrades to byte counts only. Never returns header or body text."""
    obs: dict = {
        "req_bytes": len(body),
        "messages": 0,
        "blocks": {},
        "tools": {},
        "tool_result_top": [],
        "model": "",
        "stream": False,
        "prefix": {},
    }
    if not path.split("?", 1)[0].endswith("/messages"):
        return obs
    try:
        doc = json.loads(body)
        obs["model"] = str(doc.get("model") or "")
        obs["stream"] = bool(doc.get("stream"))
        obs["prefix"] = _observe_prefix(doc)
        msgs = doc.get("messages") or []
        obs["messages"] = len(msgs)
        blocks: dict[str, int] = {}
        tools: dict[str, int] = {}
        tool_result_sizes: list[int] = []
        for msg in msgs:
            content = msg.get("content")
            if isinstance(content, str):
                blocks["text"] = blocks.get("text", 0) + 1
                continue
            for block in content or []:
                btype = str(block.get("type") or "unknown")
                blocks[btype] = blocks.get(btype, 0) + 1
                if btype == "tool_use":
                    # Tool NAMES only (never inputs): the effort-mix signal
                    # for the session scorecard.
                    tname = str(block.get("name") or "unknown")[:64]
                    tools[tname] = tools.get(tname, 0) + 1
                if btype == "tool_result":
                    tool_result_sizes.append(
                        len(json.dumps(block.get("content", ""), ensure_ascii=False))
                    )
        obs["blocks"] = blocks
        obs["tools"] = tools
        obs["tool_result_top"] = sorted(tool_result_sizes, reverse=True)[:3]
    except Exception:
        pass
    return obs


class _UsageScanner:
    """Incremental usage read from relayed SSE chunks, framed as SSE frames
    them: a line ends at CRLF, LF or a lone CR, an event's ``data:`` lines
    join with LF, a blank line ends the event, and one UTF-8 BOM opening the
    stream is dropped. Each event whose data
    carries a usage object (``message_start``'s ``message.usage``,
    ``message_delta``'s ``usage``) is parsed, a partial line carried to the
    next chunk; later events win (message_delta carries the final counts).
    Only the top-level usage counts (see :func:`_usage_parts`):
    ``usage.iterations`` holds the advisor's and each sampling iteration's
    own counters."""

    def __init__(self) -> None:
        self._line = b""
        # The last chunk ended in CR: an LF opening the next ends no line.
        self._cr = False
        # The event's data lines so far; None once they outgrow
        # _MAX_SSE_LINE (such an event carries no usage).
        self._data: list[bytes] | None = []
        self._size = 0
        # No line has ended yet: the first may open with a BOM.
        self._bom = True
        self.usage: dict[str, int] = {}
        self.written_1h: int | None = None
        self.prompt: int | None = None

    def feed(self, chunk: bytes) -> None:
        try:
            if self._cr and chunk[:1] == b"\n":
                chunk = chunk[1:]
                self._cr = False
            if not chunk:
                return
            self._cr = chunk[-1:] == b"\r"
            # Only the chunk is split: the partial line carried holds no
            # line end, and a lone CR is rare enough to leave to the regex.
            lines = _SSE_EOL.split(chunk) if b"\r" in chunk else chunk.split(b"\n")
            lines[0] = self._line + lines[0]
            self._line = lines.pop()
            for line in lines:
                self._field(line)
            if len(self._line) > _MAX_SSE_LINE:
                # One that long carries no usage, and what is left of it
                # joins no event (the lines before it ended theirs).
                self._line, self._data = b"", None
        except Exception:
            self._line, self._data, self._size, self._cr = b"", [], 0, False

    def finish(self) -> None:
        """The stream ended: an event it left unterminated still counts."""
        if self._line:
            self._field(self._line)
            self._line = b""
        self._field(b"")

    def _field(self, line: bytes) -> None:
        if self._bom:
            self._bom = False
            if line[:3] == b"\xef\xbb\xbf":
                line = line[3:]
        if not line:
            data, self._data, self._size = self._data, [], 0
            if data:
                joined = b"\n".join(data)
                if b'"usage"' in joined:
                    self._event(joined)
            return
        if self._data is None or not (line.startswith(b"data:") or line == b"data"):
            return
        value = line[5:]
        if value[:1] == b" ":
            value = value[1:]
        self._size += len(value) + 1
        if self._size > _MAX_SSE_LINE:
            self._data = None
        else:
            self._data.append(value)

    def _event(self, data: bytes) -> None:
        try:
            ev = json.loads(data)
        except (ValueError, RecursionError):  # not JSON, or nested too deep
            return
        if not isinstance(ev, dict):
            return
        u = ev.get("usage")
        if not isinstance(u, dict) and isinstance(ev.get("message"), dict):
            u = ev["message"].get("usage")
        if not isinstance(u, dict):
            return
        flat, hour, prompt = _usage_parts(u)
        self.usage.update(flat)
        if hour is not None:
            self.written_1h = hour
        if prompt is not None:
            self.prompt = prompt


class _Decoder:
    """Incremental content-decoding for the observer's copy of the response.

    The relayed bytes are never touched. gzip/deflate decode via zlib with
    header auto-detection; identity passes through; any other encoding (br,
    zstd) or a decode error disables observation for the exchange — the
    relay itself is indifferent to what it carries."""

    def __init__(self, encoding: str) -> None:
        enc = (encoding or "").strip().lower()
        self._z = None
        self.ok = enc in ("", "identity", "gzip", "x-gzip", "deflate")
        if self.ok and enc not in ("", "identity"):
            self._z = zlib.decompressobj(32 + zlib.MAX_WBITS)  # gzip/zlib auto

    def feed(self, chunk: bytes) -> bytes:
        if not self.ok:
            return b""
        if self._z is None:
            return chunk
        try:
            return self._z.decompress(chunk)
        except zlib.error:
            self.ok = False
            return b""


def _usage_from_json(body: bytes) -> tuple[dict[str, int], int | None, int | None]:
    """The usage of a JSON response (see :func:`_usage_parts`)."""
    try:
        u = json.loads(body).get("usage")
    except Exception:
        return {}, None, None
    return _usage_parts(u) if isinstance(u, dict) else ({}, None, None)


class _Observer:
    """Cumulative wire observations persisted to window.json + wire.jsonl.
    Every entry point is fail-open; nothing here can break the relay."""

    def __init__(self, state_dir: Path, workspace_id: str) -> None:
        self._dir = Path(state_dir)
        self._workspace_id = workspace_id
        self._lock = threading.Lock()
        self._requests = 0
        self._cum = {"cache_read": 0, "cache_creation": 0, "output": 0}
        # The first request that carried a tool catalogue: the session's
        # prefix shape, surfaced in window.json for `ctx doctor`/scorecards.
        self._prefix: dict | None = None
        self.last_window_pct: float | None = None
        # How full the working budget is (min(window, CTX_WORKING_BUDGET_TOKENS
        # or 200K)); the rescue tier opens epochs on this, like every other
        # trimming rule, so a 1M window does not delay it to 700K tokens.
        self.last_budget_pct: float | None = None

    def record(
        self,
        *,
        path: str,
        status: int,
        req_obs: dict,
        usage: dict[str, int],
        beta_1m_header: bool,
        ms: dict[str, float] | None = None,
        reused_conn: bool = False,
        prompt: int | None = None,
    ) -> None:
        """``prompt``: the response's last sampling iteration's prompt, when
        it itemizes them (see :func:`_usage_parts`)."""
        try:
            with self._lock:
                self._requests += 1
                seq = self._requests
                self._cum["cache_read"] += usage.get("cache_read_input_tokens", 0)
                self._cum["cache_creation"] += usage.get("cache_creation_input_tokens", 0)
                self._cum["output"] += usage.get("output_tokens", 0)
                self._append_wire(seq, path, status, req_obs, usage, ms, reused_conn)
                self._write_window(req_obs, usage, beta_1m_header, prompt)
        except Exception:
            pass

    def _append_wire(
        self,
        seq: int,
        path: str,
        status: int,
        req_obs: dict,
        usage: dict[str, int],
        ms: dict[str, float] | None,
        reused_conn: bool,
    ) -> None:
        record = {
            "seq": seq,
            "path": path.split("?", 1)[0],
            "status": status,
            "req_bytes": req_obs.get("req_bytes", 0),
            "messages": req_obs.get("messages", 0),
            "model": req_obs.get("model", ""),
            "blocks": req_obs.get("blocks", {}),
            "tools": req_obs.get("tools", {}),
            "tool_result_top": req_obs.get("tool_result_top", []),
            "prefix": req_obs.get("prefix", {}),
            "usage": dict(sorted(usage.items())),
            "ms": {k: round(v, 1) for k, v in sorted((ms or {}).items())},
            "reused_conn": reused_conn,
        }
        if req_obs.get("rescued"):
            record["rescued"] = int(req_obs["rescued"])
        # Only when nonzero, so wire.jsonl is byte-identical when nothing happens.
        if req_obs.get("rescue_skipped"):
            record["rescue_skipped"] = int(req_obs["rescue_skipped"])
        if req_obs.get("store_errors"):
            record["store_errors"] = int(req_obs["store_errors"])
        if req_obs.get("archive_errors"):
            record["archive_errors"] = int(req_obs["archive_errors"])
        if req_obs.get("rescue_epoch"):
            record["rescue_epoch"] = str(req_obs["rescue_epoch"])
        with (self._dir / "wire.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")

    def _write_window(
        self, req_obs: dict, usage: dict[str, int], beta_1m_header: bool, prompt: int | None = None
    ) -> None:
        model = str(req_obs.get("model") or "")
        last_input = prompt or (
            usage.get("input_tokens", 0)
            + usage.get("cache_read_input_tokens", 0)
            + usage.get("cache_creation_input_tokens", 0)
        )
        limit, window_known = _context_window(model, beta_1m_header)
        prefix = req_obs.get("prefix") or {}
        if self._prefix is None and prefix.get("tools"):
            self._prefix = dict(prefix)
        if not last_input:
            # A response with no parseable usage (HTTP error, truncated
            # stream, non-/messages call) carries no window signal. Writing
            # window_pct=0 here would clobber a correct prior value and
            # silently disengage the guard's window-pressure throttle exactly
            # when the window may be full — so skip the update entirely.
            return
        budget = working_budget_tokens(limit)
        self.last_window_pct = round(100 * last_input / limit, 1)
        self.last_budget_pct = round(100 * last_input / budget, 1)
        doc = {
            "model": model,
            "last_input_tokens": last_input,
            "context_limit": limit,
            "window_pct": self.last_window_pct,
            "window_known": window_known,
            "working_budget": budget,
            "budget_pct": self.last_budget_pct,
            "requests": self._requests,
            "cum_cache_read": self._cum["cache_read"],
            "cum_cache_creation": self._cum["cache_creation"],
            "cum_output": self._cum["output"],
            "workspace_id": self._workspace_id,
        }
        if self._prefix is not None:
            doc["prefix"] = self._prefix
        # The one name for this file lives in ctx.proxywindow, where its
        # five readers take it from; this is the sole writer.
        tmp = self._dir / (WINDOW_FILENAME + ".tmp")
        tmp.write_text(json.dumps(doc, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self._dir / WINDOW_FILENAME)


# -------------------------------------------------------------------- relay
class _FinalResponse(http.client.HTTPResponse):
    """An upstream response past its interim ones: 103 Early Hints and any
    other 1xx is skipped as http.client skips 100 Continue, so the relay
    answers with the final response and never pools a connection with it
    unread. 101 (a protocol switch, which the relay never asks for) is
    returned as it came."""

    def _read_status(self) -> tuple[str, int, str]:
        for _ in range(_MAX_INTERIM + 1):
            version, status, reason = super()._read_status()
            if not 100 <= status < 200 or status == 101:
                return version, status, reason
            http.client.parse_headers(self.fp)  # the interim response's own headers
        raise http.client.HTTPException(f"more than {_MAX_INTERIM} interim responses")


class _ProxyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    # socketserver listens with a backlog of 5. Every relayed request opens a
    # new connection (the proxy answers with Connection: close), so a burst of
    # parallel requests could overflow it and have connections reset (in the
    # review's repro, up to 25 of 60 concurrent connects under CPU load, none
    # on an idle machine).
    request_queue_size = socket.SOMAXCONN
    # Dynamic server slots, always set by _make_server before serving —
    # typed Any because their None defaults never survive construction.
    ctx_upstream: Any = None  # urlsplit result
    ctx_observer: Any = None  # _Observer
    ctx_ssl: Any = None  # ssl.SSLContext
    ctx_pool: Any = None  # list of idle upstream connections
    ctx_pool_lock: Any = None  # threading.Lock
    ctx_rescue: Any = None  # RescueState when Tier-1 rescue is opted in


class _RelayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        pass  # never log requests: paths may sit next to secrets in URLs

    # One relay routine serves every method.
    def _relay(self) -> None:
        rejection = self._check_loopback_headers()
        if rejection is not None:
            self._forbidden(rejection)
            return
        t_start = time.monotonic()
        try:
            body = self._read_request_body()
        except Exception:
            self.close_connection = True
            return

        server: _ProxyServer = self.server  # type: ignore[assignment]
        rescued = 0
        rescue_stats: dict[str, int] = {}
        rescue_epoch: str | None = None
        rescue_ran = False
        rescue_ms = 0.0
        if (
            server.ctx_rescue is not None
            and self.command == "POST"
            and self.path.split("?", 1)[0].endswith("/messages")
        ):
            # Tier-1 (opt-in) lossless rescue: deterministic epoch-latched
            # elision; the default observer never enters this branch. No
            # fullness is passed: the observer's last_budget_pct is whichever
            # conversation answered last, so RescueState uses this
            # conversation's own (note_budget_pct below), else an estimate.
            t_rescue = time.monotonic()
            body, rescued = server.ctx_rescue.maybe_rescue(body, None)
            rescue_ms = round((time.monotonic() - t_rescue) * 1000.0, 2)
            rescue_stats = server.ctx_rescue.last_stats
            rescue_epoch = getattr(server.ctx_rescue, "last_epoch", None)
            rescue_ran = True
        resp = conn = None
        reused = False
        connect_ms = ttfb_ms = 0.0
        # A pooled connection can be stale (upstream idled it out); retry
        # exactly once on a fresh one. A fresh-connection failure is real.
        for _attempt in (0, 1):
            conn, reused = self._acquire(server, allow_pool=(_attempt == 0))  # retry forces a fresh conn, not another stale pooled one
            try:
                t0 = time.monotonic()
                if not reused:
                    conn.connect()
                    connect_ms = (time.monotonic() - t0) * 1000
                t_send = time.monotonic()
                self._send_upstream(server, conn, body)
                resp = conn.getresponse()
                ttfb_ms = (time.monotonic() - t_send) * 1000
                break
            except Exception:
                conn.close()
                resp = None
                if not reused:
                    self._bad_gateway()
                    return
        if resp is None:  # two stale pooled connections in a row
            self._bad_gateway()
            return

        status = resp.status
        # A body upstream framed by its Content-Length keeps it (a cut falls
        # short of it); any other goes on chunked to an HTTP/1.1 client, its
        # last chunk sent only once upstream's body ended whole, so a cut
        # fails the client as a direct connection would. An HTTP/1.0 client
        # gets it close-delimited. A Content-Length that does not frame the
        # body (beside chunked framing, or unreadable) is not relayed.
        unframed = getattr(resp, "length", None) is None
        chunk_out = unframed and self.request_version not in ("HTTP/0.9", "HTTP/1.0")
        # No body to read (a 204 or 304 says so whatever its headers say).
        bodiless = getattr(resp, "length", None) == 0
        try:
            self.send_response_only(status, resp.reason)
            for name, value in resp.getheaders():
                lower = name.lower()
                if lower in _HOP_BY_HOP or (unframed and lower == "content-length"):
                    continue
                self.send_header(name, value)
            if chunk_out:
                self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
        except Exception:
            conn.close()
            self.close_connection = True
            return

        is_sse = "text/event-stream" in (resp.getheader("Content-Type") or "")
        decoder = _Decoder(resp.getheader("Content-Encoding") or "")
        scanner = _UsageScanner()
        accumulated = bytearray()
        upstream_done = upstream_cut = False
        beta_1m = "1m" in (self.headers.get("anthropic-beta") or "")
        noted = False

        def observe(chunk: bytes) -> None:
            try:  # observation only — never allowed to break the relay
                if is_sse:
                    scanner.feed(decoder.feed(chunk))
                elif len(accumulated) < _OBSERVE_CAP:
                    accumulated.extend(decoder.feed(chunk))
            except Exception:
                pass

        def note() -> None:
            # The response's fullness and cache writes, noted on its
            # conversation before the client can see the response end, so
            # that the conversation's next request, sent as soon as it has
            # this one, sees them. None of these calls raises (bad values
            # are ignored).
            nonlocal noted
            if noted or not rescue_ran:
                return
            noted = True
            try:
                if is_sse:
                    scanner.finish()
                usage, written_1h, prompt = (
                    (scanner.usage, scanner.written_1h, scanner.prompt)
                    if is_sse
                    else _usage_from_json(bytes(accumulated))
                )
                server.ctx_rescue.note_budget_pct(
                    _budget_pct(server.ctx_rescue.last_model, usage, beta_1m, prompt)
                )
                server.ctx_rescue.note_cache_write(
                    usage if written_1h is None
                    else {**usage, "cache_creation": {"ephemeral_1h_input_tokens": written_1h}}
                )
            except Exception:  # noqa: BLE001, S110  # fail-open: noting fullness must never break the relay
                pass

        try:
            # Unbuffered relay: read whatever bytes are available (read1 does
            # not wait to fill the window) and write+flush immediately, so
            # each SSE event reaches the client as soon as upstream emits it.
            while True:
                if bodiless:
                    # read1() would wait for a chunk if its headers say chunked.
                    upstream_done = True
                    break
                try:
                    chunk = resp.read1(_CHUNK)
                except (http.client.HTTPException, ValueError, OSError):
                    # Upstream cut the response (mid-chunk, a bad chunk
                    # line, a reset or a timeout): what came of it counts.
                    upstream_cut = True
                    break
                if not chunk:
                    # Short of its Content-Length, it was cut too.
                    upstream_cut = bool(getattr(resp, "length", None))
                    upstream_done = not upstream_cut
                    if upstream_done and chunk_out:
                        note()  # before the last chunk ends the body
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    break
                if getattr(resp, "length", None) == 0:
                    # The rest of a body its Content-Length frames: the
                    # client has the response once this is written.
                    observe(chunk)
                    note()
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    continue
                self.wfile.write(b"%x\r\n%b\r\n" % (len(chunk), chunk) if chunk_out else chunk)
                self.wfile.flush()
                observe(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass  # client went away mid-stream; nothing to salvage
        finally:
            if upstream_done and not resp.will_close and status >= 200 and not (bodiless and getattr(resp, "chunked", False)):
                # ``read1()`` reaching EOF does not perform the response
                # cleanup that ``read()`` does.  Close its file wrapper before
                # pooling the HTTPConnection; otherwise a later response
                # finalizer can close the socket after it has been released.
                # (A bodiless response whose headers say chunked may yet be
                # followed by a stray last chunk: its connection is closed.)
                resp.close()
                self._release(server, conn)
            else:
                resp.close()
                conn.close()
        if upstream_cut and unframed and not chunk_out:
            self._reset_client()
        total_ms = (time.monotonic() - t_start) * 1000

        # A response cut short, or relayed close-delimited (it ends when the
        # connection closes, after this), is noted here, before record():
        # once window.json shows a response, its conversation's next request
        # sees its fullness.
        note()
        try:
            if is_sse:
                scanner.finish()
            usage, _, prompt = (
                (scanner.usage, scanner.written_1h, scanner.prompt)
                if is_sse
                else _usage_from_json(bytes(accumulated))
            )
            req_obs = _observe_request(self.path, body)
            if rescued:
                req_obs["rescued"] = rescued  # elided blocks, disclosed on the wire
            if rescue_stats.get("skipped_not_smaller"):
                req_obs["rescue_skipped"] = rescue_stats["skipped_not_smaller"]
            if rescue_stats.get("store_errors"):
                req_obs["store_errors"] = rescue_stats["store_errors"]
            if rescue_stats.get("archive_errors"):
                req_obs["archive_errors"] = rescue_stats["archive_errors"]
            if rescue_epoch:
                req_obs["rescue_epoch"] = rescue_epoch  # what opened an epoch on this request
            _ms = {"connect": connect_ms, "ttfb": ttfb_ms, "total": total_ms}
            if rescue_ran:
                _ms["rescue"] = rescue_ms
            server.ctx_observer.record(
                path=self.path,
                status=status,
                req_obs=req_obs,
                usage=usage,
                beta_1m_header=beta_1m,
                ms=_ms,
                reused_conn=reused,
                prompt=prompt,
            )
        except Exception:
            pass

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _relay

    def _reset_client(self) -> None:
        """Upstream cut a response relayed close-delimited (to an HTTP/1.0
        client) short: reset the client's connection, the one way left to
        fail it, instead of ending the body as if it were whole. Closed here
        with a zero linger, the socket is let go when the handler's files
        close, before socketserver would shut it down cleanly (bytes still
        queued toward the client are lost with it)."""
        try:
            self.connection.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
            )
            self.connection.close()
        except OSError:
            pass

    def _send_upstream(
        self, server: _ProxyServer, conn: http.client.HTTPConnection, body: bytes
    ) -> None:
        upstream = server.ctx_upstream
        fwd_path = self.path
        if upstream.path and upstream.path != "/":
            fwd_path = upstream.path.rstrip("/") + self.path
        conn.putrequest(self.command, fwd_path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", upstream.netloc)
        had_length = False
        for name, value in self.headers.items():
            lower = name.lower()
            if lower in _HOP_BY_HOP:
                continue
            if lower == "content-length":
                # Always recomputed below: the body may have been de-chunked
                # or (Tier-1 rescue) deterministically rewritten.
                had_length = True
                continue
            conn.putheader(name, value)
        if body:
            conn.putheader("Content-Length", str(len(body)))
        elif had_length:
            conn.putheader("Content-Length", "0")
        conn.endheaders(body if body else None)

    def _acquire(self, server: _ProxyServer, *, allow_pool: bool = True) -> tuple[http.client.HTTPConnection, bool]:
        while allow_pool:
            with server.ctx_pool_lock:
                if not server.ctx_pool:
                    break
                conn = server.ctx_pool.pop()
            if _quiet(conn):
                return conn, True
            # Anything there to read (bytes past the end of its last answer,
            # such as a body after a HEAD, 204 or 304, or the upstream's
            # close) would be read as the next answer, and the request sent
            # again on a new connection: the upstream would get it twice.
            conn.close()
        u = server.ctx_upstream
        if u.scheme == "https":
            conn = http.client.HTTPSConnection(
                u.hostname, u.port or 443, context=server.ctx_ssl, timeout=600
            )
        else:
            conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=600)
        conn.response_class = _FinalResponse
        return conn, False

    def _release(self, server: _ProxyServer, conn: http.client.HTTPConnection) -> None:
        with server.ctx_pool_lock:
            if len(server.ctx_pool) < _POOL_MAX:
                server.ctx_pool.append(conn)
                return
        conn.close()

    def _read_request_body(self) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            out = bytearray()
            while True:
                size_line = self.rfile.readline(65536).strip()
                size = int(size_line.split(b";")[0], 16)
                if size == 0:
                    while True:  # drain trailers up to the blank line
                        trailer = self.rfile.readline(65536)
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    return bytes(out)
                out += self._read_exact(size)
                self.rfile.readline(65536)  # chunk-terminating CRLF
        length = int(self.headers.get("Content-Length") or 0)
        return self._read_exact(length) if length > 0 else b""

    def _read_exact(self, n: int) -> bytes:
        out = bytearray()
        while len(out) < n:
            piece = self.rfile.read(n - len(out))
            if not piece:
                raise EOFError(
                    f"unexpected EOF while reading request body ({len(out)}/{n} bytes)"
                )
            out += piece
        return bytes(out)

    @staticmethod
    def _is_loopback_host(raw: str) -> bool:
        host = raw.strip()
        if not host or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in host):
            return False
        if host.startswith("["):
            if host == "[::1]":
                return True
            if host.startswith("[::1]:"):
                port = host[6:]
                return bool(port) and port.isascii() and port.isdigit() and 1 <= int(port) <= 65535
            return False
        if any(ch in host for ch in "@/\\?#[]"):
            return False
        if ":" in host:
            name, _, port = host.partition(":")
            if ":" in port or not (port and port.isascii() and port.isdigit() and 1 <= int(port) <= 65535):
                return False
        else:
            name = host
        return name.lower() in ("127.0.0.1", "localhost")

    @staticmethod
    def _header_values(headers: Any, name: str) -> list[str]:
        get_all = getattr(headers, "get_all", None)
        if callable(get_all):
            return list(get_all(name) or ())
        if isinstance(headers, dict):
            want = name.lower()
            return [str(v) for k, v in headers.items() if str(k).lower() == want]
        return []

    def _check_loopback_headers(self) -> bytes | None:
        if self._header_values(self.headers, "Origin"):
            return b'{"error":"ctx proxy: Origin header not allowed"}'
        hosts = self._header_values(self.headers, "Host")
        if hosts and (len(hosts) != 1 or not self._is_loopback_host(hosts[0])):
            return b'{"error":"ctx proxy: non-loopback Host header"}'
        return None

    def _forbidden(self, payload: bytes) -> None:
        try:
            self.send_response_only(403, "Forbidden")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)
        except Exception:
            pass
        self.close_connection = True

    def _bad_gateway(self) -> None:
        try:
            payload = b'{"error":"ctx proxy: upstream unreachable"}'
            self.send_response_only(502, "Bad Gateway")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        except Exception:
            pass
        self.close_connection = True


# -------------------------------------------------------------- entry point
def _make_server(
    port: int,
    upstream: str,
    state_dir: Path,
    workspace_id: str = "",
    rescue_pct: float = 0.0,
    rescue_break_even: bool = False,
    workspace_root: Path | None = None,
) -> _ProxyServer:
    if "://" not in upstream:
        upstream = "https://" + upstream
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    server = _ProxyServer(("127.0.0.1", port), _RelayHandler)  # loopback ONLY
    server.ctx_upstream = urlsplit(upstream)
    server.ctx_observer = _Observer(state_dir, workspace_id)
    server.ctx_ssl = ssl.create_default_context()
    server.ctx_pool = []
    server.ctx_pool_lock = threading.Lock()
    if (rescue_pct and rescue_pct > 0) or rescue_break_even:
        from ctx.rescue import RescueState

        server.ctx_rescue = RescueState(
            state_dir, max(rescue_pct or 0.0, 0.0), workspace_id=workspace_id,
            break_even=rescue_break_even,
            # The repository whose price override break-even reads; None
            # leaves RescueState to infer it from the `ctx wrap` state layout.
            workspace_root=workspace_root,
            # Until a conversation's first response reports usage, its
            # fullness is estimated from the body (rescue's priced estimate:
            # messages as laid out, images and documents by _media_chars) against
            # the model's working budget, assuming no 1M beta header (the
            # smaller window, so the higher percentage).
            estimate_budget=lambda model: working_budget_tokens(_context_window(model, False)[0]),
        )
        if server.ctx_rescue.observe_only:
            print(
                "ctx proxy: another writer holds rescue.lock; rescue DISABLED (observe-only)",
                file=sys.stderr,
            )
    return server


def serve_proxy(
    port: int,
    upstream: str,
    state_dir: Path,
    workspace_id: str = "",
    rescue_pct: float = 0.0,
    rescue_break_even: bool = False,
    workspace_root: Path | None = None,
) -> None:
    """Run the observer proxy in the foreground until SIGINT."""
    server = _make_server(
        port, upstream, state_dir, workspace_id, rescue_pct, rescue_break_even, workspace_root
    )
    host, bound_port = str(server.server_address[0]), int(server.server_address[1])
    print(f"ctx proxy: listening on {host}:{bound_port} -> {upstream}", file=sys.stderr)
    if server.ctx_rescue is not None and not server.ctx_rescue.observe_only:
        degraded = server.ctx_rescue.degraded_reason
        cap = working_budget_cap()
        budget_label = f"the window, at most {cap:,} tokens" if cap is not None else "the full window"
        if rescue_break_even:
            rs = server.ctx_rescue
            when = (
                f"old large tool_results from {rescue_pct:g}% of the working budget "
                f"({budget_label}) when it pays, and regardless from {rs.ceiling_pct:g}%"
                if rs.threshold_pct > 0 else "old large tool_results never (no --rescue-pct)"
            )
            print(
                "ctx proxy: Tier-1 rescue ENABLED, break-even — an epoch opens only when "
                "it pays for its cache rebuild, or when the cache has gone cold; dead "
                f"content (superseded Reads and edits, resolved failed edits) at any fullness, "
                f"{when}; stubs are file-backed (lossless); this mode is not byte-exact"
                + (f" [degraded: {degraded}]" if degraded else ""),
                file=sys.stderr,
            )
        else:
            print(
                f"ctx proxy: Tier-1 rescue ENABLED at {rescue_pct:g}% of the working budget "
                f"({budget_label}) — "
                "old large tool_results elide to file-backed stubs (lossless); "
                "this mode is not byte-exact"
                + (f" [degraded: {degraded}]" if degraded else ""),
                file=sys.stderr,
            )
        if server.ctx_rescue.store_unavailable():
            print(
                "ctx proxy: rescue degraded: store unavailable, file-backed stubs only (still lossless)",
                file=sys.stderr,
            )
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
