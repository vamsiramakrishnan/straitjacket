"""Deterministic diagnostic receipts for edits owned by ``ctx``.

The host hooks can observe edits, but they cannot prove that diagnostics
reported immediately afterwards describe the bytes that were just written.
This module gives ctx-owned edit transactions a small diagnostic seam:

1. capture a document digest and optional diagnostic version before writing;
2. run dependency-free syntax checks and/or an injected LSP-like provider;
3. classify every result as ``fresh``, ``stale``, or ``unavailable``; and
4. persist an idempotent, content-addressed receipt outside the repository.

It deliberately does not perform the edit and is not wired into host hooks.
Only a caller that owns the write has enough ordering information to use this
contract honestly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from ctx.textutil import clip_redacting, one_line, sanitize_for_model  # redaction-aware clips
import difflib
import hashlib
import json
from pathlib import Path
import tempfile
import tomllib
from typing import Any, Callable, Iterable, Literal, Mapping, Sequence

from ctx.sessiondir import session_reads_path
from ctx.textutil import EVIDENCE_LINE_CHARS

_DEFAULT_REDACTION_CACHE: Any = None


def _default_redaction():
    global _DEFAULT_REDACTION_CACHE
    if _DEFAULT_REDACTION_CACHE is None:
        from ctx.config import Redaction

        _DEFAULT_REDACTION_CACHE = Redaction()
    return _DEFAULT_REDACTION_CACHE


RECEIPT_SCHEMA = "ctx.post-edit-diagnostics/v1"
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
MAX_DIAGNOSTICS = 50
MAX_MESSAGE_CHARS = 500

Freshness = Literal["fresh", "stale", "unavailable"]

_SEVERITY_RANK = {
    "error": 0,
    "warning": 1,
    "information": 2,
    "info": 2,
    "hint": 3,
}


@dataclass(frozen=True)
class Diagnostic:
    """One provider-neutral diagnostic without a source-code excerpt."""

    message: str
    severity: str = "error"
    line: int | None = None
    column: int | None = None
    code: str | None = None


@dataclass(frozen=True)
class DiagnosticSnapshot:
    """A check provider's diagnostics and the evidence that dates them.

    ``document_digest`` should be the SHA-256 of the exact bytes inspected.
    LSP adapters that cannot provide bytes may instead report a monotonically
    advancing ``version``. A snapshot with neither is available but cannot be
    proven current, and is therefore classified as stale.
    """

    source: str
    diagnostics: tuple[Diagnostic, ...] = field(default_factory=tuple)
    document_digest: str | None = None
    version: int | str | None = None
    available: bool = True
    reason: str | None = None


@dataclass(frozen=True)
class DiagnosticBaseline:
    """Facts captured before an owned edit begins."""

    path: str
    document_digest: str | None
    diagnostic_version: int | str | None = None
    diagnostic_fingerprint: str | None = None
    diagnostics: tuple[Diagnostic, ...] = field(default_factory=tuple)
    baseline_available: bool | None = None
    before_text_lines: tuple[str, ...] | None = None


@dataclass(frozen=True)
class DiagnosticDelta:
    """Line-shift-aware comparison between pre-edit and post-edit diagnostics.

    When ``baseline_available`` is True, diagnostics whose unchanged pre-edit
    line maps to their post-edit line with matching ``(severity, code, message)``
    are classified as ``pre_existing`` and suppressed from introduced/resolved.
    When ``baseline_available`` is False, errors in the post-edit snapshot are
    placed in ``reported`` without claiming they were absent before the edit.
    """

    path: str
    baseline_available: bool
    introduced: tuple[Diagnostic, ...] = field(default_factory=tuple)
    resolved: tuple[Diagnostic, ...] = field(default_factory=tuple)
    pre_existing: tuple[Diagnostic, ...] = field(default_factory=tuple)
    reported: tuple[Diagnostic, ...] = field(default_factory=tuple)
    source: str | None = None
    freshness: Freshness = "fresh"

    @property
    def has_errors(self) -> bool:
        items = (*self.introduced, *self.reported)
        return any(str(item.severity).lower() == "error" for item in items)

    @property
    def is_clean(self) -> bool:
        if self.freshness == "unavailable":
            return True
        return not self.introduced and not self.resolved and not self.reported

    def to_dict(self, *, max_items: int = MAX_DIAGNOSTICS) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "path": self.path,
            "baselineAvailable": self.baseline_available,
            "freshness": self.freshness,
            "introducedCount": len(self.introduced),
            "resolvedCount": len(self.resolved),
            "preExistingCount": len(self.pre_existing),
        }
        if self.source:
            doc["source"] = clip_redacting(str(self.source), 80)
        if self.introduced:
            shown = self.introduced[:max_items]
            doc["introduced"] = [_diagnostic_doc(item) for item in shown]
            if len(self.introduced) > len(shown):
                doc["omittedIntroduced"] = len(self.introduced) - len(shown)
        if self.resolved:
            shown = self.resolved[:max_items]
            doc["resolved"] = [_diagnostic_doc(item) for item in shown]
            if len(self.resolved) > len(shown):
                doc["omittedResolved"] = len(self.resolved) - len(shown)
        if not self.baseline_available or self.reported:
            doc["reportedCount"] = len(self.reported)
            if self.reported:
                shown = self.reported[:max_items]
                doc["reported"] = [_diagnostic_doc(item) for item in shown]
                if len(self.reported) > len(shown):
                    doc["omittedReported"] = len(self.reported) - len(shown)
        return doc


DiagnosticProvider = Callable[[Path, DiagnosticBaseline], DiagnosticSnapshot]


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _owned_path(workspace_root: Path, path: Path | str) -> tuple[Path, str]:
    root = Path(workspace_root).resolve()
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve(strict=False)
    try:
        relative = resolved.relative_to(root).as_posix()
    except ValueError as exc:
        raise ValueError("diagnostic target must be inside the workspace") from exc
    return resolved, relative


def _document_digest(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(128 * 1024):
                digest.update(chunk)
        return digest.hexdigest()
    except (FileNotFoundError, IsADirectoryError):
        return None


def _clean_diagnostic_message(message: object) -> str:
    policy = _default_redaction()
    sanitized, _ = sanitize_for_model(str(message), policy)
    return clip_redacting(sanitized, MAX_MESSAGE_CHARS, policy)


def _diagnostic_doc(diagnostic: Diagnostic) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "message": _clean_diagnostic_message(diagnostic.message),
        "severity": str(diagnostic.severity).lower()[:24] or "error",
    }
    if diagnostic.line is not None:
        line = int(diagnostic.line)
        doc["line"] = line if line > 0 else 1
    if diagnostic.column is not None:
        column = int(diagnostic.column)
        doc["column"] = column if column > 0 else 1
    if diagnostic.code is not None:
        doc["code"] = str(diagnostic.code)[:80]
    return doc


def _diagnostic_fingerprint(diagnostics: Iterable[Diagnostic]) -> str:
    docs = [_diagnostic_doc(item) for item in diagnostics]
    return _sha256(_canonical(docs))


def _sort_key(diagnostic: Diagnostic) -> tuple[int, int, int, str, str]:
    sev = (str(diagnostic.severity).lower()[:24] or "error")
    line = int(diagnostic.line) if diagnostic.line is not None else 0
    if diagnostic.line is not None and line <= 0:
        line = 1
    col = int(diagnostic.column) if diagnostic.column is not None else 0
    if diagnostic.column is not None and col <= 0:
        col = 1
    code = str(diagnostic.code)[:80] if diagnostic.code is not None else ""
    msg = _clean_diagnostic_message(diagnostic.message)
    return (_SEVERITY_RANK.get(sev, 4), line, col, code, msg)


def _norm_delta_key(
    diagnostic: Diagnostic,
    mapped_line: int | None,
) -> tuple[str, str | None, str, int | None]:
    sev = (str(diagnostic.severity).lower()[:24] or "error")
    code = str(diagnostic.code)[:80] if diagnostic.code is not None else None
    msg = _clean_diagnostic_message(diagnostic.message)
    ln = (int(mapped_line) if int(mapped_line) > 0 else 1) if mapped_line is not None else None
    return (sev, code, msg, ln)


def compute_line_map(
    before_lines: Sequence[str],
    after_lines: Sequence[str],
) -> dict[int, int]:
    """Map 1-based unchanged pre-edit line numbers to post-edit line numbers.

    Uses ``difflib.SequenceMatcher`` with ``autojunk=False`` so alignment is
    exact and deterministic across all file sizes.
    """

    matcher = difflib.SequenceMatcher(a=before_lines, b=after_lines, autojunk=False)
    mapping: dict[int, int] = {}
    for tag, i1, i2, j1, _j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                mapping[i1 + offset + 1] = j1 + offset + 1
    return mapping


def compute_diagnostic_delta(
    after: DiagnosticSnapshot | Iterable[Diagnostic],
    baseline: DiagnosticBaseline | None = None,
    *,
    before_text: str | None = None,
    after_text: str | None = None,
    line_map: Mapping[int, int] | None = None,
    path: str | None = None,
    baseline_available: bool | None = None,
    source: str | None = None,
    freshness: Freshness = "fresh",
) -> DiagnosticDelta:
    """Compute a deterministic, line-shift-aware diagnostic delta.

    Pre-existing diagnostics on unchanged lines whose shifted line number and
    ``(severity, code, message)`` match the post-edit diagnostic are classified
    as ``pre_existing`` rather than falsely reported as ``resolved + introduced``.
    """

    rel = path or (baseline.path if baseline is not None else "")
    resolved_source = source
    resolved_freshness = freshness
    if isinstance(after, DiagnosticSnapshot):
        if resolved_source is None:
            resolved_source = after.source
        if not after.available:
            avail = (
                baseline_available
                if baseline_available is not None
                else bool(
                    baseline is not None
                    and (
                        baseline.baseline_available
                        if baseline.baseline_available is not None
                        else (baseline.diagnostics or baseline.diagnostic_fingerprint is not None)
                    )
                )
            )
            return DiagnosticDelta(
                path=rel,
                baseline_available=avail,
                source=resolved_source,
                freshness="unavailable",
            )
        after_items = tuple(sorted(after.diagnostics, key=_sort_key))
    else:
        after_items = tuple(sorted(after, key=_sort_key))

    if baseline_available is not None:
        has_baseline = bool(baseline_available)
    elif baseline is None:
        has_baseline = False
    elif baseline.baseline_available is not None:
        has_baseline = bool(baseline.baseline_available)
    else:
        has_baseline = bool(
            baseline.diagnostics or baseline.diagnostic_fingerprint is not None
        )

    if not has_baseline:
        reported_errors = tuple(
            item for item in after_items if str(item.severity).lower() == "error"
        )
        return DiagnosticDelta(
            path=rel,
            baseline_available=False,
            reported=reported_errors,
            source=resolved_source,
            freshness=resolved_freshness,
        )

    effective_line_map: Mapping[int, int] | None = line_map
    if effective_line_map is None and after_text is not None:
        before_lines: Sequence[str] | None = None
        if before_text is not None:
            before_lines = before_text.splitlines()
        elif baseline is not None and baseline.before_text_lines is not None:
            before_lines = baseline.before_text_lines
        if before_lines is not None:
            effective_line_map = compute_line_map(before_lines, after_text.splitlines())

    before_items = tuple(
        sorted(baseline.diagnostics, key=_sort_key) if baseline is not None else ()
    )

    after_buckets: dict[tuple[str, str | None, str, int | None], list[Diagnostic]] = {}
    for item in after_items:
        key = _norm_delta_key(item, item.line)
        after_buckets.setdefault(key, []).append(item)

    pre_existing: list[Diagnostic] = []
    resolved: list[Diagnostic] = []
    for old_item in before_items:
        if old_item.line is None:
            mapped_line: int | None = None
        elif effective_line_map is None:
            mapped_line = int(old_item.line) if int(old_item.line) > 0 else 1
        else:
            old_ln = int(old_item.line) if int(old_item.line) > 0 else 1
            if old_ln not in effective_line_map:
                resolved.append(old_item)
                continue
            mapped_line = effective_line_map[old_ln]
        key = _norm_delta_key(old_item, mapped_line)
        bucket = after_buckets.get(key)
        if bucket:
            pre_existing.append(bucket.pop(0))
        else:
            resolved.append(old_item)

    introduced: list[Diagnostic] = []
    for remaining in after_buckets.values():
        introduced.extend(remaining)

    return DiagnosticDelta(
        path=rel,
        baseline_available=True,
        introduced=tuple(sorted(introduced, key=_sort_key)),
        resolved=tuple(sorted(resolved, key=_sort_key)),
        pre_existing=tuple(sorted(pre_existing, key=_sort_key)),
        source=resolved_source,
        freshness=resolved_freshness,
    )


def _format_one_diagnostic(prefix: str, item: Diagnostic) -> str:
    doc = _diagnostic_doc(item)
    parts = [f"  {prefix} {doc['severity']}"]
    if "line" in doc:
        loc = f"L{doc['line']}"
        if "column" in doc:
            loc += f":{doc['column']}"
        parts.append(loc)
    if "code" in doc:
        parts.append(f"[{doc['code']}]")
    parts.append(one_line(doc["message"]))
    return " ".join(parts)


def format_diagnostic_delta(
    delta: DiagnosticDelta,
    *,
    max_items: int = 8,
    max_bytes: int | None = None,
) -> str:
    """Format a deterministic, concise diagnostic delta string.

    Returns ``""`` when clean and zero diagnostics were resolved (including when
    all post-edit diagnostics are suppressed pre-existing ones), so clean edits
    add zero bytes to model context.
    """

    if delta.freshness == "unavailable":
        return ""
    if not delta.introduced and not delta.resolved and not delta.reported:
        return ""

    src_part = f" ({delta.source})" if delta.source else ""

    def _render(cap: int) -> str:
        lines: list[str] = []
        counts: list[str] = []
        if delta.introduced:
            counts.append(f"+{len(delta.introduced)} introduced")
        if delta.resolved:
            counts.append(f"-{len(delta.resolved)} resolved")
        if delta.reported:
            if delta.baseline_available:
                counts.append(f"{len(delta.reported)} current error(s) (no baseline)")
            else:
                counts.append(f"{len(delta.reported)} current error(s)")

        if delta.baseline_available:
            header = f"diagnostics {delta.path}{src_part}: " + ", ".join(counts)
            if delta.pre_existing:
                header += f" ({len(delta.pre_existing)} pre-existing suppressed)"
        else:
            header = f"diagnostics {delta.path}{src_part} [no baseline]: " + ", ".join(counts)
        lines.append(header)

        for item in delta.introduced[:cap]:
            lines.append(_format_one_diagnostic("+", item))
        if len(delta.introduced) > cap:
            lines.append(
                f"  ... +{len(delta.introduced) - cap} more introduced diagnostics omitted"
            )
        for item in delta.reported[:cap]:
            lines.append(_format_one_diagnostic("!", item))
        if len(delta.reported) > cap:
            lines.append(
                f"  ... +{len(delta.reported) - cap} more current diagnostics omitted"
            )
        for item in delta.resolved[:cap]:
            lines.append(_format_one_diagnostic("- resolved", item))
        if len(delta.resolved) > cap:
            lines.append(
                f"  ... +{len(delta.resolved) - cap} more resolved diagnostics omitted"
            )
        return "\n".join(lines)

    cap = max(0, int(max_items))
    rendered = _render(cap)
    if max_bytes is None or len(rendered.encode("utf-8")) <= max_bytes:
        return rendered
    while cap > 0:
        cap -= 1
        rendered = _render(cap)
        if len(rendered.encode("utf-8")) <= max_bytes:
            return rendered
    if max_bytes <= 0:
        return ""
    clipped = clip_redacting(rendered, max(0, max_bytes - 3), _default_redaction())
    while len(clipped.encode("utf-8")) > max_bytes and len(clipped) > 1:
        clipped = clipped[:-1]
    return clipped if len(clipped.encode("utf-8")) <= max_bytes else ""


def capture_baseline(
    workspace_root: Path,
    path: Path | str,
    *,
    diagnostics: DiagnosticSnapshot | None = None,
    before_text: str | None = None,
) -> DiagnosticBaseline:
    """Capture the file identity and optional provider state before an edit."""

    target, relative = _owned_path(workspace_root, path)
    avail = bool(diagnostics and diagnostics.available)
    return DiagnosticBaseline(
        path=relative,
        document_digest=_document_digest(target),
        diagnostic_version=diagnostics.version if diagnostics else None,
        diagnostic_fingerprint=(
            _diagnostic_fingerprint(diagnostics.diagnostics) if avail else None
        ),
        diagnostics=tuple(diagnostics.diagnostics) if avail else (),
        baseline_available=avail,
        before_text_lines=(
            tuple(before_text.splitlines()) if before_text is not None else None
        ),
    )


def builtin_syntax_snapshot_from_bytes(
    name_or_rel: str,
    raw: bytes,
) -> DiagnosticSnapshot:
    """Check Python, JSON, or TOML syntax in memory without filesystem I/O."""

    suffix = Path(name_or_rel).suffix.lower()
    source_by_suffix = {
        ".py": "python-compile",
        ".json": "json-parser",
        ".toml": "toml-parser",
    }
    source = source_by_suffix.get(suffix, "builtin-syntax")
    if suffix not in source_by_suffix:
        return DiagnosticSnapshot(
            source=source, available=False, reason="unsupported_file_type"
        )
    if len(raw) > MAX_DOCUMENT_BYTES:
        return DiagnosticSnapshot(
            source=source, available=False, reason="document_too_large"
        )

    digest = _sha256(raw)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return DiagnosticSnapshot(
            source=source,
            document_digest=digest,
            diagnostics=(
                Diagnostic(
                    message="document is not valid UTF-8",
                    line=1,
                    column=exc.start + 1,
                    code="invalid-utf8",
                ),
            ),
        )

    try:
        if suffix == ".py":
            # compile() checks the grammar without creating __pycache__ files.
            compile(text, Path(name_or_rel).name, "exec", dont_inherit=True)
        elif suffix == ".json":
            json.loads(text)
        else:
            tomllib.loads(text)
    except SyntaxError as exc:
        diagnostic = Diagnostic(
            message=exc.msg or "invalid syntax",
            line=exc.lineno,
            column=exc.offset,
            code="syntax-error",
        )
        return DiagnosticSnapshot(
            source=source, diagnostics=(diagnostic,), document_digest=digest
        )
    except json.JSONDecodeError as exc:
        diagnostic = Diagnostic(
            message=exc.msg,
            line=exc.lineno,
            column=exc.colno,
            code="json-syntax-error",
        )
        return DiagnosticSnapshot(
            source=source, diagnostics=(diagnostic,), document_digest=digest
        )
    except tomllib.TOMLDecodeError as exc:
        diagnostic = Diagnostic(message=str(exc), code="toml-syntax-error")
        return DiagnosticSnapshot(
            source=source, diagnostics=(diagnostic,), document_digest=digest
        )
    return DiagnosticSnapshot(source=source, document_digest=digest)


def builtin_syntax_snapshot(path: Path) -> DiagnosticSnapshot:
    """Check Python, JSON, or TOML syntax synchronously and without side effects.

    A bounded read prevents a generated file from turning a receipt into an
    expensive surprise. Unsupported and oversized files are unavailable rather
    than optimistically clean.
    """

    source_by_suffix = {
        ".py": "python-compile",
        ".json": "json-parser",
        ".toml": "toml-parser",
    }
    source = source_by_suffix.get(path.suffix.lower(), "builtin-syntax")
    if path.suffix.lower() not in source_by_suffix:
        return DiagnosticSnapshot(
            source=source, available=False, reason="unsupported_file_type"
        )
    try:
        size = path.stat().st_size
        if size > MAX_DOCUMENT_BYTES:
            return DiagnosticSnapshot(
                source=source, available=False, reason="document_too_large"
            )
        raw = path.read_bytes()
    except OSError:
        return DiagnosticSnapshot(source=source, available=False, reason="read_failed")
    return builtin_syntax_snapshot_from_bytes(path.name, raw)


def _freshness(
    snapshot: DiagnosticSnapshot,
    *,
    current_digest: str | None,
    baseline_version: int | str | None,
) -> tuple[Freshness, str | None]:
    if not snapshot.available:
        return "unavailable", snapshot.reason or "provider_unavailable"
    if snapshot.document_digest is not None:
        if snapshot.document_digest == current_digest:
            return "fresh", None
        return "stale", "document_digest_mismatch"
    if snapshot.version is not None and baseline_version is not None:
        current_version = snapshot.version
        previous_version = baseline_version
        if (
            isinstance(current_version, int)
            and not isinstance(current_version, bool)
            and isinstance(previous_version, int)
            and not isinstance(previous_version, bool)
            and current_version > previous_version
        ):
            return "fresh", None
        if isinstance(current_version, str) and isinstance(previous_version, str):
            try:
                if int(current_version) > int(previous_version):
                    return "fresh", None
            except ValueError:
                # Opaque unequal versions do not prove ordering. Providers with
                # opaque versions must attach the inspected document digest.
                pass
    return "stale", "freshness_unproven"


def _check_doc(
    snapshot: DiagnosticSnapshot,
    *,
    current_digest: str | None,
    baseline_version: int | str | None,
) -> dict[str, Any]:
    status, reason = _freshness(
        snapshot,
        current_digest=current_digest,
        baseline_version=baseline_version,
    )
    all_diagnostics = tuple(snapshot.diagnostics)
    shown = all_diagnostics[:MAX_DIAGNOSTICS]
    doc: dict[str, Any] = {
        "source": str(snapshot.source)[:80],
        "freshness": status,
        "diagnosticCount": len(all_diagnostics),
        # Computed before bounding the rendered list: an error at position 51
        # must not turn a noisy failing check into a clean receipt.
        "hasErrors": any(
            str(item.severity).lower() == "error" for item in all_diagnostics
        ),
        "diagnosticFingerprint": _diagnostic_fingerprint(all_diagnostics),
        "diagnostics": [_diagnostic_doc(item) for item in shown],
        "omittedDiagnostics": max(0, len(all_diagnostics) - len(shown)),
    }
    if reason:
        doc["reason"] = str(reason)[:EVIDENCE_LINE_CHARS]
    if snapshot.version is not None:
        doc["version"] = snapshot.version
    return doc


def _receipt_dir(workspace_root: Path) -> Path:
    return session_reads_path(workspace_root, "post-edit-diagnostics")


def persist_receipt(workspace_root: Path, receipt: dict[str, Any]) -> Path:
    """Atomically persist a receipt under its content-derived identifier."""

    receipt_id = str(receipt.get("receiptId", ""))
    if len(receipt_id) != 64 or any(ch not in "0123456789abcdef" for ch in receipt_id):
        raise ValueError("receipt has no valid content identifier")
    target_dir = _receipt_dir(workspace_root)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{receipt_id}.json"
    if target.exists():
        return target
    fd, temporary_name = tempfile.mkstemp(prefix=".receipt-", dir=target_dir)
    try:
        with open(fd, "wb", closefd=True) as handle:
            handle.write(_canonical(receipt) + b"\n")
        Path(temporary_name).replace(target)
    finally:
        Path(temporary_name).unlink(missing_ok=True)
    return target


def load_receipt(workspace_root: Path, receipt_id: str) -> dict[str, Any]:
    """Retrieve an addressable receipt and verify its content identity."""

    path = _receipt_dir(workspace_root) / f"{receipt_id}.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    claimed = doc.pop("receiptId", None)
    actual = _sha256(_canonical(doc))
    doc["receiptId"] = claimed
    if claimed != receipt_id or actual != receipt_id:
        raise ValueError("diagnostic receipt failed content verification")
    return doc


def verify_post_edit(
    workspace_root: Path,
    path: Path | str,
    baseline: DiagnosticBaseline,
    *,
    providers: Iterable[DiagnosticProvider] = (),
    run_builtin: bool = True,
    persist: bool = True,
    expected_digest: str | None = None,
) -> dict[str, Any]:
    """Run post-edit checks and return a deterministic, addressable receipt."""

    target, relative = _owned_path(workspace_root, path)
    if relative != baseline.path:
        raise ValueError("baseline belongs to a different diagnostic target")
    current_digest = _document_digest(target)
    snapshots: list[DiagnosticSnapshot] = []
    if run_builtin:
        snapshots.append(builtin_syntax_snapshot(target))
    for provider in providers:
        try:
            snapshot = provider(target, baseline)
            if not isinstance(snapshot, DiagnosticSnapshot):
                raise TypeError("provider returned the wrong snapshot type")
        except Exception as exc:  # Provider failure belongs in the receipt.
            snapshots.append(
                DiagnosticSnapshot(
                    source=getattr(provider, "__name__", "external-provider"),
                    available=False,
                    reason=f"provider_error:{type(exc).__name__}",
                )
            )
        else:
            snapshots.append(snapshot)

    final_digest = _document_digest(target)
    changed_during_checks = final_digest != current_digest
    unexpected_bytes = expected_digest is not None and final_digest != expected_digest
    checks = [
        _check_doc(
            snapshot,
            current_digest=current_digest,
            baseline_version=baseline.diagnostic_version,
        )
        for snapshot in snapshots
    ]
    if changed_during_checks or unexpected_bytes:
        for check in checks:
            if check["freshness"] == "fresh":
                check["freshness"] = "stale"
                check["reason"] = "edited_bytes_changed"
    fresh = [check for check in checks if check["freshness"] == "fresh"]
    if changed_during_checks or unexpected_bytes:
        outcome = "stale"
    elif fresh:
        has_errors = any(check["hasErrors"] for check in fresh)
        outcome = "issues" if has_errors else "clean"
    elif any(check["freshness"] == "stale" for check in checks):
        outcome = "stale"
    else:
        outcome = "unavailable"

    body: dict[str, Any] = {
        "schema": RECEIPT_SCHEMA,
        "path": relative,
        "baselineDocumentDigest": baseline.document_digest,
        "postEditDocumentDigest": current_digest,
        "changeObserved": baseline.document_digest != current_digest,
        "outcome": outcome,
        "checks": checks,
    }
    if baseline.diagnostic_version is not None:
        body["baselineDiagnosticVersion"] = baseline.diagnostic_version
    if baseline.diagnostic_fingerprint is not None:
        body["baselineDiagnosticFingerprint"] = baseline.diagnostic_fingerprint
    receipt_id = _sha256(_canonical(body))
    receipt = {**body, "receiptId": receipt_id}
    if persist:
        persist_receipt(workspace_root, receipt)
    return receipt
