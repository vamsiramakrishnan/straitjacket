"""AST-aware call-site search lifting and failure traceback hydration.

Lifts flat ``file:line:content`` matches (``search/v1``) and ``pytest/v2``
traceback loci into symbol-anchored cards: enclosing definition signature,
semantic role (definition / call / test / import / reference), bounded ±1 line
source window, and warm-only callgraph callers.

Security and determinism invariants:
- Every disk read goes through ``ws.confine(..., must_exist=True)``,
  ``ws.rel_if_inside(...)``, and ``not ws.is_ignored(...)`` (refusing path
  traversal, symlinks outside root, ignored dirs, and credential files).
- Every emitted snippet, signature, and caller label passes through
  :func:`ctx.textutil.clip_redacting` with zero raw text slices.
- Synthetic/non-existent paths yield empty results so fixture tests without
  files on disk remain byte-identical.
- Never builds a cold repository callgraph during digest rendering; only reads
  existing cached graphs under ``indexes/callgraph/graphs``.
"""

from __future__ import annotations

import ast
import os
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ctx.secretpaths import is_credential_file
from ctx.textutil import clip_redacting, fmt_int, short_path
from ctx.workspace import WorkspaceError

if TYPE_CHECKING:
    from ctx.digest.base import DigestContext
    from ctx.evidence import EvidenceGraph

_MAX_FILE_BYTES = 512 * 1024
_MAX_UNIQUE_FILES = 40

_DECL_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|static|final|export|pub|async)\s+)*"
    r"(?:def|class|func|function|fn|type|struct|interface|trait|impl)\s+"
    r"[A-Za-z_]\w*"
)

_ROLE_WEIGHTS: dict[str, float] = {
    "definition": 3.0,
    "call": 2.2,
    "reference": 1.4,
    "test": 0.8,
    "import": 0.4,
}


@dataclass(frozen=True)
class CallSiteCard:
    """One deduplicated symbol-anchored match card for search or locus rendering."""

    rel_path: str
    line: int
    stdout_line: int
    symbol: str
    symbol_kind: str
    symbol_range: tuple[int, int] | None
    signature: str
    role: str
    snippet: tuple[str, ...]
    callers: tuple[str, ...]
    score: float
    span_id: str | None = None
    extra_in_symbol: int = 0


def _safe_workspace_file(ws: Any, raw_path: str) -> tuple[str, Path] | None:
    """Confine ``raw_path`` inside ``ws.root``, refusing ignores, creds, and >512 KiB."""
    if not raw_path or not isinstance(raw_path, str):
        return None
    if is_credential_file(raw_path):
        return None
    try:
        resolved = ws.confine(raw_path, must_exist=True)
        if not resolved.is_file():
            return None
        if resolved.stat().st_size > _MAX_FILE_BYTES:
            return None
        rel = ws.rel_if_inside(resolved)
        if rel is None or ws.is_ignored(rel) or is_credential_file(rel):
            return None
        return rel, resolved
    except (WorkspaceError, OSError, ValueError):
        return None


def _read_source_lines(resolved: Path) -> list[str] | None:
    """Read UTF-8 source lines, skipping binaries."""
    try:
        raw = resolved.read_bytes()
    except OSError:
        return None
    if raw.find(b"\x00", 0, 4096) != -1:
        return None
    return raw.decode("utf-8", "replace").splitlines()


def _python_ast_symbols(lines: list[str]) -> list[dict[str, Any]]:
    """Lightweight stdlib AST symbol fallback when no Store skeleton cache is attached."""
    source = "\n".join(lines)
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    syms: list[dict[str, Any]] = []

    def visit(body: list[ast.stmt], scope: str | None) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                kind = "method" if scope else "function"
                a = int(node.lineno)
                b = int(getattr(node, "end_lineno", None) or a)
                sig = lines[a - 1].strip() if 1 <= a <= len(lines) else node.name
                syms.append({
                    "name": node.name,
                    "kind": kind,
                    "scope": scope,
                    "range": [a, max(a, b)],
                    "signature": sig,
                })
            elif isinstance(node, ast.ClassDef):
                a = int(node.lineno)
                b = int(getattr(node, "end_lineno", None) or a)
                sig = lines[a - 1].strip() if 1 <= a <= len(lines) else f"class {node.name}"
                syms.append({
                    "name": node.name,
                    "kind": "class",
                    "scope": scope,
                    "range": [a, max(a, b)],
                    "signature": sig,
                })
                visit(node.body, node.name)
            elif isinstance(node, ast.Try):
                visit(node.body, scope)
                for h in node.handlers:
                    visit(h.body, scope)
                visit(node.orelse, scope)
                visit(node.finalbody, scope)
            elif isinstance(node, (ast.If, ast.With, ast.AsyncWith)):
                visit(node.body, scope)
                if isinstance(node, ast.If):
                    visit(node.orelse, scope)

    visit(tree.body, None)
    return syms


