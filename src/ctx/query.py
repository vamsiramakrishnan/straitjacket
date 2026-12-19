"""``ctx q`` — the M-H composition algebra (docs/ALGEBRA.md).

A TOTAL pipeline language over typed record streams: stages joined by
``|``, no loops, no recursion, hard cap of 8 stages. Totality is by
construction — every query terminates and its cost is statically
boundable, which is exactly WHY this algebra is safe for the bounded MCP
tier later, where arbitrary-code ``ctx py`` can never live. This wave
deliberately ships NO MCP wiring (prefix-asset churn); the CLI verb is
the only entry point.

Streams: a stream is a ``list[dict]`` of records with a declared kind —
``symbols | sites | files | records | text``. Every stage declares
``(input_kinds, output_kind)``; a mismatch fails fast with a one-line
teaching error listing the valid pipelines.

Registry contract (FROZEN — fact stages register against it):
``STAGES: dict[str, Stage]`` and ``register_stage(name, fn, *,
input_kinds, output_kind, doc, empty_hint=None)`` are module-level and
importable (``empty_hint`` is an additive keyword — see below).
Late-bound: ``ctx.facts`` (engineer C) registers its stages at import
time; ``run_query`` imports it lazily and fail-open, so ``ctx q`` works
when facts is absent.

Self-healing empty results (ALGEBRA-wide principle; debt fac2339eff — the
live A/B receipt: a pipeline whose empty result teaches nothing converts
to re-execution, 3 identical dry joins + 1 malformed before abandonment):

* A 0-row result is never rendered as a bare census. The renderer walks
  the per-stage trace (built unconditionally, ``--trace`` only controls
  printing it) and names WHERE the stream went empty and why-shaped
  guidance: ``0 rows after stage N (<name>): <hint>``. The hint comes
  from, in order: the ``Stream.note`` the stage attached at runtime (the
  facts note channel), the stage's static ``empty_hint`` registration
  keyword, else a generic per-position emptiness hint.
* Unknown-stage and kind-mismatch errors carry a did-you-mean line with
  concrete working pipelines (difflib close matches + stages present
  elsewhere in the query — the live failure ``'last | fails'`` inverted
  stage and argument).
* Dry-run guard rail: the workspace remembers (``.ctx-session-reads/
  q-dry.json``, fail-open, house ledger pattern) the last
  ``Q_DRY_REMEMBER`` pipeline texts that returned 0 rows this session; an
  IDENTICAL re-issue after a 0-row result gets a stronger banner naming
  the missing precondition while STILL executing (never blocks), and
  appends ``{"op": "q_dry_rerun", "pipeline": ...}`` to
  ``.ctx-session-reads/q-dry.jsonl`` (``ts`` operational-only) for the
  reflex plane. The banner is deterministic given the session's query
  sequence; the ledger dir is generation-excluded, so this state never
  perturbs generation hashing.

Boundedness: every stage respects a per-stage row cap (default 200) with
declared omission. Emission rides the EDC spirit — bounded digest, a
REQUIRED census (never silent truncation), and the final result set
minted as a derived canonical-JSON blob whose ``blob:<id>`` rides the
header. Per-stage result blobs are the natural v2 (per-stage provenance
today is the ``--trace`` row ledger); deferred, declared.

Determinism: same repo state + same query ⇒ identical bytes (sorted
orderings everywhere; content-addressed provenance only).
"""

from __future__ import annotations

from ctx.textutil import clip_redacting  # redaction-aware clips
import math

from ctx import bounds

import difflib
import json
import os
import re
import shlex
import tempfile
import time
from dataclasses import dataclass, field
from typing import Callable

from ctx.sessiondir import LEDGER_DIR_NAME, session_reads_path
from ctx.store import Store, canonical_json
from ctx.textutil import EVIDENCE_LINE_CHARS, bounded, fmt_int, index_lines, short_id
from ctx.workspace import Workspace

# ------------------------------------------------------------------ model
KINDS = ("symbols", "sites", "files", "records", "text")
SAME = "same"  # output_kind sentinel: combinator passes its input kind through

# Closure lattice (docs/DIGEST-CLOSURE.md): the representation kinds are the
# bounded, digest-rate stream types; ``text`` is the sole terminal kind that
# carries raw byte payload. The single-refinement-boundary theorem holds
# because no stage maps TERMINAL_KIND back to a REPRESENTATION_KIND.
REPRESENTATION_KINDS = ("symbols", "sites", "files", "records")
TERMINAL_KIND = "text"

MAX_STAGES = 8  # hard totality cap — never raise without an MCP-tier review
DEFAULT_ROW_CAP = 200
GET_SITE_CAP = 24  # ``get`` fans out one bounded slice per site
OUTLINE_FILE_CAP = 12  # ``outline`` fans out one outline per file
RENDER_CAP = 100  # rows rendered inline; remainder declared + addressable


class QueryError(Exception):
    """One-line teaching error: what broke, and what would be valid."""


@dataclass
class Stream:
    """Typed record stream between stages.

    ``note`` (additive, default ``None`` — no existing-call breakage) is
    the runtime hint channel: a stage that KNOWS why it produced nothing
    (e.g. facts' ``fails`` with no captured run) attaches the missing
    precondition here; the empty-result diagnosis prefers it over the
    stage's static ``empty_hint``.
    """

    kind: str
    rows: list[dict]
    omitted: int = 0  # rows dropped by declared caps anywhere upstream
    groups: list[tuple[str, int]] | None = None  # set by ``group``
    note: str | None = None  # runtime empty-result hint (facts note channel)
    # Selection receipt (M-K2, additive): a source that SELECTS from a larger
    # population (``corpus``) attaches {considered, selected, engine, …} here;
    # the executor carries it through combinators and the renderer declares it.
    coverage: dict | None = None
    # Why rows were dropped, and the flag that gets them back. Appended LAST
    # on purpose: Stream is constructed positionally in places
    # (``Stream("sites", [], 3, [("k", 3)])``), and a field inserted mid-list
    # silently rebinds those arguments -- which is what the back-compat test
    # for this dataclass exists to catch, and did.
    #
    # The default tail ("narrow with where/top") is right for a row cap and
    # wrong for everything else: callers/callees/impact drop UNSCOPED edges,
    # which no narrowing recovers. A drop declared with the wrong remedy is
    # only half-declared.
    #
    # A stage sets it for the rows IT dropped; the executor (``_advance``)
    # keeps a ledger and rewrites it to cover all of ``omitted``, each drop
    # with its own count once there are several.
    omitted_reason: str | None = None
    # A statement about how the SOURCE produced these rows that the reader
    # must see whatever stages follow (appended last, like omitted_reason).
    # `refs` sets it when Python member accesses the semantic engine did not
    # return were added (rows marked ``via``): a later `count` or `files`
    # sheds the marked rows' identity, so the executor carries this through
    # every stage and the renderer prints it under the census. `search` sets
    # it when its walk stopped at the file cap (``_declare_unread``). None
    # for an answer that needs no caveat, which keeps those outputs
    # byte-identical.
    disclosure: str | None = None
    # A note the renderer prints LAST, after the redaction line, carried
    # through every stage like ``disclosure``: `refs` sets it to the member
    # pass's notes that name files (``codeverbs.RefsLabel.trailer``: the
    # files that did not parse, the NUL note), whose length a
    # budget cut must never take from the rows above it; the stored
    # ``ctx.q/v1`` answer keeps it as ``note``. None otherwise.
    trailer: str | None = None


@dataclass(frozen=True)
class Stage:
    """One registered verb. ``fn(qc, stream, args) -> Stream``.

    ``input_kinds == ()`` marks a source stage (must open the pipeline);
    ``output_kind == SAME`` passes the input kind through unchanged.
    """

    name: str
    fn: Callable
    input_kinds: tuple
    output_kind: str
    doc: str
    row_cap: int = DEFAULT_ROW_CAP
    empty_hint: str | None = None  # static why-shaped hint for 0-row results

    @property
    def closure(self) -> str:
        """Digest-closure class, derived from the type signature alone
        (docs/DIGEST-CLOSURE.md). A stage is:

        * ``source``     — opens a pipeline (``input_kinds == ()``): lifts the
          fact store / repo into the bounded ``sites`` representation.
        * ``materialize`` — emits the terminal ``text`` kind: the single point
          where raw artifact bytes enter the stream (the priced refinement
          boundary). Design law: byte materialization MUST emit ``text``.
        * ``closed``     — representation → representation, computable at
          digest-rate without rehydrating raw bytes.

        The single-refinement-boundary theorem: no stage maps ``text`` back to
        a representation kind (``sites``/``files``/``symbols``), so a pipeline
        materializes bytes at most once, and only terminally. Enforced by
        ``tests/test_digest_closure.py``.
        """
        if not self.input_kinds:
            return "source"
        if self.output_kind == "text":
            return "materialize"
        return "closed"


#: FROZEN registry (engineer C's facts.py registers fact stages here).
STAGES: dict[str, Stage] = {}


def register_stage(
    name: str,
    fn,
    *,
    input_kinds: tuple,
    output_kind: str,
    doc: str,
    row_cap: int = DEFAULT_ROW_CAP,
    empty_hint: str | None = None,
) -> None:
    """Register a pipeline stage. Module-level, importable, late-bound.

    FROZEN contract surface, extended additively: the required keywords
    (``input_kinds``, ``output_kind``, ``doc``) are unchanged; existing
    registrations keep working verbatim.

    ``input_kinds``: tuple of stream kinds accepted (``()`` = source stage,
    must be first). ``output_kind``: one of KINDS, or ``SAME`` for
    kind-preserving combinators. ``empty_hint`` (optional, additive): a
    why-shaped teaching line used when a pipeline goes to 0 rows at this
    stage — name the likely missing precondition and the command that
    creates it. A ``Stream.note`` attached at runtime by the stage takes
    precedence over this static hint; with neither, the diagnosis falls
    back to a generic per-stage emptiness hint.
    """
    if output_kind != SAME and output_kind not in KINDS:
        raise ValueError(f"unknown output kind {output_kind!r}; kinds: {KINDS}")
    for k in input_kinds:
        if k not in KINDS:
            raise ValueError(f"unknown input kind {k!r}; kinds: {KINDS}")
    STAGES[name] = Stage(
        name, fn, tuple(input_kinds), output_kind, doc, row_cap, empty_hint
    )


