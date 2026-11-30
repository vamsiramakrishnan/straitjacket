"""Pre/post-edit baseline capture, diagnostic deltas, and 1-hop caller impact.

Stdlib-first, deterministic edit-delta plane shared by hooks, ctx-owned edit
transactions, and MCP edits:

- ``capture_pre_edit`` snapshots file sha256, bounded bytes (<= 2 MiB),
  public symbol signatures (via ``ctx.skeleton`` / stdlib ``ast``), builtin
  syntax baseline, and warm-only cached LSP diagnostics — never cold-spawning.
- ``consume_post_edit`` computes the unified diff, runs builtin syntax plus
  warm-only LSP diagnostic deltas (triggering ``warm_background=True`` rather
  than blocking on cold LSP), checks 1-hop caller impact ONLY when public
  symbol signatures or exports changed, updates ``SessionReadLedger``, and
  formats a concise, deterministic, budgeted ``additionalContext`` string
  (returning ``None`` when clean and zero diagnostics were resolved, so clean
  edits cost 0 bytes).
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import inspect
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from ctx.post_edit_diagnostics import (
    Diagnostic,
    DiagnosticBaseline,
    DiagnosticDelta,
    DiagnosticSnapshot,
    MAX_MESSAGE_CHARS,
    _diagnostic_doc,
    builtin_syntax_snapshot,
    builtin_syntax_snapshot_from_bytes,
    compute_diagnostic_delta,
    format_diagnostic_delta,
)
from ctx.read_delta import (
    MAX_SNAPSHOT_BYTES,
    SessionReadLedger,
    _default_redaction,
    _pos_one,
    is_secret_or_internal_rel,
    safe_session_id,
    safe_workspace_rel,
)
from ctx.sessiondir import LEDGER_DIR_NAME, ensure_ledger_gitignore, session_reads_dir
from ctx.textutil import clip_redacting, one_line, sanitize_for_model

BASELINE_SCHEMA = "ctx.edit-baselines/v1"
MAX_BASELINES = 32
DEFAULT_MAX_CONTEXT_BYTES = 3072
MAX_CALLER_FILES = 8
MAX_CALLER_POSITIONS = 8
MAX_DIAGNOSTICS_PER_CALLER = 4
MAX_CALLER_SCAN_FILES = 256
MAX_CALLER_SCAN_FILE_BYTES = 512 * 1024
MAX_CALLER_WALK_DIRS = 512
MAX_CALLER_WALK_ENTRIES = 4096
DEFAULT_CALLER_SCAN_TIMEOUT_S = 0.25

_LANG_EXTENSIONS: dict[str, frozenset[str]] = {
    "python": frozenset({".py", ".pyi"}),
    "typescript": frozenset({".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"}),
    "javascript": frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"}),
    "go": frozenset({".go"}),
    "rust": frozenset({".rs"}),
}
_SKIP_SCAN_DIRS = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    "target",
    "dist",
    "build",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    LEDGER_DIR_NAME,
})

_LSP_SEVERITY_MAP = {
    1: "error",
    2: "warning",
    3: "information",
    4: "hint",
}
_PYTHON_PUBLIC_DUNDERS = frozenset({"__init__", "__new__", "__call__"})
_PYTHON_SIG_DECORATORS = frozenset(
    {"staticmethod", "classmethod", "property", "abstractmethod", "overload"}
)


@dataclass(frozen=True)
class PreEditBaseline:
    """Facts captured before an edit modifies a workspace file."""

    path: str
    exists: bool
    sha256: str | None
    size_bytes: int
    truncated: bool
    snapshot_blob: str | None
    snapshot_file: str | None
    symbols: tuple[dict[str, Any], ...]
    builtin_snapshot: DiagnosticSnapshot | None
    lsp_snapshot: DiagnosticSnapshot | None
    symbol_callers: dict[str, list[dict[str, Any]]] | None = None


@dataclass(frozen=True)
class EditDeltaResult:
    """Deterministic post-edit diff, diagnostic delta, and caller impact."""

    path: str
    changed: bool
    before_sha256: str | None
    after_sha256: str | None
    diff_text: str
    diff_summary: dict[str, int]
    diagnostic_delta: DiagnosticDelta
    signature_changes: tuple[dict[str, Any], ...]
    caller_impact: tuple[dict[str, Any], ...]
    additional_context: str | None

    def to_receipt_fields(self) -> dict[str, Any]:
        return {
            "diffSummary": dict(self.diff_summary),
            "delta": self.diagnostic_delta.to_dict(max_items=8),
            "callerImpact": list(self.caller_impact),
        }


# ------------------------------------------------------------------ serialization
def _snapshot_to_json(snap: DiagnosticSnapshot | None) -> dict[str, Any]:
    if snap is None or not snap.available:
        return {"available": False}
    return {
        "available": True,
        "source": snap.source,
        "documentDigest": snap.document_digest,
        "version": snap.version,
        "diagnostics": [_diagnostic_doc(d) for d in snap.diagnostics],
    }


def _snapshot_from_json(doc: Any) -> DiagnosticSnapshot | None:
    if not isinstance(doc, dict) or not doc.get("available"):
        return None
    diags: list[Diagnostic] = []
    for item in doc.get("diagnostics") or ():
        if not isinstance(item, dict):
            continue
        diags.append(
            Diagnostic(
                message=str(item.get("message", "")),
                severity=str(item.get("severity", "error")),
                line=item.get("line"),
                column=item.get("column"),
                code=item.get("code"),
            )
        )
    return DiagnosticSnapshot(
        source=str(doc.get("source") or "lsp"),
        diagnostics=tuple(diags),
        document_digest=doc.get("documentDigest"),
        version=doc.get("version"),
        available=True,
    )


def _atomic_write_bytes(path: Path, data: bytes, *, prefix: str = ".edit-delta-") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _baseline_index_path(workspace_root: Path, session_id: str) -> Path:
    return Path(
        session_reads_dir(
            workspace_root, "edit-baselines", f"{safe_session_id(session_id)}.json"
        )
    )


def _baseline_blobs_dir(workspace_root: Path) -> Path:
    return Path(session_reads_dir(workspace_root, "edit-baselines", "blobs"))


def _load_baseline_index(path: Path) -> dict[str, Any]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if (
            isinstance(doc, dict)
            and doc.get("schema") == BASELINE_SCHEMA
            and isinstance(doc.get("entries"), dict)
        ):
            seq = doc.get("seq", 0)
            return {
                "schema": BASELINE_SCHEMA,
                "seq": int(seq) if isinstance(seq, int) else 0,
                "entries": dict(doc["entries"]),
            }
    except (OSError, ValueError, TypeError):
        pass
    return {"schema": BASELINE_SCHEMA, "seq": 0, "entries": {}}


def _prune_orphan_baseline_blobs(workspace_root: Path) -> None:
    """Remove unreferenced snapshot files under ``edit-baselines/blobs``."""
    base_dir = Path(session_reads_dir(workspace_root, "edit-baselines"))
    blobs_dir = base_dir / "blobs"
    if not blobs_dir.is_dir():
        return
    referenced: set[str] = set()
    try:
        for idx_file in base_dir.glob("*.json"):
            doc = _load_baseline_index(idx_file)
            for entry in doc["entries"].values():
                if isinstance(entry, dict) and isinstance(entry.get("snapshotFile"), str):
                    referenced.add(entry["snapshotFile"])
        for blob_file in blobs_dir.iterdir():
            if blob_file.is_file() and blob_file.name not in referenced:
                blob_file.unlink(missing_ok=True)
    except OSError:
        pass


def _save_baseline_index(workspace_root: Path, path: Path, state: dict[str, Any]) -> None:
    entries: dict[str, dict[str, Any]] = state["entries"]
    evicted = False
    if len(entries) > MAX_BASELINES:
        ordered = sorted(
            entries.items(),
            key=lambda kv: (int(kv[1].get("seq", 0)), kv[0]),
        )
        state["entries"] = dict(ordered[-MAX_BASELINES:])
        evicted = True
    ensure_ledger_gitignore(workspace_root)
    payload = (
        json.dumps(state, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
        + b"\n"
    )
    _atomic_write_bytes(path, payload, prefix=".edit-baselines-")
    if evicted:
        _prune_orphan_baseline_blobs(workspace_root)


# ------------------------------------------------------------------ LSP interop
def _lsp_disabled() -> bool:
    return os.environ.get("CTX_LSP", "").strip().lower() in {"off", "0", "false"}


def _callable_params(fn: Any) -> tuple[dict[str, inspect.Parameter], bool]:
    try:
        params = dict(inspect.signature(fn).parameters)
    except (TypeError, ValueError):
        return {}, False
    has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    return params, has_varkw


def _lsp_has_slice1_or_mock() -> bool:
    from ctx import lsp

    if getattr(lsp, "cached_diagnostic_snapshot", None) is not None:
        return True
    sr = getattr(lsp, "semantic_request", None)
    if sr is None:
        return False
    params, _ = _callable_params(sr)
    if "warm_only" in params:
        return True
    if getattr(sr, "__module__", "") != "ctx.lsp":
        return True
    dp = getattr(lsp, "diagnostic_provider", None)
    if dp is not None:
        dp_params, _ = _callable_params(dp)
        if "warm_only" in dp_params or getattr(dp, "__module__", "") != "ctx.lsp":
            return True
    return False


def _diagnostics_from_lsp_items(items: Any) -> tuple[Diagnostic, ...]:
    if not isinstance(items, (list, tuple)):
        return ()
    out: list[Diagnostic] = []
    for item in items:
        if isinstance(item, Diagnostic):
            out.append(item)
            continue
        if not isinstance(item, dict):
            continue
        raw_sev = item.get("severity", 1)
        if isinstance(raw_sev, int):
            sev = _LSP_SEVERITY_MAP.get(raw_sev, "error")
        else:
            sev = str(raw_sev or "error").lower()
        line: int | None
        col: int | None
        if isinstance(item.get("range"), dict):
            start = item["range"].get("start") or {}
            line = int(start.get("line", 0)) + 1
            col = int(start.get("character", 0)) + 1
        elif item.get("line") is not None:
            line = int(item["line"])
            col = int(item["column"]) if item.get("column") is not None else None
        else:
            line = 1
            col = 1
        code = str(item["code"]) if item.get("code") is not None else None
        out.append(
            Diagnostic(
                message=clip_redacting(str(item.get("message", "")), MAX_MESSAGE_CHARS),
                severity=sev,
                line=line,
                column=col,
                code=code,
            )
        )
    return tuple(out)


def lsp_snapshot_from_report(
    report: Any,
    *,
    default_source: str = "lsp",
) -> DiagnosticSnapshot | None:
    """Convert an ``lsp.semantic_request`` diagnostic response into a snapshot."""
    if report is None:
        return None
    if isinstance(report, DiagnosticSnapshot):
        return report
    if not isinstance(report, dict):
        return None
    answer = report.get("answer")
    if not isinstance(answer, dict):
        return None
    server = str(report.get("server") or "").strip()
    source = f"lsp:{server}" if server else default_source
    fresh = bool(answer.get("fresh", True))
    if answer.get("available") is False or answer.get("cached") is False:
        return DiagnosticSnapshot(
            source=source,
            available=False,
            reason=str(answer.get("reason") or "lsp_unavailable"),
        )
    diagnostics = _diagnostics_from_lsp_items(answer.get("items", []))
    return DiagnosticSnapshot(
        source=source,
        diagnostics=diagnostics,
        document_digest=answer.get("digest") if fresh else None,
        version=answer.get("version"),
        available=True,
        reason=answer.get("reason"),
    )


def warm_cached_lsp_diagnostics(
    root: Path,
    rel: str,
    *,
    timeout: float = 0.25,
    expected_digest: str | None = None,
) -> DiagnosticSnapshot | None:
    """Fetch cached LSP diagnostics from a warm broker; NEVER cold-spawns."""
    if _lsp_disabled():
        return None
    from ctx import lsp

    resolved_root = Path(root).resolve()
    cached_fn = getattr(lsp, "cached_diagnostic_snapshot", None)
    if callable(cached_fn):
        try:
            snap = cached_fn(resolved_root, rel, timeout=timeout)
        except Exception:
            return None
        if not isinstance(snap, DiagnosticSnapshot) or not snap.available:
            return None
        if expected_digest and snap.document_digest and snap.document_digest != expected_digest:
            return None
        return snap

    sr = getattr(lsp, "semantic_request", None)
    if sr is None:
        return None
    params, has_varkw = _callable_params(sr)
    if "warm_only" not in params and getattr(sr, "__module__", "") == "ctx.lsp":
        return None
    kwargs: dict[str, Any] = {"timeout": timeout}
    if "warm_only" in params or has_varkw:
        kwargs["warm_only"] = True
    try:
        report = sr(resolved_root, rel, "cached_diagnostics", **kwargs)
    except Exception:
        return None
    snap = lsp_snapshot_from_report(report)
    if snap is None or not snap.available:
        return None
    if expected_digest and snap.document_digest and snap.document_digest != expected_digest:
        return None
    return snap


def make_lsp_diagnostic_provider(
    root: Path,
    *,
    timeout: float = 5.0,
    changed_paths: Sequence[str] | None = None,
    warm_only: bool = False,
    warm_background: bool = False,
):
    """Build an ``lsp.diagnostic_provider`` passing Slice 1 kwargs when supported."""
    from ctx import lsp

    resolved_root = Path(root).resolve()
    dp = lsp.diagnostic_provider
    params, has_varkw = _callable_params(dp)
    kwargs: dict[str, Any] = {"timeout": timeout}
    if changed_paths is not None and ("changed_paths" in params or has_varkw):
        kwargs["changed_paths"] = list(changed_paths)
    if warm_only and ("warm_only" in params or has_varkw):
        kwargs["warm_only"] = True
    if warm_background and ("warm_background" in params or has_varkw):
        kwargs["warm_background"] = True
    provider = dp(resolved_root, **kwargs)

    def _safe_collect(path: Path, baseline: DiagnosticBaseline) -> DiagnosticSnapshot:
        snap = provider(path, baseline)
        if snap is None:
            return DiagnosticSnapshot(
                source="lsp", available=False, reason="lsp_cold_or_unavailable"
            )
        return snap

    return _safe_collect


def post_edit_lsp_diagnostics(
    root: Path,
    rel: str,
    *,
    baseline: DiagnosticBaseline,
    timeout: float = 1.5,
    changed_paths: Sequence[str] | None = None,
    warm_only: bool = True,
    warm_background: bool = True,
) -> DiagnosticSnapshot | None:
    """Query post-edit LSP diagnostics without cold-spawning when ``warm_only=True``."""
    if _lsp_disabled():
        return None
    from ctx import lsp

    if warm_only and not _lsp_has_slice1_or_mock():
        return None

    resolved_root = Path(root).resolve()
    dp = getattr(lsp, "diagnostic_provider", None)
    dp_params, _ = _callable_params(dp) if dp is not None else ({}, False)
    if dp is not None and (
        not warm_only
        or "warm_only" in dp_params
        or getattr(dp, "__module__", "") != "ctx.lsp"
    ):
        try:
            provider = make_lsp_diagnostic_provider(
                resolved_root,
                timeout=timeout,
                changed_paths=changed_paths,
                warm_only=warm_only,
                warm_background=warm_background,
            )
            snap = provider(resolved_root / rel, baseline)
            return snap if isinstance(snap, DiagnosticSnapshot) and snap.available else None
        except Exception:
            return None

    sr = getattr(lsp, "semantic_request", None)
    if sr is None:
        return None
    sr_params, sr_has_varkw = _callable_params(sr)
    if warm_only and "warm_only" not in sr_params and getattr(sr, "__module__", "") == "ctx.lsp":
        return None
    kwargs: dict[str, Any] = {"timeout": timeout}
    if changed_paths is not None and ("changed_paths" in sr_params or sr_has_varkw):
        kwargs["changed_paths"] = list(changed_paths)
    if warm_only and ("warm_only" in sr_params or sr_has_varkw):
        kwargs["warm_only"] = True
    if warm_background and ("warm_background" in sr_params or sr_has_varkw):
        kwargs["warm_background"] = True
    try:
        report = sr(Path(root), rel, "diagnostics", **kwargs)
    except Exception:
        return None
    snap = lsp_snapshot_from_report(report)
    return snap if snap is not None and snap.available else None


# -------------------------------------------------------- symbol signature diff
def _find_identifier_col(lines: Sequence[str], line_1based: int, name: str) -> int:
    if 1 <= line_1based <= len(lines):
        row = lines[line_1based - 1]
        m = re.search(rf"\b{re.escape(name)}\b", row)
        if m:
            return m.start() + 1
        idx = row.find(name)
        if idx >= 0:
            return idx + 1
    return 1


def _collapse_ws(text: str) -> str:
    return " ".join(text.split())


def _header_signature(lines: Sequence[str], start_1based: int, max_lines: int = 8) -> str:
    """Capture a multi-line declaration header up to its opening brace/arrow/semicolon."""
    parts: list[str] = []
    idx0 = max(0, start_1based - 1)
    for line in lines[idx0 : idx0 + max_lines]:
        stripped = line.strip()
        if not stripped:
            if parts:
                break
            continue
        parts.append(stripped)
        if any(tok in stripped for tok in ("{", "=>", ";")):
            break
    joined = _collapse_ws(" ".join(parts))
    # Drop trailing body after opening brace if present on the header line.
    if "{" in joined:
        joined = joined.split("{", 1)[0].rstrip()
    return clip_redacting(joined, 240)


def _python_all_exports(tree: ast.Module) -> set[str] | None:
    """Extract literal string exports from top-level ``__all__``, if statically defined."""
    exports: set[str] | None = None
    for node in tree.body:
        target_is_all = False
        value: ast.AST | None = None
        augment = False
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == "__all__":
                    target_is_all = True
                    value = node.value
                    break
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == "__all__":
                target_is_all = True
                value = node.value
        elif isinstance(node, ast.AugAssign) and isinstance(node.op, ast.Add):
            if isinstance(node.target, ast.Name) and node.target.id == "__all__":
                target_is_all = True
                value = node.value
                augment = True
        if not target_is_all or value is None:
            continue
        if isinstance(value, (ast.List, ast.Tuple, ast.Set)) and all(
            isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            for elt in value.elts
        ):
            names = {str(elt.value) for elt in value.elts}  # type: ignore[attr-defined]
            if augment and exports is not None:
                exports |= names
            else:
                exports = names
        else:
            return None
    return exports


def _python_fn_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
    args_str = ast.unparse(node.args)
    ret_str = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    decs: list[str] = []
    for dec in node.decorator_list:
        dname = ast.unparse(dec)
        leaf = dname.split(".")[-1]
        if leaf in _PYTHON_SIG_DECORATORS:
            decs.append(f"@{leaf}")
    dec_prefix = (" ".join(decs) + " ") if decs else ""
    return clip_redacting(_collapse_ws(f"{dec_prefix}{prefix}{node.name}({args_str}){ret_str}"), 240)


def _python_class_signature(node: ast.ClassDef) -> str:
    bases = [ast.unparse(b) for b in node.bases]
    kws = [f"{kw.arg}={ast.unparse(kw.value)}" if kw.arg else f"**{ast.unparse(kw.value)}" for kw in node.keywords]
    inside = ", ".join(bases + kws)
    sig = f"class {node.name}({inside})" if inside else f"class {node.name}"
    return clip_redacting(_collapse_ws(sig), 240)


def _extract_python_symbols(source: str) -> list[dict[str, Any]]:
    tree = ast.parse(source)
    lines = source.splitlines()
    explicit_all = _python_all_exports(tree)
    symbols: list[dict[str, Any]] = []
    seen_top: set[str] = set()

    def _is_public_top(name: str) -> bool:
        if explicit_all is not None:
            return name in explicit_all
        return not name.startswith("_")

    def _visit(body: Sequence[ast.stmt], scope: str | None, scope_public: bool) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                kind = "method" if scope else "function"
                sym_id = f"{scope}.{node.name}" if scope else node.name
                if scope is None:
                    seen_top.add(node.name)
                    is_pub = _is_public_top(node.name)
                else:
                    is_pub = scope_public and (
                        not node.name.startswith("_")
                        or node.name in _PYTHON_PUBLIC_DUNDERS
                    )
                line = int(node.lineno)
                symbols.append(
                    {
                        "id": sym_id,
                        "name": node.name,
                        "kind": kind,
                        "scope": scope,
                        "signature": _python_fn_signature(node),
                        "line": line,
                        "col": _find_identifier_col(lines, line, node.name),
                        "public": is_pub,
                    }
                )
            elif isinstance(node, ast.ClassDef):
                sym_id = f"{scope}.{node.name}" if scope else node.name
                if scope is None:
                    seen_top.add(node.name)
                    is_pub = _is_public_top(node.name)
                else:
                    is_pub = scope_public and not node.name.startswith("_")
                line = int(node.lineno)
                symbols.append(
                    {
                        "id": sym_id,
                        "name": node.name,
                        "kind": "class",
                        "scope": scope,
                        "signature": _python_class_signature(node),
                        "line": line,
                        "col": _find_identifier_col(lines, line, node.name),
                        "public": is_pub,
                    }
                )
                _visit(node.body, sym_id, is_pub)
            elif isinstance(node, ast.Try):
                _visit(node.body, scope, scope_public)
                for handler in node.handlers:
                    _visit(handler.body, scope, scope_public)
                _visit(node.orelse, scope, scope_public)
                _visit(node.finalbody, scope, scope_public)
            elif isinstance(node, (ast.If, ast.With, ast.AsyncWith)):
                _visit(node.body, scope, scope_public)
                if isinstance(node, ast.If):
                    _visit(node.orelse, scope, scope_public)

    _visit(tree.body, None, True)
    if explicit_all is not None:
        for exported in sorted(explicit_all - seen_top):
            symbols.append(
                {
                    "id": exported,
                    "name": exported,
                    "kind": "export",
                    "scope": None,
                    "signature": f"export {exported}",
                    "line": 1,
                    "col": 1,
                    "public": True,
                }
            )
    symbols.sort(key=lambda s: (s["id"], s["kind"], s["line"]))
    return symbols


def _is_non_python_public(
    language: str,
    name: str,
    sig: str,
    scope: str | None,
    public_scopes: set[str],
) -> bool:
    stripped = sig.strip()
    if language in ("typescript", "javascript"):
        if scope is not None:
            if scope not in public_scopes:
                return False
            if stripped.startswith(("private ", "protected ", "#")) or name.startswith("_"):
                return False
            return True
        return bool(re.match(r"^export\b", stripped))
    if language == "go":
        if scope is not None:
            return scope in public_scopes and bool(name) and name[0].isupper()
        return bool(name) and name[0].isupper()
    if language == "rust":
        if scope is not None:
            return bool(re.match(r"^pub(?:\s|\()", stripped))
        return bool(re.match(r"^pub(?:\s|\()", stripped))
    if language in ("java", "kotlin", "c#", "scala", "swift", "php"):
        if re.match(r"^(?:private|protected|internal)\b", stripped):
            return False
        if scope is not None and scope not in public_scopes:
            return False
        return "public " in f"{stripped} " or not name.startswith("_")
    if language in ("c", "c++"):
        return not stripped.startswith("static ") and not name.startswith("_")
    return not name.startswith("_")


def extract_public_symbols(source: str, rel: str) -> list[dict[str, Any]]:
    """Extract deterministic symbol signatures and public/export flags.

    Works with zero third-party dependencies under ``CTX_CODE_ENGINE=ast``
    (stdlib ``ast`` for Python and ``ctx.skeleton`` regex fallback for other
    languages).
    """
    from ctx import skeleton

    language = skeleton.language_for(rel)
    if language is None:
        return []

    if language == "python":
        try:
            return _extract_python_symbols(source)
        except SyntaxError:
            return []

    lines = source.splitlines()
    code_engine = os.environ.get("CTX_CODE_ENGINE", "").strip().lower()
    raw_syms: list[dict[str, Any]]
    if code_engine == "ast":
        try:
            raw_syms, _ = skeleton._regex_extract(source, language)
        except Exception:
            raw_syms = []
    else:
        try:
            raw_syms, _, _ = skeleton._extract(source, language, rel)
        except Exception:
            raw_syms = []

    public_scopes: set[str] = set()
    prepared: list[tuple[dict[str, Any], str, int]] = []
    for sym in raw_syms:
        name = str(sym.get("name") or "")
        if not name:
            continue
        rng = sym.get("range") or [1, 1]
        line = _pos_one(int(rng[0]))
        header_sig = _header_signature(lines, line) or _collapse_ws(
            str(sym.get("signature") or name)
        )
        prepared.append((sym, header_sig, line))
        if sym.get("scope") is None and _is_non_python_public(
            language, name, header_sig, None, public_scopes
        ):
            public_scopes.add(name)

    out: list[dict[str, Any]] = []
    for sym, header_sig, line in prepared:
        name = str(sym["name"])
        kind = str(sym.get("kind") or "symbol")
        scope = sym.get("scope")
        sym_id = f"{scope}.{name}" if scope else name
        is_pub = _is_non_python_public(language, name, header_sig, scope, public_scopes)
        out.append(
            {
                "id": sym_id,
                "name": name,
                "kind": kind,
                "scope": scope,
                "signature": header_sig,
                "line": line,
                "col": _find_identifier_col(lines, line, name),
                "public": is_pub,
            }
        )
    out.sort(key=lambda s: (s["id"], s["kind"], s["line"]))
    return out


def diff_public_signatures(
    before_syms: Sequence[Mapping[str, Any]],
    after_syms: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Detect public symbol signature changes or removed exports between versions.

    Edits limited to bodies, comments, private helpers, or purely additive new
    symbols return ``[]`` so 1-hop caller impact checks are never wasted on
    non-breaking edits.
    """
    before_pub = {str(s["id"]): s for s in before_syms if s.get("public")}
    after_pub = {str(s["id"]): s for s in after_syms if s.get("public")}
    after_all = {str(s["id"]): s for s in after_syms}

    changes: list[dict[str, Any]] = []
    for sym_id in sorted(before_pub):
        b = before_pub[sym_id]
        a = after_pub.get(sym_id)
        if a is None:
            demoted = after_all.get(sym_id)
            after_pos = (
                [int(demoted["line"]), int(demoted["col"])]
                if demoted is not None and demoted.get("line") and demoted.get("col")
                else None
            )
            changes.append(
                {
                    "id": sym_id,
                    "kind": str(b.get("kind", "symbol")),
                    "change": "removed",
                    "beforeSignature": str(b.get("signature", "")),
                    "afterSignature": None,
                    "beforePos": [int(b.get("line", 1)), int(b.get("col", 1))],
                    "afterPos": after_pos,
                }
            )
        elif (
            str(b.get("signature", "")) != str(a.get("signature", ""))
            or str(b.get("kind", "")) != str(a.get("kind", ""))
        ):
            changes.append(
                {
                    "id": sym_id,
                    "kind": str(a.get("kind", "symbol")),
                    "change": "signature_changed",
                    "beforeSignature": str(b.get("signature", "")),
                    "afterSignature": str(a.get("signature", "")),
                    "beforePos": [int(b.get("line", 1)), int(b.get("col", 1))],
                    "afterPos": [int(a.get("line", 1)), int(a.get("col", 1))],
                }
            )
    return changes