def _load_symbols(
    ctx: DigestContext,
    rel_path: str,
    lines: list[str],
    skel_cache: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    cached = skel_cache.get(rel_path)
    if cached is not None:
        return cached
    syms: list[dict[str, Any]] = []
    if ctx.store is not None:
        try:
            from ctx.skeleton import skeleton_for

            skel = skeleton_for(ctx.store, ctx.ws, rel_path)
            raw_syms = skel.get("symbols") or []
            if isinstance(raw_syms, list):
                syms = [s for s in raw_syms if isinstance(s, dict) and isinstance(s.get("range"), list)]
        except (WorkspaceError, OSError, ValueError, KeyError, TypeError, RuntimeError):
            syms = []
    if not syms and rel_path.endswith(".py"):
        syms = _python_ast_symbols(lines)
    skel_cache[rel_path] = syms
    return syms


def _enclosing_symbol(
    syms: list[dict[str, Any]], line_no: int
) -> tuple[str, str, tuple[int, int] | None, str]:
    """Return deepest ``(qual_name, kind, (a, b), signature)`` spanning ``line_no``."""
    best: dict[str, Any] | None = None
    best_key: tuple[int, int] | None = None
    for sym in syms:
        rng = sym.get("range")
        if not isinstance(rng, list) or len(rng) != 2:
            continue
        a, b = int(rng[0]), int(rng[1])
        if a <= line_no <= b:
            key = (b - a, -a)
            if best_key is None or key < best_key:
                best = sym
                best_key = key
    if best is None:
        return "", "", None, ""
    name = str(best.get("name") or "")
    scope = str(best.get("scope") or "")
    qual = f"{scope}.{name}" if scope and name else name
    kind = str(best.get("kind") or "")
    rng = best.get("range") or [0, 0]
    sig = clip_redacting(str(best.get("signature") or "").strip(), 110) if best.get("signature") else ""
    return qual, kind, (int(rng[0]), int(rng[1])), sig


def _is_test_context(rel_path: str, sym_name: str) -> bool:
    norm = rel_path.replace("\\", "/")
    base = os.path.basename(norm)
    if (
        norm.startswith("tests/")
        or "/tests/" in norm
        or base.startswith("test_")
        or re.search(r"(?:_test|\.test|\.spec)\.[^.]+$", base)
    ):
        return True
    leaf = sym_name.rsplit(".", 1)[-1]
    return leaf.startswith("test_") or sym_name.startswith("Test")


def _classify_role(
    rel_path: str,
    line_no: int,
    content: str,
    sym_name: str,
    sym_range: tuple[int, int] | None,
) -> str:
    stripped = (content or "").strip()
    if stripped.startswith(("import ", "from ")) and (" import " in stripped or stripped.startswith("import ")):
        return "import"
    if _DECL_RE.match(content or "") or (
        sym_range is not None and line_no == sym_range[0] and not _is_test_context(rel_path, sym_name)
    ):
        if _is_test_context(rel_path, sym_name):
            return "test"
        return "definition"
    if _is_test_context(rel_path, sym_name):
        return "test"
    if "(" in stripped and not stripped.startswith(("#", "//", "/*", "*")):
        return "call"
    return "reference"


def _warm_callgraph_neighbors(
    store: Any, ws: Any, sites: list[tuple[str, int]], *, limit: int = 3
) -> dict[tuple[str, int], dict[str, Any]]:
    """Query caller neighbors strictly when a cached callgraph already exists on disk."""
    if store is None or not sites:
        return {}
    try:
        graphs_dir = Path(store.root) / "indexes" / "callgraph" / "graphs"
        if not graphs_dir.is_dir() or not any(p.is_file() for p in graphs_dir.iterdir()):
            return {}
        from ctx.callgraph import context_neighbors

        return context_neighbors(store, ws, sites, limit=limit)
    except (WorkspaceError, OSError, ValueError, KeyError, TypeError, RuntimeError):
        return {}


def _build_snippet(lines: list[str], line_no: int, *, radius: int = 1) -> tuple[str, ...]:
    if not lines or line_no < 1 or line_no > len(lines):
        return ()
    from ctx import bounds

    window = bounds.span(line_no - radius, line_no + radius, len(lines))
    if window is None:
        return ()
    start, end = window
    out: list[str] = []
    for ln in range(start, end + 1):
        marker = ">" if ln == line_no else " "
        txt = clip_redacting(lines[ln - 1].rstrip(), 108)
        out.append(f"L{ln}{marker} {txt}")
    return tuple(out)


def lift_search_matches(
    ctx: DigestContext,
    matches: list[tuple[str, int, str, int]],
    *,
    max_cards: int = 8,
) -> tuple[list[CallSiteCard], dict[str, int]]:
    """Lift raw ``(file, line, content, stdout_line)`` matches into ranked CallSiteCards.

    Returns ``([], {})`` when zero matches resolve to real confined workspace files.
    """
    if not matches or getattr(ctx, "ws", None) is None:
        return [], {}

    file_cache: dict[str, tuple[str, Path] | None] = {}
    lines_cache: dict[str, list[str] | None] = {}
    skel_cache: dict[str, list[dict[str, Any]]] = {}

    def _resolve(raw_f: str) -> tuple[str, Path, list[str]] | None:
        if raw_f not in file_cache:
            if len(file_cache) >= _MAX_UNIQUE_FILES:
                file_cache[raw_f] = None
            else:
                file_cache[raw_f] = _safe_workspace_file(ctx.ws, raw_f)
        hit = file_cache[raw_f]
        if hit is None:
            return None
        rel, resolved = hit
        if rel not in lines_cache:
            lines_cache[rel] = _read_source_lines(resolved)
        lines = lines_cache[rel]
        if lines is None:
            return None
        return rel, resolved, lines

    ws_files: set[str] = set()
    try:
        from ctx.task_context import read_working_set

        wdoc = read_working_set(str(ctx.ws.root))
        if isinstance(wdoc.get("files"), list):
            ws_files = {str(x).replace("\\", "/") for x in wdoc["files"] if isinstance(x, str)}
    except (OSError, ValueError, TypeError, AttributeError):
        ws_files = set()

    focus_terms = tuple(getattr(ctx, "focus_terms", ()) or ())
    role_counts: Counter[str] = Counter()
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}

    for raw_file, line_no, content, stdout_line in matches:
        res = _resolve(raw_file)
        if res is None:
            continue
        rel, _resolved, lines = res
        syms = _load_symbols(ctx, rel, lines, skel_cache)
        sym_name, sym_kind, sym_range, sig = _enclosing_symbol(syms, line_no)
        role = _classify_role(rel, line_no, content, sym_name, sym_range)
        role_counts[role] += 1

        score = _ROLE_WEIGHTS.get(role, 1.0)
        if rel in ws_files or os.path.basename(rel) in {os.path.basename(w) for w in ws_files}:
            score += 1.5
        if focus_terms:
            hay = f"{rel} {sym_name} {sig} {content}".lower()
            hits = sum(1 for t in focus_terms if t in hay)
            score += hits * 2.0

        group_sym = sym_name if sym_name else f"__line_{line_no}"
        grouped.setdefault((rel, group_sym), []).append({
            "rel_path": rel,
            "line": line_no,
            "stdout_line": stdout_line,
            "symbol": sym_name,
            "symbol_kind": sym_kind,
            "symbol_range": sym_range,
            "signature": sig,
            "role": role,
            "score": score,
            "lines": lines,
        })

    if not grouped:
        return [], {}

    # Choose best hit per (rel_path, symbol) group.
    prelim: list[dict[str, Any]] = []
    for (_rel, _sym), items in grouped.items():
        items.sort(key=lambda d: (-float(d["score"]), int(d["stdout_line"])))
        best = dict(items[0])
        best["extra_in_symbol"] = max(0, len(items) - 1)
        prelim.append(best)

    prelim.sort(key=lambda d: (-float(d["score"]), int(d["stdout_line"])))

    # Warm-only caller enrichment for top ranked symbol ranges.
    sites: list[tuple[str, int]] = []
    for item in prelim[:max_cards]:
        rng = item["symbol_range"]
        if rng is not None and item["symbol"]:
            sites.append((str(item["rel_path"]), int(rng[0])))
    neighbors = _warm_callgraph_neighbors(ctx.store, ctx.ws, sites, limit=3)

    cards: list[CallSiteCard] = []
    for item in prelim[:max_cards]:
        rel = str(item["rel_path"])
        line_no = int(item["line"])
        rng = item["symbol_range"]
        callers: list[str] = []
        if rng is not None:
            nb = neighbors.get((rel, int(rng[0])))
            if isinstance(nb, dict):
                for row in nb.get("rows") or ():
                    if isinstance(row, dict) and row.get("direction") == "caller":
                        c_sym = clip_redacting(str(row.get("symbol") or ""), 48)
                        c_file = short_path(str(row.get("file") or ""))
                        c_line = int(row.get("line") or 0)
                        callers.append(f"{c_sym} ({c_file}:{c_line})")
        try:
            sid = ctx.mint_span(
                ctx.stdout,
                "region",
                a=int(item["stdout_line"]),
                b=int(item["stdout_line"]),
            )
        except KeyError:
            sid = None
        snippet = _build_snippet(item["lines"], line_no, radius=1)
        cards.append(
            CallSiteCard(
                rel_path=rel,
                line=line_no,
                stdout_line=int(item["stdout_line"]),
                symbol=str(item["symbol"]),
                symbol_kind=str(item["symbol_kind"]),
                symbol_range=rng,
                signature=str(item["signature"]),
                role=str(item["role"]),
                snippet=snippet,
                callers=tuple(callers[:3]),
                score=float(item["score"]),
                span_id=sid,
                extra_in_symbol=int(item["extra_in_symbol"]),
            )
        )
    return cards, dict(role_counts)


