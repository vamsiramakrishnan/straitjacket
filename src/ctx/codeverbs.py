"""Symbol-addressed code verbs (ROADMAP M-B): ``ctx def / refs / diag``.

Meaning-indexed access replaces byte dumps: resolve one definition, cite one
span. Backend policy: **jedi** (pure-Python, library-mode) when importable
and ``CTX_CODE_ENGINE`` is not ``ast``; otherwise the existing stdlib-ast
machinery. The engine in use is disclosed in every output header. Provenance
contract: every emitted site is snapshot-backed and (for definitions)
span-tagged, so evidence stays resolvable after the worktree changes.
"""

from __future__ import annotations

from ctx.textutil import clip_redacting  # redaction-aware clips
import ast
import os
import re
import warnings
from pathlib import Path

from ctx import anchors
from ctx.execution import snapshot_file
from ctx.retrieval import (
    RetrievalError,
    _emit,
    _python_symbol_span,
    _resolve_repo_targets,
    record_telemetry,
)
from ctx.store import Store
from ctx.textutil import EVIDENCE_LINE_CHARS, fmt_bytes, fmt_int, index_lines, short_id
from ctx.workspace import Workspace

_ENGINE_JEDI = "jedi"
_ENGINE_AST = "ast"
_ENGINE_SKELETON = "skeleton"
_ENGINE_SCIP = "scip (exact)"
_DIAG_MAX_FILES = 200


# ----------------------------------------------------------------- engine
def _select_engine(rel: str = "") -> str:
    """Which definition backend to try first, for this file.

    Both Python-only backends used to be chosen without looking at the file.
    `ctx map` advertises symbols for eighteen languages — it prints the exact
    address to use, `repo:path --symbol name` — and every one of those
    addresses outside Python was then handed to jedi, which reported the
    symbol "not found ... (engine jedi)". Measured across six languages with
    the full optional dependency set installed: 18/18 Python addresses
    resolved, 0/62 everything else (`evals/verb_coverage.py`). The discovery
    surface and the resolution surface disagreed, and an agent following the
    map's own printed affordance dead-ended every time.

    So a non-Python file goes straight to the skeleton, which already knows
    how to extract symbol spans for those languages through tree-sitter and
    ctags. Python keeps jedi first: it resolves across files, which the
    skeleton does not.
    """
    if rel and not rel.endswith((".py", ".pyi")):
        return _ENGINE_SKELETON
    if os.environ.get("CTX_CODE_ENGINE") == _ENGINE_AST:
        return _ENGINE_AST
    try:
        import jedi  # noqa: F401
    except Exception:
        return _ENGINE_AST
    return _ENGINE_JEDI


def _skeleton_def(
    store: Store, ws: Workspace, rel: str, symbol: str
) -> tuple[str, int, int, str]:
    """(def_rel, start, end, kind) from the file's skeleton; raises on no match.

    Reuses :func:`ctx.skeleton.skeleton_for` rather than adding a third symbol
    extractor: it is already multi-language, already cached by source blob, and
    already the thing `ctx map` consults. Resolution therefore agrees with
    discovery by construction, which is the defect this closes.

    Scoped names match both ways round, because callers write `Class.method`
    and skeletons record the scope separately.
    """
    from ctx.skeleton import language_for, skeleton_for

    if language_for(rel) is None:
        raise RetrievalError(
            f"no skeleton language for {rel} (engine skeleton resolves "
            "definitions in supported source files only)"
        )
    try:
        rows = skeleton_for(store, ws, rel).get("symbols") or []
    except Exception as exc:  # noqa: BLE001 — a backend that will not run is data
        raise RetrievalError(
            f"skeleton unavailable for {rel}: {type(exc).__name__}"
        ) from None

    row = _match_symbol(rows, symbol)
    if row is None:
        # The map's inventory is ctags'; the skeleton's is whichever backend
        # answered first, and for non-Python that is usually tree-sitter with
        # a narrower idea of what counts. That gap is how `ctx map` came to
        # advertise `--symbol accept` for a Go package constant that `ctx def`
        # then refused. One more rung, not a second source of truth.
        row = _match_symbol(_ctags_rows(store, ws, rel), symbol)
        if row is not None:
            a, b = int(row["range"][0]), int(row["range"][1])
            return rel, a, b, str(row.get("kind") or "symbol")
        raise RetrievalError(
            f"symbol {symbol!r} not found in {rel} (engine skeleton; "
            f"{len(rows)} symbols known for this file)"
        )
    a, b = int(row["range"][0]), int(row["range"][1])
    return rel, a, b, str(row.get("kind") or "symbol")


def _match_symbol(rows: list[dict], symbol: str) -> dict | None:
    """Best symbol row for a possibly scoped name, or None.

    Scoped names match both ways round, because callers write `Class.method`
    and skeletons record the scope separately.
    """
    wanted = symbol.split(".")
    matches = []
    for row in rows:
        name = str(row.get("name") or "")
        scope = str(row.get("scope") or "")
        if name == symbol:
            matches.append((0, row))
        elif len(wanted) == 2 and name == wanted[1] and scope.endswith(wanted[0]):
            matches.append((1, row))
        elif scope and f"{scope}.{name}" == symbol:
            matches.append((1, row))
    if not matches:
        return None
    # Prefer an exact name, then the widest span: an outer definition is what
    # a caller asking for a bare name almost always means.
    matches.sort(key=lambda m: (m[0], -(m[1]["range"][1] - m[1]["range"][0])))
    return matches[0][1]