# --------------------------------------------------------- 1-hop caller impact
def collect_pre_edit_lsp_callers(
    ws: Any,
    rel: str,
    positions: Sequence[Sequence[int]],
    *,
    exclude_paths: Sequence[str] | None = None,
    timeout: float = 0.35,
    max_files: int = MAX_CALLER_FILES,
) -> list[dict[str, Any]]:
    """Query warm-only LSP references BEFORE a symbol is removed or renamed.

    Never cold-spawns an LSP server. Returns bounded, workspace-confined
    ``[{"path": ..., "sites": [...]}]`` entries sorted deterministically.
    """
    if not positions or _lsp_disabled() or timeout <= 0:
        return []
    from ctx import lsp
    import time

    sr = getattr(lsp, "semantic_request", None)
    if sr is None or not _lsp_has_slice1_or_mock():
        return []

    excluded = {rel}
    if exclude_paths:
        excluded.update(str(p) for p in exclude_paths)

    sr_params, sr_has_varkw = _callable_params(sr)
    deadline = time.monotonic() + float(timeout)
    by_path: dict[str, set[int]] = {}
    seen_pos: set[tuple[int, int]] = set()
    for pos in positions:
        if not isinstance(pos, (list, tuple)) or len(pos) < 2:
            continue
        ln, col = _pos_one(int(pos[0])), _pos_one(int(pos[1]))
        if (ln, col) in seen_pos:
            continue
        seen_pos.add((ln, col))
        if len(seen_pos) > MAX_CALLER_POSITIONS:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0.02:
            break
        kwargs: dict[str, Any] = {
            "line": ln,
            "col": col,
            "timeout": min(remaining, 0.25),
        }
        if "warm_only" in sr_params or sr_has_varkw:
            kwargs["warm_only"] = True
        try:
            report = sr(Path(ws.root), rel, "references", **kwargs)
        except Exception:
            continue
        if not isinstance(report, dict):
            continue
        sites = report.get("answer")
        if not isinstance(sites, list):
            continue
        for row in sites:
            if not isinstance(row, (list, tuple)) or len(row) < 2:
                continue
            cand_rel = safe_workspace_rel(ws.root, str(row[0]), ws=ws)
            if cand_rel is None or cand_rel in excluded:
                continue
            if cand_rel not in by_path:
                if len(by_path) >= max_files:
                    continue
                by_path[cand_rel] = set()
            if isinstance(row[1], int) and not isinstance(row[1], bool) and row[1] > 0:
                by_path[cand_rel].add(int(row[1]))

    return [
        {"path": p, "sites": sorted(lines)[:8]}
        for p, lines in sorted(by_path.items())[:max_files]
    ]


