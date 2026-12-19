"""``ctx get``: exact bounded slice with provenance (SPEC §6.4). Oversized
requests return a bounded preview plus continuation coordinates — never
silent flooding."""

from __future__ import annotations

from ctx import anchors, bounds

import json
from dataclasses import dataclass
from typing import Any

from ctx.capture import CapMap, blanked_read
from ctx.execution import snapshot_file
from ctx.store import Store
from ctx.textutil import index_lines, decode_exact, encode_exact, fmt_int, short_id
from ctx.workspace import Workspace

from .common import (
    RetrievalError,
    _emit,
    _emitted,
    _parse,
    _peek_blob,
    _read_bytes_range,
    _routed_workspace,
    blob_reader,
    edge_masked_bytes,
)
from .spans import _resolve_span
from .telemetry import record_telemetry


@dataclass(frozen=True, slots=True)
class Selector:
    lines: tuple[int, int] | None = None
    bytes: tuple[int, int] | None = None
    records: tuple[int, int] | None = None
    json_pointer: str | None = None
    part: str | None = None  # structured container/notebook part (sheet:, slide:, section:, cell:, table:, member:)
    symbol: str | None = None  # Python: dotted def/class name via stdlib ast
    span: str | None = None  # opaque span token minted by a digest (SPEC §6.4)
    #: Content the caller asserts is at ``lines`` (see ``ctx.anchors``). Set
    #: only by an anchored ``--lines A:B@anchor``; verification, relocation and
    #: refusal all hang off it being present.
    lines_anchor: str | None = None
    #: Render ``L40:a3| text`` instead of ``L40: text`` — per-line content tags
    #: the model can name individual lines by when it goes on to edit them.
    hashlines: bool = False
    #: Render the selected slice as a deterministic monospace bitmap PNG
    #: (``ctx.snapcompact``), store it via the blob store, and return its
    #: ``blob:`` ref instead of the raw text — the "snapcompact" technique
    #: (docs/ARCHITECTURE.md, Delivery plane). Opt-in only; never changes
    #: default behavior. See ``ctx.snapcompact`` for what is and is not
    #: verified about the cost/fidelity tradeoff this makes available.
    snapcompact: bool = False


def _window(flag: str, a: int, b: int, total: int, unit: str) -> tuple[int, int]:
    """Clamp a range selector into the content, or refuse it. One shape.

    Every ``ctx get`` range selector makes the same promise: the header says
    ``--<flag> A:B of N`` and the body is what that range covers. A start past
    the end breaks it in the quietest possible way -- an empty body, exit 0,
    and a header stating a range whose start exceeds its own total.

    ``--lines`` was hardened for this twice, once per code path, and the
    hardening stopped there; the next bug bash walked in through ``--records``,
    which had the identical hole. Three selectors, one contract, so one
    function: a new selector inherits the refusal instead of re-earning it.
    """
    window = bounds.span(a, b, total)
    if window is None:
        if total <= 0:
            # No range can select from nothing; the old text suggested
            # `--lines 1:1`, which raised this same error again.
            raise RetrievalError(
                f"--{flag} {a}:{b} selects nothing: the content is empty "
                f"(0 {unit}). Omit --{flag} to see that."
            )
        suggest = min(total, 200)
        raise RetrievalError(
            f"--{flag} {a}:{b} selects nothing: the content has "
            f"{fmt_int(total)} {unit}. Use --{flag} 1:{suggest} or omit "
            f"--{flag}."
        )
    return window


#: Room left for the two header lines so the body is what the header claims.
_HEADER_RESERVE = 256


def _resolve_anchor(
    all_lines: list[str], a: int, b: int, want: str, ref_text: str
) -> tuple[int, int, str | None]:
    """Resolve an anchored ``--lines A:B@anchor`` against the file as it is now.

    Three outcomes, and the caller can tell them apart:

      * unchanged -- the anchored content is still at ``a:b``; returns the range
        untouched with no note, so a verified read looks exactly like the read
        that minted the address. Declaring omissions is house style; narrating
        successes is window tax.
      * moved -- the content is elsewhere in the file; returns its current range
        and a note naming the move. The caller asked for *content*, and the
        content is what comes back.
      * gone -- raises. The alternative is to return whatever now occupies lines
        ``a:b``, which is what an unanchored address already does and is the
        entire defect this grammar exists to close. A read that cannot keep its
        promise fails; it does not quietly answer a different question.
    """
    span_len = b - a + 1
    window = all_lines[a - 1 : b] if 1 <= a <= len(all_lines) else []
    if len(window) == span_len and anchors.anchor(window) == want:
        return a, b, None
    moved = anchors.relocate(all_lines, want, span_len, a)
    if moved is None:
        raise RetrievalError(
            f"anchor @{want} not found in {ref_text}: the content that was at "
            f"lines {a}:{b} is no longer in this file (it was edited or "
            f"deleted). Re-navigate — `ctx def`/`ctx refs`/`ctx search` mint a "
            f"fresh anchored address — or read the current lines with "
            f"`ctx get {ref_text} --lines {a}:{b}` if the coordinates are what "
            f"you meant."
        )
    end = moved + span_len - 1
    return moved, end, f"anchor: @{want} moved L{a}:{b} → L{moved}:{end} (content unchanged)"


#: Default single-call retrieval budget (Budgets.result_tokens). Elastic
#: tail-slack and turn-carriage scaling apply only at or above this floor so
#: explicitly tightened caller/test budgets keep their exact cut points.
_DEFAULT_RESULT_TOKENS = 1200


