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
import posixpath
import re
import shlex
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
from ctx.textutil import (
    EVIDENCE_LINE_CHARS,
    decode_exact,
    encode_exact,
    fmt_bytes,
    fmt_int,
    index_lines,
    short_id,
)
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


def member_search_command(name: str, *, bare: bool = False, path: str | None = None) -> str:
    """The ``ctx search`` that lists every textual ``.name`` (or, ``bare``,
    every ``name``) in Python files: the remedy each member-pass note names.

    ``path`` scopes it to the subtree the pass scanned (`ctx refs --path`).
    The search walks the same first 5,000 Python files the pass does, so a
    repo-wide search named under ``--path`` could miss a subtree that lies
    past them, which the pass itself reads."""
    rx = rf"\b{name}\b" if bare else rf"\.{name}\b"
    return f"ctx search {shlex.quote('repo:' + (path or ''))} {shlex.quote(rx)} lang:python"


def member_grep_command(name: str, files: list[str], scope: str | None = None) -> str:
    """The ``ctx run -- grep -a`` that lists every textual ``.name`` in
    ``files``: the remedy for Python files `ctx search` skips as binary (a
    NUL byte in the first 8 KiB), which ``grep -a`` reads as text. With no
    ``files``, every ``.py``/``.pyi`` file under ``scope`` (the repository
    when None) is read, so files the note counts but does not name are read
    too. ``--cwd .`` runs it at the workspace root, where the repo-relative
    paths resolve, from whatever directory the reader is in. The pattern
    goes after ``-e`` and the operands after ``--``, so a file named
    ``-n.py`` is a file to grep, not an option.

    ``--passthrough`` prints grep's own lines, whole, when they fit the
    inline budget (16 KiB and 240 lines by default, adjusted to the context
    window: lower under pressure, higher when it has room, from the base
    ``[budgets]`` sets). The run digest it printed without it shows a
    search's first 8 matches, and with 20 long paths it spent its budget on
    the echoed command line and showed none. Past the budget it still prints
    that digest, and ``ctx get run:<id>#stdout`` holds every line, which the
    note says. A line grep prints that holds the NUL byte makes its output
    binary when it falls in the output's first 8 KiB, which is all ``ctx
    run`` sniffs: it then shows a binary digest with no line. The note says
    that too, with the ``--bytes`` read ``ctx get`` needs then.

    ``files`` are named only while there are at most :data:`_GREP_FILES_MAX`
    of them and the command stays within :data:`_GREP_COMMAND_MAX_BYTES`.
    Past either bound the command reads every Python file under the deepest
    directory that holds them all (``scope``, or the repository, when they
    share none), so its length no longer grows with theirs: 20 files at
    200-character paths made a 4 KB command, and the label that carried it
    overflowed the result budget, cutting the command mid-path and the
    engine's own sites after it."""
    rx = rf"\.{name}\b"
    # `run + [...]`, not `[*run, ...]`: a list whose head is starred reads,
    # to the source scan in tests/test_no_cwd_shadowing.py, as an
    # interpreter's argv, and `--include=*.py` as the script it runs.
    run = ["ctx", "run", "--passthrough", "--cwd", ".", "--", "grep"]
    if files and len(files) <= _GREP_FILES_MAX:
        named = shlex.join(run + ["-an", "-e", rx, "--", *files])
        if len(encode_exact(named)) <= _GREP_COMMAND_MAX_BYTES:
            return named
    where = _common_dir(files) or scope or "."
    return shlex.join(
        run + ["-anr", "--include=*.py", "--include=*.pyi", "-e", rx, "--", where]
    )


def _common_dir(rels: list[str]) -> str | None:
    """The deepest directory that holds every one of ``rels`` (repo-relative
    POSIX paths), or None when there is none short of the root."""
    dirs = [posixpath.dirname(rel) for rel in rels]
    if not dirs or not all(dirs):
        return None
    return posixpath.commonpath(dirs) or None


#: How many NUL-byte files the member pass's note hands to ``grep`` by name.
#: Up to this many the grep reads exactly those files, so its output is
#: their accesses alone; past it, the recursive form reads every Python file
#: under the deepest directory that holds them, the NUL files' lines among
#: the rest.
_GREP_FILES_MAX = 20
#: The longest grep command, in bytes, that names its files: past it the
#: recursive form is named instead, whose length does not grow with the
#: files'. 20 files at 76-character paths fit; at 120 characters they do
#: not. The default result budget is 4,800 bytes, and the label that
#: carries the command shares it with the engine's own sites.
_GREP_COMMAND_MAX_BYTES = 2048
#: Bytes on each side of the middle of a NUL file's first match in the
#: ``ctx get --bytes`` span the note names with that file: about 1 KiB of
#: text around the line, where a span from byte 1 paged a large file from
#: its start (a 577 KB file's access was ~127 pages away over MCP).
_NUL_SPAN_HALF = 512