def _ctags_rows(store: Store, ws: Workspace, rel: str) -> list[dict]:
    """Symbol rows straight from ctags — the inventory `ctx map` advertises
    from. Empty on any failure; this rung only ever adds resolutions."""
    from ctx.skeleton import _ctags_extract, language_for

    language = language_for(rel)
    if language is None:
        return []
    try:
        source = ws.confine(rel, must_exist=True).read_bytes().decode("utf-8", "replace")
        return _ctags_extract(source, language, rel)[0]
    except Exception:  # noqa: BLE001 — a backend that will not run is data
        return []


def _scip_def(store: Store, ws: Workspace, rel: str, symbol: str):
    """(def_rel, start, end, kind) from the workspace's SCIP index, or None.

    `ctx refs` has had the exact, compiler-backed tier since M-K4; `ctx def`
    never did, so the two verbs disagreed about how precisely ctx could answer
    the same question about the same tree.

    SCIP gives the definition's exact line — which is the part a heuristic
    gets wrong — but an occurrence is a point, and `ctx def` owes the caller a
    body. The enclosing span therefore comes from the skeleton, chosen as the
    tightest symbol range containing that line, so the coordinates stay the
    compiler's while the extent stays what the map already agrees with.
    """
    try:
        from ctx import scip_ingest

        sites = scip_ingest.refs(ws, symbol, definitions_only=True, store=store)
        if sites is None:
            # Per-file currency (see resolve_refs): exact for a definition in
            # a file the index still describes.
            partial = scip_ingest.refs_partial(ws, symbol, definitions_only=True, store=store)
            sites = partial[0] if partial is not None else None
    except Exception:
        return None
    if not sites:
        return None  # no index, or indexed and not defined — the ladder decides
    want = rel.replace("\\", "/")
    line = next((ln for f, ln, _ in sites if f == want), None)
    if line is None:
        return None
    try:
        from ctx.skeleton import skeleton_for

        rows = skeleton_for(store, ws, want).get("symbols") or []
    except Exception:
        rows = []
    enclosing = [
        r for r in rows
        if int(r["range"][0]) <= line <= int(r["range"][1])
        and str(r.get("name") or "") == symbol.split(".")[-1]
    ]
    if enclosing:
        row = min(enclosing, key=lambda r: int(r["range"][1]) - int(r["range"][0]))
        return want, int(row["range"][0]), int(row["range"][1]), str(row.get("kind") or "symbol")
    return want, line, line, "definition"


def _within_root(ws: Workspace, module_path: object) -> str | None:
    """Repo-relative POSIX path when inside the workspace, else None."""
    if module_path is None:
        return None
    try:
        return Path(str(module_path)).resolve().relative_to(ws.root.resolve()).as_posix()
    except (ValueError, OSError):
        return None


def _allowed_ref_path(ws: Workspace, rel: str) -> bool:
    """True only when ``rel`` resolves to a regular file inside ``ws`` that
    passes both workspace ignore rules and credential-file exclusions."""
    from ctx.secretpaths import is_credential_file

    try:
        full = ws.confine(rel, must_exist=True)
    except Exception:
        return False
    if not full.is_file():
        return False
    asked = ws.relativize_as_asked(rel)
    resolved = ws.relativize(full)
    for candidate in (asked, resolved):
        if ws.is_ignored(candidate) or is_credential_file(candidate):
            return False
    return True


# ----------------------------------------------------------------- target
def _parse_target(target: str) -> tuple[str, str]:
    """``repo:path/file.py:Symbol.dotted`` or ``repo:path/file.py --symbol
    Symbol.dotted`` — one string, two coordinates."""
    grammar = (
        "target grammar: repo:<path>:<Symbol.dotted> "
        "(or 'repo:<path> --symbol <Symbol.dotted>')"
    )
    t = target.strip()
    sym: str | None = None
    if "--symbol" in t:
        left, _, right = t.partition("--symbol")
        t, sym = left.strip(), right.strip()
    if t.startswith("repo:"):
        t = t[len("repo:") :]
    if sym is None:
        if ":" not in t:
            raise RetrievalError(f"missing symbol; {grammar}")
        t, sym = t.rsplit(":", 1)
    rel = t.strip().strip("/")
    sym = sym.strip()
    if not rel or not sym or not all(p.isidentifier() for p in sym.split(".")):
        raise RetrievalError(f"unparseable target {target!r}; {grammar}")
    if ".." in rel.split("/"):
        raise RetrievalError(f"target path must not contain '..': {rel!r}")
    return rel, sym


