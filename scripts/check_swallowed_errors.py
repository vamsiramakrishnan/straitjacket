#!/usr/bin/env python3
"""Static AST ratchet for swallowed broad exception handlers under ``src/ctx/``.

A handler counts when its exception type is ``Exception``, ``BaseException``,
a tuple containing either, or a bare ``except:``, and its body contains no
``raise`` statement (outside nested ``def``/``class`` scopes).

This ratchet intentionally lives in ``scripts/swallowed_errors_baseline.json``
rather than ``.ctx-debt.jsonl``: ``.ctx-debt.jsonl`` tracks runtime and
architectural technical-debt tickets managed via ``ctx debt``, whereas this
script enforces a static per-file AST count that can only stay equal or go down.

Usage:
    python3 scripts/check_swallowed_errors.py
    python3 scripts/check_swallowed_errors.py --update
"""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
import re
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASELINE = REPO_ROOT / "scripts" / "swallowed_errors_baseline.json"

#: Explicit list of modules whose documented contract is fail-open:
#: - hook / promptgate: PreToolUse and UserPromptSubmit hot paths
#:   (spec/SPEC.md, spec/adr/003-pretool-routing.md, docs/CONFIGURATION.md,
#:   CONTRIBUTING.md)
#: - tooltelemetry, route_telemetry, setup_telemetry, _retrieval/telemetry:
#:   operational telemetry must never block commands or retrieval (SPEC §17)
#: - reflex, engagement, edit_outcomes, evidence_outcomes, sessiondir:
#:   append-only behavioral / bookkeeping ledgers (docs/REFLEX.md)
#: - proxy, rescue: pass-through observer / parse-failure fallback
#:   (docs/TROUBLESHOOTING.md, docs/LOSSLESS-RESCUE.md)
#: - statusline, resolver: host REPL status line and delivery-plan resolver
#:   (fail-open by module contract so neither can break the host or emission)
#:
#: Only handlers in these modules may carry ``# fail-open: <reason>`` on the
#: ``except`` line to be exempted from the ratchet.
FAIL_OPEN_MODULES = frozenset({
    "src/ctx/_retrieval/telemetry.py",
    "src/ctx/edit_outcomes.py",
    "src/ctx/engagement.py",
    "src/ctx/evidence_outcomes.py",
    "src/ctx/hook.py",
    "src/ctx/promptgate.py",
    "src/ctx/proxy.py",
    "src/ctx/reflex.py",
    "src/ctx/rescue.py",
    "src/ctx/resolver.py",
    "src/ctx/route_telemetry.py",
    "src/ctx/sessiondir.py",
    "src/ctx/setup_telemetry.py",
    "src/ctx/statusline.py",
    "src/ctx/tooltelemetry.py",
})

_FAIL_OPEN_COMMENT_RE = re.compile(r"#\s*fail-open\s*:\s*\S+", re.IGNORECASE)


def is_documented_fail_open(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    return norm in FAIL_OPEN_MODULES


def _is_broad_exception_expr(expr: ast.expr | None) -> bool:
    if expr is None:
        return True
    if isinstance(expr, ast.Name) and expr.id in ("Exception", "BaseException"):
        return True
    if isinstance(expr, ast.Attribute) and expr.attr in ("Exception", "BaseException"):
        return True
    if isinstance(expr, ast.Tuple):
        return any(_is_broad_exception_expr(elt) for elt in expr.elts)
    return False


def _body_contains_raise(stmts: list[ast.stmt]) -> bool:
    """Return True if ``stmts`` contains a ``raise`` in the handler's own scope.

    Nested function and class definitions are skipped because a ``raise``
    inside a newly defined helper does not re-raise from the handler itself.
    """
    stack: list[ast.AST] = list(stmts)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Raise):
            return True
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        stack.extend(ast.iter_child_nodes(node))
    return False


def _except_header_end_lineno(lines: list[str], handler: ast.ExceptHandler) -> int:
    """Return the 1-indexed line number containing the colon ending ``except``."""
    start = max(1, handler.lineno)
    body_start = handler.body[0].lineno if handler.body else start
    if body_start == start:
        return start
    limit = min(len(lines), max(start, body_start - 1))
    depth = 0
    in_quote: str | None = None
    for lineno in range(start, limit + 1):
        line = lines[lineno - 1]
        i = 0
        n = len(line)
        while i < n:
            ch = line[i]
            if in_quote is not None:
                if ch == "\\":
                    i += 2
                    continue
                if ch == in_quote:
                    in_quote = None
                i += 1
                continue
            if ch == "#":
                break
            if ch in ("'", '"'):
                in_quote = ch
            elif ch in "([{":
                depth += 1
            elif ch in ")]}" and depth > 0:
                depth -= 1
            elif ch == ":" and depth == 0:
                return lineno
            i += 1
    return start