def format_callsite_cards(cards: list[CallSiteCard]) -> list[str]:
    """Format call-site cards cleanly using only already-redacted components."""
    lines: list[str] = []
    for card in cards:
        head = f"  [{card.role}] {short_path(card.rel_path)}:{card.line}"
        if card.symbol:
            rng_tag = f" L{card.symbol_range[0]}-{card.symbol_range[1]}" if card.symbol_range else ""
            head += f" · in {card.symbol_kind or 'symbol'} {card.symbol}{rng_tag}"
        if card.extra_in_symbol > 0:
            head += f" (+{fmt_int(card.extra_in_symbol)} more)"
        if card.span_id:
            head += f" · span {card.span_id}"
        lines.append(head)
        if card.signature and card.role != "definition":
            lines.append(f"    sig: {card.signature}")
        for snip in card.snippet:
            lines.append(f"    {snip}")
        if card.callers:
            lines.append("    callers: " + " · ".join(card.callers))
    return lines


def hydrate_failure_loci(
    ctx: DigestContext,
    graph: EvidenceGraph,
    *,
    max_loci: int = 3,
) -> list[str]:
    """Hydrate failing test traceback loci with enclosing symbol and ±2 source context.

    Returns ``[]`` if zero failing items resolve to confined workspace files on disk.
    """
    if getattr(ctx, "ws", None) is None or not getattr(graph, "items", ()):
        return []

    skel_cache: dict[str, list[dict[str, Any]]] = {}
    hydrated: list[tuple[str, int, str, tuple[int, int] | None, str, list[str]]] = []
    seen_loci: set[tuple[str, int]] = set()

    for item in graph.items:
        loc = str(item.location or "").strip()
        if not loc or ":" not in loc:
            continue
        raw_file, raw_line = loc.rsplit(":", 1)
        if not raw_line.isdigit():
            continue
        line_no = int(raw_line)
        resolved_pair = _safe_workspace_file(ctx.ws, raw_file)
        if resolved_pair is None:
            continue
        rel, resolved = resolved_pair
        if (rel, line_no) in seen_loci:
            continue
        lines = _read_source_lines(resolved)
        if lines is None or line_no < 1 or line_no > len(lines):
            continue
        seen_loci.add((rel, line_no))
        syms = _load_symbols(ctx, rel, lines, skel_cache)
        sym_name, _sym_kind, sym_range, sig = _enclosing_symbol(syms, line_no)
        snip = list(_build_snippet(lines, line_no, radius=2))
        hydrated.append((rel, line_no, sym_name, sym_range, sig, snip))
        if len(hydrated) >= max_loci:
            break

    if not hydrated:
        return []

    sites = [(rel, rng[0]) for rel, _, _, rng, _, _ in hydrated if rng is not None]
    neighbors = _warm_callgraph_neighbors(ctx.store, ctx.ws, sites, limit=2)
    out = ["failure loci:"]
    for rel, line_no, sym_name, sym_range, sig, snip in hydrated:
        sym_tag = f" · in {sym_name}" if sym_name else ""
        out.append(f"  {short_path(rel)}:{line_no}{sym_tag}")
        if sig:
            out.append(f"    sig: {sig}")
        for sline in snip:
            out.append(f"    {sline}")
        if sym_range is not None:
            nb = neighbors.get((rel, sym_range[0]))
            if isinstance(nb, dict):
                callers = [
                    f"{clip_redacting(str(r.get('symbol') or ''), 48)} ({short_path(str(r.get('file') or ''))}:{int(r.get('line') or 0)})"
                    for r in (nb.get("rows") or ())
                    if isinstance(r, dict) and r.get("direction") == "caller"
                ]
                if callers:
                    out.append("    callers: " + " · ".join(callers[:2]))
    return out