# -------------------------------------------------------------------- def
def _jedi_def(ws: Workspace, rel: str, symbol: str) -> tuple[str, int, int, str]:
    """(def_rel, start_line, end_line, kind) via jedi; raises on no match."""
    import jedi

    project = jedi.Project(str(ws.root))
    script = jedi.Script(path=str(ws.root / rel), project=project)
    want = symbol.split(".")

    cands = []
    for n in script.get_names(all_scopes=True, definitions=True):
        if n.type not in ("function", "class"):
            continue
        dotted = (n.full_name or n.name or "").split(".")
        if dotted[-len(want) :] == want:
            cands.append(n)
    if not cands:
        # Follow imports: the named file may only re-export the symbol.
        for hit in script.search(symbol):
            for n in hit.goto(follow_imports=True):
                dotted = (n.full_name or n.name or "").split(".")
                if n.type in ("function", "class") and dotted[-len(want) :] == want:
                    cands.append(n)
    if not cands:
        raise RetrievalError(
            f"definition {symbol!r} not found from {rel} (engine jedi)"
        )
    cands.sort(key=lambda n: (str(n.module_path or ""), n.line or 0, n.column or 0))
    pick = cands[0]
    def_rel = _within_root(ws, pick.module_path)
    if def_rel is None:
        raise RetrievalError(
            f"definition of {symbol!r} resolves outside the workspace"
        )
    a = pick.get_definition_start_position()[0]
    b = pick.get_definition_end_position()[0]
    return def_rel, a, b, pick.type


def _ast_def(ws: Workspace, rel: str, symbol: str) -> tuple[str, int, int, str]:
    source = ws.confine(rel, must_exist=True).read_bytes().decode("utf-8", "replace")
    span = _python_symbol_span(source, symbol)
    if span is None:
        raise RetrievalError(
            f"symbol {symbol!r} not found in {rel} "
            "(engine ast resolves definitions within the named file only)"
        )
    lines = source.splitlines()
    first = lines[span[0] - 1].strip() if span[0] <= len(lines) else ""
    kind = "class" if first.startswith("class ") else "function"
    return rel, span[0], span[1], kind


def cmd_def(store: Store, ws: Workspace, target: str) -> str:
    """Definition site for one symbol: file+line span, snapshot, minted
    region span, and the body when it fits ``max_inline_lines``."""
    budget = ws.config.budgets
    rel, symbol = _parse_target(target)
    ws.confine(rel, must_exist=True)

    scip_hit = _scip_def(store, ws, rel, symbol)
    if scip_hit is not None:
        def_rel, a, b, kind = scip_hit
        engine = _ENGINE_SCIP
    else:
        engine = _select_engine(rel)
    if engine == _ENGINE_JEDI:
        try:
            def_rel, a, b, kind = _jedi_def(ws, rel, symbol)
        except RetrievalError:
            # jedi resolves across files but only for Python, and a name it
            # cannot see may still be in this file's skeleton. Try that before
            # giving up; the original message is kept if it cannot either.
            try:
                def_rel, a, b, kind = _skeleton_def(store, ws, rel, symbol)
                engine = _ENGINE_SKELETON
            except RetrievalError:
                raise
        except Exception:
            engine = _ENGINE_AST
    if engine == _ENGINE_SKELETON:
        def_rel, a, b, kind = _skeleton_def(store, ws, rel, symbol)
    elif engine == _ENGINE_AST:
        def_rel, a, b, kind = _ast_def(ws, rel, symbol)

    snap = snapshot_file(store, ws, def_rel)
    snap_short = short_id(snap["id"])
    blob = str(snap["blob"]).removeprefix("sha256:")
    sid = store.register_span(blob, "region", a=a, b=b, note=f"def {symbol}")

    data = store.get_blob(blob)
    lines = data.decode("utf-8", "replace").splitlines()
    body = lines[a - 1 : b]
    n_lines = b - a + 1

    # `ctx def` is the verb that runs immediately BEFORE an edit -- the model
    # asks where a symbol lives, then changes it. That makes it the one place
    # a bare line range is most likely to be handed back after the file has
    # already moved under it, so this is where the anchor earns its nine
    # characters. Listing verbs (`refs`, `diag`) pay it per row for addresses
    # that mostly get navigated, not edited, and are deliberately left bare.
    anch = anchors.anchor(body)
    live = f"ctx get repo:{def_rel} --lines {anchors.format_span(a, b, anch)}"

    out = [f"[ctx def repo:{rel}:{symbol} · engine {engine}]"]
    out.append(f"definition: repo:{def_rel} L{a}:{b}@{anch} ({kind})")
    out.append(f"snapshot: snapshot:{snap_short}")
    # Two addresses for two different questions, labelled so they cannot be
    # confused. The span resolves against the snapshot this call froze, so it
    # answers "what did I read" forever and keeps answering it after the file
    # changes. The anchored range resolves against the worktree, so it answers
    # "what is there now" and follows the definition if an edit moves it. The
    # span alone used to be offered for both, which quietly returned the
    # pre-edit body to a reader asking about current code.
    out.append(
        f"span: {sid} (region L{a}:{b}) · as captured: "
        f"ctx get repo:{def_rel} --span {sid}"
    )
    out.append(f"live: {live}")
    if n_lines <= budget.max_inline_lines:
        out.append("body (complete):")
        shown = body
    else:
        out.append(
            f"body: {fmt_int(n_lines)} lines — showing first 10 · "
            f"full body: {live}"
        )
        shown = body[:10]
    out.extend(f"L{a + i}: {ln}" for i, ln in enumerate(shown))

    result = _emit(ws, "\n".join(out), budget.result_tokens)
    record_telemetry(store, "code", len(data), len(result.encode("utf-8")))
    return result


