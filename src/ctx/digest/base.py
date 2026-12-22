"""Shared digest profile machinery.

A digest is a pure function of artifact bytes + normalized invocation
metadata + profile version + policy version + normalized focus. It must not
contain timestamps, absolute paths, elapsed-time noise, random samples,
locale-dependent formatting, or ANSI sequences (SPEC §8).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ctx.store import Store
from ctx.textutil import (
    EVIDENCE_LINE_CHARS,
    clip_redacting,
    estimate_tokens,
    fmt_bytes,
    fmt_int,
    index_lines,
)
from ctx.workspace import Workspace

# Cap how much of a stream a profile parses in memory. Coverage reporting
# makes any partial parse explicit.
MAX_PARSE_BYTES = 32 * 1024 * 1024

# ---------------------------------------------------------------- intake origin
#: ``argv[0]`` of every manifest minted by :mod:`ctx.intake` (pasted text, a
#: file or the clipboard handed to ``ctx intake``). The colon makes it a name
#: no shell command resolves to, so a captured command run never carries it.
#:
#: Profiles that should only ever apply to content a user handed over --
#: never to a command's own output, whose digests are pinned byte-for-byte by
#: golden tests and published receipts -- gate on :func:`from_intake`, not on
#: this string directly.
INTAKE_TOOL = "ctx:intake"


#: The status a run with no exit code, no signal and no timeout reads as. Only
#: a background job whose supervisor vanished produces that triple; printing
#: "signal None" for it said nothing.
LOST_STATUS = "lost (ctx stopped supervising it)"


def result_status(r: dict[str, Any]) -> str:
    """The one-line outcome of a run manifest's ``result`` block."""
    if r.get("exitCode") is not None:
        status = f"exit {r['exitCode']}"
    elif r.get("signal") is not None:
        status = f"signal {r['signal']}"
    else:
        # A kill that raced orphan adoption reads as the timeout it always did.
        return "timed out" if r.get("timedOut") else LOST_STATUS
    if r.get("timedOut"):
        status += " · timed out"
    return status


def from_intake(ctx: "DigestContext | dict[str, Any]") -> bool:
    """True only for a manifest created by :mod:`ctx.intake`.

    Accepts a :class:`DigestContext` or a bare manifest. This is THE predicate
    for "this artifact entered through intake": an intake-only profile
    (``chunkmap/v1``, and any later traceback/CSV/diff profile that must not
    change command-output digests) puts ``if not from_intake(ctx): return
    None`` first in ``detect``. Intake manifests are synthesized with
    ``argv == [INTAKE_TOOL, ...]``, ``shell`` false and a nulled git source;
    all three are checked so a stray command named ``ctx:intake`` captured
    inside a repository is not mistaken for one.
    """
    manifest = ctx if isinstance(ctx, dict) else getattr(ctx, "manifest", None)
    if not isinstance(manifest, dict):
        return False
    argv = manifest.get("argv") or []
    source = manifest.get("source") or {}
    return (
        bool(argv) and argv[0] == INTAKE_TOOL
        and manifest.get("shell") is False
        and source.get("gitHead") is None
    )


def intake_meta(manifest: dict[str, Any]) -> dict[str, str]:
    """``label``/``name``/``encoding`` intake recorded as ``key:value`` argv
    elements after :data:`INTAKE_TOOL`. ``label`` defaults to ``paste``."""
    meta = {"label": "paste"}
    for arg in (manifest.get("argv") or [])[1:]:
        if isinstance(arg, str) and ":" in arg:
            key, _, value = arg.partition(":")
            if key in ("label", "name", "encoding") and value:
                meta[key] = value
    return meta


@dataclass
class StreamView:
    name: str
    bytes: int
    lines: int
    media_type: str
    text: str  # decoded (possibly lossy) view, capped at MAX_PARSE_BYTES
    parsed_fully: bool
    head: bytes = b""  # first raw bytes, for binary-format sniffing pre-decode
    _cached_text_source: str | None = field(
        default=None, init=False, repr=False, compare=False
    )
    _cached_text_lines: list[str] | None = field(
        default=None, init=False, repr=False, compare=False
    )

    @property
    def text_lines(self) -> list[str]:
        if self._cached_text_lines is None or self._cached_text_source is not self.text:
            self._cached_text_lines = index_lines(self.text)
            self._cached_text_source = self.text
        return self._cached_text_lines  # fix: splitlines() also breaks on \r etc, disagreeing with the store's \n-only line index