def _first_match_span(text: str, name: str, size: int) -> tuple[int, int, int] | None:
    """Where ``name`` first occurs in a NUL-holding file of ``size`` bytes:
    its line as ``grep -n`` and ``ctx get`` count lines (``\\n`` ends one),
    and a 1-based inclusive byte span centred on the match, clamped to the
    file, that ``ctx get --bytes A:B`` reads. A member access (``.name``) is
    preferred to any other spelling of the name; None when neither occurs.

    ``text`` is the file decoded with ``surrogateescape``, so an invalid
    UTF-8 byte stays one character and re-encodes to the one byte it was:
    the offsets are the file's own bytes."""
    m = re.search(rf"\.{re.escape(name)}\b", text) or re.search(
        rf"\b{re.escape(name)}\b", text
    )
    if m is None:
        return None
    first = len(text[: m.start()].encode("utf-8", "surrogateescape")) + 1
    last = first + len(m.group().encode("utf-8", "surrogateescape")) - 1
    mid = (first + last) // 2
    line = text.count("\n", 0, m.start()) + 1
    return line, max(1, mid - _NUL_SPAN_HALF), min(size, mid + _NUL_SPAN_HALF)


class _MemberScan:
    """What one pass over the workspace's Python files found for a name."""

    __slots__ = (
        "accesses", "counts", "defined", "unparsed", "binary", "binary_at",
        "binary_printed", "considered", "read",
    )

    def __init__(self) -> None:
        # One entry per (file, line) holding an access: a row cites a line.
        self.accesses: dict[tuple[str, int], str] = {}
        # How many ``Attribute`` nodes each of those lines holds
        # (``gw.charge(1) + alt.charge(2)`` is two accesses on one line).
        self.counts: dict[tuple[str, int], int] = {}
        # A Python def/class of this name, or a member assignment to it (a
        # class attribute, ``self.name = …``): evidence the name is a Python
        # member when the engine's own answer cites no file to tell.
        self.defined = False
        # Files naming it that Python cannot parse, sorted: a syntax error,
        # syntax newer than this interpreter, source too deeply nested for
        # the parser (``MemoryError``), or a NUL byte past the first 8 KiB.
        self.unparsed: list[str] = []
        # Files naming it with a NUL byte in their first 8 KiB, sorted: the
        # walk sets them aside as binary, Python does not parse them either,
        # and `ctx search` skips them too, so they need a remedy of their own.
        self.binary: list[str] = []
        # Where the name first occurs in each of those files: its line (as
        # grep counts lines) and a byte span around it that `ctx get --bytes`
        # reads (it refuses binary content without `--bytes`, and over MCP,
        # which has no `run`, it is the only way to read one).
        self.binary_at: dict[str, tuple[int, int, int]] = {}
        # Those of them in which a line holding a member access holds the NUL
        # byte too (a CR-only file is one line): `grep -a` prints that line,
        # NUL and all, so `ctx run` shows a binary digest, not its lines.
        self.binary_printed: set[str] = set()
        self.considered = 0  # Python files in the scanned tree
        self.read = 0  # Python files actually read (<= the cap)

    def may_hold_member(self) -> bool:
        """True when the scan found the name defined or assigned as a Python
        member, or could not rule that out (a file it could not parse, or
        files past its cap)."""
        return bool(
            self.defined or self.unparsed or self.binary or self.considered > self.read
        )


def _assigns_name(body: list, name: str) -> bool:
    """True when a statement directly in ``body`` (a class or module body)
    binds ``name``: ``name = …``, ``name: T = …``, ``name += …``."""
    for stmt in body:
        if isinstance(stmt, ast.Assign):
            targets = list(stmt.targets)
        elif isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
            targets = [stmt.target]
        else:
            continue
        while targets:
            tgt = targets.pop()
            if isinstance(tgt, (ast.Tuple, ast.List)):
                targets.extend(tgt.elts)
            elif isinstance(tgt, ast.Name) and tgt.id == name:
                return True
    return False