# ------------------------------------------------------------------- refs
def _jedi_refs(ws: Workspace, symbol: str) -> tuple[list[tuple[str, int, str]], int]:
    """Reference sites across the workspace via jedi; raises to trigger the
    textual fallback (no definition found, engine trouble)."""
    import jedi

    from ctx.textutil import PRIVATE_KEY_LINE, in_line_ranges, private_key_line_ranges

    project = jedi.Project(str(ws.root))
    defs = []
    for n in project.search(symbol):
        if n.line is None:
            continue
        def_rel = _within_root(ws, n.module_path)
        if def_rel is not None and _allowed_ref_path(ws, def_rel):
            defs.append(n)
    if not defs:
        raise RetrievalError(f"no definition found for {symbol!r}")
    defs.sort(key=lambda n: (str(n.module_path), n.line or 0, n.column or 0))
    d = defs[0]

    script = jedi.Script(path=str(d.module_path), project=project)
    refs = script.get_references(d.line, d.column, include_builtins=False)

    sites: list[tuple[str, int, str]] = []
    texts: dict[str, tuple[list[str], list[tuple[int, int]]]] = {}
    scanned = 0
    for r in refs:
        rel = _within_root(ws, r.module_path)
        if rel is None or r.line is None or not _allowed_ref_path(ws, rel):
            continue
        if rel not in texts:
            try:
                raw = (ws.root / rel).read_bytes()
            except OSError:
                continue
            scanned += len(raw)
            decoded = raw.decode("utf-8", "replace")
            key_ranges = private_key_line_ranges(decoded, policy=ws.config.redaction)
            texts[rel] = (decoded.splitlines(), key_ranges)
        lines, key_ranges = texts[rel]
        if in_line_ranges(r.line, key_ranges):
            text = PRIVATE_KEY_LINE
        else:
            text = lines[r.line - 1] if 0 < r.line <= len(lines) else ""
        sites.append((rel, r.line, text.rstrip()))
    return sites, scanned


def _ast_refs(
    store: Store, ws: Workspace, symbol: str, scope_path: str | None
) -> tuple[list[tuple[str, int, str]], int]:
    """Word-boundary textual references over source files (labeled, not
    semantic).

    This is the ladder's floor, so it must be the *least* language-specific
    rung, not the most. It scanned ``**/*.py`` only, which meant `ctx refs`
    on a Go repository answered "sites: 0" — indistinguishable from a symbol
    that genuinely has no references, and so a wrong answer rather than an
    honest refusal. The file set is now every language the skeleton knows.
    """
    from ctx.refs import parse_ref
    from ctx.skeleton import language_for

    ref = parse_ref("repo:" + (scope_path or ""))
    targets, _, _ = _resolve_repo_targets(store, ws, ref, glob=None, scope=None)
    rx = re.compile(rf"\b{re.escape(symbol.split('.')[-1])}\b")
    sites: list[tuple[str, int, str]] = []
    scanned = 0
    for t in targets:
        if language_for(t.label) is None:
            continue
        scanned += len(t.text)
        for i, ln in enumerate(t.text.splitlines(), start=1):
            if rx.search(ln):
                sites.append((t.label, i, ln.rstrip()))
    return sites, scanned


def _stale_index_note(ws: Workspace, store: Store) -> str:
    """Disclose an exact tier skipped because its index went stale.

    CONTRIBUTING's rule is that a fallback is never anonymous. Silently
    dropping to the regex because `ctx index` has not been re-run since the
    last edit would look identical to never having indexed at all, and the
    remedy is one command.
    """
    try:
        from ctx import scip_ingest

        index = scip_ingest.find_index(ws, store)
        if index is not None and not scip_ingest.index_is_current(ws, index):
            return " · stale index skipped, re-run ctx index"
    except Exception:
        pass
    return ""


class UnresolvedSite(tuple):
    """A ``(path, line, text)`` reference site that the semantic rung did NOT
    return: a Python member access ``<expr>.name`` found by ``ast``, whose
    receiver nobody resolved to the symbol.

    Still a plain 3-tuple to every caller that unpacks sites, so adding the
    class changed no call shape; ``isinstance`` is how a renderer tells these
    apart from the engine's own answer and marks them (``via ast``).
    """

    __slots__ = ()

    def __new__(cls, rel: str, line: int, text: str) -> "UnresolvedSite":
        return super().__new__(cls, (rel, line, text))


#: How a row added by the member-access pass is marked downstream (the ``via``
#: field of a ``ctx q`` row, the ``· via ast`` suffix of a ``ctx refs`` line).
MEMBER_VIA = "ast"
#: Python files the member-access pass reads at most per call (the retrieval
#: walk's own default cap, applied to Python files only).
_MEMBER_SCAN_MAX_FILES = 5000
#: Identity of the ladder's output shape, for caches keyed on the engine
#: (plan_exec): a result cached before the member-access pass existed is not
#: an answer this ladder would give now.
REFS_LADDER_REVISION = "members1"