@dataclass
class DigestContext:
    ws: Workspace
    manifest: dict[str, Any]
    stdout: StreamView
    stderr: StreamView
    focus_terms: tuple[str, ...] = field(default_factory=tuple)
    # Store access lets profiles mint deterministic span tokens at omission
    # points (SPEC §6.4). Optional so rendering stays testable store-free.
    store: Store | None = None
    # Graduated engagement (mechanism C): how many "next:" suggestions this
    # digest may carry. 0 = passive session, 1 = lean-model profile, 3 = full.
    suggestion_cap: int = 3
    # Reflex arc (docs/REFLEX.md layer 3): densify-on-starvation. When True,
    # a profile should spend its budget on the full census — every failing
    # test name, every diagnostic, inline evidence instead of hints.
    # Profiles read it via ``getattr(ctx, "dense", False)``; rendering stays
    # deterministic — dense selects WHICH deterministic rendering, and the
    # choice is declared in the printed header by the caller, never baked
    # into stored digest identity by this flag alone.
    dense: bool = False
    # EDC delivery plan (docs/EDC.md §5.4): duck-typed against
    # ctx.resolver.DeliveryPlan — the resolver owns the type; profiles read
    # it via ``getattr(ctx, "plan", None)`` and fall back to a local default
    # when absent. Like ``dense``, the plan selects WHICH deterministic
    # rendering; identity stays a pure function of the rendered bytes.
    plan: Any = None
    # Profiles that version their renderings per outcome (pytest/v2 failure
    # renders vs the byte-identical pytest/v1 pass path) declare the final
    # version here; None means the profile's static ``version``.
    meta_profile_version: str | None = None
    # Evidence-map picker (ctx.digest.picker.PickerRun) for a live delivery
    # path with [picker] mode shadow/model; None means the local rule.
    picker: Any = None
    # Redaction pattern names the evidence map replaced while rendering, so
    # the digest's "redaction: applied" note names them.
    evmap_fired: set = field(default_factory=set)

    def mint_span(self, stream: "StreamView", kind: str, **kw: Any) -> str | None:
        """Mint an addressable span into ``stream``.

        A region's coordinates must be LINE NUMBERS IN THAT STREAM. Two
        profiles were minting from something else and the span silently
        addressed the wrong bytes: search/v1 passed match ORDINALS (match #9
        is nowhere near stdout line 9 once grep prints -C context), and
        lint/v1 mixed line numbers from stdout and stderr into one range and
        minted it against whichever stream the file was seen on first.
        Neither produced an error -- just a span resolving to unrelated text.

        The guard lives here because every profile mints through this one
        door: an out-of-range region is refused rather than registered, so a
        digest loses one address instead of gaining a wrong one.
        """
        if self.store is None:
            return None
        if kind == "region":
            a, b = kw.get("a"), kw.get("b")
            total = stream.lines
            if not isinstance(a, int) or not isinstance(b, int):
                return None
            if a < 1 or b < a or (total and b > total):
                return None
        elif kind == "bytes":
            # 1-based inclusive byte offsets, the ``ctx get --bytes`` shape.
            a, b = kw.get("a"), kw.get("b")
            if not isinstance(a, int) or not isinstance(b, int):
                return None
            if a < 1 or b < a or b > stream.bytes:
                return None
        elif kind in ("messages", "messages_from"):
            # messages: rows a..b; messages_from: map from line a, page row b
            a, b = kw.get("a"), kw.get("b")
            if not isinstance(a, int) or not isinstance(b, int) or a < 1 or b < 1:
                return None
            if kind == "messages" and b < a:
                return None
        blob = str(self.manifest["streams"][stream.name]["blob"])
        return self.store.register_span(blob, kind, **kw)

    @classmethod
    def load(
        cls, store: Store, ws: Workspace, manifest: dict[str, Any], *, focus: str | None
    ) -> "DigestContext":
        views: dict[str, StreamView] = {}
        for name in ("stdout", "stderr"):
            meta = manifest["streams"][name]
            blob_hash = str(meta["blob"]).removeprefix("sha256:")
            size = int(meta["bytes"])
            if size == 0:
                views[name] = StreamView(name, 0, 0, meta["mediaType"], "", True)
                continue
            # Bound the READ, not only the subsequent parse. get_blob() loaded
            # the entire spool before slicing, so a GiB log needed GiB RAM.
            path = store.blob_path(store.resolve_id(blob_hash, kinds=("blob",)))
            with path.open("rb") as stream:
                data = stream.read(MAX_PARSE_BYTES + 1)
            # A capped stream's bytes beside its cuts are blanked here, so
            # no profile shows a secret whose start the cut dropped.
            from ctx.capture import CapMap, cut_masked_read, file_reader

            data = cut_masked_read(
                CapMap.of(meta), file_reader(path, data), ws.config.redaction)(0, len(data))
            head = data[:64]
            parsed_fully = len(data) <= MAX_PARSE_BYTES
            if not parsed_fully:
                data = data[:MAX_PARSE_BYTES]
            if str(meta["mediaType"]).startswith("application/octet-stream"):
                text = ""
            else:
                text = data.decode("utf-8", "replace")
            views[name] = StreamView(
                name, size, int(meta["lines"]), meta["mediaType"], text, parsed_fully, head
            )
        terms = tuple(t for t in re.split(r"\W+", (focus or "").lower()) if len(t) >= 2)
        # Note: engagement (mechanism C) deliberately does NOT influence
        # rendering — the stored digest is a pure function of bytes+config
        # (SPEC §8). Affordance filtering happens at the emission boundary
        # (ctx.engagement.filter_digest), keeping re-digests byte-identical.
        return cls(
            ws=ws,
            manifest=manifest,
            stdout=views["stdout"],
            stderr=views["stderr"],
            focus_terms=terms,
            store=store,
        )

    # ------------------------------------------------------------- helpers
    def command_line(self) -> str:
        argv = self.manifest["argv"]
        if self.manifest.get("shell"):
            return argv[0]
        return " ".join(argv)

    def intake_line(self, *, sizes: bool = True, total: bool = False) -> str:
        """The provenance line of an intake digest, in place of cwd/command/
        exit: what was handed over (label, name, source encoding) and, with
        ``sizes``, how big it is. ``total`` marks the sizes as the whole
        payload's when a digest also reports a smaller scope."""
        meta = intake_meta(self.manifest)
        line = f"intake: {meta['label']}"
        if "name" in meta:
            line += f" · {meta['name']}"
        if "encoding" in meta:
            line += f" · decoded from {meta['encoding']}"
        if sizes:
            out = self.stdout
            scope = " total" if total else ""
            line += (
                f" · {fmt_int(out.lines)} lines · {fmt_bytes(out.bytes)}{scope} · est "
                f"{fmt_int(estimate_tokens(out.bytes))} tokens if inlined"
            )
        return line

    def header_lines(self) -> list[str]:
        if from_intake(self):
            # Content handed over is not a command: no cwd, command or exit
            # status that would tell the model something ran and succeeded.
            return [self.intake_line()]
        r = self.manifest["result"]
        status = result_status(r)
        out, err = self.stdout, self.stderr
        lines = [
            f"cwd: {self.manifest['cwd']}",
            f"command: {self.command_line()}",
            f"exit: {status.removeprefix('exit ')}" if status.startswith("exit ") else f"status: {status}",
            f"stdout: {fmt_int(out.lines)} lines · {fmt_bytes(out.bytes)} · est {fmt_int(estimate_tokens(out.bytes))} tokens",
            f"stderr: {fmt_int(err.lines)} lines · {fmt_bytes(err.bytes)}",
        ]
        return lines

    def focus_spans(self, max_spans: int = 3, context: int = 2) -> list[tuple[str, int, int, str]]:
        """Deterministic focus evidence: first lines matching any focus term,
        in stream+line order. Returns (stream, start_line, end_line, sample)."""
        if not self.focus_terms:
            return []
        spans: list[tuple[str, int, int, str]] = []
        for view in (self.stderr, self.stdout):
            for i, line in enumerate(view.text_lines, start=1):
                low = line.lower()
                if any(t in low for t in self.focus_terms):
                    spans.append(
                        (view.name, max(1, i - context), i + context, clip_redacting(line.strip(), EVIDENCE_LINE_CHARS))
                    )
                    if len(spans) >= max_spans:
                        return spans
        return spans