def pipeline_closure(stage_names: "list[str] | tuple[str, ...]") -> str:
    """Static closure verdict for a pipeline (docs/DIGEST-CLOSURE.md).

    Returns ``"closed"`` when the whole pipeline runs at digest-rate (no byte
    materialization), else ``"refinement@<n>:<name>"`` naming the 1-indexed
    stage where bytes enter the stream. The prefix before that stage is always
    digest-closed — that is the theorem, not a heuristic."""
    for i, nm in enumerate(stage_names, start=1):
        st = STAGES.get(nm)
        if st is not None and st.closure == "materialize":
            return f"refinement@{i}:{nm}"
    return "closed"


@dataclass
class _Ctx:
    ws: Workspace
    store: Store
    trace: list[str] = field(default_factory=list)
    #: May a stage run a command? Only the CLI's ``ctx q`` says yes (the
    #: ``fails`` stage's auto-capture runs the repository's test suite). The
    #: MCP ``q`` op, ``ToolSession.query`` and plan nodes are observe-only
    #: surfaces, so the default is no: a stage reads it with
    #: ``getattr(qc, "may_execute", False)``.
    may_execute: bool = False
    #: Is this a plan node whose plan may run commands (``ctx plan run``)?
    #: The node still runs none, but ``fails last`` with no captured run
    #: then names a ``test.run`` node to put before it rather than calling
    #: the surface read-only.
    plan_runs_tests: bool = False


# ------------------------------------------------------------- teaching aid
def _kinds_label(st: Stage) -> str:
    if not st.input_kinds:
        return "∅"
    if tuple(st.input_kinds) == KINDS:
        return "any"
    return "|".join(st.input_kinds)


def _pipelines_help() -> str:
    parts = [
        f"{n}({_kinds_label(st)}→{st.output_kind})" for n, st in sorted(STAGES.items())
    ]
    return "valid: " + " · ".join(parts)


#: Concrete working pipelines per stage, used by did-you-mean lines. Entries
#: for late-bound stages (facts) are inert until those stages register —
#: ``_stage_examples`` only emits examples whose every stage exists.
_EXAMPLES: dict[str, tuple[str, ...]] = {
    "refs": ("refs TokenBucket | group file | top 3 | get --context 5",),
    "callers": ("callers TokenBucket | files",),
    "callees": ("callees TokenBucket | files",),
    "impact": ("impact TokenBucket --depth 3",),
    "search": ("search TODO --glob 'src/*.py' | files",),
    "files": ("search TODO --glob 'src/*.py' | files",),
    "corpus": (
        "corpus --ext py --changed | outline",
        "corpus --glob 'src/**' --max 20",
    ),
    "records": ("records run:<id>#stdout --jsonl | group level | count",),
    "distinct": ("search TODO --glob 'src/*.py' | distinct file",),
    "histogram": ("search TODO --glob 'src/*.py' | histogram file",),
    "outline": ("search TODO --glob 'src/*.py' | files | outline",),
    "get": ("refs TokenBucket | get --context 5",),
    "group": ("search TODO --glob 'src/*.py' | group file | count",),
    "top": ("refs TokenBucket | group file | top 3",),
    "where": ("search TODO --glob 'src/*.py' | where file~src/",),
    "count": ("search TODO --glob 'src/*.py' | count",),
    # facts stages (engineer C) — live only once registered:
    "fails": ("fails last | in-changed", "fails last | shared-cause"),
    "in-changed": ("fails last | in-changed",),
    "decls": ("decls --kind class | count",),
    "shared-cause": ("fails last | shared-cause",),
}


def _stage_examples(name: str) -> tuple[str, ...]:
    """Working pipelines that use ``name``; only pipelines whose every
    stage is currently registered (registries are late-bound)."""
    out: list[str] = []
    for ex in _EXAMPLES.get(name, ()):
        heads = [seg.strip().split()[0] for seg in ex.split("|") if seg.strip()]
        if heads and all(h in STAGES for h in heads):
            out.append(ex)
    if not out and name in STAGES:
        st = STAGES[name]
        if not st.input_kinds:
            out.append(name)
        elif "sites" in st.input_kinds:
            out.append(f"search <pattern> | {name}")
        else:
            out.append(f"<{_kinds_label(st)} stage> | {name}")
    return tuple(out)


def _did_you_mean(name: str, all_stage_heads: list[str]) -> str:
    """The two most plausible correct pipelines for an unknown stage name:
    stages named elsewhere in the query first (the live failure
    ``'last | fails'`` inverted stage and argument), then difflib close
    matches over the registry. Empty string when nothing plausible."""
    candidates: list[str] = [h for h in all_stage_heads if h != name and h in STAGES]
    for m in difflib.get_close_matches(name, sorted(STAGES), n=2, cutoff=0.4):
        if m not in candidates:
            candidates.append(m)
    examples: list[str] = []
    for c in candidates:
        for ex in _stage_examples(c):
            if ex not in examples:
                examples.append(ex)
        if len(examples) >= 2:
            break
    if not examples:
        return ""
    return "did you mean: " + " · ".join(examples[:2])


# ---------------------------------------------------------------- grammar
def parse_query(text: str) -> list[tuple[str, list[str]]]:
    """Split on ``|`` shlex-aware (quoted args survive). Returns
    [(stage_name, args), ...]. Validates count and stage existence and the
    kind chain — all before anything executes (fail fast, total)."""
    try:
        tokens = shlex.split(text, posix=True)
    except ValueError as e:
        raise QueryError(f"ctx q: unparseable query ({e})") from e

    stages: list[list[str]] = [[]]
    for tok in tokens:
        if tok == "|":
            stages.append([])
        else:
            stages[-1].append(tok)
    if any(not s for s in stages) or not tokens:
        raise QueryError(
            "ctx q: empty stage; grammar: '<stage> [args] | <stage> [args] | …'"
        )
    if len(stages) > MAX_STAGES:
        raise QueryError(
            f"ctx q: {len(stages)} stages > max {MAX_STAGES} (totality bound — "
            "no loops, no recursion; split the query)"
        )

    parsed: list[tuple[str, list[str]]] = []
    kind = None  # None = start of pipeline
    for i, toks in enumerate(stages, start=1):
        name, args = toks[0], toks[1:]
        st = STAGES.get(name)
        if st is None:
            dym = _did_you_mean(name, [t[0] for t in stages])
            raise QueryError(
                f"ctx q: unknown stage {name!r} (stage {i}); "
                + (f"{dym}; " if dym else "")
                + f"known: {', '.join(sorted(STAGES))}"
            )
        example = _stage_examples(name)
        ex_tail = f"; example: {example[0]}" if example else ""
        if not st.input_kinds:  # source stage
            if kind is not None:
                raise QueryError(
                    f"ctx q: {name!r} is a source stage and must open the "
                    f"pipeline (stage {i}); {_pipelines_help()}{ex_tail}"
                )
            kind = st.output_kind
        else:
            if kind is None:
                raise QueryError(
                    f"ctx q: {name!r} needs an upstream {_kinds_label(st)} "
                    f"stream but opens the pipeline (stage {i}); "
                    f"{_pipelines_help()}{ex_tail}"
                )
            if kind not in st.input_kinds:
                raise QueryError(
                    f"ctx q: stage {name!r} (stage {i}) needs "
                    f"{_kinds_label(st)}, got {kind}; {_pipelines_help()}{ex_tail}"
                )
            kind = kind if st.output_kind == SAME else st.output_kind
        parsed.append((name, args))
    return parsed


# ------------------------------------------------------------ arg helpers
#: Flags that take NO value. Everything else in a stage's arg list consumes
#: the token after it, which is what makes that token not a positional.
#: Keeping the boolean set (small, enumerable) rather than the value set
#: means a new value-taking flag is handled correctly by default.
#: tests/test_query.py pins this against the flags the stages actually read.
_BOOLEAN_FLAGS = frozenset({"--changed", "--jsonl", "--unscoped", "--line"})


def _positionals(args: list[str]) -> list[str]:
    """The tokens that are genuinely positional.

    ``[a for a in args if not a.startswith("--")]`` is a DIFFERENT parse of
    the same list than ``_flag`` performs: ``_flag`` knows the token after
    ``--depth`` is that flag's value, and this did not. So
    ``impact --depth 3 run_query`` handed ``"3"`` to the stage as its symbol
    and dropped the real one -- silently, with no error, returning a
    plausible empty answer for a symbol nobody asked about. Flag order is
    not something a caller should have to know.

    Two parsers over one argument list is the same defect shape as two glob
    dialects over one path: each is locally reasonable and they disagree.
    """
    out: list[str] = []
    expect_value = False
    for a in args:
        if expect_value:
            expect_value = False
            continue
        if a.startswith("--"):
            expect_value = a not in _BOOLEAN_FLAGS
            continue
        out.append(a)
    return out


def _need_arg(args: list[str], stage: str, what: str) -> str:
    pos = _positionals(args)
    if not pos:
        raise QueryError(f"ctx q: stage {stage!r} needs {what}")
    return pos[0]