def _effective_result_tokens(ws: Workspace | None, budget) -> int:
    """Scale single-call retrieval budget by proxy-observed turn carriage.

    When ``window.json`` reports high per-turn prompt carriage (>= 12K tokens),
    each extra ``ctx get`` pagination hop re-bills tens of thousands of prompt
    tokens. Scaling toward ``turn_retrieval_tokens`` (default 2,800) while the
    context window is below pressure halves pagination round-trips without
    exceeding the per-turn retrieval cap. Fail-open to ``budget.result_tokens``.
    """
    base = bounds.count(bounds.explicit(getattr(budget, "result_tokens", None), _DEFAULT_RESULT_TOKENS))
    if ws is None or base < _DEFAULT_RESULT_TOKENS:
        return base
    try:
        import math
        from ctx.proxywindow import budget_pct, read_window_doc

        doc = read_window_doc(getattr(ws, "root", None))
        # How full the working budget is, not the window: a 1M window must
        # not postpone trimming to 700K tokens (see ctx.proxywindow).
        pct = budget_pct(doc)
        raw_pressure = bounds.explicit(getattr(budget, "window_pressure_pct", None), 70)
        pressure = float(raw_pressure) if isinstance(raw_pressure, (int, float)) else 70.0
        if (
            isinstance(pct, (int, float))
            and not isinstance(pct, bool)
            and math.isfinite(float(pct))
            and float(pct) >= pressure
        ):
            return base
        raw_c = doc.get("turn_carriage_tokens")
        if raw_c is None:
            raw_c = doc.get("last_input_tokens")
        carriage = (
            int(raw_c)
            if isinstance(raw_c, (int, float))
            and not isinstance(raw_c, bool)
            and math.isfinite(float(raw_c))
            else 0
        )
        if carriage >= 12000:
            turn_cap = bounds.count(
                bounds.explicit(getattr(budget, "turn_retrieval_tokens", None), 2800)
            )
            if turn_cap > base:
                return min(turn_cap, max(base, carriage // 16))
    except Exception:
        pass
    return base


def _byte_window(ref_text, a: int, b: int, total: int, budget, result_tokens: int | None = None):
    """Clamp a byte range to the inline budget and address the remainder.

    `--lines` has always clamped to max_inline_lines and pointed at the next
    window; `--bytes` did not, so an oversized request went to the generic
    result-budget backstop instead -- which cuts at a line boundary, and on
    the newline-sparse content --bytes exists to serve that cut landed on the
    HEADER's own newline and deleted the whole payload. Worse, the fallback
    address dropped the selector, so the continuation offering to reach the
    rest re-read the stream as lines.

    Clamping here means the cut is the SELECTOR's, so the continuation can
    name the next window and actually advance. Under standard budgets, small
    orphan remainders (<= min(2400, 40% of cap)) are absorbed rather than
    forcing an extra retrieval turn.
    """
    # The TIGHTER of the two budgets that apply. max_inline_bytes bounds the
    # selector; the result-token budget bounds the emission, and it is
    # usually smaller. Clamping to only the first left the header saying
    # "--bytes 1:16384" over a body that bounded() had since cut to ~4.7 KB
    # -- the header describing a range the body does not contain, which is
    # the same lie in a smaller font.
    rtok = bounds.count(
        result_tokens if result_tokens is not None else getattr(budget, "result_tokens", 0)
    )
    room = bounds.budget_bytes(rtok) - _HEADER_RESERVE
    # A reserve that leaves the body less room than itself sizes nothing
    # useful: MCP maxTokens 65 left 4 bytes, and a 7,920-byte read took
    # 1,980 pages. Under that the window is the request, and the caller fits it
    # to what its page emits (`_fit_emitted`), as it does every window.
    cap = min(
        bounds.count(getattr(budget, "max_inline_bytes", 0)) or (b - a + 1),
        room if room >= _HEADER_RESERVE else (b - a + 1),
    )
    slack = min(2400, int(cap * 0.40)) if rtok >= _DEFAULT_RESULT_TOKENS else 0
    if b - a + 1 <= cap + slack:
        nxt = f"ctx get {ref_text} --bytes {b + 1}:{min(total, b + (b - a + 1))}"
        return a, b, (nxt if b < total else None)
    b = a + cap - 1
    return a, b, f"ctx get {ref_text} --bytes {b + 1}:{min(total, b + cap)}"


def _fit_window(
    flag: str, ref_text, a: int, b: int, total: int, rendered: list[str], budget,
    addr=None, result_tokens: int | None = None,
):
    """Trim a 1-based item window to what the result budget can actually hold.

    `--lines` clamped to max_inline_lines and stopped there, but 240 lines of
    a wide file still exceed the token budget -- so bounded() cut it again,
    and THAT cut belongs to nobody: the header still claimed A:B and the
    fallback continuation re-issued the same range, sending the reader back
    to a line already shown. `--bytes` learned this in round 12; `--lines`
    is the same lesson, and the selector has to own the cut for the
    continuation to advance.

    `flag` rather than a hardcoded `--lines`, because `--records` was the
    third door onto this same contract and was still open: a `--records A:B`
    covering the final record with a body over budget had no selector-level
    continuation at all, so bounded() fell back to the verbatim handle and
    the emitted `next:` re-issued the identical range -- the same truncated
    prefix, forever. One fitter for every item-window selector is what stops
    a fourth one being written; `tests/test_selector_continuation.py`
    enumerates them so a new selector fails until it is wired in here.

    Measured on the RENDERED body rather than estimated from a width, which
    is the only way the header, the body and the address agree exactly.

    `addr` spells the continuation's selector value. A continuation that
    dropped the anchor would hand back a *weaker* address than the one that
    produced it, so following the chain would silently shed verification at
    the first budget cut -- the same class of defect as dropping the selector
    itself, which is what this helper was written for.
    """
    rtok = bounds.count(
        result_tokens if result_tokens is not None else getattr(budget, "result_tokens", 0)
    )
    room = bounds.budget_bytes(rtok) - _HEADER_RESERVE
    if room <= 0:
        return b, None
    kept, used = 0, 0
    for line in rendered:
        used += len(encode_exact(line)) + 1
        if used > room:
            break
        kept += 1
    if kept >= len(rendered):
        return b, None
    if kept == 0:
        # nothing fit at all (e.g. a single oversized line) -- forcing kept=1 below
        # produced an inverted continuation range (new_b==b, so next start > next end)
        return b, None
    if rtok >= _DEFAULT_RESULT_TOKENS:
        rem_lines = len(rendered) - kept
        rem_bytes = sum(len(encode_exact(ln)) + 1 for ln in rendered[kept:])
        slack_bytes = min(2400, int(room * 0.40))
        if rem_lines <= 40 and rem_bytes <= slack_bytes:
            return b, None
    kept = max(1, kept)
    # Reached only when the window was actually trimmed (`kept < len(rendered)`
    # above), so `new_b < b <= total`: there is always a next item to address
    # and the continuation strictly advances. That is the invariant the whole
    # helper exists to hold, and it is why the trimming branch may never
    # return None -- a cut with no forward address is the loop itself.
    # The next window is as wide as this one was asked, not as the part that
    # fit: one long line narrowed a page to it, and every page after it was
    # then one line wide (282 pages for 300 lines).
    new_b = a + kept - 1
    nxt_a, nxt_b = new_b + 1, min(total, new_b + (b - a + 1))
    value = addr(nxt_a, nxt_b) if addr else f"{nxt_a}:{nxt_b}"
    return new_b, f"ctx get {ref_text} {flag} {value}"


def _next_lines(ref_text, start: int, width: int, total: int, addr=None) -> str | None:
    """The ``ctx get`` of the ``width`` lines from line ``start`` (clamped to
    ``total``), or None when ``start`` is past the end: the window after a
    page that was not cut. Such a page named no next one, so following a
    chain of continuations stopped at the first page that fit whole
    (``--lines 109:216 of 300``), and the default page of a 300-line output
    (``--lines 1:240``) named none at all; ``--bytes`` has always named the
    window after an uncut one."""
    if start > total:
        return None
    end = min(total, start + width - 1)
    value = addr(start, end) if addr else f"{start}:{end}"
    return f"ctx get {ref_text} --lines {value}"


class _Window:
    """A ``--lines`` or ``--bytes`` window a ``get`` sized, which
    :func:`_fit_emitted` narrows to what the answer EMITS.

    The window was sized on the raw bytes it reads, and a ``_HEADER_RESERVE``
    for the rest: redaction that lengthens a page (an AWS key becomes its
    longer marker), a header longer than the reserve, or a budget under it
    (MCP ``maxTokens`` 64 leaves no room at all) made ``bounded()`` cut the
    page after all. That cut belongs to nobody: ``--bytes`` named its own
    selector as ``next:`` (a loop), and ``--lines`` named the window after
    the one it was cut inside, skipping every line it did not show.

    ``render(b2)`` gives the window ``a..b2`` as its selector line, the
    header notes that depend on it, and its body; ``header[sel_at]`` is the
    selector line, and ``header[notes_at:notes_at + n_notes]`` those notes.
    ``next_item(x)`` is the item after ``x`` (None past the end); for
    ``--lines``, ``line_span(x)`` is line ``x``'s 1-based inclusive byte
    span, and ``addr`` spells a ``--lines`` value (anchored for ``repo:``).
    ``bare(b2)``, when given, renders the page without the notes it can go
    without (a capped capture's ``redacted (*)`` note), for a budget that
    cannot hold them and one byte.
    """

    __slots__ = ("a", "addr", "b", "bare", "end_of", "flag", "line_span", "n_notes",
                 "next_item", "notes_at", "render", "sel_at", "total", "width")

    def __init__(self, flag, a, b, total, sel_at, render, next_item, *,
                 line_span=None, addr=None, notes_at=None, n_notes=0, width=None,
                 end_of=None, bare=None):
        self.flag, self.a, self.b, self.total = flag, a, b, total
        self.sel_at, self.render, self.next_item = sel_at, render, next_item
        self.bare = bare
        self.line_span, self.addr = line_span, addr
        self.notes_at = notes_at if notes_at is not None else sel_at + 1
        self.n_notes = n_notes
        #: How wide the window after a narrowed page is: for ``--lines`` the
        #: width this page was asked at (None: as wide as the part shown).
        self.width = width
        #: The last item a named window starting at ``x`` may reach: a capped
        #: capture's head window stops at the head's end, short of the lines
        #: that were not stored (None: ``total``).
        self.end_of = end_of

    def value(self, x: int, y: int) -> str:
        return self.addr(x, y) if self.addr else f"{x}:{y}"

    def after(self, ref_text, b2: int, width: int) -> str | None:
        """The ``ctx get`` of the ``width`` items after ``b2``."""
        x = self.next_item(b2)
        if x is None:
            return None
        end = self.end_of(x) if self.end_of else self.total
        return f"ctx get {ref_text} {self.flag} {self.value(x, min(end, x + width - 1))}"


def _fit_emitted(ref_text, win: _Window, header: list[str], body: str, text_of, fits,
                 continuation=None):
    """Narrow ``win`` until the answer it renders fits the budget AS EMITTED,
    and name what follows the window it shows. Returns ``(header, body,
    continuation)``, or None when the window fits as it is; ``continuation``
    is the one named after the whole window.

    ``header`` and ``body`` are the window ``a..b`` as rendered;
    ``text_of(header, body)`` is the full text; ``fits(text)`` says whether
    :func:`_emit` would hand it back uncut. When not even one item fits: a
    ``--lines`` page shows its first line (the budget cuts it) and names a
    ``--bytes`` read of all of that line, then the ``--lines`` window after
    it, so no line is skipped and none is named twice in a row; a
    ``--bytes`` page has no smaller window to show: it goes without the
    notes ``win.bare`` leaves out when that lets it show one byte, and a
    header the budget cannot hold even so is an error that says so, not a
    ``next:`` naming itself."""

    def page(b2: int, render=win.render) -> tuple[list[str], str]:
        sel, notes, body = render(b2)
        hdr = list(header)
        hdr[win.sel_at] = sel
        hdr[win.notes_at:win.notes_at + win.n_notes] = notes
        return hdr, body

    if fits(text_of(header, body)):  # the window as rendered, ``a..b``
        return None
    width = win.b - win.a + 1
    for render in (win.render, win.bare):
        if render is None or not fits(text_of(*page(win.a, render))):
            continue
        if render is win.bare:  # the whole window, if it fits without the notes
            whole = page(win.b, render)
            if fits(text_of(*whole)):
                return (*whole, continuation)
        lo, hi = win.a, win.b  # lo fits, hi does not
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if fits(text_of(*page(mid, render))):
                lo = mid
            else:
                hi = mid
        hdr, body = page(lo, render)
        return hdr, body, win.after(ref_text, lo, win.width or (lo - win.a + 1))
    hdr, body = page(win.a, win.bare or win.render)  # the least it needs, for the error
    if win.line_span is None:
        need = len(encode_exact(text_of(hdr, "")))
        raise RetrievalError(
            f"{ref_text} {win.flag} {win.a}:{win.b}: the result budget cannot hold this "
            f"answer's header and one byte ({fmt_int(need)} bytes before any); ask with a "
            "larger budget (MCP maxTokens, [budgets] result_tokens)")
    p, q = win.line_span(win.a)
    continuation = f"ctx get {ref_text} --bytes {p}:{q} (all of L{win.a})"
    then = win.after(ref_text, win.a, win.width or width)
    if then:
        continuation += f", then {then}"
    return hdr, body, continuation


def _edge_masked_lines(data: bytes, all_lines: list[str], a: int, b: int, policy) -> list[str]:
    """Lines ``a..b`` of in-memory ``data`` for display, with a secret that
    crosses the window's edges blanked at the same width (``all_lines``
    itself, which anchors are minted from, is left untouched). Identity --
    the same list slice -- when nothing crosses."""
    start = 0
    for _ in range(a - 1):
        start = data.find(b"\n", start) + 1
    end = start
    for _ in range(b - a + 1):
        nl = data.find(b"\n", end)
        end = len(data) if nl < 0 else nl + 1
    masked = edge_masked_bytes(lambda x, y: data[x:y], start, end, len(data), policy)
    shown = all_lines[a - 1: b]
    if masked == data[start:end].decode("utf-8", "replace"):
        return shown
    out = index_lines(masked)
    return out if len(out) == len(shown) else shown


def get(store: Store, ws: Workspace, ref_text: str, selector: "Selector") -> str:
    """Exact bounded slice; see :func:`_get`. Range edges and clips honour
    the target workspace's redaction policy."""
    return _get(store, ws, ref_text, selector)


def _get(
    store: Store,
    ws: Workspace,
    ref_text: str,
    selector: Selector,
) -> str:
    """Exact bounded slice with provenance. Oversized requests return a
    bounded preview plus continuation coordinates (never silent flooding)."""
    from ctx.textutil import redaction_scope

    ref = _parse(ref_text)
    with _routed_workspace(store, ws, ref) as (routed_store, routed_ws):
        with redaction_scope(routed_ws.config.redaction):
            return _get_routed(routed_store, routed_ws, ref, ref_text, selector)


def _get_routed(
    store: Store,
    ws: Workspace,
    ref: Any,
    ref_text: str,
    selector: Selector,
) -> str:
    budget = ws.config.budgets
    eff_rtok = _effective_result_tokens(ws, budget)

    label: str
    data: bytes
    divergence: str | None = None

    # Whether the bytes behind this address can change under it. Only repo:
    # names a live worktree file; run:, blob: and snapshot: name content the
    # store has frozen. Anchors are minted for the mutable kind alone -- an
    # address that cannot go stale does not need a staleness check, and paying
    # for one on every immutable line span would be pure window tax.
    mutable = ref.kind == "repo"

    capmap: CapMap | None = None  # a capped run stream (ctx.capture)
    fast_lines: tuple[str, int] | None = None  # (blob_hash, total_lines)
    fast_lines_raw = 0
    fast_bytes: tuple[str, int] | None = None  # (blob_hash, total_bytes)

    # A selector combination that will end up needing the FULL decoded blob
    # regardless of ref kind: json-pointer (JSON parse) and records (must
    # scan every line to index non-blank records). Line-index/byte-range
    # fast paths below are only ever eligible when neither is requested —
    # this mirrors the priority the render dispatch below already uses
    # (json_pointer > records > bytes > lines), so no selector combination
    # changes behavior, only which path avoids a redundant full read.
    #
    # An anchored --lines joins them: verifying content that is where it was
    # needs only the window, but RELOCATING content that moved needs the whole
    # file to search. Deciding per outcome would make the fast path's
    # eligibility depend on a result it has not computed yet, so an anchor
    # simply opts out of seeking. It costs a full read on the one selector
    # that asked to be checked, and keeps verification uniform across every
    # ref kind rather than strong on some addresses and absent on others.
    needs_full_scan = (
        selector.json_pointer is not None
        or selector.part is not None
        or selector.records is not None
        or selector.lines_anchor is not None
    )

    if ref.kind == "run":
        manifest = store.get_manifest(ref.id or "")
        if manifest.get("schema") != "ctx.invocation/v1" or not isinstance(manifest.get("streams"), dict):
            raise RetrievalError(
                f"expected run:<id> (ctx.invocation/v1), got {manifest.get('schema') or 'unknown'!r}"
            )
        short = short_id(manifest["id"])
        stream = ref.stream or "stdout"
        meta = manifest["streams"].get(stream)
        if meta is None:
            raise RetrievalError(f"run:{short} has no stream {stream!r}")
        blob_hash = str(meta["blob"]).removeprefix("sha256:")
        label = f"run:{short}#{stream}"
        is_octet_stream = str(meta["mediaType"]).startswith("application/octet-stream")
        capmap = CapMap.of(meta)
        if capmap is not None and (needs_full_scan or selector.symbol is not None
                                   or selector.span is not None
                                   or (is_octet_stream and selector.bytes is None)):
            # Record numbers, JSON documents, anchors and symbols all need
            # the whole stream; a capped one is missing its middle.
            raise RetrievalError(
                f"run:{short}#{stream} is a capped capture (its middle was not "
                "stored: " + capmap.gap_text() + "); only --lines and --bytes "
                "address it, in the original stream's numbering")
        if selector.span is not None:
            data = b""  # span resolution reads only what it needs
        elif not needs_full_scan and selector.bytes is not None:
            # Byte-range selector: seek instead of loading the whole stream.
            fast_bytes = (blob_hash, int(meta["bytes"]))
            data = b""
        elif not needs_full_scan and not is_octet_stream:
            # Line-index fast path: touch only the requested byte range.
            # Covers both an explicit --lines and the implicit default view
            # (head lines) — both end up in the same "lines" render branch
            # below, so both are eligible.
            fast_lines = (blob_hash, int(meta["lines"]))
            fast_lines_raw = int(meta["bytes"])
            data = b""
        else:
            data = store.get_blob(blob_hash)
    elif ref.kind in ("blob", "snapshot"):
        if ref.kind == "snapshot":
            manifest = store.get_manifest(ref.id or "")
            if manifest.get("schema") != "ctx.snapshot/v1" or "blob" not in manifest:
                raise RetrievalError(
                    f"expected snapshot:<id> (ctx.snapshot/v1), got {manifest.get('schema') or 'unknown'!r}"
                )
            data = store.get_blob(str(manifest["blob"]).removeprefix("sha256:"))
            label = f"snapshot:{short_id(manifest['id'])} ({manifest.get('path', '?')})"
            # Label divergence when the current worktree differs (SPEC §15).
            # (Needs the full blob either way, to diff byte-for-byte against
            # the live file — no fast path applies here.)
            try:
                current = ws.confine(str(manifest["path"])).read_bytes()
                if current != data:
                    divergence = "current worktree file differs from this snapshot"
            except Exception:
                divergence = "file no longer present in worktree"
        else:
            blob_id = store.resolve_id(ref.id or "", kinds=("blob",))
            label = f"blob:{short_id(blob_id)}"
            if selector.span is not None:
                data = b""
            elif not needs_full_scan and selector.bytes is not None:
                fast_bytes = (blob_id, store.blob_path(blob_id).stat().st_size)
                data = b""
            elif (
                not needs_full_scan
                and selector.symbol is None
                and b"\x00" not in _peek_blob(store, blob_id)
            ):
                idx = store.line_index(blob_id)
                fast_lines = (blob_id, max(0, len(idx) - 1))
                fast_lines_raw = int(idx[-1]) if idx else 0
                data = b""
            else:
                data = store.get_blob(blob_id)
    elif ref.kind == "repo":
        if not ref.path:
            raise RetrievalError("get repo: requires a file path (repo:<path>)")
        snap = snapshot_file(store, ws, ref.path)
        data = store.get_blob(str(snap["blob"]).removeprefix("sha256:"))
        label = f"repo:{ref.path} (snapshot:{short_id(snap['id'])})"
    else:
        raise RetrievalError(f"cannot get reference kind {ref.kind!r}")

    header = [f"[ctx get {label}]"]
    body: str
    continuation: str | None = None
    lines_handle: str | None = None
    win: _Window | None = None  # a --lines/--bytes window, fitted to its emission

    if selector.snapcompact and selector.span is not None:
        # Declared, not silent (same house rule the --symbol/anchor
        # combination below enforces): --span resolves and returns through
        # its own path (`_resolve_span`, never reaching the snapcompact
        # rendering below), so silently accepting the flag here would make
        # `--span X --snapcompact` a no-op that looks like it worked.
        raise RetrievalError(
            "--snapcompact cannot be combined with --span: a span already "
            "names a fixed rendering. Use --lines/--bytes/--records/"
            "--json-pointer or --symbol instead."
        )

    if selector.span is not None:
        # A span names a region of ONE artifact; it is honoured only on the
        # artifact the reference names, so `ctx get run:A --span S` can never
        # read a span minted over some other blob (a snapshot, say).
        span_blob = str(store.get_span(selector.span)["blob"]).removeprefix("sha256:")
        if ref.kind == "run":
            owned = {str(m.get("blob", "")).removeprefix("sha256:")
                     for m in (manifest.get("streams") or {}).values()}
        elif ref.kind == "blob":
            owned = {blob_id}
        elif ref.kind == "snapshot":
            owned = {str(manifest["blob"]).removeprefix("sha256:")}
        else:
            owned = {str(snap["blob"]).removeprefix("sha256:")}
        if span_blob not in owned:
            raise RetrievalError(
                f"span {selector.span} does not belong to {label}; use the reference "
                "the digest printed with it")
        result = _resolve_span(store, ws, ref_text, label, selector.span)
        record_telemetry(store, "get", len(data) if data else 0, len(encode_exact(result)),
                         ref=ref_text)
        return result

    if selector.symbol is not None:
        # --symbol REPLACES the line range, so an anchor supplied alongside it
        # describes a range that is about to be discarded. Ignoring it would
        # leave the caller holding an address that looks verified and is not --
        # the precise failure anchors exist to remove, reintroduced by a
        # selector combination rather than by an edit.
        if selector.lines_anchor is not None:
            raise RetrievalError(
                "--symbol resolves its own line range, so it cannot be combined "
                f"with an anchored --lines A:B@{selector.lines_anchor}. Use one "
                "or the other: --symbol to look the range up now, or the "
                "anchored range to verify a range you already hold."
            )
        if fast_lines is not None:
            data = store.get_blob(fast_lines[0])
            fast_lines = None
        if fast_bytes is not None:
            data = store.get_blob(fast_bytes[0])
            fast_bytes = None
        span = _python_symbol_span(data.decode("utf-8", "replace"), selector.symbol)
        if span is None:
            raise RetrievalError(
                f"symbol {selector.symbol!r} not found (Python ast parser; "
                "for other languages use ctx search + --lines)"
            )
        header.append(f"symbol: {selector.symbol} → lines {span[0]}:{span[1]}")
        # Rebuilt as a line selector, but RENDER settings survive the rewrite:
        # dropping `hashlines` here would make `--symbol foo --hashlines` a
        # silently ignored flag. `lines_anchor` deliberately does not survive --
        # the anchor described the caller's own range, and the range has just
        # been replaced by one the symbol resolver chose.
        selector = Selector(
            lines=span, hashlines=selector.hashlines, snapcompact=selector.snapcompact
        )

    if selector.part is not None:
        from ctx.containers import ContainerError, _shell_part_arg, extract_part

        part_budget = bounds.budget_bytes(eff_rtok) - _HEADER_RESERVE
        if part_budget < 512:
            part_budget = 512
        try:
            part_label, body, next_part = extract_part(
                data,
                selector.part,
                policy=ws.config.redaction,
                max_lines=budget.max_inline_lines,
                max_bytes=part_budget,
            )
        except ContainerError as e:
            recovered_part = None
            if b"\x00" not in data[:4096]:
                from ctx.digest import strip_line_number_wrapper

                cleaned = strip_line_number_wrapper(data.decode("utf-8", "replace"))
                if cleaned is not None:
                    try:
                        recovered_part = extract_part(
                            cleaned.encode("utf-8"),
                            selector.part,
                            policy=ws.config.redaction,
                            max_lines=budget.max_inline_lines,
                            max_bytes=part_budget,
                        )
                    except ContainerError:
                        recovered_part = None
            if recovered_part is None:
                raise RetrievalError(str(e)) from None
            part_label, body, next_part = recovered_part
        header.append(f"selector: --part {part_label}")
        if next_part:
            continuation = f"ctx get {ref_text} --part {_shell_part_arg(next_part)}"
    elif selector.json_pointer is not None:
        from ctx.textutil import loads_fast

        raw_text = data.decode("utf-8", "replace")
        try:
            doc = loads_fast(raw_text)
        except json.JSONDecodeError as e:
            from ctx.digest import strip_line_number_wrapper

            cleaned = strip_line_number_wrapper(raw_text)
            if cleaned is None:
                raise RetrievalError(f"content is not JSON: {e}") from e
            try:
                doc = loads_fast(cleaned)
            except json.JSONDecodeError:
                raise RetrievalError(f"content is not JSON: {e}") from e
        # RFC 6901 via the one implementation (ctx.textutil.json_pointer).
        # This used to short-circuit `pointer in ("", "/")` to the whole
        # document — but "/" is the member with the EMPTY-STRING key, not
        # the root — and `lstrip("/")` collapsed "//a" to "/a".
        from ctx.textutil import JsonPointerError, json_pointer

        pointer = selector.json_pointer
        try:
            node: Any = json_pointer(doc, pointer)
        except JsonPointerError as e:
            raise RetrievalError(f"json-pointer not found: {pointer} ({e})") from None
        header.append(f"selector: --json-pointer {pointer or '/'}")
        body = json.dumps(node, indent=2, sort_keys=True, ensure_ascii=False)
    elif selector.records is not None:
        from ctx.digest import strip_line_number_wrapper

        a, b = selector.records
        raw_text = data.decode("utf-8", "replace")
        rec_text = raw_text
        cleaned = strip_line_number_wrapper(raw_text)
        if cleaned is not None:
            # Normalize numbered JSONL/record streams (captured via host read
            # tools) so `--records` addresses actual records rather than banner
            # lines or `N: ` prefixes.
            sample = [ln.strip() for ln in cleaned.splitlines() if ln.strip()][:5]
            if sample and all(ln[:1] in "{[" for ln in sample):
                from ctx.textutil import loads_fast

                try:
                    for ln in sample:
                        loads_fast(ln)
                    rec_text = cleaned
                except json.JSONDecodeError:
                    pass
        lines = [ln for ln in rec_text.splitlines() if ln.strip()]
        # Third door onto the contract _window now owns: a start past the
        # record count returned an empty body under a header claiming the
        # range, and exited 0.
        a, b = _window("records", a, b, len(lines), "records")
        rendered = lines[a - 1 : b]
        # Fit BEFORE the header is written, so the header reports the range
        # actually shown. Writing it first is how `--lines` originally came
        # to claim a range wider than its own body.
        b, fit_next = _fit_window(
            "--records", ref_text, a, b, len(lines), rendered, budget, result_tokens=eff_rtok
        )
        rendered = rendered[: b - a + 1]
        if fit_next:
            continuation = fit_next
        elif b < len(lines):
            continuation = f"ctx get {ref_text} --records {b + 1}:{min(len(lines), b + (b - a + 1))}"
        header.append(f"selector: --records {a}:{b} of {fmt_int(len(lines))}")
        body = "\n".join(rendered)
    elif selector.bytes is not None:
        a, b = selector.bytes
        if fast_bytes is not None and capmap is not None:
            a, b, body, continuation, win = _capped_bytes(
                store, ws, ref_text, fast_bytes[0], capmap, a, b, budget, eff_rtok, header)
        else:
            if fast_bytes is not None:
                total_b = fast_bytes[1]
                read = blob_reader(store, fast_bytes[0])
            else:
                total_b = len(data)
                read = lambda x, y: data[x:y]  # the in-memory door, same contract
            a, b = _window("bytes", a, b, total_b, "bytes")
            a, b, continuation = _byte_window(
                ref_text, a, b, total_b, budget, result_tokens=eff_rtok
            )

            def render_bytes(b2: int, a=a, total_b=total_b, read=read):
                # decode_exact, not errors="replace": --bytes is THE exact-bytes
                # escape hatch (it is what this module tells callers to use for
                # binary content), and "replace" turned every undecodable byte
                # into a 3-byte U+FFFD -- neither the same bytes nor even the
                # same LENGTH, through the tool's own exactness interface. A
                # secret crossing either edge is blanked at the same width.
                return (f"selector: --bytes {a}:{b2} of {fmt_int(total_b)}", [],
                        edge_masked_bytes(read, a - 1, b2, total_b, ws.config.redaction,
                                          exact=True))

            sel, _, body = render_bytes(b)
            header.append(sel)
            win = _Window("--bytes", a, b, total_b, len(header) - 1, render_bytes,
                          lambda x, n=total_b: x + 1 if x < n else None)
    else:
        if fast_lines is not None and capmap is not None:
            body, continuation, win = _capped_lines(
                store, ws, ref_text, fast_lines[0], capmap, selector, budget, eff_rtok, header)
        elif fast_lines is not None:
            blob_hash, total = fast_lines
            a, b = selector.lines if selector.lines is not None else (1, total)
            if selector.lines is None:
                b = min(total, ws.config.budgets.max_inline_lines)
            if total == 0 and selector.lines is None:
                # An empty file or stream is a complete answer. Every path
                # through _window refused it ("selects nothing"), so `ctx
                # get` could not return an empty blob at all -- and the
                # refusal suggested `--lines 1:1`, which refused again.
                header.append("selector: --lines 1:0 of 0 (empty)")
                body = ""
            else:
                # bounds.span, not a lone `min(b, total)`: only the END was
                # clamped, so a START past EOF printed a self-contradictory
                # header (start > total) over a silently empty body and
                # still exited 0. An empty span is empty, and says so.
                a, b = _window("lines", a, b, total, "lines")
                if b - a + 1 > budget.max_inline_lines:
                    b = a + budget.max_inline_lines - 1
                    continuation = f"ctx get {ref_text} --lines {b + 1}:{min(total, b + budget.max_inline_lines)}"
                asked = b - a + 1
                idx = store.line_index(blob_hash)
                # Edge-aware: a secret crossing the window's first or last
                # line boundary (a private-key block) is blanked, same width.
                all_lines = index_lines(edge_masked_bytes(
                    blob_reader(store, blob_hash), int(idx[a - 1]), int(idx[b]),
                    int(idx[-1]) if len(idx) else 0, ws.config.redaction))
                rendered = anchors.render_window(all_lines, a, tagged=selector.hashlines)
                b, fit_next = _fit_window(
                    "--lines", ref_text, a, b, total, rendered, budget, result_tokens=eff_rtok
                )
                if fit_next:
                    continuation = fit_next
                    rendered = rendered[: b - a + 1]
                elif continuation is None:
                    continuation = _next_lines(ref_text, b + 1, b - a + 1, total)

                def render_fast(b2: int, a=a, total=total, rendered=rendered):
                    return (f"selector: --lines {a}:{b2} of {fmt_int(total)}", [],
                            "\n".join(rendered[: b2 - a + 1]))

                sel, _, body = render_fast(b)
                header.append(sel)
                win = _Window("--lines", a, b, total, len(header) - 1, render_fast,
                              lambda x, n=total: x + 1 if x < n else None,
                              line_span=lambda x, idx=idx: (int(idx[x - 1]) + 1, int(idx[x])),
                              width=asked)
        else:
            if b"\x00" in data[:8192]:
                raise RetrievalError("binary content: use --bytes A:B for exact slices")
            all_lines = index_lines(data.decode("utf-8", "replace"))
            if selector.lines is None and not all_lines:
                header.append("selector: --lines 1:0 of 0 (empty)")
                body = ""
            else:
                if selector.lines is None:
                    a, b = 1, min(len(all_lines), ws.config.budgets.max_inline_lines)
                else:
                    a, b = selector.lines
                # Anchor resolution runs BEFORE the range is clamped. An edit that
                # deleted lines can leave an anchored address pointing past the new
                # end of file, and _window refuses a start past the end -- so
                # clamping first would answer "that range selects nothing" about
                # content that is still in the file, three lines up. The address
                # names content; where that content currently sits is the answer,
                # not a precondition for looking.
                if selector.lines_anchor is not None:
                    a, b, moved = _resolve_anchor(
                        all_lines, a, b, selector.lines_anchor, ref_text
                    )
                    if moved:
                        header.append(moved)
                # Second door onto the same contract: this path clamped only the
                # END too, so `--lines 1000:5` on a 5-line file printed the header
                # "--lines 1000:5 of 5" -- a range whose start exceeds its own
                # total -- over an empty body, and exited 0.
                a, b = _window("lines", a, b, len(all_lines), "lines")
                # How this ref spells a --lines value. A mutable target (repo:)
                # mints the anchor of the window being addressed, so every address
                # this call emits -- the selector it echoes and any continuation it
                # offers -- is verifiable when it comes back. Immutable targets
                # mint nothing: their bytes cannot move, and the nine characters
                # would buy a guarantee the ref kind already gives for free.
                def _addr(x: int, y: int) -> str:
                    if not mutable:
                        return f"{x}:{y}"
                    return anchors.format_span(x, y, anchors.anchor(all_lines[x - 1 : y]))

                if b - a + 1 > budget.max_inline_lines:
                    b = a + budget.max_inline_lines - 1
                    nxt_b = min(len(all_lines), b + budget.max_inline_lines)
                    continuation = f"ctx get {ref_text} --lines {_addr(b + 1, nxt_b)}"
                asked = b - a + 1
                rendered = anchors.render_window(
                    _edge_masked_lines(data, all_lines, a, b, ws.config.redaction),
                    a, tagged=selector.hashlines,
                )
                b, fit_next = _fit_window(
                    "--lines", ref_text, a, b, len(all_lines), rendered, budget,
                    addr=_addr, result_tokens=eff_rtok,
                )
                if fit_next:
                    continuation = fit_next
                    rendered = rendered[: b - a + 1]
                elif continuation is None:
                    continuation = _next_lines(
                        ref_text, b + 1, b - a + 1, len(all_lines), addr=_addr
                    )

                n_all = len(all_lines)

                def render_mem(b2: int, a=a, rendered=rendered, n=n_all):
                    return (f"selector: --lines {_addr(a, b2)} of {fmt_int(n)}", [],
                            "\n".join(rendered[: b2 - a + 1]))

                def line_span(x: int) -> tuple[int, int]:
                    start = 0
                    for _ in range(x - 1):
                        start = data.find(b"\n", start) + 1
                    nl = data.find(b"\n", start)
                    return start + 1, len(data) if nl < 0 else nl + 1

                header.append(render_mem(b)[0])
                win = _Window("--lines", a, b, n_all, len(header) - 1, render_mem,
                              lambda x, n=n_all: x + 1 if x < n else None,
                              line_span=line_span, addr=_addr, width=asked)
                # The budget-truncation fallback address, resolved. `selector.lines`
                # holds what the CALLER asked for, which after a relocation is the
                # range the content has just been shown to have left -- so the one
                # address emitted when the token budget cuts the body would send the
                # reader back to coordinates this very call reported as stale.
                lines_handle = f"{ref_text} --lines {_addr(a, b)}"
                body = "\n".join(rendered)

    if selector.snapcompact and body:
        # Opt-in transport swap (docs/ARCHITECTURE.md, Delivery plane): the
        # slice is already fully selected and budget-fitted above by the
        # ordinary text path -- this only changes how it leaves the tool,
        # not what it contains or how much of it there is. Render exactly
        # that bounded text, store the PNG as a blob (the store's existing
        # binary-artifact path, SPEC §12), and hand back its `blob:` ref
        # instead of the text itself. The caller still has to separately
        # fetch the bytes and attach them as vision input -- ctx has no
        # channel of its own to hand a model an image inline.
        from ctx.snapcompact import SnapcompactUnavailable, estimate_savings, render_text_to_png

        try:
            png_bytes = render_text_to_png(body)
            stats = estimate_savings(body)
        except SnapcompactUnavailable as e:
            raise RetrievalError(str(e)) from e
        blob_hash = store.put_blob(png_bytes)
        header.append(
            f"snapcompact: blob:{short_id(blob_hash)} (image/png, "
            f"{stats['image_width_px']}x{stats['image_height_px']}px, "
            f"cell {stats['cell_width_px']}x{stats['cell_height_px']}px/char, "
            f"~{fmt_int(stats['image_tokens'])} image tokens vs "
            f"~{fmt_int(stats['raw_tokens'])} raw text tokens (est.) "
            f"[UNVERIFIED transcription fidelity — see ctx.snapcompact])"
        )
        body = (
            f"ctx get blob:{short_id(blob_hash)} --bytes 1:{len(png_bytes)}\n"
            "(fetch the rendered PNG bytes above and pass them as an `image` "
            "content block -- not as text)"
        )

    if divergence:
        header.append(f"divergence: {divergence}")
    # The budget-truncation fallback address must carry the SELECTOR, not
    # just the ref. Without it an over-budget `--bytes A:B` emitted
    # "next: ctx get run:<id>#stdout" -- an address that re-reads the whole
    # stream as lines, so the bytes the caller asked for became unreachable
    # through the very continuation offering to reach them.
    handle = ref_text
    if lines_handle is not None:
        handle = lines_handle
    elif selector.bytes is not None:
        handle = f"{ref_text} --bytes {selector.bytes[0]}:{selector.bytes[1]}"
    elif selector.records is not None:
        handle = f"{ref_text} --records {selector.records[0]}:{selector.records[1]}"
    elif selector.part is not None:
        from ctx.containers import _shell_part_arg

        handle = f"{ref_text} --part {_shell_part_arg(selector.part)}"
    elif selector.json_pointer is not None:
        # was falling through to the bare ref, dropping --json-pointer from the continuation
        handle = f"{ref_text} --json-pointer {selector.json_pointer}"
    elif selector.lines is not None:
        # --lines was the one selector this fix skipped when it was written,
        # so an over-budget `--lines A:B` emitted "next: ctx get <ref>" --
        # an address that re-reads the stream from line 1. The continuation
        # offering to reach the rest sent the reader back to the start.
        handle = f"{ref_text} --lines {selector.lines[0]}:{selector.lines[1]}"
    def text_of(hdr: list[str], bdy: str) -> str:
        return "\n".join(hdr) + "\n" + bdy

    def tokens_of(text: str) -> int:
        """The budget the answer is emitted under: past the default, a page
        a little over it is let through whole rather than cut."""
        if eff_rtok >= _DEFAULT_RESULT_TOKENS and selector.json_pointer is None and not selector.snapcompact:
            raw_bytes = len(encode_exact(text))
            if raw_bytes <= bounds.budget_bytes(eff_rtok) + 2464:
                return max(eff_rtok, (raw_bytes + 67) // 4)
        return eff_rtok

    exact = selector.bytes is not None
    if win is not None and not selector.snapcompact:
        # The window was sized on the raw bytes it reads; the budget applies
        # to what it emits (redacted, with its redaction line). Narrowed
        # here to that, the selector owns the cut and `next:` advances.
        fitted = _fit_emitted(
            ref_text, win, header, body, text_of,
            lambda text: len(encode_exact(_emitted(ws, text, exact=exact)))
            <= bounds.budget_bytes(tokens_of(text)),
            continuation,
        )
        if fitted is not None:
            header, body, continuation = fitted
    full_text = text_of(header, body)
    result = _emit(ws, full_text, tokens_of(full_text), continuation,
                   handle=handle, exact=exact)
    if fast_lines is not None:
        raw_len = fast_lines_raw
    elif fast_bytes is not None:
        raw_len = fast_bytes[1]
    else:
        raw_len = len(data)
    record_telemetry(store, "get", raw_len, len(encode_exact(result)), ref=ref_text)
    return result


def _capped_note(cm: CapMap) -> str:
    return (f"capture: capped · stored {cm.kept_text()} of {fmt_int(cm.total_lines)} "
            f"lines; not stored: {cm.gap_text()}")


def _capped_lines(store, ws, ref_text, blob_hash, cm: CapMap, selector, budget, eff_rtok,
                  header: list[str]) -> tuple[str, str | None, _Window]:
    """``--lines`` on a capped run stream, in the ORIGINAL stream's line
    numbers. One stored segment (head or tail) per answer: a range that
    starts in the dropped middle starts at the tail and says so; a range
    that runs into it stops at the end of the head and continues at the
    tail. A range wholly inside the middle is refused, never shown as
    something else."""
    total = cm.total_lines
    if selector.lines is None:
        a = 1 if cm.head_lines else cm.tail_first
        b = a + budget.max_inline_lines - 1
    else:
        a, b = selector.lines
    a, b = _window("lines", a, b, total, "lines")
    header.append(_capped_note(cm))
    gap_a, gap_b = cm.gap
    if cm.blob_line(a) is None:
        if not cm.tail_lines or b < cm.tail_first:
            raise RetrievalError(
                f"--lines {a}:{b} of {ref_text} lies in the dropped middle of a capped "
                f"capture: {cm.gap_text()} were not stored. Stored: {cm.kept_text()}.")
        header.append(f"note: lines {a}:{cm.tail_first - 1} were not stored; "
                      f"showing from L{cm.tail_first}")
        a = cm.tail_first
    in_head = a <= cm.head_lines
    seg_end = cm.head_lines if in_head else cm.last_line
    # The width the page was asked at, before the head's end clamps it: the
    # window after the head is the tail's, as wide as the request.
    asked = min(b, a + budget.max_inline_lines - 1) - a + 1
    if b > seg_end:
        if in_head and gap_b >= gap_a:
            header.append(f"note: lines {gap_a}:{min(b, gap_b)} were not stored")
        b = seg_end
    b = min(b, a + budget.max_inline_lines - 1)
    # The head's last line when the capture cut it and its end is stored at
    # the tail's start: a head page shows only its head part.
    cut = cm.head_lines if in_head and cm.tail_lines and cm.tail_first == cm.head_lines else None
    blob_a = cm.blob_line(a, prefer_tail=not in_head)
    blob_b, b0 = blob_a + (b - a), b  # stored line blob_b is original line b0
    idx = store.line_index(blob_hash)
    raw = blob_reader(store, blob_hash)
    spans = cm.cut_spans(raw, ws.config.redaction)
    first_byte = int(idx[blob_a - 1])  # the window's first stored byte
    all_lines = index_lines(edge_masked_bytes(
        blanked_read(raw, spans), first_byte, int(idx[blob_b]),
        int(idx[-1]) if len(idx) else 0, ws.config.redaction))
    rendered = anchors.render_window(all_lines, a, tagged=selector.hashlines)
    # A window named inside the head stops at the head's end: past it the
    # lines were not stored, and a window running into them carries the gap's
    # note on every page.
    b, continuation = _fit_window(
        "--lines", ref_text, a, b, seg_end, rendered, budget, result_tokens=eff_rtok)
    rendered = rendered[: b - a + 1]

    def render(b2: int) -> tuple[str, list[str], str]:
        notes = _cut_line_notes(cm, a, b2, in_head, ref_text)
        blanked = cm.blanked_note(spans, first_byte, int(idx[blob_b - (b0 - b2)]))
        return (f"selector: --lines {a}:{b2} of {fmt_int(total)}",
                notes + ([blanked] if blanked else []), "\n".join(rendered[: b2 - a + 1]))

    def next_line(x: int) -> int | None:
        if cm.blob_line(x + 1) is not None:
            return x + 1
        return cm.tail_first if cm.tail_lines and x < cm.tail_first else None

    def line_span(x: int) -> tuple[int, int]:
        """Line ``x``'s bytes in the ORIGINAL stream's offsets, which
        ``--bytes`` on a capped capture takes: for the line the head's cut
        fell in, from its start in the head to its end in the tail (the
        ``--bytes`` pages skip the dropped middle and say so)."""
        bl = cm.blob_line(x, prefer_tail=not in_head or x == cut)
        if bl is None:  # the window's lines are stored ones: not reached
            raise RetrievalError(f"L{x} of {ref_text} was not stored: {cm.gap_text()}")
        p, q = int(idx[bl - 1]) + 1, int(idx[bl])
        if bl <= cm.head_lines:
            return p, min(q, cm.head_bytes)
        shift = cm.tail_start - cm.head_bytes - cm.added - 1
        return (1 + int(idx[x - 1]) if x == cut else p + shift), q + shift

    sel, notes, body = render(b)
    header.insert(1, sel)
    notes_at = len(header)
    header.extend(notes)
    if in_head and b == cm.head_lines:
        # A window named in the head stops at its end, so a page that ends
        # there may have been asked narrower than it was first named: the
        # tail's window after it is a whole page at least.
        asked = max(asked, budget.max_inline_lines)
    win = _Window("--lines", a, b, total, 1, render, next_line, line_span=line_span,
                  notes_at=notes_at, n_notes=len(notes), width=asked,
                  end_of=lambda x: cm.head_lines if x < cm.tail_first else cm.last_line)
    if continuation is None and b == cut:
        # A page that ends at the cut line has shown only its head part: it
        # names a read of all of that line, then the window after it, as a
        # page whose line is too long to show does.
        p, q = line_span(b)
        continuation = f"ctx get {ref_text} --bytes {p}:{q} (all of L{b})"
        then = win.after(ref_text, b, asked)
        if then:
            continuation += f", then {then}"
    elif continuation is None:
        continuation = win.after(ref_text, b, asked)
    return body, continuation, win


def _cut_line_notes(cm: CapMap, a: int, b: int, in_head: bool, ref_text: str) -> list[str]:
    """Say so when a shown line is only part of an original line: the head
    was cut inside its last line, or the tail starts inside its first."""
    notes = []
    h = cm.head_lines
    if in_head and cm.added and a <= h <= b:
        if cm.tail_lines and cm.tail_first == h:
            notes.append(
                f"note: L{h} was cut by the capture: shown up to byte {cm.head_bytes:,}; "
                f"its end is stored from byte {cm.tail_start:,} (ctx get {ref_text} "
                f"--bytes {cm.tail_start}:{cm.total_bytes}), and bytes "
                f"{cm.head_bytes + 1:,}-{cm.tail_start - 1:,} of it were not stored")
        else:
            notes.append(f"note: L{h} was cut by the capture after byte {cm.head_bytes:,}; "
                         "the rest of it was not stored")
    if (not in_head and cm.tail_lines and not cm.c.get("tailStartsLine", True)
            and a <= cm.tail_first <= b):
        notes.append(f"note: L{cm.tail_first} is shown from byte {cm.tail_start:,} of the "
                     "stream; its beginning was not stored")
    return notes


def _capped_bytes(store, ws, ref_text, blob_hash, cm: CapMap, a, b, budget, eff_rtok,
                  header: list[str]):
    """``--bytes`` on a capped run stream, in the original stream's byte
    offsets; the same one-segment rule as :func:`_capped_lines`.

    ``next:`` is always the window after the last byte the page shows, as
    wide as the page was asked, where the byte after the head's last is the
    tail's first (``next_byte``); a window named inside the head stops at
    its last stored byte. After a page that ends at the head's last byte,
    the tail's window reaches as far as the request asked and is
    ``[budgets] max_inline_bytes`` wide at least: ``1:8144`` named
    ``8144:8144`` when only the request's end counted, and the tail was read
    a byte a page. The page that ended at the head's last byte used to name
    the tail only when its own request ran past it, so once a small budget
    had narrowed the first page (MCP ``maxTokens`` 64: ``--bytes 1:52``,
    then ``53:104`` ...), the chain stopped at the head's end and never
    reached the tail."""
    total = cm.total_bytes
    a, b = _window("bytes", a, b, total, "bytes")
    header.append(_capped_note(cm))
    if cm.orig_byte_to_blob(a) is None:
        if not cm.tail_bytes or b < cm.tail_start:
            raise RetrievalError(
                f"--bytes {a}:{b} of {ref_text} lies in the dropped middle of a capped "
                f"capture: bytes {cm.head_bytes + 1}:{cm.tail_start - 1} were not stored.")
        header.append(f"note: bytes {a}:{cm.tail_start - 1} were not stored; "
                      f"showing from byte {cm.tail_start}")
        a = cm.tail_start
    in_head = a <= cm.head_bytes
    seg_end = cm.head_bytes if in_head else total
    to_tail = in_head and bool(cm.tail_bytes)

    def next_byte(x: int) -> int | None:
        if x < seg_end:
            return x + 1
        return cm.tail_start if to_tail else None

    asked_b = b
    # Said on the page that reaches the head's end, not on one the budget
    # narrowed short of it, which names the rest of the head as its next.
    gap_note = (f"note: bytes {seg_end + 1}:{min(b, cm.tail_start - 1)} were not stored"
                if in_head and b > seg_end else None)
    b = min(b, seg_end)
    a, b, _ = _byte_window(ref_text, a, b, total, budget, result_tokens=eff_rtok)
    # The width this page was asked at, which the window after a page the
    # budget narrows keeps (the first page of a read across the dropped
    # middle carries its note, and every page after it was that narrow).
    asked = b - a + 1
    continuation = None
    width = asked
    if b == seg_end and to_tail:
        # The tail's window after the head reaches as far as the request
        # asked, and is a whole inline page at least: the head's last page is
        # often a remainder a few bytes wide, and the tail went that many
        # bytes a page.
        width = max(width, bounds.count(getattr(budget, "max_inline_bytes", 0)))
    nxt = next_byte(b)
    if nxt is not None:
        end = max(asked_b, nxt + width - 1)
        if nxt <= cm.head_bytes:
            end = min(end, cm.head_bytes)  # a window named in the head stops at its end
        continuation = f"ctx get {ref_text} --bytes {nxt}:{min(total, end)}"
    off = cm.orig_byte_to_blob(a) - a
    stored = int(store.blob_path(store.resolve_id(blob_hash, kinds=("blob",))).stat().st_size)
    raw = blob_reader(store, blob_hash)
    spans = cm.cut_spans(raw, ws.config.redaction)
    read = blanked_read(raw, spans)

    def render(b2: int, say_blanked: bool = True) -> tuple[str, list[str], str]:
        notes = [gap_note] if gap_note and b2 == seg_end else []
        blanked = cm.blanked_note(spans, a - 1 + off, b2 + off) if say_blanked else None
        return (f"selector: --bytes {a}:{b2} of {fmt_int(total)}", notes + ([blanked] if blanked else []),
                edge_masked_bytes(read, a - 1 + off, b2 + off, stored,
                                  ws.config.redaction, exact=True))

    sel, notes, body = render(b)
    header.insert(1, sel)
    notes_at = len(header)
    header.extend(notes)
    return a, b, body, continuation, _Window(
        "--bytes", a, b, total, 1, render, next_byte, width=asked,
        notes_at=notes_at, n_notes=len(notes),
        end_of=lambda x: cm.head_bytes if x <= cm.head_bytes else total,
        bare=lambda b2: render(b2, say_blanked=False))


def _python_symbol_span(source: str, dotted: str) -> tuple[int, int] | None:
    """Line span of a def/class by dotted-name suffix using stdlib ast.
    Matches ``func``, ``Class.method``, or ``module-level path`` suffixes."""
    import ast

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    want = dotted.split(".")

    def walk(node: Any, path: list[str]) -> tuple[int, int] | None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                new_path = path + [child.name]
                if new_path[-len(want) :] == want:
                    end = getattr(child, "end_lineno", child.lineno)
                    # Include decorators in the span.
                    start = min(
                        [child.lineno] + [d.lineno for d in child.decorator_list]
                    )
                    return (start, end)
                found = walk(child, new_path)
                if found:
                    return found
        return None

    return walk(tree, [])