class Profile:
    """Base profile: subclasses set ``version`` and implement detect/render."""

    version = "base/v0"

    def detect(self, ctx: DigestContext) -> str | None:
        raise NotImplementedError

    def render(self, ctx: DigestContext) -> str:
        raise NotImplementedError

    def extract(self, ctx: DigestContext):
        """Typed extraction for the FACT tier, or None when this profile
        has none. Returns an ``EvidenceGraph``.

        The digest tier has always known several runners; the fact tier
        called ``extract_pytest`` directly and therefore knew exactly one.
        A captured `python -m unittest` run rendered as ``unittest/v1``
        with real failures and inserted ZERO rows, so `ctx q 'fails last'`
        answered "no captured test run" about a run captured seconds
        earlier -- the census that is supposed to be the work queue,
        silently empty.

        Profiles that can extract override this. A profile that cannot
        returns None and the fact tier records nothing for it, which is a
        gap it can at least see.
        """
        return None

    # Shared closing sections -------------------------------------------------
    def coverage_lines(self, ctx: DigestContext, shown_spans: int, omitted: int | None = None) -> list[str]:
        total = ctx.stdout.lines + ctx.stderr.lines
        parsed = total if (ctx.stdout.parsed_fully and ctx.stderr.parsed_fully) else "partial"
        lines = ["coverage:"]
        if parsed == "partial":
            lines.append(f"  parsed: partial (streams exceed {fmt_bytes(MAX_PARSE_BYTES)}) of {fmt_int(total)} lines")
        else:
            lines.append(f"  parsed: {fmt_int(total)}/{fmt_int(total)} lines")
        omitted_n = omitted if omitted is not None else max(0, total - shown_spans)
        lines.append(f"  shown: {shown_spans} spans · omitted: {fmt_int(omitted_n)} lines")
        return lines

    def evidence_map(self, ctx: DigestContext, above: list[str] | None = None):
        """``(lines, suggestions, render)`` of the shared evidence map
        (:func:`ctx.digest.evidence_map.section`), or None. ``above`` is the
        profile body delivered before it: a message whose lines it already
        prints verbatim gets nothing more, and a map with nothing left to add
        is not emitted at all."""
        from ctx.digest.evidence_map import section

        return section(ctx, above)

    def next_lines(self, ctx: DigestContext, suggestions: list[str]) -> list[str]:
        # Graduated engagement (mechanism C): a passive session gets zero
        # suggestions (small models over-execute them as work items), a
        # lean-model session gets one, an active session gets up to three.
        cap = min(3, max(0, getattr(ctx, "suggestion_cap", 3)))
        if not suggestions or cap == 0:
            return []
        return ["next:"] + [f"  {s}" for s in suggestions[:cap]]

    def inline_body(self, ctx: DigestContext) -> list[str] | None:
        """Zero-hop path: when the complete output fits well inside the
        digest budget, include it verbatim (deterministic given bytes) so no
        retrieval round-trip is needed. Returns None when too large."""
        if ctx.manifest["result"].get("outputIncomplete"):
            return None  # a head with its tail lost is not "complete"
        total = ctx.stdout.bytes + ctx.stderr.bytes
        # Inline generously: a retrieval hop costs a full model turn, which
        # dwarfs a few hundred extra inline tokens. Bounded by the result
        # budget (the digest emitter's backstop bound is raised to match).
        limit = ctx.ws.config.budgets.result_tokens * 3
        if total == 0 or total > limit:
            return None
        if ctx.stdout.media_type.startswith("application/octet-stream") or (
            ctx.stderr.media_type.startswith("application/octet-stream")
        ):
            return None
        lines = ["output (complete):"]
        for view in (ctx.stdout, ctx.stderr):
            if view.bytes:
                if view is ctx.stderr and ctx.stdout.bytes:
                    lines.append(f"--- {view.name} ---")
                lines.extend("  " + ln for ln in view.text_lines)
        return lines