def _flag(args: list[str], name: str, default, cast=str):
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            try:
                return cast(args[i + 1])
            except (TypeError, ValueError) as e:
                raise QueryError(f"ctx q: bad value for {name}: {args[i+1]!r}") from e
        raise QueryError(f"ctx q: {name} needs a value")
    return default


def _multi_flag(args: list[str], name: str) -> list[str]:
    """All values of a repeatable ``--flag value`` pair, in order."""
    out: list[str] = []
    for i, a in enumerate(args):
        if a == name:
            # A following FLAG is a missing value, not a value. _flag has
            # always refused this for singular flags; _multi_flag swallowed
            # the next token whatever it was, so `--glob --ext py` silently
            # globbed for the literal string "--ext".
            nxt = args[i + 1] if i + 1 < len(args) else None
            if nxt is None or nxt.startswith("--"):
                raise QueryError(f"ctx q: {name} needs a value")
            out.append(nxt)
    return out


# ------------------------------------------------------------ source stages
def _stage_refs(qc: _Ctx, stream: Stream, args: list[str]) -> Stream:
    symbol = _need_arg(args, "refs", "a <Symbol>")
    from ctx import codeverbs

    # The shared engine ladder: SCIP (precise) → jedi → ast (docs/SUBSTRATE
    # §M-K4). The engine label rides the stream note so the code.refs op and
    # the digest can disclose which tier answered.
    sites, engine = codeverbs.resolve_refs(qc.store, qc.ws, symbol)
    # Python member accesses the semantic rung did not return (untyped
    # receivers) arrive marked; their rows carry ``via`` so `where via!=ast`
    # can separate them, and the stream carries the engine label as a
    # disclosure so no later stage can present the mixed set as resolved.
    uniq: dict[tuple[str, int], str] = {}
    added: dict[tuple[str, int], str] = {}
    for site in sites:
        rel, line, text = site
        bucket = added if isinstance(site, codeverbs.UnresolvedSite) else uniq
        bucket.setdefault((rel, line), text)
    for key in uniq:
        added.pop(key, None)

    def row(rel: str, line: int, text: str) -> dict:
        return {"file": rel, "line": line, "text": clip_redacting(text.strip(), EVIDENCE_LINE_CHARS), "symbol": symbol}

    rows = [row(rel, line, text) for (rel, line), text in sorted(uniq.items())]
    out = Stream("sites", rows)
    # The member pass's notes that name files: printed after the answer, not on the
    # disclosure line (see Stream.trailer); the note channel, which the plan
    # surfaces print as the engine, keeps the whole label.
    trailer = getattr(engine, "trailer", None)
    out.note = f"engine: {engine}" + (f" · {trailer}" if trailer else "")
    if trailer:
        out.trailer = f"note: {trailer}"
    if added or codeverbs.member_pass_noted(engine) or trailer:
        out.disclosure = f"refs engine: {engine}"
        # Under a disclosure each of the engine's rows says so (a private
        # field: never rendered, never stored), so a later stage can count
        # them. Lacking `via` does not make a row the engine's: the file,
        # count and distinct rows later stages derive lack it too.
        for r in rows:
            r[ENGINE_ROW] = True
    if not added:
        return out
    # The engine's own rows first, the candidates after: the source cap is
    # applied here, before any `where` runs, so candidates sorted in among
    # the engine's rows used to fill it -- `refs Store.get | where via!=ast`
    # (the census line's own remedy) returned 0 rows where the engine had
    # answered 3, because 250 `d.get` calls filled the 200 slots first.
    cand = [
        {**row(rel, line, text), "via": codeverbs.MEMBER_VIA}
        for (rel, line), text in sorted(added.items())
    ]
    cap = STAGES["refs"].row_cap if "refs" in STAGES else DEFAULT_ROW_CAP
    if len(rows) + len(cand) <= cap:
        out.rows = rows + cand
        return out
    # Declared here, with the remedy that works: a later `where` cannot bring
    # back rows the source never emitted, so "narrow with where/top" (the
    # executor's default) would send the reader the wrong way.
    engine_kept = rows[:cap]
    cand_kept = cand[: cap - len(engine_kept)]
    dropped_engine = len(rows) - len(engine_kept)
    dropped_cand = len(cand) - len(cand_kept)
    out.rows = engine_kept + cand_kept
    out.omitted = dropped_engine + dropped_cand
    via = f"via {codeverbs.MEMBER_VIA} candidates"
    what = (
        f"{fmt_int(dropped_engine)} engine rows and {fmt_int(dropped_cand)} {via}"
        if dropped_engine
        else f"all {via}, after every row the engine returned"
    )
    out.omitted_reason = (
        f"{what}; the source cap is {fmt_int(cap)} rows; "
        f"ctx refs {symbol} --path <subtree> narrows them"
    )
    return out


#: The remedy for an unscoped drop. `ctx callers/impact` already declare this
#: tail via callgraph._omission_note; the q stages filtered the same edges and
#: said nothing, so `ctx ask --intent impact` reported 0 rows for a symbol with
#: hundreds of real callers -- an empty answer that looked like a fact.
_UNSCOPED_REASON = (
    "unscoped: name matched repo-wide but the caller's file neither defines "
    "nor imports the target; resolve with --unscoped"
)


def _callgraph(qc: _Ctx):
    from ctx import callgraph

    return callgraph, callgraph._load_graph(qc.store, qc.ws)


def _stage_callers(qc: _Ctx, stream: Stream, args: list[str]) -> Stream:
    """Rows carry the CALL-SITE line, not the caller's definition line: a
    site stream whose coordinates point at a `def` cannot be zoomed to the
    call it claims to have found. Unscoped edges are excluded — a query
    algebra row is consumed as a fact by later stages."""
    symbol = _need_arg(args, "callers", "a <Symbol>")
    # The flag the omission note tells the reader to use. It was registered
    # as a recognized token and never READ, so `ctx q 'callers X --unscoped'`
    # returned the scoped answer again -- the remedy the tool prints being a
    # no-op is worse than no remedy, because it looks answered.
    unscoped = "--unscoped" in args
    cg, g = _callgraph(qc)
    rows = []
    hidden = 0
    for t in cg._resolve_target(g, symbol):
        for qual, line, tier in g.in_edges.get(t, []):
            n = g.nodes.get(qual)
            if n is None:
                continue
            if tier == cg._TIER_REPO and not unscoped:
                hidden += 1  # declared below, never silently dropped
                continue
            rows.append({"file": n.rel, "line": line, "symbol": n.qual})
    rows.sort(key=lambda r: (r["file"], r["line"], r["symbol"]))
    return Stream("sites", rows, omitted=hidden,
                  omitted_reason=_UNSCOPED_REASON if hidden else None)


def _stage_callees(qc: _Ctx, stream: Stream, args: list[str]) -> Stream:
    symbol = _need_arg(args, "callees", "a <Symbol>")
    cg, g = _callgraph(qc)
    rows = []
    seen: set[str] = set()
    hidden = 0
    unscoped = "--unscoped" in args
    for t in cg._resolve_target(g, symbol):
        for _name, _line, quals, tier in g.out_edges.get(t, []):
            if tier == cg._TIER_REPO and not unscoped:
                hidden += 1
                continue
            for qual in quals:
                n = g.nodes.get(qual)
                if n is not None and qual not in seen:
                    seen.add(qual)  # node id: two files' same-named defs are two rows
                    rows.append({"file": n.rel, "line": n.lineno, "symbol": n.qual})
    rows.sort(key=lambda r: (r["file"], r["line"], r["symbol"]))
    return Stream("sites", rows, omitted=hidden,
                  omitted_reason=_UNSCOPED_REASON if hidden else None)


def _stage_impact(qc: _Ctx, stream: Stream, args: list[str]) -> Stream:
    symbol = _need_arg(args, "impact", "a <Symbol>")
    depth = min(bounds.count(_flag(args, "--depth", 6, int)), 6)
    cg, g = _callgraph(qc)
    rows: list[dict] = []
    targets = cg._resolve_target(g, symbol)
    unscoped = "--unscoped" in args
    scoped = cg._reachable(g, targets, depth, unscoped)
    for qual, d in scoped.items():
        n = g.nodes.get(qual)
        if n is not None:
            rows.append({"file": n.rel, "line": n.lineno, "symbol": n.qual, "depth": d})
    rows.sort(key=lambda r: (r["depth"], r["file"], r["line"], r["symbol"]))
    # Reachability COMPOUNDS the omission: one dropped edge at depth 1 hides
    # its whole cone, so the honest count is the difference between the two
    # walks, not the number of edges skipped. A second bounded BFS is the
    # only way to say a true number.
    hidden = len(set(cg._reachable(g, targets, depth, True)) - set(scoped))
    return Stream("sites", rows, omitted=hidden,
                  omitted_reason=_UNSCOPED_REASON if hidden else None)