class _MemberScan:
    """What one pass over the workspace's Python files found for a name."""

    __slots__ = ("accesses", "defined", "unparsed", "considered", "read")

    def __init__(self) -> None:
        self.accesses: dict[tuple[str, int], str] = {}
        self.defined = False  # a Python def/class of this name exists
        self.unparsed = 0  # files naming it that ast could not parse
        self.considered = 0  # Python files in the workspace
        self.read = 0  # Python files actually read (<= the cap)


def _python_member_scan(store: Store, ws: Workspace, name: str) -> _MemberScan:
    """Every ``<expr>.name`` in the workspace's Python files, via ``ast``.

    The file set is the retrieval walk's (``.gitignore``/``.ctxignore``
    honoured, the session ledger excluded) minus credential files, so the
    pass can never cite a file `ctx refs` would refuse. A substring and
    word-boundary prefilter means only files that spell the name are parsed — one parse
    per such file per call; there is no per-blob tree cache to reuse (the
    skeleton caches symbols and the call graph caches call edges keyed on
    the call expression's first line, neither of which is a member access).

    Parsing is what keeps comments, strings and docstrings out: they are
    not ``Attribute`` nodes. The line cited is the attribute's END line,
    where the name token sits — the line a language server reports — so a
    site the engine did return is recognised as already present.
    """
    from ctx.refs import parse_ref
    from ctx.secretpaths import is_credential_file
    from ctx.skeleton import language_for

    scan = _MemberScan()
    targets, considered, _ = _resolve_repo_targets(
        store,
        ws,
        parse_ref("repo:"),
        glob=None,
        scope=None,
        max_files=_MEMBER_SCAN_MAX_FILES,
        keep=lambda rel: language_for(rel) == "python" and not is_credential_file(rel),
    )
    scan.considered = considered
    scan.read = min(considered, _MEMBER_SCAN_MAX_FILES)
    rx = re.compile(rf"\b{re.escape(name)}\b")
    for t in targets:
        # Substring first (C speed over every file), the word boundary only
        # on what survives: the regex over the whole corpus was half the cost.
        if name not in t.text or not rx.search(t.text):
            continue
        try:
            # The parser warns (to stderr) about an invalid escape in any
            # string it reads; that is the file's business, not this answer's.
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                warnings.simplefilter("ignore", DeprecationWarning)
                tree = ast.parse(t.text)
        except (SyntaxError, ValueError, RecursionError):
            scan.unparsed += 1
            continue
        # `\n`-split, as the store's line index and the parser count lines.
        lines = index_lines(t.text)
        want = [i for i, ln in enumerate(lines, start=1) if name in ln]
        for node in _nodes_on_lines(tree, want):
            if isinstance(node, ast.Attribute) and node.attr == name:
                ln = int(node.end_lineno or node.lineno)
                text = lines[ln - 1].rstrip() if 0 < ln <= len(lines) else ""
                scan.accesses.setdefault((t.label, ln), text)
            elif (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.name == name
            ):
                scan.defined = True
    return scan


def _nodes_on_lines(tree: ast.AST, want: list[int]):
    """``ast.walk`` restricted to subtrees whose line span holds a wanted line.

    Every node this pass looks for spells the name on a line inside its own
    span (an attribute's name token is on its end line; a definition's name
    on its first), so a subtree that touches no line containing the name
    cannot hold one and is skipped whole. On this repository that cut the
    walk over `put_blob`'s 65 files by most of its cost. Nodes without a
    position (``arguments``, ``comprehension``) are always descended, and
    so is everything inside an f-string, whose inner positions older
    parsers report loosely. A decorated definition's span starts at its
    ``def``/``class`` line, so its decorators widen it upwards.
    """
    import bisect

    stack = [tree]
    while stack:
        node = stack.pop()
        yield node
        whole = isinstance(node, ast.JoinedStr)
        for child in ast.iter_child_nodes(node):
            a = getattr(child, "lineno", None)
            if a is not None and not whole:
                b = getattr(child, "end_lineno", None) or a
                for dec in getattr(child, "decorator_list", None) or ():
                    a = min(a, int(getattr(dec, "lineno", a)))
                i = bisect.bisect_left(want, a)
                if i == len(want) or want[i] > b:
                    continue
            stack.append(child)


