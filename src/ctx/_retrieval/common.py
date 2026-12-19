"""Shared errors, ref parsing, and emission helpers for the retrieval package.

Internal — nothing outside ``ctx.retrieval`` (the public facade) and its
sibling ``ctx._retrieval.*`` modules should import from here directly.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from ctx.refs import Ref, parse_ref
from ctx.store import Store
from ctx.textutil import _redaction_of, bounded, redact, sanitize_with_trailer
from ctx.workspace import Workspace


from ctx import CtxError


class RetrievalError(CtxError):
    pass


def _emit(
    ws: Workspace,
    text: str,
    budget_tokens: int,
    continuation: str | None = None,
    *,
    handle: str | None = None,
    exact: bool = False,
    trailer: str | None = None,
) -> str:
    """Bound a retrieval result, keeping a way back to the rest of it.

    ``continuation`` is set when the *caller* decided to cut (a line span it
    clipped itself). ``handle`` covers the other cut: ``bounded`` trimming on
    the token budget, which the caller cannot predict. Without it a
    budget-truncated result ends at the bare truncation note, with no address
    — the same defect fixed on the digest side, and it lives here too.

    ``exact`` marks an EXACT-BYTES answer (``ctx get --bytes``). Control
    stripping is a display nicety everywhere else and the thing that makes
    this answer wrong: it silently deletes every byte below 0x20 from a slice
    the caller asked for verbatim. Redaction still runs -- it is a security
    control, not a presentation one, and it announces itself when it fires,
    so the one case where an exact answer is not byte-exact says so.

    ``trailer`` is a note printed after the redaction line (``ctx refs``'
    NUL note), so the budget cuts it before that line and the answer above
    it (:func:`ctx.textutil.sanitize_with_trailer`). Not with ``exact``.
    """
    fallback = f"ctx get {handle}" if handle else None
    return bounded(_emitted(ws, text, exact=exact, trailer=trailer), budget_tokens,
                   continuation, truncation_continuation=fallback)


def _emitted(ws: Workspace, text: str, *, exact: bool = False, trailer: str | None = None) -> str:
    """The text :func:`_emit` hands ``bounded()``: sanitized (redacted only,
    when ``exact``), then its ``redaction: applied`` line, then ``trailer``.
    A caller that sizes a window by what it emits measures this."""
    if exact:
        if trailer is not None:
            raise ValueError("_emit: an exact-bytes answer takes no trailer")
        # The exact path skips control STRIPPING, not redaction -- but it goes
        # through the same switch, so `[redaction] enabled = false` means the
        # same thing here as everywhere else.
        enabled, patterns = _redaction_of(ws.config.redaction)
        text, redactions = redact(text, patterns) if enabled else (text, [])
        if redactions:
            text += "\nredaction: applied [" + ", ".join(redactions) + "]"
        return text
    head, tail = sanitize_with_trailer(text, ws.config.redaction, trailer)
    return head + tail


#: Bytes read either side of a returned range so a secret crossing its edge
#: is judged whole: the regex context (as bytes, 4 per char at most) after,
#: and the private-key look-behind before.
def _edge_context_bytes() -> tuple[int, int]:
    from ctx.textutil import PEM_LOOKBEHIND_CHARS, REDACTION_CONTEXT_CHARS, TOKEN_RUN_SCAN_CHARS

    before = 4 * max(REDACTION_CONTEXT_CHARS, PEM_LOOKBEHIND_CHARS, TOKEN_RUN_SCAN_CHARS)
    after = 4 * max(REDACTION_CONTEXT_CHARS, TOKEN_RUN_SCAN_CHARS)
    return before, after


def edge_masked_bytes(read, start: int, end: int, total: int, policy, *, exact: bool = False) -> str:
    """Bytes ``[start, end)`` (0-based) of an artifact, decoded, with every
    secret that CROSSES the range's edges blanked at the same width.

    Every range ctx returns -- ``--bytes``, ``--lines``, ``--records``,
    ``--span``, and the continuation windows ctx prints for them -- has
    edges somebody chose, often ctx itself, and a secret cut by an edge is
    recognized by the emission pass on neither side: the head of a token in
    one answer and its tail in the next reassemble it. So the range is
    judged with a bounded amount of the artifact around it
    (:func:`_edge_context_bytes`) and the crossing part is blanked with
    ``*`` -- one per byte, newlines kept -- so the answer's declared width,
    byte count and line count do not move and continuations still tile the
    artifact. Secrets wholly inside are left to the emission pass.

    ``read(a, b)`` returns bytes ``[a, b)``; ``exact`` decodes with the
    byte-exact error handler (``--bytes``), else with replacement.
    """
    from ctx.textutil import decode_exact, edge_masked

    before, after = _edge_context_bytes()
    lo, hi = max(0, start - before), min(total, end + after)
    raw = read(lo, hi)
    dec = decode_exact if exact else (lambda b: b.decode("utf-8", "replace"))
    pre, mid, post = dec(raw[: start - lo]), dec(raw[start - lo: end - lo]), dec(raw[end - lo:])
    return edge_masked(pre, mid, post, policy)


def blob_reader(store: Store, blob_hash: str):
    """``read(a, b)`` over a stored blob by seek (bounded memory)."""
    def read(a: int, b: int) -> bytes:
        return _read_bytes_range(store, blob_hash, a + 1, b)
    return read


def _parse(ref_text: str) -> Ref:
    return parse_ref(ref_text)


def _peek_blob(store: Store, blob_hash: str, n: int = 8192) -> bytes:
    """Read only the first ``n`` bytes of a blob (default: the same 8 KiB
    binary-sniff window used everywhere else in this package).

    Perf/memory (task 3, "bounded memory on huge blobs"): a blob that turns
    out to be binary must not be fully materialized into a Python ``bytes``
    object just to be rejected. Callers that need the binary verdict before
    deciding whether to do a full ``store.get_blob`` read use this instead.
    """
    from ctx.store import MIN_ID_DISPLAY, UnknownIdError

    resolved = store.resolve_id(blob_hash, kinds=("blob",))
    try:
        with store.blob_path(resolved).open("rb") as fh:
            return fh.read(n)
    except FileNotFoundError:
        # Parity with Store.get_blob's own not-found translation.
        raise UnknownIdError(f"blob:{resolved[:MIN_ID_DISPLAY]} not found") from None


def _read_bytes_range(store: Store, blob_hash: str, a: int, b: int) -> bytes:
    """Byte range [a, b] (1-indexed, inclusive) without loading the whole
    blob into memory — mirrors ``data[a - 1 : b]`` slicing semantics
    exactly (short reads near EOF silently return fewer bytes, never an
    error), just backed by a seek instead of a full read.

    Perf/memory (task 3): the ``--bytes`` selector is, by construction, a
    request for a small bounded slice; loading a 50 MiB blob to return 40
    requested bytes was the unbounded-memory gap this closes.
    """
    resolved = store.resolve_id(blob_hash, kinds=("blob",))
    path = store.blob_path(resolved)
    start = max(0, a - 1)
    length = b - start
    if length <= 0:
        return b""
    with path.open("rb") as fh:
        fh.seek(start)
        return fh.read(length)


def _route_workspace(store: Store, ws: Workspace, ref: Ref) -> tuple[Store, Workspace]:
    """Resolve a ws:<alias>/ reference to its target workspace and store.

    A reference carrying an alias must never silently execute against the
    current workspace (wrong-repository evidence). Unknown aliases are
    rejected with the fix, not guessed (SPEC §5.1, §15).
    """
    if ref.workspace_alias is None:
        return store, ws
    from pathlib import Path as _Path

    from ctx.workspace import resolve_workspace

    path = ws.config.aliases.get(ref.workspace_alias)
    if path is None:
        known = ", ".join(sorted(ws.config.aliases)) or "none configured"
        raise RetrievalError(
            f"unknown workspace alias {ref.workspace_alias!r} (known: {known}); "
            "define it under [aliases] in ctx.toml or pass --workspace"
        )
    target_path = _Path(path)
    if not target_path.is_absolute():
        target_path = ws.root / target_path
    target = resolve_workspace(str(target_path))
    try:
        routed = Store(
            target.workspace_id,
            retention_days=target.config.store.retention_days,
            workspace_root=target.root,
        )
    except TypeError:
        routed = Store(
            target.workspace_id,
            retention_days=target.config.store.retention_days,
        )
    return routed, target


@contextmanager
def _routed_workspace(
    store: Store, ws: Workspace, ref: Ref
) -> Iterator[tuple[Store, Workspace]]:
    """Context manager wrapping :func:`_route_workspace` so routed stores always close."""
    routed_store, routed_ws = _route_workspace(store, ws, ref)
    try:
        yield routed_store, routed_ws
    finally:
        if routed_store is not store:
            routed_store.close()


# The span grammar itself lives in ``ctx.anchors`` — pure, with no retrieval
# imports — so an emission site can mint and parse an anchored address without
# pulling this package onto the hook's hot import path. It keeps the hoisted
# module-level compile the perf pass put here: ``re.match`` on a repeated
# literal is memoized by the stdlib's internal cache, but that cache is shared
# and gets evicted by the arbitrary user-supplied search patterns compiled
# elsewhere in this package (``ctx.retrieval.search``), so only an explicit
# module-level compile never pays for that churn.
def _span_anchored(spec: str) -> tuple[int, int, str | None]:
    """``A:B`` or ``A:B@anchor`` — the grammar for a *line* selector.

    The anchor is the content the caller believes is at those lines (see
    ``ctx.anchors``). Only line selectors carry one, because only they address
    a moving target: ``--bytes`` and ``--records`` are offsets into an
    immutable stream, and an anchor there would be a promise about nothing.
    """
    from ctx.anchors import parse_span

    try:
        return parse_span(spec)
    except ValueError as e:
        raise RetrievalError(str(e)) from None


def _span(spec: str) -> tuple[int, int]:
    """``A:B`` for the selectors that cannot be anchored.

    Rejects the anchored form rather than dropping the anchor: silently
    ignoring it would accept an address that *looks* verified and is not,
    which is the exact failure anchors exist to remove.
    """
    a, b, span_anchor = _span_anchored(spec)
    if span_anchor is not None:
        raise RetrievalError(
            f"invalid span {spec!r}: only --lines takes a content anchor "
            "(--bytes/--records address an immutable stream)"
        )
    return a, b