def _stage_search(qc: _Ctx, stream: Stream, args: list[str]) -> Stream:
    """``search <pattern> [filters…] [--glob G]`` — regex over repo files.

    Filters are the query language's (``file:`` ``!file:`` ``lang:`` ``sym:``
    ``case:``; docs/CODE-SEARCH.md). The text index narrows the corpus to
    trigram candidates when it can; every candidate is verified against the
    live file, so the index is a speed-up, never an answer."""
    from ctx import searchq

    pos = _positionals(args)
    if not pos:
        raise QueryError("ctx q: stage 'search' needs a <pattern>")
    try:
        sq = searchq.parse(pos)
    except searchq.QueryError as e:
        raise QueryError(f"ctx q: search: {e}") from e
    if sq.kind != "code":
        raise QueryError("ctx q: search: history is the 'commits' stage (type: is not a search filter here)")
    if not sq.patterns:
        raise QueryError("ctx q: stage 'search' needs a <pattern> (filters alone select nothing)")
    pattern = sq.patterns[0]
    glob = _flag(args, "--glob", None)
    flags = re.IGNORECASE if sq.case is False else 0
    try:
        rx = re.compile(pattern, flags)
    except re.error as e:
        raise QueryError(f"ctx q: invalid search pattern {pattern!r} ({e})") from e
    unread: list[str] = []
    targets = _search_targets(qc, sq, pattern, glob, unread=unread)
    rows = []
    for t in targets:  # targets arrive path-sorted
        for i, ln in enumerate(index_lines(t.text), start=1):  # \n-only split to match store's line_index geometry
            m = rx.search(ln)
            if m:
                # Span-precise sites (M-K1): 1-based [col_a, col_b) character
                # columns of the first match on the line.
                rows.append(
                    {
                        "file": t.label,
                        "line": i,
                        "col_a": m.start() + 1,
                        "col_b": m.end() + 1,
                        "text": clip_redacting(ln.strip(), EVIDENCE_LINE_CHARS),
                    }
                )
    out = Stream("sites", rows)
    if unread:
        _declare_unread(out, pos, sq, glob, unread)
    return out


def _declare_unread(
    out: Stream, pos: list[str], sq, glob: str | None, unread: list[str]
) -> None:
    """Say what a search stage whose walk stopped at its file cap did not
    read. The walk reads the first ``REPO_SCAN_MAX_FILES`` files in path
    order, as ``ctx search``'s Python scan does, and said nothing of the
    rest: `search '\\.charge\\b' lang:python` on a 5,007-file tree returned
    0 rows, and the empty diagnosis told the reader the evidence "may not
    exist yet", for an access in a file past the cap.

    The statement rides ``disclosure``, so it is printed under the census
    whatever stages follow (a `count` of 0 is no answer either): how many
    files the walk read of how many, then ``ctx search``'s own capped line,
    which counts the files it did not read, names the subtrees holding them
    and gives the ``ctx search`` of the first, with the stage's pattern and
    filters (only the first pattern: it is the only one the stage
    searches). ``note`` makes a 0-row result say so instead of blaming the
    source."""
    from ctx._retrieval.search import _unread_note
    from ctx._retrieval.targets import REPO_SCAN_MAX_FILES
    from ctx.refs import parse_ref

    tokens: list[str] = []
    first = True
    for tok in pos:
        if tok in sq.patterns:  # a token is a filter or a pattern by itself
            if not first:
                continue
            first = False
        tokens.append(tok)
    capped = _unread_note(
        parse_ref("repo:"), unread, tokens, fixed=False, mode_all=False, glob=glob, roots=None
    ).strip()
    read = REPO_SCAN_MAX_FILES
    k = len(unread)
    out.disclosure = (
        f"search scanned: {fmt_int(read)} of {fmt_int(read + k)} files · {capped}"
    )
    out.note = (
        f"no match in the {fmt_int(read)} files the walk read; the {fmt_int(k)} "
        f"past its cap {'were' if k != 1 else 'was'} not searched (the search scanned "
        "line under the census names the search that reads them)"
    )


def _search_targets(
    qc: _Ctx, sq, pattern: str, glob: str | None, *, unread: list[str] | None = None
):
    """The files a search stage reads: index candidates when the index can
    narrow, else the whole (filtered) corpus, of which the walk reads the
    first ``REPO_SCAN_MAX_FILES`` in path order. ``unread``, when given,
    receives the paths past that cap (the index path has none)."""
    from ctx import codeindex, searchq
    from ctx._retrieval.targets import REPO_SCAN_MAX_FILES
    from ctx.refs import parse_ref
    from ctx.retrieval import _resolve_repo_targets

    keep = (lambda rel: searchq.keep_path(rel, sq)) if sq.has_filters else None
    expr = codeindex.expr_for_regex(pattern)
    idx = None
    if not codeindex.is_unrestricted(expr) or sq.syms:
        try:
            idx = codeindex.open_index(qc.store, qc.ws)
        except Exception:
            idx = None
    if idx is None:
        targets, _, _ = _resolve_repo_targets(
            qc.store, qc.ws, parse_ref("repo:"), glob=glob, scope=None, keep=keep,
            max_files=REPO_SCAN_MAX_FILES, unread=unread,
        )
        # The session ledger is bookkeeping, never evidence (hook.py rule;
        # execution.py excludes it from generation hashing likewise) — and
        # since the q dry-run guard rail records pipeline texts there, a
        # ledger-scanning search would match its own guard state.
        return [t for t in targets
                if LEDGER_DIR_NAME not in str(t.label).replace("\\", "/").split("/")]
    try:
        from ctx._retrieval.targets import _glob_match

        subset = [r for r in idx.files if not glob or _glob_match(r, glob)]
        if keep is not None:
            subset = [r for r in subset if keep(r)]
        if sq.syms:
            defining = set()
            for name in sq.syms:
                defining.update(rel for rel, _k, _l in idx.files_defining(name))
            subset = [r for r in subset if r in defining]
        rels = idx.candidates(expr, subset=subset)
    finally:
        idx.close()
    from ctx._retrieval.targets import SearchTarget

    out = []
    for rel in rels:
        try:
            data = (qc.ws.root / rel).read_bytes()
        except OSError:
            continue
        if b"\x00" in data[:8192]:
            continue
        out.append(SearchTarget(label=rel, text=data.decode("utf-8", "replace")))
    return out


# ------------------------------------------------------------ history stages
HISTORY_FILE_CAP = 24  # files annotated per ``history`` stage


def _stage_commits(qc: _Ctx, stream: Stream, args: list[str]) -> Stream:
    """``commits <text> [type:diff] [after:D] [before:D] [author:A] [file:P]
    [--max N]`` — commits as evidence rows (git log). ``type:commit`` (the
    default) matches messages; ``type:diff`` matches what changed."""
    from ctx import searchq

    pos = _positionals(args)
    try:
        sq = searchq.parse(pos)
    except searchq.QueryError as e:
        raise QueryError(f"ctx q: commits: {e}") from e
    if sq.kind == "code":
        sq.kind = "commit"
    cap = _flag(args, "--max", DEFAULT_ROW_CAP, int)
    try:
        rows = searchq.history(qc.ws, sq, max_count=max(1, cap))
    except searchq.QueryError as e:
        raise QueryError(f"ctx q: commits: {e}") from e
    out = [
        {"sha": r.sha, "date": r.date, "author": r.author, "subject": r.subject,
         "n_files": len(r.files), "files": ",".join(r.files), "_files": list(r.files)}
        for r in rows
    ]
    return Stream("records", out)


def _stage_touched(qc: _Ctx, stream: Stream, args: list[str]) -> Stream:
    """``touched`` — the files the commit rows name, counted per file
    (most-touched first, then path)."""
    counts: dict[str, int] = {}
    for r in stream.rows:
        files = r.get("_files")
        if files is None:
            files = [f for f in str(r.get("files", "")).split(",") if f]
        for f in files:
            counts[f] = counts.get(f, 0) + 1
    rows = [{"file": f, "commits": n} for f, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    return Stream("files", rows, omitted=stream.omitted)


def _stage_history(qc: _Ctx, stream: Stream, args: list[str]) -> Stream:
    """``history [--line]`` — annotate sites/files with the commit that last
    changed the file (or, with ``--line``, that line: git blame). Bounded to
    the first HISTORY_FILE_CAP distinct files; the rest carry no annotation
    and the omission is declared in the note."""
    from ctx import searchq

    by_line = "--line" in args
    cache: dict[tuple[str, int | None], object] = {}
    tracked_files: set[str] = set()
    all_files: set[str] = set()
    rows = []
    for r in stream.rows:
        rel = str(r.get("file", ""))
        key = (rel, int(r["line"]) if by_line and r.get("line") else None)
        all_files.add(rel)
        if rel not in tracked_files:
            if len(tracked_files) >= HISTORY_FILE_CAP:
                rows.append(dict(r))
                continue
            tracked_files.add(rel)
        if key not in cache:
            cache[key] = searchq.last_change(qc.ws, rel, line=key[1])
        c = cache[key]
        row = dict(r)
        if c is not None:
            row.update({"commit": c.sha, "date": c.date, "author": c.author, "subject": c.subject})
        rows.append(row)
    out = Stream(stream.kind, rows, omitted=stream.omitted, groups=stream.groups)
    if len(all_files) > HISTORY_FILE_CAP:
        out.note = f"history annotated the first {HISTORY_FILE_CAP} files of {len(all_files)}"
    return out


def _stage_corpus(qc: _Ctx, stream: Stream, args: list[str]) -> Stream:
    """M-K2 ``file_select``: the bounded eligible file set, with a coverage
    receipt. Engines (git → fd → walk) live in ``ctx.filesets``."""
    from ctx import filesets

    rows, coverage, omitted = filesets.select(
        qc.ws,
        exts=_multi_flag(args, "--ext"),
        globs=_multi_flag(args, "--glob"),
        excludes=_multi_flag(args, "--exclude"),
        changed="--changed" in args,
        max_files=_flag(args, "--max", None, int),
    )
    out = Stream("files", rows, omitted=omitted)
    out.coverage = coverage
    if not rows and "--changed" in args:
        out.note = (
            "no changed files this generation — clean tree, or a non-git "
            "workspace (changed binds to generation facts, never mtime); "
            "drop --changed to select from the full corpus"
        )
    return out


def _json_pointer(doc, pointer: str):
    """RFC 6901, via the one implementation in :mod:`ctx.textutil`."""
    from ctx.textutil import json_pointer

    return json_pointer(doc, pointer)


def _records_rows(text: str, *, jsonl: bool, pointer: str | None) -> list[dict]:
    """Typed rows from a stored JSON/JSONL artifact. Dict items become rows
    verbatim; scalars/arrays are wrapped as ``{"value": item}``."""

    def _norm(items) -> list[dict]:
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list):
            items = [items]
        return [
            it if isinstance(it, dict) else {"value": it}
            for it in items
        ]

    if jsonl:
        rows: list[dict] = []
        for i, ln in enumerate(text.splitlines(), start=1):
            if not ln.strip():
                continue
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError as e:
                raise QueryError(
                    f"ctx q: records --jsonl: line {i} is not JSON ({e.msg})"
                ) from e
            rows.extend(_norm(obj))
        return rows
    try:
        doc = json.loads(text)
    except json.JSONDecodeError:
        # One labeled retry as JSONL before failing: tool output is often
        # JSON Lines without saying so.
        try:
            return _records_rows(text, jsonl=True, pointer=None)
        except QueryError:
            raise QueryError(
                "ctx q: records: artifact is neither a JSON document nor JSON "
                "Lines; for line-delimited streams pass --jsonl"
            ) from None
    if pointer:
        from ctx.textutil import JsonPointerError

        try:
            doc = _json_pointer(doc, pointer)
        except (JsonPointerError, KeyError, IndexError, ValueError) as e:
            raise QueryError(
                f"ctx q: records --pointer {pointer!r} does not resolve ({e})"
            ) from e
    return _norm(doc)