def _add_unresolved_members(
    store: Store,
    ws: Workspace,
    symbol: str,
    sites: list[tuple[str, int, str]],
    label: str,
) -> tuple[list[tuple[str, int, str]], str]:
    """Add the Python member accesses a semantic rung did not return.

    pyright, jedi and scip-python resolve a member access through the
    receiver's TYPE. An untyped parameter (``def settle(gateway):
    gateway.charge(...)``) has no declared one, so the access can be
    invisible to them (measured with pyright), and the rung answers with a
    short list that looks complete: `ctx q 'refs charge'` printed ``rows (census): 1`` — the
    definition alone — on a fixture that accesses ``.charge`` 24 times, 2 of
    2 times. A confident wrong census is worse than a labelled approximation.

    So after a semantic rung answers, every ``<expr>.<last name component>``
    in the workspace's Python files that it did not return is added as an
    :class:`UnresolvedSite`, and the label says how many. These are
    candidates: the receiver is unchecked, so a same-named method of an
    unrelated class lands here too — the label and the ``via`` mark exist so
    the reader can tell, and drop them, rather than never see them.

    Python only, on purpose: the gap is dynamic typing. A language server
    for a statically typed language resolves the receiver from its declared
    type, so its answer is left exactly as the server gave it. The pass also
    runs only when the name is a Python ``def``/``class`` in the workspace,
    so a Go symbol, or a name the repository never defines, keeps the
    engine's answer as it was. Nothing to add (and nothing skipped) leaves
    sites and label byte-identical.
    """
    name = symbol.split(".")[-1]
    try:
        scan = _python_member_scan(store, ws, name)
    except (RetrievalError, OSError) as exc:
        return sites, (
            f"{label} · member-access pass unavailable ({type(exc).__name__}; "
            f"ctx search '\\.{name}\\b' finds the accesses)"
        )
    if not scan.defined:
        return sites, label
    have = {(s[0], int(s[1])) for s in sites}
    added = [
        UnresolvedSite(rel, ln, text)
        for (rel, ln), text in sorted(scan.accesses.items())
        if (rel, ln) not in have
    ]
    notes: list[str] = []
    if added:
        n = len(added)
        notes.append(
            f"{fmt_int(n)} .{name} member access{'es' if n != 1 else ''} not returned "
            f"by the engine added via {MEMBER_VIA} (receiver type unchecked)"
        )
    if scan.unparsed:
        k = scan.unparsed
        notes.append(
            f"member-access pass skipped {fmt_int(k)} python file{'s' if k != 1 else ''} "
            f"naming {name} that did not parse (ctx diag lists syntax errors)"
        )
    if scan.considered > scan.read:
        notes.append(
            f"member-access pass read {fmt_int(scan.read)} of "
            f"{fmt_int(scan.considered)} python files "
            f"(ctx search '\\.{name}\\b' for the rest)"
        )
    if not notes:
        return sites, label
    merged = sorted([*sites, *added], key=lambda s: (s[0], int(s[1])))
    return merged, label + "".join(f" · {n}" for n in notes)


def member_pass_noted(label: str) -> bool:
    """True when :func:`resolve_refs` appended member-access notes to an
    engine label (rows added, files skipped, the scan capped or unavailable).
    Renderers that do not print the label on every answer (``ctx q``) use it
    to decide that this one must be printed."""
    return " member access" in label or "member-access pass" in label


def resolve_refs(
    store: Store, ws: Workspace, symbol: str
) -> tuple[list[tuple[str, int, str]], str]:
    """The reference-resolution engine ladder, one place: SCIP (precise,
    compiler-backed — when an ``index.scip`` and the protobuf runtime are
    present) → language server → jedi (semantic) → ast (textual
    approximation). Returns ``(sites, engine_label)``; the label is
    disclosed by callers so a fallback is never anonymous (CONTRIBUTING
    rule).

    When a semantic rung answers, Python member accesses it did not return
    are added as :class:`UnresolvedSite` rows and the label counts them
    (:func:`_add_unresolved_members`). The textual floor already matches
    every occurrence of the name, so it is left as it was."""
    sites, label, semantic = _refs_ladder(store, ws, symbol)
    if semantic:
        return _add_unresolved_members(store, ws, symbol, sites, label)
    return sites, label


def _refs_ladder(
    store: Store, ws: Workspace, symbol: str
) -> tuple[list[tuple[str, int, str]], str, bool]:
    """The rungs themselves: ``(sites, label, answered_semantically)``."""
    try:
        from ctx import scip_ingest

        scip_sites = scip_ingest.refs(ws, symbol, store=store)
        # `refs` distinguishes "no index" (None) from "indexed, and this
        # symbol has no references" ([]). Treating both as falsy threw the
        # second away and fell through to the regex, which then reported
        # matches in comments and strings as references — replacing an exact
        # answer with a wrong one, the failure this ladder exists to avoid.
        if scip_sites is not None:
            return scip_sites, "scip (exact)", True
        # Per-file currency: an index built by `ctx index` knows which files
        # it described. The unchanged ones are still answered exactly; the
        # changed ones by the textual rung, restricted to those files, and
        # the header says how many. Complete, and honest about each part.
        partial = scip_ingest.refs_partial(ws, symbol, store=store)
        if partial is not None:
            exact_sites, stale = partial
            stale_set = set(stale)
            textual, _ = _ast_refs(store, ws, symbol, None)
            merged = {(f, ln): t for f, ln, t in exact_sites}
            for f, ln, t in textual:
                if f in stale_set:
                    merged.setdefault((f, ln), t)
            sites = sorted((f, ln, t) for (f, ln), t in merged.items())
            n = len(stale)
            label = f"scip (exact) · {n} changed file{'s' if n != 1 else ''} via ast (textual)"
            return sites, label, True
    except Exception:
        pass
    # Whichever lower rung answers, say if the exact one was skipped because
    # its index no longer describes the tree: that reads identically to never
    # having indexed, and the remedy is one command.
    note = _stale_index_note(ws, store)
    # Language-server rung: semantic across files for every language that
    # has a server on PATH (jedi below is Python-only). Off with CTX_LSP=off.
    if os.environ.get("CTX_LSP", "").lower() not in ("off", "0", "false"):
        try:
            hit = _lsp_refs(store, ws, symbol)
            if hit is not None:
                sites, server = hit
                return sites, f"lsp ({server}){note}", True
        except Exception:
            pass
    if _select_engine() == _ENGINE_JEDI:
        try:
            sites, _ = _jedi_refs(ws, symbol)
            return sites, f"{_ENGINE_JEDI}{note}", True
        except Exception:
            pass
    sites, _ = _ast_refs(store, ws, symbol, None)
    return sites, f"ast (textual){note}", False