def _has_fail_open_comment_on_except(lines: list[str], handler: ast.ExceptHandler) -> bool:
    start = max(1, handler.lineno)
    end = _except_header_end_lineno(lines, handler)
    for lineno in range(start, end + 1):
        if lineno <= len(lines) and _FAIL_OPEN_COMMENT_RE.search(lines[lineno - 1]):
            return True
    return False


def scan_tree(root: Path) -> tuple[dict[str, int], dict[str, list[int]], list[str]]:
    """Scan ``root/src/ctx/**/*.py``.

    Returns ``(counts_by_file, lines_by_file, disallowed_exemptions)``.
    """
    pkg_dir = root / "src" / "ctx"
    counts: dict[str, int] = {}
    lines_by_file: dict[str, list[int]] = {}
    disallowed: list[str] = []
    if not pkg_dir.is_dir():
        return counts, lines_by_file, disallowed

    for py_path in sorted(pkg_dir.rglob("*.py")):
        rel = py_path.relative_to(root).as_posix()
        text = py_path.read_text(encoding="utf-8")
        lines = text.splitlines()
        tree = ast.parse(text, filename=rel)
        found_lines: list[int] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            if not _is_broad_exception_expr(node.type):
                continue
            if _body_contains_raise(node.body):
                continue
            if _has_fail_open_comment_on_except(lines, node):
                if is_documented_fail_open(rel):
                    continue
                disallowed.append(
                    f"{rel}:{node.lineno}: # fail-open exemption is only allowed in documented fail-open modules"
                )
            found_lines.append(node.lineno)
        if found_lines:
            counts[rel] = len(found_lines)
            lines_by_file[rel] = sorted(found_lines)
    return counts, lines_by_file, disallowed


def check_ratchet(
    root: Path,
    baseline_path: Path,
    *,
    update: bool = False,
) -> tuple[int, list[str]]:
    """Run ratchet check. Returns ``(exit_code, messages)``."""
    counts, lines_by_file, disallowed = scan_tree(root)
    messages: list[str] = []

    if disallowed:
        messages.extend(disallowed)

    if not baseline_path.is_file():
        messages.append(f"missing baseline file: {baseline_path}")
        return 1, messages

    raw = json.loads(baseline_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("files"), dict):
        messages.append(f"invalid baseline format in {baseline_path}")
        return 1, messages

    baseline_files: dict[str, int] = {
        str(k): int(v) for k, v in raw["files"].items()
    }
    regressions: list[str] = []
    for rel, count in sorted(counts.items()):
        allowed = baseline_files.get(rel, 0)
        if count > allowed:
            linenos = ", ".join(str(n) for n in lines_by_file.get(rel, ()))
            regressions.append(
                f"{rel}: swallowed-error count {count} exceeds baseline {allowed} (lines: {linenos})"
            )

    if regressions:
        messages.extend(regressions)
        return 1, messages
    if disallowed:
        return 1, messages

    if update:
        new_files = {rel: cnt for rel, cnt in sorted(counts.items()) if cnt > 0}
        new_doc = {
            "schema": "ctx.swallowed_errors_baseline/v1",
            "total": sum(new_files.values()),
            "files": new_files,
        }
        baseline_path.write_text(
            json.dumps(new_doc, indent=2, sort_keys=False) + "\n",
            encoding="utf-8",
        )
        messages.append(
            f"Swallowed-error baseline updated: {new_doc['total']} across {len(new_files)} files"
        )
        return 0, messages

    stale = [
        f"{rel}: {counts.get(rel, 0)} < {allowed} (lower with --update)"
        for rel, allowed in sorted(baseline_files.items())
        if counts.get(rel, 0) < allowed
    ]
    total = sum(counts.values())
    note = f" ({len(stale)} file(s) below baseline)" if stale else ""
    messages.append(
        f"Swallowed-error ratchet: PASS ({total} across {len(counts)} files){note}"
    )
    return 0, messages


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="Repository root")
    parser.add_argument("--baseline", type=Path, default=None, help="Baseline JSON path")
    parser.add_argument(
        "--update",
        action="store_true",
        help="Lower baseline counts when swallowed handlers are removed (never increases)",
    )
    ns = parser.parse_args(argv)
    root = ns.root.resolve()
    baseline = (ns.baseline or (root / "scripts" / "swallowed_errors_baseline.json")).resolve()
    code, msgs = check_ratchet(root, baseline, update=ns.update)
    stream = sys.stdout if code == 0 else sys.stderr
    for m in msgs:
        print(m, file=stream)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