def _python_member_scan(
    store: Store, ws: Workspace, name: str, path: str | None = None
) -> _MemberScan:
    """Every ``<expr>.name`` in the workspace's Python files, via ``ast``.

    ``path`` narrows the walk to that subtree (or file), so the file cap and
    the read/considered counts are the subtree's: walked repo-wide and
    filtered after, a subtree past the first 5,000 Python files was never
    read, and ``--path`` could not reach it. A path that does not exist, or
    leaves the workspace, holds no file.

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

    Lines are counted as the parser and the language servers count them:
    ``\\r\\n``, ``\\r`` and ``\\n`` each end one (LSP 3.17 §3.16.1, which
    :func:`ctx.lsp.lsp_splitlines` implements and the engine's own rows
    use). The store's ``\\n``-only index disagrees after a bare ``\\r``; the
    walk pruned by that index's line numbers dropped every access after a
    docstring holding one, and all of a file saved with CR-only line ends,
    with nothing counted. A leading byte-order mark is not source either:
    Python skips it, and parsing it made a valid file "did not parse".

    A file Python cannot parse is recorded in ``unparsed`` when it spells
    the name, whatever the reason: a ``SyntaxError``, the parser's own
    ``MemoryError`` for source nested too deeply, or a NUL byte past the
    first 8 KiB. A file with a NUL byte inside them is recorded in
    ``binary`` instead: the walk sets it aside before any parse is tried,
    and `ctx search`, which shares the walk, skips it as well.
    """
    from ctx.refs import RefError, parse_ref
    from ctx.secretpaths import is_credential_file
    from ctx.skeleton import language_for
    from ctx.workspace import WorkspaceError

    scan = _MemberScan()
    binary: list[str] = []
    try:
        targets, considered, _ = _resolve_repo_targets(
            store,
            ws,
            parse_ref("repo:" + (path or "")),
            glob=None,
            scope=None,
            max_files=_MEMBER_SCAN_MAX_FILES,
            keep=lambda rel: language_for(rel) == "python" and not is_credential_file(rel),
            binary=binary,
        )
    except (WorkspaceError, RefError):
        if path is None:
            raise
        # `--path` named nothing in the workspace: no file there to scan, as
        # no engine site there survives the caller's filter.
        return scan
    scan.considered = considered
    scan.read = min(considered, _MEMBER_SCAN_MAX_FILES)
    rx = re.compile(rf"\b{re.escape(name)}\b")
    unparsed: set[str] = set()
    # The walk skips a file with a NUL byte in its first 8 KiB as binary.
    # Python refuses NUL anywhere in source ("source code string cannot
    # contain null bytes"), so such a .py file is one that does not parse;
    # dropped with the binaries it was neither read nor counted. It is not
    # "unparsed": that note's remedy, `ctx search`, skips it too.
    nul: set[str] = set()
    member = re.compile(rf"\.{re.escape(name)}\b")  # the grep's pattern
    for rel in binary:
        try:
            data = (ws.root / rel).read_bytes()
        except OSError:
            continue
        text = data.decode("utf-8", "surrogateescape")
        at = _first_match_span(text, name, len(data)) if name in text else None
        if at is not None:
            nul.add(rel)
            scan.binary_at[rel] = at
            if any("\x00" in ln and member.search(ln) for ln in text.split("\n")):
                scan.binary_printed.add(rel)
    scan.binary = sorted(nul)
    for t in targets:
        # Substring first (C speed over every file), the word boundary only
        # on what survives: the regex over the whole corpus was half the cost.
        if name not in t.text or not rx.search(t.text):
            continue
        # A UTF-8 byte-order mark decodes to U+FEFF, which `ast.parse` of a
        # str rejects; Python skips it when it reads the file. No line moves.
        src = t.text[1:] if t.text.startswith("\ufeff") else t.text
        try:
            # The parser warns (to stderr) about an invalid escape in any
            # string it reads; that is the file's business, not this answer's.
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                warnings.simplefilter("ignore", DeprecationWarning)
                tree = ast.parse(src)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            # MemoryError is the parser's own limit, not exhaustion: CPython
            # raises "Parser stack overflowed - Python source too complex to
            # parse" for a file Python itself cannot load (about 6,000
            # chained `elif`s, nested conditionals or unary `not`s, as
            # generated dispatch tables have). It escaped this handler and
            # took the engine's whole answer down with it.
            unparsed.add(t.label)
            continue
        # The parser's line geometry, in which node positions, the pruning
        # below and the engine's own rows all count (see the docstring).
        if "\r" in src:
            from ctx.lsp import lsp_splitlines

            lines = lsp_splitlines(src, keepends=False)
        else:
            lines = index_lines(src)  # the same lines, split faster
        want = [i for i, ln in enumerate(lines, start=1) if name in ln]
        for node in _nodes_on_lines(tree, want):
            if isinstance(node, ast.Attribute) and node.attr == name:
                ln = int(node.end_lineno or node.lineno)
                text = lines[ln - 1].rstrip() if 0 < ln <= len(lines) else ""
                scan.accesses.setdefault((t.label, ln), text)
                scan.counts[(t.label, ln)] = scan.counts.get((t.label, ln), 0) + 1
                if isinstance(node.ctx, ast.Store):
                    scan.defined = True
            elif (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.name == name
            ):
                scan.defined = True
            if (
                not scan.defined
                and isinstance(node, (ast.Module, ast.ClassDef))
                and _assigns_name(node.body, name)
            ):
                scan.defined = True
    scan.unparsed = sorted(unparsed)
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
    exact: list[tuple[str, int, str]] | None = None,
    path: str | None = None,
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
    candidates: the receiver is unchecked, so a same-named member of an
    unrelated class lands here too (``d.get`` on a dict, for ``Store.get``)
    — the label and the ``via`` mark exist so the reader can tell, and drop
    them, rather than never see them. The engine's own sites come FIRST, in
    the order the engine gave them, and the added ones after, sorted: a
    renderer that caps its output keeps the exact answer whole. A name used
    bare (``charge(x)`` through a parameter bound to the method) is not a
    member access and is not searched; the note says so and names the
    search that lists those.

    Which symbols: the engine's answer decides. When it cites a Python file
    the symbol is Python's — a method, a class, or an attribute (a class
    attribute or ``self.name = …`` field: SCIP and jedi answer for those
    too). When it cites only files of other languages, a server for that
    language answered (gopls for a Go method), the receiver was typed from
    its declaration, and the answer is left exactly as given, even if an
    unrelated Python class shares the name. When it cites nothing at all,
    the pass runs if a Python file defines or assigns the name, or if the
    pass could not rule that out (a file that did not parse, a capped
    scan). "The engine's answer" is ``exact`` when the rung passes it: the
    stale-SCIP rung's ``sites`` also hold textual matches from changed files,
    comments included, and one changed Python file mentioning a Go method's
    name in a comment must not turn gopls's answer into a Python one.

    Nothing is ever skipped silently: a Python file that names the symbol
    and does not parse (syntax newer than this interpreter's ``ast``,
    broken, too deeply nested for the parser, or holding a NUL byte past
    its first 8 KiB) is counted and named (the first
    :data:`_UNPARSED_NAMED`, then how many more) with the search that reads
    it as text. A file with a NUL byte inside its first 8 KiB is counted in
    a note of its own: `ctx search` skips it as binary, so its remedy is a
    ``grep -a`` handed every such file (up to :data:`_GREP_FILES_MAX`, in
    a command of at most :data:`_GREP_COMMAND_MAX_BYTES`; past either, the
    recursive form over the deepest directory that holds them), run with
    ``--passthrough`` so its lines print whole while they fit the inline
    budget (past it, ``ctx get run:<id>#stdout`` holds them, which the note
    says; when a line it prints holds the NUL byte, its output can be
    binary, and the note names ``--bytes 1:<n>`` for that handle). Each file the note names comes with the line the name first
    occurs on and a ``--bytes`` span centred on it, which ``ctx get`` reads
    over the CLI or MCP (no `run` there) without paging from byte 1. A scan
    capped at ``_MEMBER_SCAN_MAX_FILES`` names ``--path``, which scans a
    subtree on its own (the searches share the cap, and the bare-name one
    says so), and a scan that failed names the search. Each note appears
    whether or not anything was added. Nothing to add and nothing skipped
    leaves sites and label byte-identical.

    The count is exact on both axes a reader sees: a row cites a line, and a
    line can hold several accesses (``gw.charge(1) + alt.charge(2)``), so the
    label counts the accesses and, when the two differ, the lines they are
    on, which is what a census of rows counts.

    ``path`` is the subtree the caller narrows the answer to (`ctx refs
    --path`): the pass walks that subtree alone, so its file cap, the added
    sites, every count in the label and the searches it names are the
    subtree's, and the header agrees with the coverage line under it.
    Whether the pass runs at all is still decided by the whole answer and
    the whole tree (an empty answer with no definition in the subtree
    consults a repo-wide scan); the engine's own sites are returned whole,
    for the caller to filter as it always has.
    """
    from ctx.skeleton import language_for

    name = symbol.split(".")[-1]
    if not name.isidentifier():
        return sites, label  # no member access can spell it
    answer = sites if exact is None else exact
    if answer and not any(language_for(str(s[0])) == "python" for s in answer):
        return sites, label
    try:
        # Unscoped, the call keeps its three-argument shape, which stand-ins
        # for the scan (tests, embedders) are written against.
        scan = (
            _python_member_scan(store, ws, name)
            if path is None
            else _python_member_scan(store, ws, name, path)
        )
        # Whether the pass runs is the whole tree's question: under `--path`
        # the name may be defined outside the subtree and accessed inside it.
        if (
            not answer
            and not scan.may_hold_member()
            and (path is None or not _python_member_scan(store, ws, name).may_hold_member())
        ):
            return sites, label
    except (RetrievalError, OSError, MemoryError, RecursionError) as exc:
        return sites, (
            f"{label} · member-access pass unavailable ({type(exc).__name__}; "
            f"{member_search_command(name, path=path)} finds the accesses)"
        )
    have = {(s[0], int(s[1])) for s in sites}
    added = [
        UnresolvedSite(rel, ln, text)
        for (rel, ln), text in sorted(scan.accesses.items())
        if (rel, ln) not in have and _under(rel, path)
    ]
    unparsed = [rel for rel in scan.unparsed if _under(rel, path)]
    binary = [rel for rel in scan.binary if _under(rel, path)]
    notes: list[str] = []
    capped = scan.considered > scan.read
    if added:
        n = len(added)
        k = sum(scan.counts.get((s[0], s[1]), 1) for s in added)
        on = f" on {fmt_int(n)} line{'s' if n != 1 else ''}" if k != n else ""
        # Past the cap the search reads the same first files the pass did
        # (the retrieval walk's cap), so it lists no bare use in the rest;
        # the cap note below names the `--path` that scopes it.
        shares = ", which shares this pass's file cap" if capped else ""
        notes.append(
            f"{fmt_int(k)} .{name} member access{'es' if k != 1 else ''}{on} not returned "
            f"by the engine added via {MEMBER_VIA} (receiver type unchecked; "
            f"bare-name uses not searched: "
            f"{member_search_command(name, bare=True, path=path)}{shares})"
        )
    if unparsed:
        k = len(unparsed)
        # The search reads every one of them as text, the named and the
        # rest; `ctx diag`, named here before, checks `.py` files only, the
        # first 200 of them, so a stub or a file past the 200th was "none".
        notes.append(
            f"member-access pass skipped {fmt_int(k)} python file{'s' if k != 1 else ''} "
            f"naming {name} that did not parse ({_named(unparsed)}; "
            f"{member_search_command(name, path=path)} finds the accesses as text)"
        )
    if binary:
        k = len(binary)
        # `ctx search` shares the walk that set these aside, so the search
        # the note above names listed none of their accesses; `grep -a`
        # reads them. It is handed every one of them by name, the ones the
        # note does not name too, so its output is their accesses alone;
        # only past _GREP_FILES_MAX files, or a command past
        # _GREP_COMMAND_MAX_BYTES, does it read every Python file under the
        # deepest directory that holds them, with these among the rest.
        grep = member_grep_command(name, binary, scope=path)
        # `ctx run` is a CLI verb (the MCP tool has no `run` op); `ctx get`
        # reads such a file over either, given a byte span (it refuses
        # binary content without one). Each named file comes with the line
        # its first match is on and a span centred there, so a reader goes
        # straight to it instead of paging a large file from byte 1.
        def at(rel: str) -> str:
            line, a, b = scan.binary_at[rel]
            return f"{rel} L{line}" + (f" --bytes {a}:{b}" if k > 1 else "")

        # A line grep prints that holds the NUL byte can make its output
        # binary: `ctx run` sniffs the first 8 KiB of a stream for a NUL, and
        # when it finds one prints a binary digest with no line, which `ctx
        # get` refuses without `--bytes`. Past those 8 KiB the output is
        # text. Which of the two a run gets is not predicted (the recursive
        # form reads files in directory order), so the note says both.
        printed = [rel for rel in binary if rel in scan.binary_printed]
        if printed:
            listing = (
                f"{grep} lists the accesses (all of them at ctx get run:<id>#stdout when "
                f"it prints a digest instead); a line it prints holds the NUL byte "
                f"({_named(printed)}), and when one falls in the first 8 KiB of its "
                f"output the run prints a binary digest and ctx get run:<id>#stdout "
                f"--bytes 1:<n>, n the bytes it counts, shows them"
            )
        else:
            listing = (
                f"{grep} lists the accesses as text (all of them at ctx get run:<id>#stdout "
                f"when it prints a digest instead)"
            )
        if k == 1:
            line, a, b = scan.binary_at[binary[0]]
            get = (f"ctx get {shlex.quote('repo:' + binary[0])} --bytes {a}:{b} "
                   f"shows the text around L{line}")
        else:
            get = ("ctx get repo:<file> --bytes <the span named with it> shows the "
                   "text around that line")
        notes.append(
            f"member-access pass skipped {fmt_int(k)} python file{'s' if k != 1 else ''} "
            f"naming {name} that hold{'s' if k == 1 else ''} a NUL byte, which ctx search "
            f"skips as binary ({_named([at(rel) for rel in binary])}; {listing}; "
            f"without ctx run, {get})"
        )
    if capped:
        # The searches share this cap (the first 5,000 Python files in path
        # order), so "ctx search ... for the rest" found none of the rest.
        # `--path` walks the subtree alone, under a cap of its own.
        notes.append(
            f"member-access pass read {fmt_int(scan.read)} of "
            f"{fmt_int(scan.considered)} python files (the first in path order; "
            f"ctx refs {symbol} --path <subtree> scans a subtree alone)"
        )
    if not notes:
        return sites, label
    return [*sites, *added], label + "".join(f" · {n}" for n in notes)


def _named(rels: list[str]) -> str:
    """The first :data:`_UNPARSED_NAMED` of ``rels``, then how many more."""
    named = ", ".join(rels[:_UNPARSED_NAMED])
    if len(rels) > _UNPARSED_NAMED:
        named += f" and {fmt_int(len(rels) - _UNPARSED_NAMED)} more"
    return named


#: How many unparsed files the member pass's note names before "and N more".
_UNPARSED_NAMED = 3


def _under(rel: str, path: str | None) -> bool:
    """True when ``rel`` is ``path`` or inside it (``None``: everything) --
    the test `ctx refs --path` filters its sites with."""
    return path is None or rel == path or rel.startswith(path + "/")


#: The fewest bytes of a label :func:`clip_label` keeps, however little room
#: the rest of an answer leaves it: the engine's name and its first note. A
#: label this long or shorter is never cut.
_LABEL_FLOOR_BYTES = 512


def clip_label(store: Store, label: str, room: int, policy=None) -> str:
    """``label`` whole when it fits in ``room`` bytes (UTF-8); else its head,
    cut at a character boundary, and after it how many bytes of it are shown
    and the ``ctx get blob:<id> --bytes`` that reads the rest. The whole
    label is stored as that blob, and ``--bytes`` pages it with ``next:``
    through the CLI and the MCP ``get`` op alike.

    A renderer gives it the room its answer leaves after the engine's sites
    and coverage, so a long label (many member-pass notes, long paths, a
    small result budget) is what is cut, not the exact answer under it. The
    head keeps at least :data:`_LABEL_FLOOR_BYTES` (``cmd_refs`` then holds
    the engine's sites to what it leaves). A label that fits, or whose cut
    and handle would take as many bytes as it does, is returned unchanged.

    The head is cut with :func:`clip_redacting` under ``policy`` (the
    workspace's ``[redaction]`` section): a secret that straddles the cut
    (a token in a NUL file's path) is blanked to ``*`` at the same width,
    as the emission pass cannot match a prefix shorter than its pattern.
    Characters, and so the ``--bytes`` offsets, stay where they were."""
    data = encode_exact(label)
    total = len(data)
    if total <= room:
        return label

    def tail(n: int, short: str) -> str:
        return (f"… (label cut at {fmt_int(n)} of {fmt_int(total)} bytes; the rest: "
                f"ctx get blob:{short} --bytes {n + 1}:{total})")

    # The tail at its widest (the numbers at their largest) sizes the head.
    keep = max(_LABEL_FLOOR_BYTES, room - len(encode_exact(tail(total, "0" * 12))))
    if keep >= total:
        return label
    while keep > 0 and data[keep] & 0xC0 == 0x80:  # not mid-character
        keep -= 1
    # A cut that is no shorter than the label hides its end for nothing.
    if keep + len(encode_exact(tail(keep, "0" * 12))) >= total:
        return label
    # How many characters the first `keep` bytes hold (a measure, never shown).
    chars = len(decode_exact(data[:keep]))
    short = short_id(store.put_blob(data))
    return clip_redacting(label, chars, policy) + tail(keep, short)


def fit_label(store: Store, label: str, limit: int, measure, policy=None) -> str:
    """``label``, or the :func:`clip_label` cut of it that keeps an answer
    inside ``limit`` bytes, where ``measure(head)`` is the size of the
    answer, as emitted, with ``head`` in the label's place.

    The room is what the answer takes with an empty label. Redaction can
    then make the answer longer than the head's own bytes (a secret wholly
    in the head becomes its marker, and the ``redaction: applied`` line
    follows), so a head that leaves the answer over is cut again by the
    excess, twice at most; the floor of :func:`clip_label` still holds."""
    if measure(label) <= limit:
        return label
    room = limit - measure("")
    head = clip_label(store, label, room, policy)
    for _ in range(2):
        over = measure(head) - limit
        if over <= 0 or head == label:
            break
        room -= over
        again = clip_label(store, label, room, policy)
        if again == head:
            break
        head = again
    return head


def member_pass_noted(label: str) -> bool:
    """True when :func:`resolve_refs` appended member-access notes to an
    engine label (rows added, files skipped, the scan capped or unavailable).
    Renderers that do not print the label on every answer (``ctx q``) use it
    to decide that this one must be printed."""
    return " member access" in label or "member-access pass" in label


def resolve_refs(
    store: Store, ws: Workspace, symbol: str, *, path: str | None = None
) -> tuple[list[tuple[str, int, str]], str]:
    """The reference-resolution engine ladder, one place: SCIP (precise,
    compiler-backed — when an ``index.scip`` and the protobuf runtime are
    present) → language server → jedi (semantic) → ast (textual
    approximation). Returns ``(sites, engine_label)``; the label is
    disclosed by callers so a fallback is never anonymous (CONTRIBUTING
    rule).

    When a semantic rung answers for a Python symbol, the Python member
    accesses it did not return follow its own sites as
    :class:`UnresolvedSite` rows and the label counts them
    (:func:`_add_unresolved_members`). The textual floor already matches
    every occurrence of the name, so it is left as it was.

    ``path``: the subtree a caller will narrow the answer to. The member
    pass then adds and counts only what lies inside it, so the label
    describes the narrowed answer; the engine's own sites are returned
    whole either way."""
    sites, label, exact = _refs_ladder(store, ws, symbol)
    if exact is not None:
        return _add_unresolved_members(store, ws, symbol, sites, label, exact, path)
    return sites, label


def _refs_ladder(
    store: Store, ws: Workspace, symbol: str
) -> tuple[list[tuple[str, int, str]], str, list[tuple[str, int, str]] | None]:
    """The rungs themselves: ``(sites, label, exact)``, where ``exact`` is the
    part of ``sites`` a semantic engine returned (all of it, except on the
    stale-SCIP rung, which adds textual matches from changed files), or None
    when the textual floor answered."""
    try:
        from ctx import scip_ingest

        scip_sites = scip_ingest.refs(ws, symbol, store=store)
        # `refs` distinguishes "no index" (None) from "indexed, and this
        # symbol has no references" ([]). Treating both as falsy threw the
        # second away and fell through to the regex, which then reported
        # matches in comments and strings as references — replacing an exact
        # answer with a wrong one, the failure this ladder exists to avoid.
        if scip_sites is not None:
            return scip_sites, "scip (exact)", scip_sites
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
            return sites, label, list(exact_sites)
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
                return sites, f"lsp ({server}){note}", sites
        except Exception:
            pass
    if _select_engine() == _ENGINE_JEDI:
        try:
            sites, _ = _jedi_refs(ws, symbol)
            return sites, f"{_ENGINE_JEDI}{note}", sites
        except Exception:
            pass
    sites, _ = _ast_refs(store, ws, symbol, None)
    return sites, f"ast (textual){note}", None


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
    """Reference sites as coordinates: deterministic order (the engine's
    sites by path and line, then any added candidates the same way),
    budget-capped with continuation, snapshot-on-first-cite per file.

    The engine's own sites come first; the Python member accesses the
    ladder added (:class:`UnresolvedSite`, marked ``· via ast``) follow, so
    no number of candidates can push the exact answer out of the cap. The
    candidates also get only the room the budget has left after the engine's
    lines and the coverage block, so the coverage line that counts them is
    never what the budget cuts. The engine's sites get the room the label
    (:func:`fit_label`) leaves, at least one, so the coverage block and the
    ``next:`` count describe the sites printed; when even one does not fit,
    the cut answer ends at a ``ctx get blob:<id> --bytes`` read of all of it."""
    _check_refs_symbol(symbol)
    budget = ws.config.budgets
    cap = budget.max_matches

    # The label is computed for the same subtree the sites are narrowed to:
    # computed repo-wide, a `--path` answer's header counted 31 candidates
    # over a coverage line counting 1.
    # Unscoped, the call keeps its three-argument shape, which stand-ins for
    # the ladder (tests, embedders) are written against.
    pfx = scope_path.strip("/") if scope_path else None
    sites, label = (
        resolve_refs(store, ws, symbol) if pfx is None else resolve_refs(store, ws, symbol, path=pfx)
    )
    sites = [s for s in sites if _allowed_ref_path(ws, s[0])]

    if pfx is not None:
        sites = [s for s in sites if _under(s[0], pfx)]

    uniq: dict[tuple[str, int], str] = {}
    added: dict[tuple[str, int], str] = {}
    for site in sites:
        rel, line, text = site
        (added if isinstance(site, UnresolvedSite) else uniq).setdefault((rel, line), text)
    for key in uniq:
        added.pop(key, None)
    ordered = sorted(uniq.items())
    ordered_added = sorted(added.items())

    # Snapshot every candidate file BEFORE emitting source lines so policy-
    # excluded or unreadable files are dropped rather than leaked unredacted.
    shown_engine = ordered[:cap]
    shown_added = ordered_added[: cap - len(shown_engine)]
    snap_ids: dict[str, str] = {}
    rejected_rels: set[str] = set()
    for rel in sorted({rel for (rel, _), _ in [*shown_engine, *shown_added]}):
        try:
            snap_ids[rel] = short_id(snapshot_file(store, ws, rel)["id"])
        except Exception:
            rejected_rels.add(rel)

    if rejected_rels:
        ordered = [item for item in ordered if item[0][0] not in rejected_rels]
        ordered_added = [item for item in ordered_added if item[0][0] not in rejected_rels]
        shown_engine = [item for item in shown_engine if item[0][0] in snap_ids]
        shown_added = [item for item in shown_added if item[0][0] in snap_ids]
    n_sites = len(ordered) + len(ordered_added)
    scope_note = f" · path {scope_path}" if scope_path else ""

    def render(n_engine: int, n_added: int, head: str) -> tuple[str, str | None]:
        shown = [*shown_engine[:n_engine], *shown_added[:n_added]]
        truncated = n_sites > len(shown)
        out = [f"[ctx refs {symbol}{scope_note} · engine {head}]"]
        for i, ((rel, line), text) in enumerate(shown):
            mark = f" · via {MEMBER_VIA}" if i >= n_engine else ""
            out.append(
                f"repo:{rel}:L{line}: "
                f"{clip_redacting(text, EVIDENCE_LINE_CHARS, ws.config.redaction)}{mark}"
            )
        via = ""
        if ordered_added:
            via = f" · via {MEMBER_VIA} (receiver unchecked): {fmt_int(len(ordered_added))}"
            if n_added < len(ordered_added):
                via += f", {fmt_int(n_added)} shown"
        out.append("coverage:")
        out.append(
            f"  sites: {fmt_int(n_sites)} · shown: {fmt_int(len(shown))}"
            + (" · truncated" if truncated else "")
            + via
        )
        cited = sorted({rel for (rel, _), _ in shown})
        if cited:
            out.append("snapshots:")
            out.extend(f"  {rel} → snapshot:{snap_ids[rel]}" for rel in cited)
        continuation = None
        if truncated:
            omitted = n_sites - len(shown)
            omitted_added = len(ordered_added) - n_added
            tail = ""
            if omitted_added:
                share = "all" if omitted_added == omitted else fmt_int(omitted_added)
                tail = f", {share} of them via {MEMBER_VIA} candidates"
            continuation = (
                f"ctx refs {symbol} --path <subtree> "
                f"(narrow scope; {fmt_int(omitted)} sites omitted{tail})"
            )
        return "\n".join(out), continuation

    from ctx.bounds import budget_bytes
    from ctx.textutil import sanitize_for_model

    limit = budget_bytes(budget.result_tokens)

    def size(text: str) -> int:
        text, redactions = sanitize_for_model(text, ws.config.redaction)
        if redactions:
            text += "\nredaction: applied [" + ", ".join(redactions) + "]"
        return len(encode_exact(text))

    def largest(lo: int, hi: int, fits) -> int:
        """The largest k in [lo, hi] for which ``fits(k)``; ``lo`` if none."""
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if fits(mid):
                lo = mid
            else:
                hi = mid - 1
        return lo

    # The label takes what the budget leaves after the engine's lines, the
    # coverage block and the snapshots: past it, its head and a handle to
    # the rest (`clip_label`). A label of member-pass notes naming 20 files
    # at 200-character paths filled the budget alone, and the engine's own
    # site, the line it is the label of, was what the budget cut.
    n_engine = len(shown_engine)
    head = fit_label(
        store, label, limit, lambda h: size(render(n_engine, 0, h)[0]), ws.config.redaction
    )
    # The engine's sites take what the label leaves, at least one: past it,
    # the coverage block says how many were shown and `next:` how many were
    # not. The budget used to cut them, and the coverage block under them,
    # while `next:` counted only what the site cap left out.
    n_engine = largest(
        min(1, n_engine), n_engine, lambda k: size(render(k, 0, head)[0]) <= limit
    )
    # The candidates take what the budget leaves: the most that keep the
    # whole answer (engine lines, coverage, snapshots) inside it. With no
    # candidates this is the one render the command always made.
    n_added = 0
    if n_engine == len(shown_engine) and shown_added:
        n_added = largest(
            0, len(shown_added), lambda k: size(render(n_engine, k, head)[0]) <= limit
        )
    text, continuation = render(n_engine, n_added, head)
    handle = None
    if size(text) > limit:
        # Even one site leaves the budget short (a budget under the label's
        # floor): the cut answer ends at a read of the whole of it, which
        # `--bytes` pages with `next:` under any budget, whatever line the
        # cut fell in. It used to end at the truncation marker alone.
        whole = encode_exact(text + (f"\nnext: {continuation}" if continuation else ""))
        short = short_id(store.put_blob(whole))
        handle, continuation = f"blob:{short} --bytes 1:{len(whole)}", None
    result = _emit(ws, text, budget.result_tokens, continuation, handle=handle)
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
    in-process so no ``.pyc`` files land in the worktree.

    The file's bytes are compiled, as ``py_compile`` compiles them, so the
    source encoding is Python's own decision (a byte-order mark, a coding
    cookie). Compiling a UTF-8 decode of them reported a valid file saved
    with a BOM as ``invalid non-printable character U+FEFF``."""
    diags: list[tuple[str, int, str, str]] = []
    for rel in rels:
        try:
            source = (ws.root / rel).read_bytes()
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