def _root_gitignore_matcher(root: Path):
    """Best-effort matcher for root ``.gitignore`` rules without spawning git."""
    gi = root / ".gitignore"
    if not gi.is_file() or gi.is_symlink():
        return None
    try:
        if gi.stat().st_size > 256 * 1024:
            return None
        lines = [
            ln.strip()
            for ln in gi.read_text(encoding="utf-8", errors="replace").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
    except OSError:
        return None
    if not lines:
        return None
    try:
        import pathspec

        try:
            spec = pathspec.PathSpec.from_lines("gitignore", lines)
        except KeyError:
            spec = pathspec.PathSpec.from_lines("gitwildmatch", lines)
        return lambda rel: spec.match_file(rel) or spec.match_file(rel + "/")
    except Exception:
        from ctx import pathglob

        pats = [p for p in lines if not p.startswith("!")]
        return lambda rel: any(
            pathglob.matches(rel, p)
            or (p.endswith("/") and pathglob.matches(rel, p.rstrip("/")))
            or (p.endswith("/**") and pathglob.matches(rel, p.removesuffix("/**")))
            for p in pats
        )


def find_removed_symbol_callers(
    ws: Any,
    rel: str,
    symbol_names: Sequence[str],
    *,
    exclude_paths: Sequence[str] | None = None,
    max_files: int = MAX_CALLER_FILES,
    max_elapsed_s: float = DEFAULT_CALLER_SCAN_TIMEOUT_S,
) -> list[dict[str, Any]]:
    """Bounded same-language workspace scan for files referencing removed/renamed symbols.

    Respects workspace confinement, ignore policy (pruning ``.ctxignore`` and
    ``.gitignore`` directories before descending), secret-path rules, refuses
    symlinks, and enforces hard directory, entry, file, and elapsed-time limits
    so large trees never stall edit hooks. Candidate files are validated by the
    language server inside ``caller_diagnostics`` so textual hits without real
    semantic errors emit zero diagnostics.
    """
    import time
    from ctx.skeleton import language_for

    valid_names = sorted(
        {
            n.strip()
            for n in symbol_names
            if isinstance(n, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", n.strip())
        }
    )
    if not valid_names or max_files <= 0 or max_elapsed_s <= 0:
        return []

    lang = language_for(rel)
    if lang and lang in _LANG_EXTENSIONS:
        exts = _LANG_EXTENSIONS[lang]
    else:
        suffix = Path(rel).suffix.lower()
        exts = frozenset({suffix}) if suffix else frozenset()
    if not exts:
        return []

    pattern = re.compile(r"\b(?:" + "|".join(re.escape(n) for n in valid_names) + r")\b")
    excluded = {rel}
    if exclude_paths:
        excluded.update(str(p) for p in exclude_paths)

    root = Path(ws.root).resolve()
    respect_gi = getattr(getattr(getattr(ws, "config", None), "workspace", None), "respect_gitignore", True)
    gi_match = _root_gitignore_matcher(root) if respect_gi else None
    deadline = time.monotonic() + float(max_elapsed_s)
    found: list[dict[str, Any]] = []
    dirs_visited = 0
    entries_visited = 0
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        if dirs_visited >= MAX_CALLER_WALK_DIRS or time.monotonic() >= deadline:
            return found
        dirs_visited += 1
        cur_dir = Path(dirpath)
        try:
            dir_rel = "" if cur_dir == root else cur_dir.relative_to(root).as_posix()
        except ValueError:
            dirnames[:] = []
            continue
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in _SKIP_SCAN_DIRS or d.startswith("."):
                continue
            if (cur_dir / d).is_symlink():
                continue
            sub_rel = f"{dir_rel}/{d}" if dir_rel else d
            if (
                is_secret_or_internal_rel(sub_rel)
                or ws.is_ignored(sub_rel)
                or (gi_match is not None and gi_match(sub_rel))
            ):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            entries_visited += 1
            if (
                entries_visited > MAX_CALLER_WALK_ENTRIES
                or scanned >= MAX_CALLER_SCAN_FILES
                or len(found) >= max_files
            ):
                return found
            if (entries_visited & 63) == 0 and time.monotonic() >= deadline:
                return found
            if Path(fname).suffix.lower() not in exts:
                continue
            full = cur_dir / fname
            if full.is_symlink():
                continue
            cand_rel = f"{dir_rel}/{fname}" if dir_rel else fname
            if cand_rel in excluded:
                continue
            if gi_match is not None and gi_match(cand_rel):
                continue
            safe_rel = safe_workspace_rel(root, cand_rel, ws=ws)
            if safe_rel is None or safe_rel in excluded:
                continue
            try:
                st = full.stat()
            except OSError:
                continue
            if st.st_size <= 0 or st.st_size > MAX_CALLER_SCAN_FILE_BYTES:
                continue
            scanned += 1
            try:
                data = full.read_bytes()
            except OSError:
                continue
            if data.find(b"\x00", 0, 8192) != -1:
                continue
            try:
                source_text = data.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if not pattern.search(source_text):
                continue
            sites: list[int] = []
            for idx, ln in enumerate(source_text.splitlines(), 1):
                if pattern.search(ln):
                    sites.append(idx)
                    if len(sites) >= 8:
                        break
            if sites:
                found.append({"path": safe_rel, "sites": sites})
    return found


def merge_removed_symbol_callers(
    ws: Any,
    rel: str,
    removed_changes: Sequence[Mapping[str, Any]],
    *,
    captured_callers: Sequence[Mapping[str, Any]] | None = None,
    exclude_paths: Sequence[str] | None = None,
    max_files: int = MAX_CALLER_FILES,
    scan_timeout_s: float = DEFAULT_CALLER_SCAN_TIMEOUT_S,
) -> list[dict[str, Any]]:
    """Preserve captured semantic callers first, filling remaining slots with bounded fallback."""
    if not removed_changes or max_files <= 0 or _lsp_disabled():
        return []

    excluded = {rel}
    if exclude_paths:
        excluded.update(str(p) for p in exclude_paths)

    captured_map: dict[str, set[int]] = {}
    if captured_callers:
        for entry in captured_callers:
            if not isinstance(entry, Mapping):
                continue
            raw_p = entry.get("path")
            if not isinstance(raw_p, str) or not raw_p:
                continue
            safe_p = safe_workspace_rel(ws.root, raw_p, ws=ws)
            if safe_p is None or safe_p in excluded:
                continue
            captured_map.setdefault(safe_p, set()).update(
                int(s)
                for s in (entry.get("sites") or ())
                if isinstance(s, int) and not isinstance(s, bool) and s > 0
            )

    primary = [
        {"path": p, "sites": sorted(sites)[:8]}
        for p, sites in sorted(captured_map.items())[:max_files]
    ]
    remaining_slots = max_files - len(primary)
    if remaining_slots <= 0 or scan_timeout_s <= 0:
        return primary

    removed_names = [
        str(ch["id"]).rsplit(".", 1)[-1]
        for ch in removed_changes
        if ch.get("id")
    ]
    if not removed_names:
        return primary

    discovered = find_removed_symbol_callers(
        ws,
        rel,
        removed_names,
        exclude_paths=sorted(excluded | set(captured_map.keys())),
        max_files=remaining_slots,
        max_elapsed_s=scan_timeout_s,
    )
    return primary + discovered[:remaining_slots]


def check_caller_impact(
    ws: Any,
    rel: str,
    positions: Sequence[Sequence[int]],
    *,
    extra_callers: Sequence[Mapping[str, Any] | str] | None = None,
    changed_paths: Sequence[str] | None = None,
    warm_only: bool = True,
    timeout: float = 1.5,
    max_files: int = MAX_CALLER_FILES,
) -> tuple[dict[str, Any], ...]:
    """Query 1-hop callers for newly introduced/reported errors on changed exports."""
    if _lsp_disabled():
        return ()
    from ctx import lsp

    sr = getattr(lsp, "semantic_request", None)
    if sr is None:
        return ()
    if not _lsp_has_slice1_or_mock():
        return ()

    clean_positions: list[list[int]] = []
    seen_pos: set[tuple[int, int]] = set()
    for pos in positions:
        if isinstance(pos, (list, tuple)) and len(pos) >= 2:
            ln, col = _pos_one(int(pos[0])), _pos_one(int(pos[1]))
            if (ln, col) not in seen_pos:
                seen_pos.add((ln, col))
                clean_positions.append([ln, col])
            if len(clean_positions) >= MAX_CALLER_POSITIONS:
                break

    excluded = {rel}
    if changed_paths:
        excluded.update(str(p) for p in changed_paths)

    clean_extras: list[dict[str, Any]] = []
    seen_extra: set[str] = set()
    if extra_callers:
        for item in extra_callers:
            if isinstance(item, str):
                raw_p = item
                raw_sites: Sequence[Any] = ()
            elif isinstance(item, Mapping) and isinstance(item.get("path"), str):
                raw_p = item["path"]
                raw_sites = item.get("sites") or ()
            else:
                continue
            safe_p = safe_workspace_rel(ws.root, raw_p, ws=ws)
            if safe_p is None or safe_p in excluded or safe_p in seen_extra:
                continue
            seen_extra.add(safe_p)
            sites = sorted(
                {int(s) for s in raw_sites if isinstance(s, int) and not isinstance(s, bool) and s > 0}
            )[:8]
            clean_extras.append({"path": safe_p, "sites": sites})
            if len(clean_extras) >= max_files:
                break

    if not clean_positions and not clean_extras:
        return ()

    sr_params, sr_has_varkw = _callable_params(sr)
    kwargs: dict[str, Any] = {"timeout": timeout}
    if "positions" in sr_params or sr_has_varkw:
        kwargs["positions"] = clean_positions
    if clean_extras and ("extra_callers" in sr_params or sr_has_varkw):
        kwargs["extra_callers"] = clean_extras
    if "max_files" in sr_params or sr_has_varkw:
        kwargs["max_files"] = int(max_files)
    if changed_paths is not None and ("changed_paths" in sr_params or sr_has_varkw):
        kwargs["changed_paths"] = list(changed_paths)
    if warm_only and ("warm_only" in sr_params or sr_has_varkw):
        kwargs["warm_only"] = True

    try:
        report = sr(Path(ws.root), rel, "caller_diagnostics", **kwargs)
    except Exception:
        return ()
    if not isinstance(report, dict):
        return ()
    answer = report.get("answer")
    if not isinstance(answer, dict) or not isinstance(answer.get("callers"), list):
        return ()

    impacts: list[dict[str, Any]] = []
    for entry in answer["callers"]:
        if not isinstance(entry, dict):
            continue
        raw_path = entry.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            continue
        caller_rel = safe_workspace_rel(ws.root, raw_path, ws=ws)
        if caller_rel is None or caller_rel in excluded:
            continue
        after_raw = entry.get("after")
        if not isinstance(after_raw, dict):
            continue
        if after_raw.get("available") is False or after_raw.get("fresh") is False:
            continue
        after_diags = _diagnostics_from_lsp_items(after_raw.get("items", []))

        before_raw = entry.get("before")
        before_avail = (
            isinstance(before_raw, dict)
            and before_raw.get("fresh", True) is not False
            and before_raw.get("cached", True) is not False
        )
        before_diags = (
            _diagnostics_from_lsp_items(before_raw.get("items", []))
            if before_avail
            else ()
        )
        baseline = DiagnosticBaseline(
            path=caller_rel,
            document_digest=before_raw.get("digest") if isinstance(before_raw, dict) else None,
            diagnostics=before_diags,
            baseline_available=before_avail,
        )
        delta = compute_diagnostic_delta(
            after_diags,
            baseline,
            path=caller_rel,
            baseline_available=before_avail,
        )
        issues = delta.introduced if delta.baseline_available else delta.reported
        if not issues:
            continue
        raw_sites = entry.get("sites") or []
        sites = sorted({int(s) for s in raw_sites if isinstance(s, int) and s > 0})
        row: dict[str, Any] = {
            "path": caller_rel,
            "sites": sites[:8],
            "baselineAvailable": delta.baseline_available,
            "introducedCount": len(delta.introduced),
            "diagnostics": [_diagnostic_doc(d) for d in issues[:MAX_DIAGNOSTICS_PER_CALLER]],
        }
        if not delta.baseline_available:
            row["reportedCount"] = len(delta.reported)
        if len(issues) > MAX_DIAGNOSTICS_PER_CALLER:
            row["omittedDiagnostics"] = len(issues) - MAX_DIAGNOSTICS_PER_CALLER
        impacts.append(row)

    impacts.sort(key=lambda r: (r["path"], r["sites"][0] if r["sites"] else 0))
    return tuple(impacts[:max_files])


# ----------------------------------------------------------- diff & delta merge
def compute_diff_and_summary(
    before_text: str,
    after_text: str,
    rel: str,
    *,
    context: int = 2,
) -> tuple[str, dict[str, int]]:
    """Compute a deterministic unified diff and compact line/hunk summary."""
    before_lines = before_text.splitlines()
    after_lines = after_text.splitlines()
    diff_lines = list(
        difflib.unified_diff(
            before_lines,
            after_lines,
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
            n=context,
            lineterm="",
        )
    )
    added = 0
    removed = 0
    hunks = 0
    for line in diff_lines:
        if line.startswith("@@ "):
            hunks += 1
        elif line.startswith("+") and not line.startswith("+++ "):
            added += 1
        elif line.startswith("-") and not line.startswith("--- "):
            removed += 1
    return "\n".join(diff_lines), {
        "linesAdded": added,
        "linesRemoved": removed,
        "hunks": hunks,
    }


def merge_diagnostic_deltas(
    builtin_delta: DiagnosticDelta | None,
    lsp_delta: DiagnosticDelta | None,
) -> DiagnosticDelta:
    """Combine builtin syntax and LSP diagnostic deltas without duplicating issues."""
    if lsp_delta is None or lsp_delta.freshness == "unavailable":
        if builtin_delta is not None:
            return builtin_delta
        path = lsp_delta.path if lsp_delta is not None else ""
        return DiagnosticDelta(
            path=path,
            baseline_available=False,
            freshness="unavailable",
        )
    if builtin_delta is None or builtin_delta.freshness == "unavailable":
        return lsp_delta

    # Any error line already accounted for by LSP (introduced, pre-existing,
    # or unbaselined reported) must not be duplicated or promoted.
    lsp_error_lines = {
        d.line
        for d in (
            *lsp_delta.introduced,
            *lsp_delta.pre_existing,
            *lsp_delta.reported,
        )
        if str(d.severity).lower() == "error"
    }
    lsp_resolved_lines = {
        d.line
        for d in lsp_delta.resolved
        if str(d.severity).lower() == "error"
    }

    if builtin_delta.baseline_available:
        extra_introduced = tuple(
            d
            for d in builtin_delta.introduced
            if str(d.severity).lower() == "error" and d.line not in lsp_error_lines
        )
        extra_resolved = tuple(
            d
            for d in builtin_delta.resolved
            if str(d.severity).lower() == "error" and d.line not in lsp_resolved_lines
        )
        extra_reported: tuple[Diagnostic, ...] = ()
    else:
        # Never promote no-baseline builtin errors into `introduced`.
        extra_introduced = ()
        extra_resolved = ()
        extra_reported = tuple(
            d
            for d in builtin_delta.reported
            if str(d.severity).lower() == "error" and d.line not in lsp_error_lines
        )

    if lsp_delta.baseline_available:
        if not extra_introduced and not extra_resolved and not extra_reported:
            return lsp_delta
        return DiagnosticDelta(
            path=lsp_delta.path,
            baseline_available=True,
            introduced=lsp_delta.introduced + extra_introduced,
            resolved=lsp_delta.resolved + extra_resolved,
            pre_existing=lsp_delta.pre_existing,
            reported=lsp_delta.reported + extra_reported,
            source=lsp_delta.source,
            freshness=lsp_delta.freshness,
        )

    if (
        not lsp_delta.reported
        and not lsp_delta.introduced
        and not lsp_delta.resolved
        and builtin_delta.baseline_available
        and (builtin_delta.introduced or builtin_delta.resolved)
    ):
        return builtin_delta
    if not extra_introduced and not extra_resolved and not extra_reported:
        return lsp_delta
    return DiagnosticDelta(
        path=lsp_delta.path,
        baseline_available=False,
        introduced=lsp_delta.introduced + extra_introduced,
        resolved=lsp_delta.resolved + extra_resolved,
        pre_existing=lsp_delta.pre_existing,
        reported=lsp_delta.reported + extra_reported,
        source=lsp_delta.source,
        freshness=lsp_delta.freshness,
    )


def format_caller_impact(
    caller_impact: Sequence[Mapping[str, Any]],
    *,
    max_bytes: int | None = None,
) -> str:
    """Format compact, deterministic 1-hop caller impact lines."""
    if not caller_impact:
        return ""
    if max_bytes is not None and max_bytes <= 0:
        return ""

    def _render(file_cap: int, diag_cap: int) -> str:
        shown_files = list(caller_impact[:file_cap])
        lines = [f"caller impact ({len(caller_impact)} file(s)):"]
        for entry in shown_files:
            sites = entry.get("sites") or []
            site_note = (
                " (sites " + ",".join(f"L{s}" for s in sites[:4]) + ")"
                if sites
                else ""
            )
            diags = entry.get("diagnostics") or []
            if entry.get("baselineAvailable", True):
                count_note = f"+{entry.get('introducedCount', len(diags))} introduced"
                prefix = "+"
            else:
                count_note = (
                    f"[no baseline] {entry.get('reportedCount', len(diags))} current error(s)"
                )
                prefix = "!"
            lines.append(f"  {entry['path']}{site_note}: {count_note}")
            for d in diags[:diag_cap]:
                parts = [f"    {prefix} {d.get('severity', 'error')}"]
                if d.get("line") is not None:
                    loc = f"L{d['line']}"
                    if d.get("column") is not None:
                        loc += f":{d['column']}"
                    parts.append(loc)
                if d.get("code") is not None:
                    parts.append(f"[{d['code']}]")
                parts.append(one_line(str(d.get("message", ""))))
                lines.append(" ".join(parts))
            omitted_here = int(entry.get("omittedDiagnostics", 0)) + max(
                0, len(diags) - diag_cap
            )
            if omitted_here > 0:
                lines.append(f"    ... +{omitted_here} more caller diagnostics omitted")
        if len(caller_impact) > len(shown_files):
            lines.append(
                f"  ... +{len(caller_impact) - len(shown_files)} more impacted caller file(s) omitted"
            )
        return "\n".join(lines)

    file_cap = len(caller_impact)
    diag_cap = MAX_DIAGNOSTICS_PER_CALLER
    rendered = _render(file_cap, diag_cap)
    if max_bytes is None or len(rendered.encode("utf-8")) <= max_bytes:
        return rendered
    while diag_cap > 1 and len(rendered.encode("utf-8")) > max_bytes:
        diag_cap -= 1
        rendered = _render(file_cap, diag_cap)
    while file_cap > 1 and len(rendered.encode("utf-8")) > max_bytes:
        file_cap -= 1
        rendered = _render(file_cap, diag_cap)
    if len(rendered.encode("utf-8")) <= max_bytes:
        return rendered
    rendered = _render(0, 0)
    if len(rendered.encode("utf-8")) <= max_bytes:
        return rendered
    clipped = clip_redacting(rendered, max(0, max_bytes - 3), _default_redaction())
    while len(clipped.encode("utf-8")) > max_bytes and len(clipped) > 1:
        clipped = clipped[:-1]
    return clipped if len(clipped.encode("utf-8")) <= max_bytes else ""


def format_additional_context(
    rel: str,
    diagnostic_delta: DiagnosticDelta,
    caller_impact: Sequence[Mapping[str, Any]],
    *,
    redaction: Any = None,
    max_bytes: int = DEFAULT_MAX_CONTEXT_BYTES,
) -> str | None:
    """Build deterministic, budgeted ``additionalContext`` or ``None`` if clean.

    Returns ``None`` whenever there are no introduced/resolved/reported
    diagnostics and no impacted callers — ensuring clean edits cost 0 bytes.
    """
    if max_bytes <= 0:
        return None
    diag_text = format_diagnostic_delta(diagnostic_delta)
    caller_text = format_caller_impact(caller_impact)
    if not diag_text and not caller_text:
        return None

    header = f"[ctx edit-delta repo:{rel}]"
    header_bytes = len(header.encode("utf-8")) + 1
    body_budget = max(0, max_bytes - header_bytes)

    if diag_text and caller_text:
        diag_budget = int(body_budget * 0.6)
        caller_budget = max(0, body_budget - diag_budget - 1)
        diag_text = format_diagnostic_delta(diagnostic_delta, max_bytes=diag_budget)
        caller_text = format_caller_impact(caller_impact, max_bytes=caller_budget)
        parts = [header, diag_text, caller_text]
    elif diag_text:
        diag_text = format_diagnostic_delta(diagnostic_delta, max_bytes=body_budget)
        parts = [header, diag_text]
    else:
        caller_text = format_caller_impact(caller_impact, max_bytes=body_budget)
        parts = [header, caller_text]

    combined = "\n".join(p for p in parts if p)
    effective_redaction = _default_redaction() if redaction is None else redaction
    sanitized, _ = sanitize_for_model(combined, effective_redaction)
    if len(sanitized.encode("utf-8")) <= max_bytes:
        return sanitized
    # Strictly enforce max_bytes deterministically even if redaction expanded markers.
    trimmed = sanitized
    while len(trimmed.encode("utf-8")) > max_bytes and len(trimmed) > 1:
        trimmed = trimmed[:-1]
    return trimmed if len(trimmed.encode("utf-8")) <= max_bytes else ""


# ----------------------------------------------------------- main public API
def capture_pre_edit(
    workspace_root: Path | str,
    path: Path | str,
    *,
    session_id: str = "default",
    store: Any = None,
    ws: Any = None,
    lsp_timeout: float = 0.25,
    persist: bool = True,
    old_text: str | None = None,
    new_text: str | None = None,
) -> PreEditBaseline | None:
    """Capture bounded pre-edit baseline facts for ``path``.

    Refuses paths outside the workspace, escaping symlinks, ignored paths, and
    secret-bearing paths by returning ``None`` without reading or caching them.
    Never cold-spawns an LSP server.
    """
    from ctx.workspace import resolve_workspace

    workspace = ws if ws is not None else resolve_workspace(str(workspace_root))
    rel = safe_workspace_rel(workspace.root, path, ws=workspace)
    if rel is None:
        return None

    target = workspace.root / rel
    exists = target.is_file()
    sha256_hex: str | None = None
    size_bytes = 0
    truncated = False
    snapshot_blob: str | None = None
    snapshot_file: str | None = None
    symbols: list[dict[str, Any]] = []
    builtin_snap: DiagnosticSnapshot | None = None

    if exists:
        try:
            size_bytes = target.stat().st_size
        except OSError:
            return None
        if size_bytes > MAX_SNAPSHOT_BYTES:
            truncated = True
            try:
                digest = hashlib.sha256()
                with target.open("rb") as handle:
                    while chunk := handle.read(128 * 1024):
                        digest.update(chunk)
                sha256_hex = digest.hexdigest()
            except OSError:
                return None
        else:
            try:
                raw = target.read_bytes()
            except OSError:
                return None
            size_bytes = len(raw)
            sha256_hex = hashlib.sha256(raw).hexdigest()
            if raw.find(b"\x00", 0, 8192) == -1:
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    text = None
                if text is not None:
                    symbols = extract_public_symbols(text, rel)
                    builtin_snap = builtin_syntax_snapshot_from_bytes(rel, raw)
            if store is not None:
                try:
                    snapshot_blob = "blob:" + store.put_blob(raw)
                except Exception:
                    snapshot_blob = None
            if persist and snapshot_blob is None:
                try:
                    blobs_dir = _baseline_blobs_dir(workspace.root)
                    fname = f"{sha256_hex}.bin"
                    dest = blobs_dir / fname
                    if not dest.is_file():
                        _atomic_write_bytes(dest, raw, prefix=".snap-")
                    snapshot_file = fname
                except OSError:
                    snapshot_file = None

    lsp_snap = (
        warm_cached_lsp_diagnostics(
            workspace.root,
            rel,
            timeout=lsp_timeout,
            expected_digest=sha256_hex,
        )
        if exists
        else None
    )

    symbol_callers: dict[str, list[dict[str, Any]]] | None = None
    if (
        exists
        and symbols
        and lsp_snap is not None
        and lsp_timeout > 0
        and new_text is not None
    ):
        disappearing: list[dict[str, Any]] = []
        for sym in symbols:
            if not sym.get("public"):
                continue
            sym_name = str(sym.get("name") or "")
            if not sym_name or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", sym_name):
                continue
            pat = re.compile(r"\b" + re.escape(sym_name) + r"\b")
            if old_text is not None:
                if pat.search(old_text) and not pat.search(new_text):
                    disappearing.append(sym)
            elif not pat.search(new_text):
                disappearing.append(sym)
            if len(disappearing) >= MAX_CALLER_POSITIONS:
                break
        if disappearing:
            import time

            captured: dict[str, list[dict[str, Any]]] = {}
            deadline = time.monotonic() + min(0.25, float(lsp_timeout))
            for sym in disappearing:
                rem = deadline - time.monotonic()
                if rem <= 0.02:
                    break
                pos = [int(sym.get("line", 1)), int(sym.get("col", 1))]
                callers = collect_pre_edit_lsp_callers(
                    workspace,
                    rel,
                    [pos],
                    timeout=rem,
                    max_files=MAX_CALLER_FILES,
                )
                if callers:
                    captured[str(sym["id"])] = callers
            if captured:
                symbol_callers = captured

    baseline = PreEditBaseline(
        path=rel,
        exists=exists,
        sha256=sha256_hex,
        size_bytes=size_bytes,
        truncated=truncated,
        snapshot_blob=snapshot_blob,
        snapshot_file=snapshot_file,
        symbols=tuple(symbols),
        builtin_snapshot=builtin_snap,
        lsp_snapshot=lsp_snap,
        symbol_callers=symbol_callers,
    )

    if persist:
        idx_path = _baseline_index_path(workspace.root, session_id)
        state = _load_baseline_index(idx_path)
        seq = int(state.get("seq", 0)) + 1
        state["seq"] = seq
        entry_doc: dict[str, Any] = {
            "path": rel,
            "exists": exists,
            "sha256": sha256_hex,
            "sizeBytes": size_bytes,
            "truncated": truncated,
            "snapshotBlob": snapshot_blob,
            "snapshotFile": snapshot_file,
            "symbols": symbols,
            "builtinDiagnostics": _snapshot_to_json(builtin_snap),
            "lspDiagnostics": _snapshot_to_json(lsp_snap),
            "seq": seq,
        }
        if symbol_callers:
            entry_doc["symbolCallers"] = symbol_callers
        state["entries"][rel] = entry_doc
        _save_baseline_index(workspace.root, idx_path, state)

    return baseline


def _pop_persisted_baseline(
    workspace_root: Path,
    rel: str,
    session_id: str,
) -> PreEditBaseline | None:
    idx_path = _baseline_index_path(workspace_root, session_id)
    state = _load_baseline_index(idx_path)
    entry = state["entries"].pop(rel, None)
    if not isinstance(entry, dict):
        return None
    _save_baseline_index(workspace_root, idx_path, state)
    raw_callers = entry.get("symbolCallers")
    symbol_callers = raw_callers if isinstance(raw_callers, dict) else None
    return PreEditBaseline(
        path=rel,
        exists=bool(entry.get("exists", False)),
        sha256=entry.get("sha256"),
        size_bytes=int(entry.get("sizeBytes", 0)),
        truncated=bool(entry.get("truncated", False)),
        snapshot_blob=entry.get("snapshotBlob"),
        snapshot_file=entry.get("snapshotFile"),
        symbols=tuple(entry.get("symbols") or ()),
        builtin_snapshot=_snapshot_from_json(entry.get("builtinDiagnostics")),
        lsp_snapshot=_snapshot_from_json(entry.get("lspDiagnostics")),
        symbol_callers=symbol_callers,
    )


def _load_before_bytes(
    workspace_root: Path,
    baseline: PreEditBaseline | None,
    store: Any,
) -> bytes | None:
    if baseline is None or not baseline.exists or baseline.truncated:
        return None
    if baseline.snapshot_blob and store is not None:
        try:
            data = store.get_blob(baseline.snapshot_blob.removeprefix("blob:"))
            if len(data) <= MAX_SNAPSHOT_BYTES:
                return data
        except Exception:
            pass
    if baseline.snapshot_file:
        # Restrict snapshot_file strictly to a single filename inside blobs_dir.
        name = Path(baseline.snapshot_file).name
        if name == baseline.snapshot_file:
            snap_path = _baseline_blobs_dir(workspace_root) / name
            try:
                if snap_path.is_file() and snap_path.stat().st_size <= MAX_SNAPSHOT_BYTES:
                    return snap_path.read_bytes()
            except OSError:
                pass
    return None


def consume_post_edit(
    workspace_root: Path | str,
    path: Path | str,
    *,
    session_id: str = "default",
    store: Any = None,
    ws: Any = None,
    baseline: PreEditBaseline | None = None,
    changed_paths: Sequence[str] | None = None,
    lsp_timeout: float = 1.5,
    warm_only: bool = True,
    warm_background: bool = True,
    max_context_bytes: int = DEFAULT_MAX_CONTEXT_BYTES,
    update_read_ledger: bool = True,
) -> EditDeltaResult | None:
    """Consume post-edit state, compute diagnostic delta & 1-hop caller impact.

    Never reads or caches paths outside the workspace, escaping symlinks,
    ignored paths, or secret-bearing paths. Never blocks on cold LSP when
    ``warm_only=True`` (triggers ``warm_background=True`` instead). Sets
    ``additional_context = None`` when clean and zero diagnostics were resolved.
    """
    from ctx.workspace import resolve_workspace

    workspace = ws if ws is not None else resolve_workspace(str(workspace_root))
    rel = safe_workspace_rel(workspace.root, path, ws=workspace)
    if rel is None:
        return None

    resolved_baseline = (
        baseline
        if baseline is not None
        else _pop_persisted_baseline(workspace.root, rel, session_id)
    )
    before_bytes = _load_before_bytes(workspace.root, resolved_baseline, store)
    before_text: str | None = None
    if before_bytes is not None and before_bytes.find(b"\x00", 0, 8192) == -1:
        try:
            before_text = before_bytes.decode("utf-8")
        except UnicodeDecodeError:
            before_text = None
    elif resolved_baseline is not None and not resolved_baseline.exists:
        before_text = ""

    target = workspace.root / rel
    after_exists = target.is_file()
    after_bytes: bytes | None = None
    after_sha: str | None = None
    after_text: str | None = None
    if after_exists:
        try:
            if target.stat().st_size <= MAX_SNAPSHOT_BYTES:
                after_bytes = target.read_bytes()
                after_sha = hashlib.sha256(after_bytes).hexdigest()
                if after_bytes.find(b"\x00", 0, 8192) == -1:
                    try:
                        after_text = after_bytes.decode("utf-8")
                    except UnicodeDecodeError:
                        after_text = None
            else:
                digest = hashlib.sha256()
                with target.open("rb") as handle:
                    while chunk := handle.read(128 * 1024):
                        digest.update(chunk)
                after_sha = digest.hexdigest()
        except OSError:
            after_exists = False

    before_sha = resolved_baseline.sha256 if resolved_baseline is not None else None
    changed = before_sha != after_sha

    diff_text = ""
    diff_summary = {"linesAdded": 0, "linesRemoved": 0, "hunks": 0}
    if before_text is not None and after_text is not None:
        diff_raw, diff_summary = compute_diff_and_summary(before_text, after_text, rel)
        if diff_raw:
            diff_text, _ = sanitize_for_model(diff_raw, workspace.config.redaction)

    # 1. Builtin syntax diagnostic delta (always fast, zero external deps).
    builtin_delta: DiagnosticDelta | None = None
    if after_exists:
        after_builtin = (
            builtin_syntax_snapshot_from_bytes(rel, after_bytes)
            if after_bytes is not None
            else builtin_syntax_snapshot(target)
        )
        pre_builtin = (
            resolved_baseline.builtin_snapshot if resolved_baseline is not None else None
        )
        pre_builtin_avail = bool(pre_builtin is not None and pre_builtin.available)
        if resolved_baseline is not None and not resolved_baseline.exists:
            pre_builtin_avail = True
        builtin_baseline = DiagnosticBaseline(
            path=rel,
            document_digest=before_sha,
            diagnostics=pre_builtin.diagnostics if (pre_builtin and pre_builtin.available) else (),
            baseline_available=pre_builtin_avail,
            before_text_lines=(
                tuple(before_text.splitlines()) if before_text is not None else None
            ),
        )
        builtin_delta = compute_diagnostic_delta(
            after_builtin,
            builtin_baseline,
            before_text=before_text,
            after_text=after_text,
            path=rel,
        )

    # 2. Warm-only LSP diagnostic delta (never blocks on cold LSP; warms in background).
    lsp_delta: DiagnosticDelta | None = None
    if after_exists:
        pre_lsp = resolved_baseline.lsp_snapshot if resolved_baseline is not None else None
        pre_lsp_avail = bool(pre_lsp is not None and pre_lsp.available)
        lsp_baseline = DiagnosticBaseline(
            path=rel,
            document_digest=before_sha,
            diagnostic_version=pre_lsp.version if pre_lsp is not None else None,
            diagnostics=pre_lsp.diagnostics if pre_lsp_avail else (),
            baseline_available=pre_lsp_avail,
            before_text_lines=(
                tuple(before_text.splitlines()) if before_text is not None else None
            ),
        )
        after_lsp = post_edit_lsp_diagnostics(
            workspace.root,
            rel,
            baseline=lsp_baseline,
            timeout=lsp_timeout,
            changed_paths=list(changed_paths) if changed_paths is not None else [rel],
            warm_only=warm_only,
            warm_background=warm_background,
        )
        if after_lsp is not None and after_lsp.available:
            from ctx.post_edit_diagnostics import _freshness

            status, _reason = _freshness(
                after_lsp,
                current_digest=after_sha,
                baseline_version=lsp_baseline.diagnostic_version,
            )
            if status == "fresh":
                lsp_delta = compute_diagnostic_delta(
                    after_lsp,
                    lsp_baseline,
                    before_text=before_text,
                    after_text=after_text,
                    path=rel,
                )

    diagnostic_delta = merge_diagnostic_deltas(builtin_delta, lsp_delta)

    # 3. 1-hop caller impact ONLY when public symbol signatures/exports changed.
    signature_changes: list[dict[str, Any]] = []
    caller_impact: tuple[dict[str, Any], ...] = ()
    has_syntax_error = bool(
        builtin_delta is not None
        and builtin_delta.freshness == "fresh"
        and builtin_delta.has_errors
    )
    if (
        after_exists
        and after_text is not None
        and not has_syntax_error
        and resolved_baseline is not None
        and resolved_baseline.exists
    ):
        before_syms = (
            list(resolved_baseline.symbols)
            if resolved_baseline.symbols
            else (extract_public_symbols(before_text, rel) if before_text is not None else [])
        )
        after_syms = extract_public_symbols(after_text, rel)
        signature_changes = diff_public_signatures(before_syms, after_syms)
        if signature_changes and not _lsp_disabled() and lsp_timeout > 0:
            positions = [
                ch["afterPos"]
                for ch in signature_changes
                if isinstance(ch.get("afterPos"), list) and len(ch["afterPos"]) == 2
            ]
            removed_changes = [
                ch for ch in signature_changes if ch.get("afterPos") is None
            ]
            captured_entries: list[Mapping[str, Any]] = []
            if removed_changes and resolved_baseline.symbol_callers:
                for ch in removed_changes:
                    sym_id = str(ch.get("id") or "")
                    for entry in resolved_baseline.symbol_callers.get(sym_id, ()):
                        if isinstance(entry, Mapping):
                            captured_entries.append(entry)
            extra_callers = merge_removed_symbol_callers(
                workspace,
                rel,
                removed_changes,
                captured_callers=captured_entries,
                exclude_paths=list(changed_paths) if changed_paths is not None else [rel],
                max_files=MAX_CALLER_FILES,
                scan_timeout_s=min(DEFAULT_CALLER_SCAN_TIMEOUT_S, float(lsp_timeout)),
            )
            if positions or extra_callers:
                caller_impact = check_caller_impact(
                    workspace,
                    rel,
                    positions,
                    extra_callers=extra_callers or None,
                    changed_paths=list(changed_paths) if changed_paths is not None else [rel],
                    warm_only=warm_only,
                    timeout=min(1.5, lsp_timeout),
                )

    # 4. Update session read ledger so subsequent reads can diff cleanly.
    if update_read_ledger and changed and after_exists and after_sha is not None:
        try:
            before_blob_ref = (
                resolved_baseline.snapshot_blob if resolved_baseline is not None else None
            )
            if before_blob_ref is None and before_bytes is not None and store is not None:
                before_blob_ref = "blob:" + store.put_blob(before_bytes)
            after_blob_ref: str | None = None
            if after_bytes is not None and store is not None:
                after_blob_ref = "blob:" + store.put_blob(after_bytes)
            ledger = SessionReadLedger(workspace.root, session_id=session_id, ws=workspace)
            ledger.note_edit(
                rel,
                before_sha256=before_sha,
                before_blob_ref=before_blob_ref,
                after_sha256=after_sha,
                after_blob_ref=after_blob_ref,
                total_lines=len(after_text.splitlines()) if after_text is not None else 0,
                ws=workspace,
            )
        except Exception:
            pass

    # 5. Format deterministic, budgeted additionalContext (None when clean).
    additional_context = format_additional_context(
        rel,
        diagnostic_delta,
        caller_impact,
        redaction=workspace.config.redaction,
        max_bytes=max_context_bytes,
    )

    return EditDeltaResult(
        path=rel,
        changed=changed,
        before_sha256=before_sha,
        after_sha256=after_sha,
        diff_text=diff_text,
        diff_summary=diff_summary,
        diagnostic_delta=diagnostic_delta,
        signature_changes=tuple(signature_changes),
        caller_impact=caller_impact,
        additional_context=additional_context,
    )


__all__ = [
    "BASELINE_SCHEMA",
    "DEFAULT_MAX_CONTEXT_BYTES",
    "EditDeltaResult",
    "MAX_BASELINES",
    "MAX_CALLER_FILES",
    "PreEditBaseline",
    "capture_pre_edit",
    "check_caller_impact",
    "collect_pre_edit_lsp_callers",
    "compute_diff_and_summary",
    "consume_post_edit",
    "diff_public_signatures",
    "extract_public_symbols",
    "find_removed_symbol_callers",
    "format_additional_context",
    "format_caller_impact",
    "lsp_snapshot_from_report",
    "make_lsp_diagnostic_provider",
    "merge_diagnostic_deltas",
    "merge_removed_symbol_callers",
    "post_edit_lsp_diagnostics",
    "warm_cached_lsp_diagnostics",
]