def _lsp_refs(
    store: Store, ws: Workspace, symbol: str
) -> tuple[list[tuple[str, int, str]], str] | None:
    """References via the language server, or None when no server exists
    for any file that defines the symbol. The definition site comes from
    the skeletons (cached per source blob), so the scan is a parse of the
    repository's source files at most once, and the server is asked exactly
    one question at that position."""
    from ctx import lsp as _lsp
    from ctx.refs import parse_ref
    from ctx.skeleton import language_for, skeleton_for

    ref = parse_ref("repo:")
    targets, _, _ = _resolve_repo_targets(store, ws, ref, glob=None, scope=None)
    for t in targets:
        language = language_for(t.label)
        if language is None or _lsp.server_for(language) is None:
            continue
        try:
            rows = skeleton_for(store, ws, t.label).get("symbols") or []
        except Exception:
            continue
        if _match_symbol(rows, symbol) is None:
            continue
        pos = _lsp.symbol_position(ws.root, t.label, symbol)
        if pos is None:
            continue
        sites, server = _lsp.query(ws.root, t.label, pos[0], pos[1], "references")
        return list(sites or []), server
    return None


def _check_refs_symbol(symbol: str) -> None:
    """``refs`` takes a NAME (``foo`` or ``Class.method``), not a selector.

    Given ``repo:<path>:<Symbol>`` — which is ``ctx def``'s grammar, and a
    natural thing to try — the ladder found nothing at the SCIP or jedi rungs
    and fell through to the word-boundary regex, which matched the symbol's
    own name inside the argument and returned string literals as references.
    A degradation that turns a more precise question into a less precise
    answer is worse than an error, so this is an error.
    """
    t = (symbol or "").strip()
    if t and all(p.isidentifier() for p in t.split(".")):
        return
    hint = "symbol grammar: <name> or <Class.method>"
    if t.startswith("repo:") or "/" in t:
        hint += (
            f"; for a file-scoped lookup use 'ctx def {t}', "
            f"or 'ctx refs <name> --path <subtree>' to narrow references"
        )
    raise RetrievalError(f"unparseable symbol {symbol!r}; {hint}")


def cmd_refs(
    store: Store, ws: Workspace, symbol: str, scope_path: str | None = None
) -> str:
    """Reference sites as coordinates: deterministic (path, line) order,
    budget-capped with continuation, snapshot-on-first-cite per file."""
    _check_refs_symbol(symbol)
    budget = ws.config.budgets
    cap = budget.max_matches

    sites, label = resolve_refs(store, ws, symbol)
    sites = [s for s in sites if _allowed_ref_path(ws, s[0])]

    if scope_path:
        pfx = scope_path.strip("/")
        sites = [s for s in sites if s[0] == pfx or s[0].startswith(pfx + "/")]

    # Rows the member-access pass added (see resolve_refs) are marked on the
    # line itself: the header counts them, the mark says which they are.
    unresolved = {(s[0], s[1]) for s in sites if isinstance(s, UnresolvedSite)}
    uniq: dict[tuple[str, int], str] = {}
    for rel, line, text in sites:
        uniq.setdefault((rel, line), text)
    ordered = sorted(uniq.items())

    # Snapshot every candidate file BEFORE emitting source lines so policy-
    # excluded or unreadable files are dropped rather than leaked unredacted.
    shown_candidates = ordered[:cap]
    verified_rels: set[str] = set()
    rejected_rels: set[str] = set()
    snapshot_note: list[str] = []
    for rel in sorted({rel for (rel, _), _ in shown_candidates}):
        try:
            snap = snapshot_file(store, ws, rel)
            verified_rels.add(rel)
            snapshot_note.append(
                f"  {rel} → snapshot:{short_id(snap['id'])}"
            )
        except Exception:
            rejected_rels.add(rel)

    if rejected_rels:
        ordered = [item for item in ordered if item[0][0] not in rejected_rels]
        shown = [item for item in shown_candidates if item[0][0] in verified_rels]
    else:
        shown = shown_candidates
    truncated = len(ordered) > len(shown)

    scope_note = f" · path {scope_path}" if scope_path else ""
    out = [f"[ctx refs {symbol}{scope_note} · engine {label}]"]
    for (rel, line), text in shown:
        mark = f" · via {MEMBER_VIA}" if (rel, line) in unresolved else ""
        out.append(
            f"repo:{rel}:L{line}: "
            f"{clip_redacting(text, EVIDENCE_LINE_CHARS, ws.config.redaction)}{mark}"
        )
    n_unresolved = sum(1 for key, _ in ordered if key in unresolved)
    out.append("coverage:")
    out.append(
        f"  sites: {fmt_int(len(ordered))} · shown: {fmt_int(len(shown))}"
        + (" · truncated" if truncated else "")
        + (
            f" · via {MEMBER_VIA} (receiver unchecked): {fmt_int(n_unresolved)}"
            if n_unresolved
            else ""
        )
    )

    if snapshot_note:
        out.append("snapshots:")
        out.extend(snapshot_note)

    continuation = None
    if truncated:
        continuation = (
            f"ctx refs {symbol} --path <subtree> "
            f"(narrow scope; {fmt_int(len(ordered) - len(shown))} sites omitted)"
        )
    result = _emit(ws, "\n".join(out), budget.result_tokens, continuation)
    # Input-bytes proxy for telemetry: the resolved sites' text (the engine
    # ladder abstracts away per-engine scan volume).
    scanned = sum(len(t) for _, _, t in sites)
    record_telemetry(store, "code", scanned, len(result.encode("utf-8")))
    return result