def _stage_records_src(qc: _Ctx, stream: Stream, args: list[str]) -> Stream:
    """M-K3 ``record_transform`` source: open a stored artifact (run stream
    or blob) as the ``records`` kind — compiler/test/SARIF/lockfile JSON
    becomes queryable where it already lives, the store."""
    handle = _need_arg(args, "records", "a <handle> (run:<id>[#stream] | blob:<id>)")
    pointer = _flag(args, "--pointer", None)
    jsonl = "--jsonl" in args
    from ctx.refs import parse_ref

    try:
        ref = parse_ref(handle)
    except Exception as e:
        raise QueryError(f"ctx q: records: bad handle {handle!r} ({e})") from e
    from ctx._retrieval.targets import _resolve_run_targets, _stream_text

    try:
        if ref.kind == "blob":
            blob_id = qc.store.resolve_id(ref.id or "", kinds=("blob",))
            text = _stream_text(qc.store, blob_id)
        elif ref.kind == "run":
            targets, _skipped = _resolve_run_targets(qc.store, ref)
            if not targets:
                out = Stream("records", [])
                out.note = (
                    f"{handle} has no text streams — pick one with "
                    "#stdout/#stderr, or the run captured nothing"
                )
                return out
            text = targets[0].text
        else:
            raise QueryError(
                f"ctx q: records reads run:/blob: handles, got {ref.kind!r}"
            )
    except QueryError:
        raise
    except Exception as e:
        raise QueryError(f"ctx q: records: cannot resolve {handle!r} ({e})") from e
    return Stream("records", _records_rows(text, jsonl=jsonl, pointer=pointer))