# ------------------------------------------------------------------- diag
def _pyflakes_available() -> bool:
    import importlib.util

    return importlib.util.find_spec("pyflakes") is not None


_DIAG_LINE_RE = re.compile(r"^(?P<path>.+?):(?P<line>\d+):(?:\d+:?)?\s*(?P<msg>.+)$")


def _pyflakes_diags(
    ws: Workspace, rels: list[str]
) -> list[tuple[str, int, str, str]] | None:
    """(rel, line, severity, message) via ``python -m pyflakes``; stdout is
    lint (warning), stderr is syntax trouble (error). None → fall back."""
    import subprocess
    import sys as _sys

    try:
        proc = subprocess.run(
            # -P: run the installed pyflakes, never a `pyflakes` the repo plants.
            [_sys.executable, "-P", "-m", "pyflakes", *rels],
            cwd=ws.root,
            capture_output=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode not in (0, 1):
        return None
    diags: list[tuple[str, int, str, str]] = []
    for severity, stream in (("warning", proc.stdout), ("error", proc.stderr)):
        for raw in stream.decode("utf-8", "replace").splitlines():
            m = _DIAG_LINE_RE.match(raw)
            if not m:
                continue  # source-echo/caret lines under a syntax error
            rel = m.group("path").replace("\\", "/").removeprefix("./")
            if rel not in rels:
                continue
            diags.append((rel, int(m.group("line")), severity, m.group("msg").strip()))
    return diags


def _py_compile_diags(ws: Workspace, rels: list[str]) -> list[tuple[str, int, str, str]]:
    """Syntax-only fallback: the same check ``py_compile`` performs, run
    in-process so no ``.pyc`` files land in the worktree."""
    diags: list[tuple[str, int, str, str]] = []
    for rel in rels:
        try:
            source = (ws.root / rel).read_bytes().decode("utf-8", "replace")
        except OSError:
            continue
        try:
            compile(source, rel, "exec")
        except SyntaxError as e:
            diags.append((rel, int(e.lineno or 0), "error", e.msg or "syntax error"))
        except ValueError as e:  # null bytes
            diags.append((rel, 0, "error", str(e)))
    return diags


def cmd_diag(store: Store, ws: Workspace, path: str | None = None) -> str:
    """Deterministic diagnostics digest over the workspace's Python files:
    count by severity, first 10 sites, explicit coverage and checker."""
    budget = ws.config.budgets
    engine = _select_engine()

    rels = [r for r in ws.list_files(path) if r.endswith(".py")]
    total = len(rels)
    checked = rels[:_DIAG_MAX_FILES]
    scanned = 0
    for rel in checked:
        try:
            scanned += (ws.root / rel).stat().st_size
        except OSError:
            pass

    checker = "pyflakes" if _pyflakes_available() else "py_compile"
    diags = _pyflakes_diags(ws, checked) if checker == "pyflakes" else None
    if diags is None:
        checker = "py_compile"
        diags = _py_compile_diags(ws, checked)
    diags.sort(key=lambda d: (d[0], d[1], d[2], d[3]))

    by_sev: dict[str, int] = {}
    for _, _, sev, _ in diags:
        by_sev[sev] = by_sev.get(sev, 0) + 1

    scope_note = f"repo:{path}" if path else "repo:"
    out = [f"[ctx diag {scope_note} · engine {engine} · checker {checker}]"]
    if diags:
        counts = " · ".join(f"{sev} {fmt_int(by_sev[sev])}" for sev in sorted(by_sev))
        out.append(f"diagnostics (exact): {fmt_int(len(diags))} · {counts}")
        for rel, line, _, msg in diags[:10]:
            out.append(f"repo:{rel}:L{line}: {clip_redacting(msg, EVIDENCE_LINE_CHARS, ws.config.redaction)}")
        if len(diags) > 10:
            out.append(f"… +{fmt_int(len(diags) - 10)} more diagnostics")
    else:
        out.append("diagnostics (exact): none")
    out.append("coverage:")
    out.append(
        f"  checked: {fmt_int(len(checked))} of {fmt_int(total)} python files"
        f" · {fmt_bytes(scanned)}"
        + (" · truncated at file cap" if total > len(checked) else "")
    )

    result = _emit(ws, "\n".join(out), budget.result_tokens)
    record_telemetry(store, "code", scanned, len(result.encode("utf-8")))
    return result