# ------------------------------------------------------- transform stages
def _stage_files(qc: _Ctx, stream: Stream, args: list[str]) -> Stream:
    counts: dict[str, int] = {}
    for r in stream.rows:
        f = str(r.get("file", ""))
        counts[f] = counts.get(f, 0) + 1
    rows = [
        {"file": f, "n": n}
        for f, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return Stream("files", rows, omitted=stream.omitted)


def _outline_text(qc: _Ctx, rel: str) -> str:
    try:  # engineer A's M-F skeleton tier, when present (fail-open otherwise)
        from ctx.skeleton import (  # type: ignore[import-not-found]
            skeleton_for,
            skeleton_outline,
        )

        sk = skeleton_for(qc.store, qc.ws, rel)
        txt = (
            skeleton_outline(sk, qc.ws.config.budgets.digest_tokens)
            if isinstance(sk, dict)
            else sk
        )
        if isinstance(txt, str) and txt:
            return txt
    except Exception:
        pass
    if rel.endswith(".py"):
        try:
            from ctx.retrieval import _stats_outline

            return _stats_outline(qc.store, qc.ws, rel)
        except Exception as e:
            return f"[outline repo:{rel}] unavailable ({e})"
    return f"[outline repo:{rel}] unavailable (non-python; skeleton tier absent)"


def _stage_outline(qc: _Ctx, stream: Stream, args: list[str]) -> Stream:
    take = stream.rows[:OUTLINE_FILE_CAP]
    omitted = stream.omitted + (len(stream.rows) - len(take))
    rows = [
        {"file": str(r.get("file", "")), "text": _outline_text(qc, str(r.get("file", "")))}
        for r in take
    ]
    return Stream("text", rows, omitted=omitted)


def _stage_get(qc: _Ctx, stream: Stream, args: list[str]) -> Stream:
    context = max(0, _flag(args, "--context", 2, int))
    from ctx.retrieval import Selector, get

    take = stream.rows[:GET_SITE_CAP]
    omitted = stream.omitted + (len(stream.rows) - len(take))
    rows = []
    for r in take:
        rel, line = str(r.get("file", "")), int(r.get("line", 1) or 1)
        a, b = max(1, line - context), line + context
        try:
            text = get(qc.store, qc.ws, f"repo:{rel}", Selector(lines=(a, b)))
        except Exception:
            omitted += 1
            continue
        row = {"file": rel, "line": line, "text": text}
        if r.get("via"):
            row["via"] = r["via"]  # the census still counts what is unresolved
        if r.get(ENGINE_ROW):
            row[ENGINE_ROW] = True  # and `top` what the engine returned
        rows.append(row)
    return Stream("text", rows, omitted=omitted)


# ------------------------------------------------------------- combinators
def _stage_group(qc: _Ctx, stream: Stream, args: list[str]) -> Stream:
    """Order rows by group size and mint the group census.

    Under a source's disclosure with ``via`` rows (refs' candidates), the
    engine's answer leads instead: groups holding engine rows rank first, by
    how many they hold (then by key, which is the order they had before any
    candidate existed), candidate-only groups follow by size, and every
    engine row precedes every candidate, each class in group order. Ranked
    by size, the 197 `d.get` candidates of one file outranked the 3 sites
    pyright returned for `Store.get`, so `refs Store.get | group file`
    printed 68 candidate lines and none of the engine's, and `| top 3`
    dropped the engine's files outright. A `records` field named `via` is
    data: without a disclosure the order is size, as it always was.
    """
    fld = _need_arg(args, "group", "a <field>")
    for r in stream.rows:
        r["_group"] = str(_field(r, fld))
    rows, order = _rank_groups(stream, stream.rows)
    out = Stream(stream.kind, rows, omitted=stream.omitted, omitted_reason=stream.omitted_reason)  # was dropping the specific omission remedy
    out.groups = order
    return out


def _rank_groups(stream: Stream, rows: list[dict]) -> tuple[list[dict], list[tuple[str, int]]]:
    """``rows`` (each carrying its ``_group`` key) in group order, and the
    group census: by size, or, under ``stream``'s disclosure with ``via``
    rows among ``rows``, the engine's groups first (see :func:`_stage_group`).

    The rule is applied to the rows given, so `where` re-ranks with it: a
    rank fixed while engine rows existed outlived them, and after `where
    via=ast` removed every one, `top 1` kept a former engine group holding
    one candidate over the group holding five, under a census still saying
    "engine rows first"."""
    marked = stream.disclosure is not None and any(r.get("via") for r in rows)
    sizes: dict[str, int] = {}
    engine: dict[str, int] = {}
    for r in rows:
        k = str(r.get("_group", ""))
        sizes[k] = sizes.get(k, 0) + 1
        if not r.get("via"):
            engine[k] = engine.get(k, 0) + 1

    def group_key(kv: tuple[str, int]) -> tuple:
        k, n = kv
        if not marked:
            return (-n, k)
        e = engine.get(k, 0)
        return (0, -e, k) if e else (1, -n, k)

    order = sorted(sizes.items(), key=group_key)
    rank = {k: i for i, (k, _) in enumerate(order)}
    ranked = sorted(
        enumerate(rows),
        key=lambda ir: (
            1 if marked and ir[1].get("via") else 0,
            rank[str(ir[1].get("_group", ""))],
            ir[0],
        ),
    )
    return [r for _, r in ranked], order


def _stage_top(qc: _Ctx, stream: Stream, args: list[str]) -> Stream:
    raw = _need_arg(args, "top", "an <N>")
    try:
        # bounds.count, not max(1, ...): `top 0` must yield zero rows. Flooring
        # at 1 turned an explicit request for nothing into one row (ctx.bounds).
        n = bounds.count(int(raw))
    except ValueError as e:
        raise QueryError(f"ctx q: top needs an integer, got {raw!r}") from e
    # The reason set here is for top's OWN drops; the executor keeps the
    # upstream declaration for the rows dropped upstream (``_advance``).
    # Carrying the upstream reason over both put `refs`' "all via ast
    # candidates" on the engine rows `top` cut.
    if stream.groups is not None:
        keep = {k for k, _ in stream.groups[:n]}
        rows = [r for r in stream.rows if r.get("_group") in keep]
        dropped = [r for r in stream.rows if r.get("_group") not in keep]
        out = Stream(
            stream.kind, rows, omitted=stream.omitted + len(dropped),
            omitted_reason=_top_drop_reason(stream, dropped, n, grouped=True),
        )
        out.groups = stream.groups[:n]
        return out
    rows = stream.rows[:n]
    return Stream(
        stream.kind, rows, omitted=stream.omitted + (len(stream.rows) - len(rows)),
        omitted_reason=_top_drop_reason(stream, stream.rows[n:], n, grouped=False),
    )


def _top_drop_reason(stream: Stream, dropped: list[dict], n: int, *, grouped: bool) -> str | None:
    """What `top` cut, when it cut rows a source's engine returned.

    Under a source's disclosure, the engine's own rows are marked
    (:data:`ENGINE_ROW`, carried by `where`, `group`, `top`, `history` and
    `get`); when `top` drops any, the declaration counts them, so a result
    showing only candidates cannot read as an engine that returned nothing.
    Otherwise None: the default ("narrow with where/top") is right for a cut
    of candidates or of any other stream, and keeps those outputs as they
    were. A row a later stage derived (a `files`, `count`, `distinct`,
    `histogram` or `outline` row) is neither: it was counted as an engine
    row for lacking ``via``, and `refs charge | files | top 3` declared 11
    "engine rows" where the engine had returned 1."""
    if stream.disclosure is None:
        return None
    n_engine = sum(1 for r in dropped if r.get(ENGINE_ROW))
    if not n_engine:
        return None
    what = f"{fmt_int(n_engine)} engine row{'s' if n_engine != 1 else ''}"
    n_cand = sum(1 for r in dropped if r.get("via"))
    if n_cand:
        vias = "/".join(sorted({str(r["via"]) for r in dropped if r.get("via")}))
        what += f" and {fmt_int(n_cand)} via {vias} candidate{'s' if n_cand != 1 else ''}"
    unit = f" group{'s' if n != 1 else ''}" if grouped else ""
    return f"{what} past top {fmt_int(n)}{unit}; raise N to keep them"


_WHERE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(!=|=|~)(.*)$")


def _field(r: dict, fld: str):
    """A row's value for a field a user named (`group`, `where`, `distinct`,
    `histogram`). :data:`ENGINE_ROW` is the executor's mark, not data: it is
    absent here, so naming it neither shows nor filters on it."""
    return "" if fld == ENGINE_ROW else r.get(fld, "")


def _engine_first(stream: Stream) -> bool:
    """True when ``stream``'s groups are ranked with the engine's rows first
    (:func:`_rank_groups`): a source's disclosure, and both the engine's own
    rows and ``via`` candidates among the rows. A disclosure that is only a
    note (no candidate added) leaves the rank by size."""
    return (
        stream.groups is not None
        and stream.disclosure is not None
        and any(r.get("via") for r in stream.rows)
        and any(r.get(ENGINE_ROW) for r in stream.rows)
    )


def _regroup(groups, rows):
    """Recompute a group census from surviving rows, preserving group order.

    ``groups`` is a census OF ``rows``; the moment a stage filters rows it
    becomes a statement about data that is no longer there. Carrying it
    through unchanged is how `where` fed a stale census to every stage after
    it -- `top` picked groups by pre-filter rank and `count` reported
    pre-filter totals, both silently. Emptied groups drop out; the surviving
    order is the order they already had, so determinism is unaffected.
    """
    if groups is None:
        return None
    counts: dict = {}
    for r in rows:
        g = r.get("_group")
        if g is not None:
            counts[g] = counts.get(g, 0) + 1
    return [(k, counts[k]) for k, _ in groups if counts.get(k)]


def _stage_where(qc: _Ctx, stream: Stream, args: list[str]) -> Stream:
    cond = _need_arg(args, "where", "a <field><op><value> (ops: = != ~)")
    m = _WHERE_RE.match(cond)
    if not m:
        raise QueryError(
            f"ctx q: bad where clause {cond!r}; grammar: <field><op><value> "
            "with op one of = != ~(substring)"
        )
    fld, op, val = m.group(1), m.group(2), m.group(3)
    if op == "=":
        keep = lambda r: str(_field(r, fld)) == val  # noqa: E731
    elif op == "!=":
        keep = lambda r: str(_field(r, fld)) != val  # noqa: E731
    else:
        keep = lambda r: val in str(_field(r, fld))  # noqa: E731
    rows = [r for r in stream.rows if keep(r)]
    out = Stream(stream.kind, rows, omitted=stream.omitted)
    # Derived state must not outlive its source (see _regroup). When the
    # groups were ranked engine-first, the rank itself depends on which rows
    # are left (the engine's groups lead only while engine rows remain), so
    # it is redone. Any other rank is kept, as it always was: redone under a
    # disclosure that was only a note (a file that did not parse, no row
    # added), it re-sorted tied groups and `top` kept a different one than
    # the same pipeline without the note.
    if _engine_first(stream):
        out.rows, out.groups = _rank_groups(stream, rows)
    else:
        out.groups = _regroup(stream.groups, rows)
    return out


def _stage_count(qc: _Ctx, stream: Stream, args: list[str]) -> Stream:
    """One row of ``n``, or one per group in group order. When the groups
    are ranked engine-first, each also counts its engine rows
    (``engine_rows``), the key they are ranked by: without it a group of 2
    listed above a group of 3 read as a mis-sort, since the census line
    that says "engine rows first" is not printed for these records."""
    if stream.groups is not None:
        if _engine_first(stream):
            engine: dict[str, int] = {}
            for r in stream.rows:
                if not r.get("via"):
                    k = str(r.get("_group", ""))
                    engine[k] = engine.get(k, 0) + 1
            rows = [
                {"group": k, "n": n, "engine_rows": engine.get(k, 0)}
                for k, n in stream.groups
            ]
        else:
            rows = [{"group": k, "n": n} for k, n in stream.groups]
    else:
        rows = [{"n": len(stream.rows)}]
    return Stream("records", rows, omitted=stream.omitted)


def _stage_distinct(qc: _Ctx, stream: Stream, args: list[str]) -> Stream:
    """M-K3: the unique values of one field, sorted — ``sort -u`` as a
    typed, closed stage."""
    fld = _need_arg(args, "distinct", "a <field>")
    vals = sorted({str(_field(r, fld)) for r in stream.rows})
    return Stream("records", [{fld: v} for v in vals], omitted=stream.omitted)


_HISTOGRAM_BUCKETS = 10


def _stage_histogram(qc: _Ctx, stream: Stream, args: list[str]) -> Stream:
    """M-K3: value distribution of one field. All-numeric values get
    equal-width buckets; otherwise a categorical census sorted by
    (-count, value), capped at the bucket count with declared omission."""
    fld = _need_arg(args, "histogram", "a <field>")
    n_buckets = bounds.count(_flag(args, "--buckets", _HISTOGRAM_BUCKETS, int))
    if n_buckets == 0:
        # Zero buckets is an empty census, not one bucket and not a crash.
        # `max(1, ...)` used to hide this: it floored the request to a single
        # bucket, which silently widened it. Routing through bounds.count made
        # the zero real and exposed that the arithmetic below divides by this
        # value -- a defensive floor doing load-bearing work by accident.
        return Stream("records", [], omitted=stream.omitted)
    raw = [str(_field(r, fld)) for r in stream.rows]
    nums: list[float] | None
    try:
        nums = [float(v) for v in raw] if raw else None
    except ValueError:
        nums = None
    # `float("inf")` and `float("nan")` parse without raising, then poison
    # every downstream arithmetic step: (hi - lo) is inf or nan, the bucket
    # width follows, and int() of the result raises OverflowError out of a
    # stage documented as always producing a bounded census. A field holding
    # a non-finite value is not a numeric distribution -- fall back to the
    # categorical census, which is total by construction.
    if nums is not None and not all(math.isfinite(v) for v in nums):
        nums = None
    if nums:
        lo, hi = min(nums), max(nums)
        if lo == hi:
            rows = [{"bucket": format(lo, "g"), "n": len(nums)}]
            return Stream("records", rows, omitted=stream.omitted)
        width = (hi - lo) / n_buckets
        counts = [0] * n_buckets
        for v in nums:
            counts[min(n_buckets - 1, int((v - lo) / width))] += 1
        rows = [
            {
                "bucket": f"{format(lo + i * width, 'g')}–{format(lo + (i + 1) * width, 'g')}",
                "n": c,
            }
            for i, c in enumerate(counts)
        ]
        return Stream("records", rows, omitted=stream.omitted)
    sizes: dict[str, int] = {}
    for v in raw:
        sizes[v] = sizes.get(v, 0) + 1
    order = sorted(sizes.items(), key=lambda kv: (-kv[1], kv[0]))
    kept = order[:n_buckets]
    omitted = stream.omitted + sum(c for _, c in order[n_buckets:])
    rows = [{"bucket": k, "n": c} for k, c in kept]
    return Stream("records", rows, omitted=omitted)


# ------------------------------------------------------------ registration
register_stage("refs", _stage_refs, input_kinds=(), output_kind="sites",
               doc="refs <Symbol> — reference sites (codeverbs engine)")
register_stage("callers", _stage_callers, input_kinds=(), output_kind="sites",
               doc="callers <Symbol> — direct callers (ast call graph)")
register_stage("callees", _stage_callees, input_kinds=(), output_kind="sites",
               doc="callees <Symbol> — in-repo callees (ast call graph)")
register_stage("impact", _stage_impact, input_kinds=(), output_kind="sites",
               doc="impact <Symbol> [--depth N] — transitive callers, depth≤6")
register_stage("search", _stage_search, input_kinds=(), output_kind="sites",
               doc="search <pattern> [file:P] [!file:P] [lang:L] [sym:S] [case:no] "
                   "[--glob G] — regex over repo files (index-narrowed, verified)")
register_stage("commits", _stage_commits, input_kinds=(), output_kind="records",
               doc="commits <text> [type:diff] [after:D] [before:D] [author:A] "
                   "[file:P] [--max N] — commits as evidence (git log)",
               empty_hint="no commit matched — try type:diff for a change to the "
                          "code rather than the message, or widen after:/file:")
register_stage("touched", _stage_touched, input_kinds=("records",), output_kind="files",
               doc="touched — files the commit rows name, most-touched first")
register_stage("history", _stage_history, input_kinds=("sites", "files"), output_kind=SAME,
               doc=f"history [--line] — annotate with the last commit per file "
                   f"(or per line: blame), first {HISTORY_FILE_CAP} files")
register_stage("corpus", _stage_corpus, input_kinds=(), output_kind="files",
               doc="corpus [--ext E]… [--glob G]… [--exclude G]… [--changed] "
                   "[--max N] — bounded eligible file set (git → fd → walk)",
               empty_hint="no files selected — loosen --ext/--glob/--exclude, "
                          "or drop --changed on a clean tree")
register_stage("records", _stage_records_src, input_kinds=(), output_kind="records",
               doc="records <handle> [--jsonl] [--pointer /p] — stored JSON/JSONL "
                   "artifact as a typed record stream",
               empty_hint="the artifact parsed to zero records — check the "
                          "handle's stream (#stdout/#stderr) and --pointer")
register_stage("files", _stage_files, input_kinds=("sites",), output_kind="files",
               doc="files — dedup sites to per-file counts")
register_stage("outline", _stage_outline, input_kinds=("files",), output_kind="text",
               doc=f"outline — priced symbol outline per file (cap {OUTLINE_FILE_CAP})")
register_stage("get", _stage_get, input_kinds=("sites",), output_kind="text",
               doc=f"get [--context N] — bounded slice per site (cap {GET_SITE_CAP})")
register_stage("group", _stage_group, input_kinds=KINDS, output_kind=SAME,
               doc="group <field> — order rows by group size (an engine's rows "
                   "first after refs), mint group census")
register_stage("top", _stage_top, input_kinds=KINDS, output_kind=SAME,
               doc="top <N> — keep top N groups (after group) or first N rows")
register_stage("where", _stage_where, input_kinds=KINDS, output_kind=SAME,
               doc="where <field><op><value> — filter rows (= != ~substring)")
register_stage("count", _stage_count, input_kinds=KINDS, output_kind="records",
               doc="count — row count, or per-group counts after group (with "
                   "each group's engine_rows when the engine's rows rank first)")
register_stage("distinct", _stage_distinct, input_kinds=REPRESENTATION_KINDS,
               output_kind="records",
               doc="distinct <field> — unique values of a field, sorted")
register_stage("histogram", _stage_histogram, input_kinds=REPRESENTATION_KINDS,
               output_kind="records",
               doc="histogram <field> [--buckets N] — numeric buckets or "
                   "categorical census of a field")


# ---------------------------------------------------------------- execution
def _load_registered_extensions() -> None:
    """Late binding: engineer C's facts.py registers fact stages at import.
    Fail-open by contract — q works when facts is absent or broken."""
    try:
        import ctx.facts  # noqa: F401
    except Exception:
        pass


# ------------------------------------------- self-healing empty results
# Debt fac2339eff: an affordance whose empty result teaches nothing
# converts to re-execution (live A/B: 3 identical dry joins + 1 malformed
# variant, then abandonment). Empty results diagnose themselves; identical
# dry re-issues get a stronger banner but ALWAYS still execute.
Q_DRY_REMEMBER = 8  # last N 0-row pipeline texts remembered per session
_QDRY_STATE = "q-dry.json"
_QDRY_LEDGER = "q-dry.jsonl"


def _empty_diagnosis(
    stage_stats: list[tuple[str, int, int, str | None]],
) -> tuple[str, str] | None:
    """Walk the per-stage trace (always recorded; ``--trace`` only prints
    it) to the first stage whose output hit 0 rows. Returns
    ``(diagnosis_line, hint)`` or None when no stage went empty."""
    for i, (name, n_in, n_out, note) in enumerate(stage_stats, start=1):
        if n_out != 0:
            continue
        st = STAGES.get(name)
        hint = note or (st.empty_hint if st is not None else None)
        if not hint:
            doc = st.doc if st is not None else name
            if st is not None and not st.input_kinds:
                hint = (
                    "the source produced no rows — the evidence it reads may "
                    f"not exist yet; create it first ({doc})"
                )
            elif n_in:
                hint = (
                    f"all {fmt_int(n_in)} upstream rows were filtered out here "
                    f"— loosen this stage's arguments ({doc})"
                )
            else:
                hint = f"no rows reached this stage ({doc})"
        return f"0 rows after stage {i} ({name}): {hint}", hint
    return None


def _qdry_read(root) -> list[str]:
    """Last-N 0-row pipeline texts, oldest first. Fail-open: [] on any
    problem (the guard rail degrades to silence, never to an error)."""
    try:
        doc = json.loads(
            session_reads_path(root, _QDRY_STATE).read_text(encoding="utf-8")
        )
        dry = doc.get("dry") if isinstance(doc, dict) else None
        if isinstance(dry, list):
            return [str(p) for p in dry][-Q_DRY_REMEMBER:]
    except Exception:
        pass
    return []


def _qdry_write(root, dry: list[str]) -> None:
    """Atomic temp+rename write of the dry-pipeline state (house pattern:
    reflex.json). Fail-open — never raises."""
    try:
        d = session_reads_path(root, _QDRY_STATE).parent
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = json.dumps({"dry": dry[-Q_DRY_REMEMBER:]}, sort_keys=True)
        fd, tmp = tempfile.mkstemp(dir=str(d), prefix=".q-dry-")
        try:
            os.write(fd, payload.encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, str(d / _QDRY_STATE))
    except Exception:
        pass


def _qdry_ledger_append(root, pipeline: str) -> None:
    """One line per dry re-issue for the reflex plane. ``ts`` is
    operational-only (house rule: the ledger minus ts is a pure function
    of the session's query sequence). Fail-open — never raises."""
    try:
        d = session_reads_path(root, _QDRY_LEDGER).parent
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        line = json.dumps(
            {"op": "q_dry_rerun", "pipeline": pipeline, "ts": time.time()},
            sort_keys=True,
        )
        with open(d / _QDRY_LEDGER, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def _qdry_note(root, pipeline: str, is_empty: bool, hint: str | None) -> str | None:
    """Apply the dry-run guard rail for one executed pipeline. Returns the
    stronger banner when this exact text just returned 0 rows and did so
    again — while the caller STILL emits the executed result (never
    blocks). Deterministic given the session's query sequence; every path
    fail-open."""
    try:
        dry = _qdry_read(root)
        if not is_empty:
            if pipeline in dry:
                _qdry_write(root, [p for p in dry if p != pipeline])
            return None
        banner = None
        if pipeline in dry:
            banner = (
                "this exact query returned 0 rows moments ago — the missing "
                f"precondition is: {hint or 'unknown (no stage hint)'}; "
                "re-running unchanged will not differ"
            )
            _qdry_ledger_append(root, pipeline)
        _qdry_write(root, [p for p in dry if p != pipeline] + [pipeline])
        return banner
    except Exception:
        return None


def _row_line(kind: str, r: dict) -> str:
    hist = f" · {r['commit']} {r['date']} {r['author']}" if "commit" in r else ""
    if kind == "sites":
        what = str(r.get("text") or r.get("symbol") or "")
        depth = f" · depth {r['depth']}" if "depth" in r else ""
        via = f" · via {r['via']}" if r.get("via") else ""
        return f"repo:{r.get('file','')}:L{r.get('line','?')}: {what}{depth}{via}{hist}"
    if kind == "files":
        if "commits" in r:
            return f"{r.get('file','')} · {fmt_int(int(r.get('commits', 0)))} commits{hist}"
        if "n" in r:
            return f"{r.get('file','')} · {fmt_int(int(r.get('n', 0)))} sites{hist}"
        if "size" in r:
            return f"{r.get('file','')} · {fmt_int(int(r.get('size', 0)))} B"
        return str(r.get("file", ""))
    if kind == "symbols":
        return f"{r.get('symbol', r.get('name',''))}  {r.get('file','')}:{r.get('line','')}"
    # records (and any future kind): sorted key=value, private fields hidden
    return " · ".join(
        f"{k}={r[k]}" for k in sorted(r) if not k.startswith("_")
    )


def _render(
    ws: Workspace,
    store: Store,
    query: str,
    n_stages: int,
    out: Stream,
    trace: list[str] | None,
    empty_diag: str | None = None,
    dry_banner: str | None = None,
) -> str:
    # Derived, addressable result set (v1-lite: final stream only; per-stage
    # blobs deferred — the --trace ledger is stage provenance today).
    public_rows = [
        {k: v for k, v in r.items() if not k.startswith("_")} for r in out.rows
    ]
    payload = {
        "format": "ctx.q/v1",
        "kind": out.kind,
        "query": query,
        "rows": public_rows,
        "omitted_upstream": out.omitted,
    }
    if out.coverage:
        payload["coverage"] = out.coverage
    if out.disclosure:
        payload["disclosure"] = out.disclosure
    if out.trailer:
        # Printed after the answer, not on the disclosure line; the stored
        # answer keeps it, or a reader of the blob loses the caveat.
        payload["note"] = out.trailer
    blob_id = store.put_blob(canonical_json(payload))
    short = short_id(blob_id)

    lines = [f"[ctx q · {n_stages} stages · {out.kind} · blob:{short}]"]
    total = len(out.rows)
    shown_rows = out.rows[:RENDER_CAP]
    census = f"rows (census): {fmt_int(total)} · shown: {fmt_int(len(shown_rows))}"
    if out.omitted:
        why = out.omitted_reason or _DEFAULT_OMISSION
        census += f" · capped: {fmt_int(out.omitted)} rows omitted upstream ({why})"
    # A census of mixed provenance says so on the census line itself: rows a
    # source added outside its engine's own answer carry ``via`` (refs'
    # unresolved-receiver candidates), and counting them as resolved is the
    # confident wrong census this exists to prevent. Only under a source's
    # disclosure: a `records` artifact may well have a field named `via`.
    vias = (
        sorted({str(r["via"]) for r in out.rows if r.get("via")})
        if out.disclosure
        else []
    )
    if vias:
        n_via = sum(1 for r in out.rows if r.get("via"))
        census += (
            f" · {fmt_int(n_via)} of them via {'/'.join(vias)}: candidates the "
            f"engine did not resolve (where via!={vias[0]} drops them)"
        )
    lines.append(census)
    if out.disclosure:
        lines.append(out.disclosure)
    if out.coverage:
        cov = out.coverage
        seg = (
            f"coverage: considered {fmt_int(int(cov.get('considered', 0)))} · "
            f"selected {fmt_int(int(cov.get('selected', 0)))} · "
            f"engine {cov.get('engine', '?')}"
        )
        if cov.get("generation"):
            seg += f" · gen {cov['generation']}"
        lines.append(seg)
    # Self-healing emptiness: a 0-row result is never a bare census — the
    # per-stage diagnosis (and, on an identical dry re-issue, the stronger
    # banner) is evidence, not a suggestion; it must survive the
    # engagement filter, so it is emitted as plain lines, never under a
    # "next:" affordance block.
    if total == 0 and empty_diag:
        lines.append(empty_diag)
    if dry_banner:
        lines.append(dry_banner)
    if out.groups is not None:
        head = out.groups[:10]
        # `group` ranks the engine's groups first under a disclosure with
        # candidates; say so, or a 2-row group above a 197-row one reads
        # as a mis-sort. Only while engine rows are left to lead: with none
        # (`where via=ast`) the rank is by size and the census says nothing.
        engine_led = vias and any(r.get(ENGINE_ROW) for r in out.rows)
        ranked = ", engine rows first" if engine_led else ""
        gline = f"groups (census{ranked}): " + " · ".join(f"{k or '∅'}:{n}" for k, n in head)
        if len(out.groups) > len(head):
            gline += f" · … +{fmt_int(len(out.groups) - len(head))} more groups"
        lines.append(gline)

    if out.kind == "text":
        for r in shown_rows:
            lines.append(str(r.get("text", "")))
    else:
        for r in shown_rows:
            lines.append(_row_line(out.kind, r))
    if total > len(shown_rows):
        lines.append(
            f"… +{fmt_int(total - len(shown_rows))} more rows · full set: "
            f"ctx get blob:{short} --json-pointer /rows"
        )
    if trace is not None:
        lines.append("trace:")
        lines.extend(f"  {t}" for t in trace)
    return "\n".join(lines)


#: The private row field that marks a row as the source engine's own answer
#: when the source carries a disclosure (refs with candidates added). Private
#: fields are never rendered or stored (``_render``, the plan ops).
ENGINE_ROW = "_engine"

#: The declaration of a drop that names no reason: right for a row cap, whose
#: rows a narrower stream brings back.
_DEFAULT_OMISSION = "declared; narrow with where/top"


def _advance(
    qc: _Ctx,
    name: str,
    args: list[str],
    stream: Stream,
    drops: list[tuple[str, int, str | None]],
) -> Stream:
    """Run one stage and carry what the executor owns across it.

    The selection receipt (``coverage``) and the source caveat
    (``disclosure``) survive any stage that sets none of its own. The
    stage's row cap is applied. And ``drops``, the pipeline's omission
    ledger ``[(stage, rows, reason)]``, gains an entry for every row this
    stage dropped, so ``omitted_reason`` always accounts for ``omitted``
    as a whole: a stage's reason covers only the rows that stage dropped.
    A reason used to describe the running total, and a later stage that
    carried it while adding drops of its own put the source's statement on
    rows it never made: `refs Store.get | top 2` declared 251 rows "all
    via ast candidates" when one was an engine row `top` cut. One reason
    stays as it reads; several are listed with their counts
    (:func:`_omission_reason`). `run_query` and the ``q.pipe`` plan op
    both execute through here."""
    st = STAGES[name]
    prev_coverage, prev_disclosure = stream.coverage, stream.disclosure
    prev_trailer = stream.trailer
    prev_omitted, prev_reason = stream.omitted, stream.omitted_reason
    out = st.fn(qc, stream, args)
    if out.coverage is None and prev_coverage is not None:
        out.coverage = prev_coverage  # selection receipt survives
    if out.disclosure is None and prev_disclosure is not None:
        out.disclosure = prev_disclosure  # and so does a source caveat
    if out.trailer is None and prev_trailer is not None:
        out.trailer = prev_trailer  # and the note printed after the answer
    added = out.omitted - prev_omitted
    if added > 0:
        # A stage that handed the upstream reason back declared nothing of
        # its own for the rows it added.
        own = out.omitted_reason if out.omitted_reason != prev_reason else None
        _note_drop(drops, name, added, own)
    elif added < 0:  # a stage that restarted the count (none in tree does)
        drops.clear()
        if out.omitted:
            _note_drop(drops, name, out.omitted, out.omitted_reason)
    if len(out.rows) > st.row_cap:
        _note_drop(drops, name, len(out.rows) - st.row_cap, None)
        out.omitted += len(out.rows) - st.row_cap
        out.rows = out.rows[: st.row_cap]
    if drops:
        # Also for a stage that dropped nothing (where, files, count…): it
        # cannot change why rows were dropped upstream, and without this the
        # census after `refs X | where via!=ast` named the generic "narrow
        # with where/top" for rows no `where` can recover.
        out.omitted_reason = _omission_reason(drops)
    return out


def _note_drop(
    drops: list[tuple[str, int, str | None]], stage: str, n: int, reason: str | None
) -> None:
    if drops and drops[-1][0] == stage and drops[-1][2] == reason:
        drops[-1] = (stage, drops[-1][1] + n, reason)
    else:
        drops.append((stage, n, reason))


def _omission_reason(drops: list[tuple[str, int, str | None]]) -> str | None:
    """One declaration for every drop in the ledger. None when no drop named
    a reason (the renderer's default then covers them all, as before); a
    single drop's reason as it reads; otherwise each drop with its count and
    stage: ``53 at refs: all via ast candidates… + 1 at top: 1 engine row
    past top 2; raise N to keep them``."""
    if all(reason is None for _, _, reason in drops):
        return None
    if len(drops) == 1:
        return drops[0][2]
    return " + ".join(
        f"{fmt_int(n)} at {stage}: {reason or _DEFAULT_OMISSION}" for stage, n, reason in drops
    )


def run_query(
    ws: Workspace, store: Store, text: str, *, trace: bool = False,
    may_execute: bool = False,
) -> tuple[str, int]:
    """Execute one total pipeline. Returns (rendered, exit_code): 0 on
    success, 2 on a query error (the rendered text IS the teaching line).

    ``may_execute`` lets a stage run a command: today only ``fails last``,
    which runs the test suite when no captured run exists. Only the CLI
    (``ctx q``) passes True; on the observe-only surfaces (the MCP ``q`` op,
    ``ToolSession.query``) the stage teaches the command instead, because
    running the suite runs the repository's own code (``conftest.py``, the
    tests, a ``pytest.py`` next to them)."""
    _load_registered_extensions()
    try:
        parsed = parse_query(text)
    except QueryError as e:
        return str(e), 2

    qc = _Ctx(ws, store, may_execute=may_execute)
    stream = Stream("start", [])
    # Per-stage trace, ALWAYS recorded (the --trace flag only prints it):
    # the empty-result diagnosis walks this unconditionally.
    stage_stats: list[tuple[str, int, int, str | None]] = []
    try:
        drops: list[tuple[str, int, str | None]] = []
        for i, (name, args) in enumerate(parsed, start=1):
            n_in = len(stream.rows)
            stream = _advance(qc, name, args, stream, drops)
            stage_stats.append((name, n_in, len(stream.rows), stream.note))
            qc.trace.append(
                f"{i} {' '.join([name, *args])} · in {n_in} → out {len(stream.rows)}"
                + (f" · omitted {stream.omitted}" if stream.omitted else "")
            )
    except QueryError as e:
        return str(e), 2

    # Self-healing empty results (debt fac2339eff): diagnose WHERE the
    # stream went empty, and arm the dry-run guard rail — an identical
    # re-issue after a 0-row result banners the missing precondition but
    # STILL executes (never blocks).
    diag = _empty_diagnosis(stage_stats) if not stream.rows else None
    dry_banner = _qdry_note(
        ws.root, text.strip(), not stream.rows, diag[1] if diag else None
    )
    rendered = _render(
        ws,
        store,
        text,
        len(parsed),
        stream,
        qc.trace if trace else None,
        empty_diag=diag[0] if diag else None,
        dry_banner=dry_banner,
    )
    # EDC-spirit emission backstop: the caller may re-bound under a plan;
    # library callers get a bounded digest either way.
    # The model-visible pipeline, once, for the CLI and the MCP op alike:
    # stages quote repository lines, commit subjects and run output.
    from ctx.textutil import encode_exact, sanitize_with_trailer

    # A source's trailer (refs' NUL note) is printed last, after the
    # redaction line, so a budget cut reaches it before the rows and that
    # line. When it does not fit, the cut answer ends at a read of the whole
    # of it, which `--bytes` pages with `next:` under any budget.
    head, tail = sanitize_with_trailer(rendered, ws.config.redaction, stream.trailer)
    handle = None
    if tail and len(encode_exact(head + tail)) > bounds.budget_bytes(ws.config.budgets.result_tokens):
        whole = encode_exact(f"{rendered}\n{stream.trailer}")
        handle = f"ctx get blob:{short_id(store.put_blob(whole))} --bytes 1:{len(whole)}"
    return bounded(head + tail, ws.config.budgets.result_tokens,
                   truncation_continuation=handle), 0
