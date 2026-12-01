"""Addressable, fail-closed edit transactions.

The retrieval layer's short content anchors are excellent working addresses,
but a mutation needs a stronger contract than "this looks like the span I
read".  This module turns one or more anchored spans into a sealed plan:

``plan``
    Resolve each ``A:B@anchor`` against the current file, snapshot the complete
    source file, and record a full SHA-256 digest of the exact target bytes.

``preview``
    Re-resolve every target against the current worktree and publish the full
    diff as an immutable blob.  No source file is written.

``apply``
    Preflight every target first, then replace all files.  A target may move,
    but it may not change; zero or multiple byte-identical candidates refuse.
    Multiple edits in one file must relocate by the same offset and may not
    overlap.  The plan is compare-and-swap, not fuzzy patching.

Plans contain replacement text and should be handled like source code.  The
receipts deliberately contain only paths, spans, sizes, and digests.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import math
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ctx import CtxError, anchors
from ctx.execution import snapshot_file
from ctx.store import Store, canonical_json
from ctx.workspace import Workspace, WorkspaceError

REQUEST_SCHEMA = "ctx.edit-request/v1"
PLAN_SCHEMA = "ctx.edit-plan/v1"
RECEIPT_SCHEMA = "ctx.edit-receipt/v1"
MAX_EDITS = 128


class EditTransactionError(CtxError):
    """A refusal, optionally carrying the safe receipt that explains it."""

    def __init__(self, message: str, *, receipt: dict[str, Any] | None = None, code: str = "invalid_request"):
        self.code = code
        super().__init__(message)
        self.receipt = receipt


@dataclass(frozen=True, slots=True)
class _ResolvedEdit:
    plan: dict[str, Any]
    start: int
    end: int
    replacement: bytes


@dataclass(frozen=True, slots=True)
class _PreparedFile:
    path: Path
    rel: str
    before: bytes
    after: bytes
    mode: int
    edits: tuple[_ResolvedEdit, ...]


def _sha(data: bytes, *, domain: bytes = b"") -> str:
    return "sha256:" + hashlib.sha256(domain + data).hexdigest()


def _text_lines(data: bytes, path: str) -> tuple[list[str], list[bytes]]:
    if b"\x00" in data[:8192]:
        raise EditTransactionError(f"binary content is not editable by line span: {path}")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise EditTransactionError(f"file is not valid UTF-8: {path} ({e})") from None
    logical = text.splitlines()
    pieces = [part.encode("utf-8") for part in text.splitlines(keepends=True)]
    if len(logical) != len(pieces):  # defensive: the two stdlib modes must agree
        raise EditTransactionError(f"could not form stable line spans for {path}")
    return logical, pieces


def _span_bytes(pieces: list[bytes], start: int, span_len: int) -> bytes | None:
    window = pieces[start - 1 : start - 1 + span_len]
    if len(window) != span_len:
        return None
    return b"".join(window)


def _candidate_count(total: int, span_len: int) -> int:
    return max(0, total - span_len + 1)


def _unique_anchor_start(lines: list[str], want: str, span_len: int, near: int) -> int:
    count = _candidate_count(len(lines), span_len)
    if count > anchors.MAX_RELOCATION_CANDIDATES:
        raise EditTransactionError(
            f"anchor relocation needs {count} candidates, above the safe cap "
            f"of {anchors.MAX_RELOCATION_CANDIDATES}; narrow or refresh the span"
        )
    matches = [
        start
        for start in range(1, count + 1)
        if anchors.anchor(lines[start - 1 : start - 1 + span_len]) == want
    ]
    if not matches:
        raise EditTransactionError(f"anchor @{want} is lost; refresh the address")
    if len(matches) > 1:
        raise EditTransactionError(
            f"anchor @{want} is ambiguous at {len(matches)} locations; use a larger span"
        )
    return matches[0]


def _unique_digest_start(
    pieces: list[bytes], want: str, span_len: int, near: int
) -> int:
    current = _span_bytes(pieces, near, span_len)
    if current is not None and _sha(current, domain=b"ctx.edit.span/v1\x00") == want:
        return near
    count = _candidate_count(len(pieces), span_len)
    if count > anchors.MAX_RELOCATION_CANDIDATES:
        raise EditTransactionError(
            f"stale target relocation needs {count} candidates, above the safe cap "
            f"of {anchors.MAX_RELOCATION_CANDIDATES}; make a fresh plan"
        )
    matches = []
    for start in range(1, count + 1):
        raw = _span_bytes(pieces, start, span_len)
        if raw is not None and _sha(raw, domain=b"ctx.edit.span/v1\x00") == want:
            matches.append(start)
            if len(matches) > 1:
                break
    if not matches:
        raise EditTransactionError("planned target bytes changed or disappeared; make a fresh plan", code="stale_target")
    if len(matches) > 1:
        raise EditTransactionError("planned target is now ambiguous; refusing to choose a copy", code="ambiguous_target")
    return matches[0]


def _plan_body(plan: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in plan.items() if key != "id"}


def _seal(plan: dict[str, Any]) -> dict[str, Any]:
    sealed = dict(plan)
    sealed["id"] = _sha(canonical_json(_plan_body(sealed)), domain=b"ctx.edit.plan/v1\x00")
    return sealed


def validate_plan(ws: Workspace, plan: dict[str, Any]) -> None:
    if plan.get("schema") != PLAN_SCHEMA:
        raise EditTransactionError(f"expected {PLAN_SCHEMA}")
    if plan.get("workspaceId") != ws.workspace_id:
        raise EditTransactionError("plan belongs to a different workspace")
    expect = _sha(canonical_json(_plan_body(plan)), domain=b"ctx.edit.plan/v1\x00")
    if plan.get("id") != expect:
        raise EditTransactionError("plan integrity check failed; regenerate it")
    edits = plan.get("edits")
    if not isinstance(edits, list) or not edits:
        raise EditTransactionError("plan has no edits")


def create_edit_plan(
    ws: Workspace, store: Store, request: dict[str, Any], *, exact_files: bool = False
) -> dict[str, Any]:
    """Resolve an edit request and return a sealed, serializable plan."""
    if request.get("schema") != REQUEST_SCHEMA:
        raise EditTransactionError(f"expected {REQUEST_SCHEMA}")
    requested = request.get("edits")
    if not isinstance(requested, list) or not requested:
        raise EditTransactionError("request must contain a non-empty edits list")
    if len(requested) > MAX_EDITS:
        raise EditTransactionError(f"request exceeds the {MAX_EDITS}-edit transaction cap")

    cached: dict[tuple, tuple[bytes, list[str], list[bytes], dict[str, Any]]] = {}
    planned: list[dict[str, Any]] = []
    for index, item in enumerate(requested):
        if not isinstance(item, dict):
            raise EditTransactionError(f"edit {index} must be an object")
        path_value = item.get("path")
        span_value = item.get("span")
        replacement = item.get("replacement")
        if not isinstance(path_value, str) or not path_value:
            raise EditTransactionError(f"edit {index} needs a path")
        if path_value.startswith("repo:"):
            path_value = path_value[5:]
        if not isinstance(span_value, str):
            raise EditTransactionError(f"edit {index} needs an anchored span")
        if not isinstance(replacement, str):
            raise EditTransactionError(f"edit {index} replacement must be text")
        try:
            start, end, short_anchor = anchors.parse_span(span_value)
        except ValueError as e:
            raise EditTransactionError(str(e)) from None
        if short_anchor is None and not item.get("snapshot"):
            raise EditTransactionError(
                f"edit {index} span is unanchored; retrieve it with ctx get first"
            )

        full = ws.confine(path_value, must_exist=True)
        if not full.is_file():
            raise EditTransactionError(f"edit target is not a file: {path_value}")
        rel = ws.relativize_as_asked(path_value)
        rel_real = ws.relativize(full)
        if ws.is_ignored(rel) or ws.is_ignored(rel_real):
            is_git_meta = any(
                c == ".git" or c.startswith(".git/") or "/.git/" in c for c in (rel, rel_real)
            )
            hint = " (git metadata is protected by built-in policy)" if is_git_meta else ""
            raise EditTransactionError(
                f"edit target excluded by current policy{hint}", code="excluded_path"
            )
        cache_key = (rel, item.get("snapshot"))
        if cache_key not in cached:
            if item.get("snapshot"):
                snap_ref = str(item["snapshot"])
                if not snap_ref.startswith("snapshot:"):
                    raise EditTransactionError("expected a snapshot: observation")
                snap = store.get_manifest(snap_ref.removeprefix("snapshot:"))
                if (snap.get("schema") != "ctx.snapshot/v1" or snap.get("path") != rel
                        or snap.get("workspaceId") != ws.workspace_id):
                    raise EditTransactionError("snapshot does not identify this workspace file")
            else:
                snap = snapshot_file(store, ws, path_value)
            data = store.get_blob(snap["blob"].removeprefix("sha256:"))
            lines, pieces = _text_lines(data, rel)
            cached[cache_key] = (data, lines, pieces, snap)
        data, lines, pieces, snap = cached[cache_key]
        span_len = end - start + 1
        stated = lines[start - 1 : end] if 1 <= start <= len(lines) else []
        if len(stated) == span_len and (short_anchor is None or anchors.anchor(stated) == short_anchor):
            resolved = start
            short_anchor = anchors.anchor(stated)
        else:
            if short_anchor is None:
                raise EditTransactionError("span is outside the observed snapshot")
            resolved = _unique_anchor_start(lines, short_anchor, span_len, start)
        target = _span_bytes(pieces, resolved, span_len)
        if target is None:  # guarded above, kept total at the byte boundary
            raise EditTransactionError(f"span selects nothing in {rel}")
        planned.append(
            {
                "path": rel,
                "requestedSpan": span_value,
                "plannedSpan": anchors.format_span(
                    resolved, resolved + span_len - 1, short_anchor
                ),
                "spanLength": span_len,
                "beforeSha256": _sha(target, domain=b"ctx.edit.span/v1\x00"),
                "replacement": replacement,
                "replacementSha256": _sha(
                    replacement.encode("utf-8"), domain=b"ctx.edit.replacement/v1\x00"
                ),
                "sourceSnapshot": "snapshot:" + str(snap["id"]).removeprefix("sha256:"),
                "sourceBlob": snap["blob"],
                "sourceFileSha256": _sha(data),
            }
        )

    plan = {
        "schema": PLAN_SCHEMA,
        "workspaceId": ws.workspace_id,
        "edits": planned,
    }
    if exact_files:
        plan['exactFiles'] = True
    return _seal(plan)


def _refusal(plan: dict[str, Any], operation: str, reason: str, code: str = "invalid_plan") -> EditTransactionError:
    return EditTransactionError(
        reason, code=code,
        receipt={
            "schema": RECEIPT_SCHEMA,
            "operation": operation,
            "planId": plan.get("id"),
            "outcome": "refused",
            "reason": reason,
            "code": code,
            "retryable": code in {"stale_target", "ambiguous_target", "source_changed"},
            "recovery": [
                {"ref": "repo:" + str(e.get("path", "")),
                 "selector": {"lines": str(e.get("plannedSpan", "")).split("@")[0]},
                 "action": "read_current_context_then_replan"}
                for e in (plan.get("edits") if isinstance(plan.get("edits"), list) else [])[:MAX_EDITS]
                if isinstance(e, dict)
            ],
            "files": [],
        },
    )


def _prepare(ws: Workspace, plan: dict[str, Any], operation: str) -> list[_PreparedFile]:
    prepared: list[_PreparedFile] = []
    try:
        validate_plan(ws, plan)
        grouped: dict[str, list[dict[str, Any]]] = {}
        for edit in plan["edits"]:
            grouped.setdefault(str(edit["path"]), []).append(edit)
        for rel in sorted(grouped):
            full = ws.confine(rel, must_exist=True)
            rel_real = ws.relativize(full)
            if ws.is_ignored(rel) or ws.is_ignored(rel_real):
                is_git_meta = any(
                    c == ".git" or c.startswith(".git/") or "/.git/" in c for c in (rel, rel_real)
                )
                hint = " (git metadata is protected by built-in policy)" if is_git_meta else ""
                raise EditTransactionError(
                    f"edit target excluded by current policy{hint}", code="excluded_path"
                )
            before = full.read_bytes()
            _, pieces = _text_lines(before, rel)
            resolved: list[_ResolvedEdit] = []
            shifts: set[int] = set()
            for edit in grouped[rel]:
                if plan.get('exactFiles') and _sha(before) != edit['sourceFileSha256']:
                    raise EditTransactionError('semantic edit source file changed; replan', code='source_changed')
                pstart, pend, _ = anchors.parse_span(str(edit["plannedSpan"]))
                span_len = int(edit["spanLength"])
                if pend - pstart + 1 != span_len:
                    raise EditTransactionError("plan span length is internally inconsistent")
                start = _unique_digest_start(
                    pieces, str(edit["beforeSha256"]), span_len, pstart
                )
                shifts.add(start - pstart)
                resolved.append(
                    _ResolvedEdit(
                        edit,
                        start,
                        start + span_len - 1,
                        str(edit["replacement"]).encode("utf-8"),
                    )
                )
            if len(shifts) > 1:
                raise EditTransactionError(
                    f"edits in {rel} relocated by inconsistent offsets; make a fresh plan"
                )
            ordered = sorted(resolved, key=lambda edit: (edit.start, edit.end))
            for left, right in zip(ordered, ordered[1:]):
                if right.start <= left.end:
                    raise EditTransactionError(f"planned edits overlap after resolution in {rel}", code="overlapping_edits")
            after_parts = list(pieces)
            for edit in reversed(ordered):
                after_parts[edit.start - 1 : edit.end] = [edit.replacement]
            prepared.append(
                _PreparedFile(
                    full,
                    rel,
                    before,
                    b"".join(after_parts),
                    full.stat().st_mode,
                    tuple(ordered),
                )
            )
    except (KeyError, TypeError, ValueError, OSError, WorkspaceError, EditTransactionError) as e:
        reason = str(e) if isinstance(e, EditTransactionError) else f"invalid plan: {e}"
        raise _refusal(plan, operation, reason, e.code if isinstance(e, EditTransactionError) else "invalid_plan") from None
    return prepared


def _file_receipt(
    item: _PreparedFile,
    diagnostic: dict[str, Any] | None = None,
    *,
    diff_summary: dict[str, int] | None = None,
    delta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "path": item.rel,
        "beforeSha256": _sha(item.before),
        "afterSha256": _sha(item.after),
        "bytesBefore": len(item.before),
        "bytesAfter": len(item.after),
        "edits": [
            {
                "plannedSpan": edit.plan["plannedSpan"],
                "resolvedSpan": f"{edit.start}:{edit.end}",
                "relocated": edit.start
                != anchors.parse_span(str(edit.plan["plannedSpan"]))[0],
                "replacementSha256": edit.plan["replacementSha256"],
            }
            for edit in item.edits
        ],
    }
    if diff_summary is not None:
        receipt["diffSummary"] = dict(diff_summary)
    if diagnostic is not None:
        diag_doc: dict[str, Any] = {
            "receiptId": diagnostic.get("receiptId"),
            "outcome": diagnostic.get("outcome", "unavailable"),
        }
        if delta is not None:
            diag_doc["delta"] = delta
        receipt["diagnostics"] = diag_doc
    return receipt


def _aggregate_delta_doc(file_deltas: dict[str, Any]) -> dict[str, Any]:
    """Build a compact transaction-wide diagnostic delta summary."""
    from ctx.post_edit_diagnostics import _diagnostic_doc

    deltas = [file_deltas[k] for k in sorted(file_deltas) if file_deltas[k] is not None]
    if not deltas:
        return {
            "baselineAvailable": False,
            "introducedCount": 0,
            "resolvedCount": 0,
            "preExistingCount": 0,
            "reportedCount": 0,
        }
    all_baseline = all(d.baseline_available for d in deltas)
    introduced_rows: list[dict[str, Any]] = []
    resolved_rows: list[dict[str, Any]] = []
    reported_rows: list[dict[str, Any]] = []
    introduced_total = 0
    resolved_total = 0
    pre_existing_total = 0
    reported_total = 0
    for d in deltas:
        introduced_total += len(d.introduced)
        resolved_total += len(d.resolved)
        pre_existing_total += len(d.pre_existing)
        reported_total += len(d.reported)
        for item in d.introduced:
            if len(introduced_rows) < 8:
                introduced_rows.append({"path": d.path, **_diagnostic_doc(item)})
        for item in d.resolved:
            if len(resolved_rows) < 8:
                resolved_rows.append({"path": d.path, **_diagnostic_doc(item)})
        for item in d.reported:
            if len(reported_rows) < 8:
                reported_rows.append({"path": d.path, **_diagnostic_doc(item)})

    doc: dict[str, Any] = {
        "baselineAvailable": all_baseline,
        "introducedCount": introduced_total,
        "resolvedCount": resolved_total,
        "preExistingCount": pre_existing_total,
    }
    if introduced_rows:
        doc["introduced"] = introduced_rows
        if introduced_total > len(introduced_rows):
            doc["omittedIntroduced"] = introduced_total - len(introduced_rows)
    if resolved_rows:
        doc["resolved"] = resolved_rows
        if resolved_total > len(resolved_rows):
            doc["omittedResolved"] = resolved_total - len(resolved_rows)
    if not all_baseline or reported_total:
        doc["reportedCount"] = reported_total
        if reported_rows:
            doc["reported"] = reported_rows
            if reported_total > len(reported_rows):
                doc["omittedReported"] = reported_total - len(reported_rows)
    return doc


def _validate_preview_timeout(timeout: float) -> float:
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout < 0
    ):
        raise EditTransactionError("timeout must be a finite non-negative number")
    return min(120.0, float(timeout))


def _speculative_preview_fields(
    ws: Workspace,
    prepared: list[_PreparedFile],
    *,
    warm_only: bool,
    timeout: float,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Evaluate a prepared edit plan speculatively without touching disk."""
    import time

    from ctx import lsp
    from ctx.edit_delta import (
        MAX_DIAGNOSTICS_PER_CALLER,
        _diagnostics_from_lsp_items,
        collect_pre_edit_lsp_callers,
        compute_diff_and_summary,
        diff_public_signatures,
        extract_public_symbols,
        merge_diagnostic_deltas,
        merge_removed_symbol_callers,
    )
    from ctx.post_edit_diagnostics import (
        DiagnosticBaseline,
        DiagnosticDelta,
        DiagnosticSnapshot,
        _diagnostic_doc,
        builtin_syntax_snapshot_from_bytes,
        compute_diagnostic_delta,
    )
    from ctx.read_delta import safe_workspace_rel
    from ctx.skeleton import language_for

    before_texts: dict[str, str] = {}
    after_texts: dict[str, str] = {}
    before_shas: dict[str, str] = {}
    after_shas: dict[str, str] = {}
    file_diff_summaries: dict[str, dict[str, int]] = {}
    builtin_deltas: dict[str, DiagnosticDelta | None] = {}
    sig_changes_by_path: dict[str, list[dict[str, Any]]] = {}
    all_signature_changes: list[dict[str, Any]] = []

    # Tier 1 (always on, pure in-memory): diff summary, builtin syntax delta,
    # and public symbol signature diff.
    for item in prepared:
        b_text = item.before.decode("utf-8")
        a_text = item.after.decode("utf-8")
        b_sha = _sha(item.before).removeprefix("sha256:")
        a_sha = _sha(item.after).removeprefix("sha256:")
        before_texts[item.rel] = b_text
        after_texts[item.rel] = a_text
        before_shas[item.rel] = b_sha
        after_shas[item.rel] = a_sha

        try:
            _, diff_summary = compute_diff_and_summary(b_text, a_text, item.rel)
        except Exception:
            diff_summary = {"linesAdded": 0, "linesRemoved": 0, "hunks": 0}
        file_diff_summaries[item.rel] = diff_summary

        pre_b = builtin_syntax_snapshot_from_bytes(item.rel, item.before)
        after_b = builtin_syntax_snapshot_from_bytes(item.rel, item.after)
        if after_b.available:
            b_baseline = DiagnosticBaseline(
                path=item.rel,
                document_digest=b_sha,
                diagnostics=pre_b.diagnostics if pre_b.available else (),
                baseline_available=pre_b.available,
                before_text_lines=tuple(b_text.splitlines()),
            )
            builtin_deltas[item.rel] = compute_diagnostic_delta(
                after_b,
                b_baseline,
                before_text=b_text,
                after_text=a_text,
                path=item.rel,
            )
        else:
            builtin_deltas[item.rel] = None

        has_syntax_err = after_b.available and any(
            str(d.severity).lower() == "error" for d in after_b.diagnostics
        )
        before_syms = extract_public_symbols(b_text, item.rel)
        if not has_syntax_err:
            after_syms = extract_public_symbols(a_text, item.rel)
            sig_changes = diff_public_signatures(before_syms, after_syms)
        else:
            sig_changes = []
        sig_changes_by_path[item.rel] = sig_changes
        for ch in sig_changes:
            all_signature_changes.append({"path": item.rel, **ch})

    # Tier 2 (shadow LSP overlay): group planned files by language and evaluate
    # all files in each language group together in memory.
    limitations: list[str] = []
    lsp_deltas: dict[str, DiagnosticDelta] = {}
    caller_impact_by_path: dict[str, dict[str, Any]] = {}
    has_caller_error = False

    changed_paths = [item.rel for item in prepared]
    changed_paths_set = set(changed_paths)
    by_lang: dict[str | None, list[_PreparedFile]] = {}
    for item in prepared:
        by_lang.setdefault(language_for(item.rel), []).append(item)

    lsp_enabled = os.environ.get("CTX_LSP", "").strip().lower() not in {"off", "0", "false"}
    effective_timeout = _validate_preview_timeout(timeout)
    deadline = time.monotonic() + effective_timeout

    if not lsp_enabled:
        limitations.append("LSP checks disabled via CTX_LSP")
    else:
        for lang, group in sorted(by_lang.items(), key=lambda kv: kv[0] or ""):
            if lang is None:
                limitations.append("no language server for unsupported file type")
                continue
            argv = lsp.server_for(lang)
            if argv is None:
                limitations.append(f"no language server available for {lang}")
                continue
            server_name = Path(argv[0]).name
            if lang == "rust" or "rust-analyzer" in server_name:
                limitations.append(
                    "rust-analyzer cargo check runs on saved disk files only; "
                    "unsaved shadow buffers reflect in-memory analysis only"
                )
            total_group_bytes = sum(len(item.after) for item in group)
            if (
                len(group) > 32
                or total_group_bytes > 4 * 1024 * 1024
                or any(len(item.after) > 2 * 1024 * 1024 for item in group)
            ):
                limitations.append(f"shadow LSP skipped for {lang}: exceeds shadow overlay limits")
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                limitations.append(f"shadow LSP timeout budget exhausted for {lang}")
                continue

            group_caller_positions: list[dict[str, Any]] = []
            seen_pos: set[tuple[str, int, int]] = set()
            extra_by_path: dict[str, set[int]] = {}
            for item in group:
                sig_changes = sig_changes_by_path.get(item.rel) or []
                if not sig_changes:
                    continue
                for ch in sig_changes:
                    after_pos = ch.get("afterPos")
                    if isinstance(after_pos, list) and len(after_pos) == 2:
                        ln, col = int(after_pos[0]), int(after_pos[1])
                        key = (item.rel, ln, col)
                        if key not in seen_pos and len(group_caller_positions) < 8:
                            seen_pos.add(key)
                            group_caller_positions.append(
                                {"path": item.rel, "line": ln, "col": col}
                            )
                removed_changes = [ch for ch in sig_changes if ch.get("afterPos") is None]
                if removed_changes:
                    removed_positions = [
                        ch["beforePos"]
                        for ch in removed_changes
                        if isinstance(ch.get("beforePos"), list) and len(ch["beforePos"]) == 2
                    ]
                    rem_now = max(0.0, deadline - time.monotonic())
                    captured: list[dict[str, Any]] = []
                    if removed_positions and rem_now > 0.05:
                        try:
                            captured = collect_pre_edit_lsp_callers(
                                ws,
                                item.rel,
                                removed_positions,
                                exclude_paths=changed_paths,
                                timeout=min(0.35, rem_now * 0.25),
                            )
                        except Exception:
                            captured = []
                    try:
                        merged_removed = merge_removed_symbol_callers(
                            ws,
                            item.rel,
                            removed_changes,
                            captured_callers=captured,
                            exclude_paths=changed_paths,
                            scan_timeout_s=min(0.25, max(0.05, rem_now * 0.2)),
                        )
                    except Exception:
                        merged_removed = []
                    for entry in merged_removed:
                        epath = entry.get("path")
                        if not isinstance(epath, str) or not epath:
                            continue
                        sites = extra_by_path.setdefault(epath, set())
                        sites.update(
                            int(s)
                            for s in (entry.get("sites") or ())
                            if isinstance(s, int) and not isinstance(s, bool) and s > 0
                        )

            group_extra_callers = [
                {"path": p, "sites": sorted(sites)[:8]}
                for p, sites in sorted(extra_by_path.items())[:8]
            ]

            req_timeout = max(0.05, min(120.0, deadline - time.monotonic()))
            req_kwargs: dict[str, Any] = {
                "timeout": req_timeout,
                "warm_only": warm_only,
                "files": [{"path": item.rel, "text": after_texts[item.rel]} for item in group],
                "max_caller_files": 8,
            }
            if group_caller_positions:
                req_kwargs["caller_positions"] = group_caller_positions[:8]
            if group_extra_callers:
                req_kwargs["extra_callers"] = group_extra_callers[:8]

            try:
                report = lsp.semantic_request(
                    ws.root,
                    group[0].rel,
                    "shadow_diagnostics",
                    **req_kwargs,
                )
            except Exception as exc:
                limitations.append(f"shadow LSP unavailable for {lang}: {type(exc).__name__}")
                continue
            if report is None:
                limitations.append(f"LSP server cold for {lang} (warm-only)")
                continue

            answer = report.get("answer") if isinstance(report, dict) else None
            if not isinstance(answer, dict):
                limitations.append(f"shadow LSP returned invalid response for {lang}")
                continue

            reported_server = str(report.get("server") or server_name or "").strip()
            source_label = f"lsp:{reported_server}" if reported_server else "lsp"
            files_map = answer.get("files") if isinstance(answer.get("files"), dict) else {}

            for item in group:
                entry = files_map.get(item.rel)
                if not isinstance(entry, dict):
                    limitations.append(f"shadow LSP omitted diagnostics for {item.rel}")
                    continue
                after_raw = entry.get("after")
                if not isinstance(after_raw, dict) or not after_raw.get("fresh"):
                    reason = (
                        str(after_raw.get("reason") or "stale")
                        if isinstance(after_raw, dict)
                        else "unavailable"
                    )
                    limitations.append(f"shadow LSP diagnostics not fresh for {item.rel}: {reason}")
                    continue
                after_digest = after_raw.get("digest")
                if after_digest is not None and after_digest != after_shas[item.rel]:
                    limitations.append(f"shadow LSP digest mismatch for {item.rel}")
                    continue
                after_diags = _diagnostics_from_lsp_items(after_raw.get("items", []))
                after_snap = DiagnosticSnapshot(
                    source=source_label,
                    diagnostics=after_diags,
                    document_digest=after_digest or after_shas[item.rel],
                    version=after_raw.get("version"),
                    available=True,
                )
                before_raw = entry.get("before")
                before_avail = (
                    isinstance(before_raw, dict)
                    and before_raw.get("cached", True) is not False
                    and before_raw.get("fresh", True) is not False
                    and (
                        before_raw.get("digest") is None
                        or before_raw.get("digest") == before_shas[item.rel]
                    )
                )
                before_diags = (
                    _diagnostics_from_lsp_items(before_raw.get("items", []))
                    if before_avail
                    else ()
                )
                lsp_baseline = DiagnosticBaseline(
                    path=item.rel,
                    document_digest=before_shas[item.rel],
                    diagnostic_version=before_raw.get("version") if before_avail else None,
                    diagnostics=before_diags,
                    baseline_available=before_avail,
                    before_text_lines=tuple(before_texts[item.rel].splitlines()),
                )
                lsp_deltas[item.rel] = compute_diagnostic_delta(
                    after_snap,
                    lsp_baseline,
                    before_text=before_texts[item.rel],
                    after_text=after_texts[item.rel],
                    path=item.rel,
                )

            raw_callers = answer.get("callers")
            if isinstance(raw_callers, list):
                for entry in raw_callers:
                    if not isinstance(entry, dict):
                        continue
                    raw_path = entry.get("path")
                    if not isinstance(raw_path, str) or not raw_path:
                        continue
                    caller_rel = safe_workspace_rel(ws.root, raw_path, ws=ws)
                    if caller_rel is None or caller_rel in changed_paths_set:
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
                    c_baseline = DiagnosticBaseline(
                        path=caller_rel,
                        document_digest=before_raw.get("digest") if isinstance(before_raw, dict) else None,
                        diagnostics=before_diags,
                        baseline_available=before_avail,
                    )
                    c_delta = compute_diagnostic_delta(
                        after_diags,
                        c_baseline,
                        path=caller_rel,
                        baseline_available=before_avail,
                    )
                    issues = c_delta.introduced if c_delta.baseline_available else c_delta.reported
                    if not issues:
                        continue
                    if any(str(d.severity).lower() == "error" for d in issues):
                        has_caller_error = True
                    raw_sites = entry.get("sites") or []
                    sites = sorted({int(s) for s in raw_sites if isinstance(s, int) and s > 0})
                    row: dict[str, Any] = {
                        "path": caller_rel,
                        "sites": sites[:8],
                        "baselineAvailable": c_delta.baseline_available,
                        "introducedCount": len(c_delta.introduced),
                        "diagnostics": [_diagnostic_doc(d) for d in issues[:MAX_DIAGNOSTICS_PER_CALLER]],
                    }
                    if not c_delta.baseline_available:
                        row["reportedCount"] = len(c_delta.reported)
                    if len(issues) > MAX_DIAGNOSTICS_PER_CALLER:
                        row["omittedDiagnostics"] = len(issues) - MAX_DIAGNOSTICS_PER_CALLER
                    caller_impact_by_path.setdefault(caller_rel, row)

    # Merge builtin + shadow LSP deltas per file.
    fresh_deltas: dict[str, DiagnosticDelta | None] = {}
    for item in prepared:
        merged = merge_diagnostic_deltas(builtin_deltas.get(item.rel), lsp_deltas.get(item.rel))
        fresh_deltas[item.rel] = merged if merged.freshness == "fresh" else None

    # Concurrent disk-drift guard: verify no file changed on disk during preview.
    disk_drifted = False
    for item in prepared:
        try:
            if item.path.read_bytes() != item.before:
                disk_drifted = True
                break
        except OSError:
            disk_drifted = True
            break

    any_fresh = any(d is not None for d in fresh_deltas.values())
    any_error = any(d.has_errors for d in fresh_deltas.values() if d is not None) or has_caller_error
    if disk_drifted:
        speculative_status = "stale"
    elif any_error:
        speculative_status = "issues"
    elif any_fresh:
        speculative_status = "clean"
    else:
        speculative_status = "unavailable"

    total_diff_summary = {
        "files": len(prepared),
        "linesAdded": sum(s["linesAdded"] for s in file_diff_summaries.values()),
        "linesRemoved": sum(s["linesRemoved"] for s in file_diff_summaries.values()),
        "hunks": sum(s["hunks"] for s in file_diff_summaries.values()),
    }
    caller_impact_list = [caller_impact_by_path[k] for k in sorted(caller_impact_by_path)]
    all_signature_changes.sort(key=lambda ch: (str(ch.get("path", "")), str(ch.get("id", ""))))
    dedup_limitations = list(dict.fromkeys(limitations))

    file_rows: list[dict[str, Any]] = []
    for item in prepared:
        d = fresh_deltas[item.rel]
        file_outcome = (
            "stale"
            if disk_drifted
            else "issues"
            if (d is not None and d.has_errors)
            else "clean"
            if d is not None
            else "unavailable"
        )
        file_rows.append(
            _file_receipt(
                item,
                {"receiptId": None, "outcome": file_outcome},
                diff_summary=file_diff_summaries[item.rel],
                delta=d.to_dict(max_items=8) if d is not None else None,
            )
        )

    extra = {
        "speculative": True,
        "onDisk": False,
        "speculativeStatus": speculative_status,
        "diffSummary": total_diff_summary,
        "delta": _aggregate_delta_doc(fresh_deltas),
        "callerImpact": caller_impact_list,
        "signatureChanges": all_signature_changes,
        "limitations": dedup_limitations,
    }
    return extra, file_rows


def preview_edit_plan(
    ws: Workspace,
    store: Store,
    plan: dict[str, Any],
    *,
    speculative: bool = False,
    warm_only: bool = False,
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Preflight a plan and publish its complete current diff as a blob."""
    validated_timeout = _validate_preview_timeout(timeout)
    prepared = _prepare(ws, plan, "preview")
    diffs: list[str] = []
    try:
        for item in prepared:
            before = item.before.decode("utf-8").splitlines(keepends=True)
            after = item.after.decode("utf-8").splitlines(keepends=True)
            diffs.extend(
                difflib.unified_diff(
                    before, after, fromfile=f"a/{item.rel}", tofile=f"b/{item.rel}"
                )
            )
    except UnicodeDecodeError as e:  # should already have been rejected by _text_lines
        raise _refusal(plan, "preview", f"diff rendering failed: {e}") from None
    patch = "".join(diffs).encode("utf-8")
    blob = store.put_blob(patch)
    if not speculative:
        return {
            "schema": RECEIPT_SCHEMA,
            "operation": "preview",
            "planId": plan["id"],
            "outcome": "ready",
            "patch": f"blob:{blob}",
            "files": [_file_receipt(item) for item in prepared],
        }
    extra, file_rows = _speculative_preview_fields(
        ws,
        prepared,
        warm_only=warm_only,
        timeout=validated_timeout,
    )
    return {
        "schema": RECEIPT_SCHEMA,
        "operation": "preview",
        "planId": plan["id"],
        "outcome": "ready",
        "patch": f"blob:{blob}",
        **extra,
        "files": file_rows,
    }


def _stage(path: Path, data: bytes, mode: int) -> Path:
    fd, name = tempfile.mkstemp(prefix=".ctx-edit-", dir=path.parent)
    staged = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(staged, mode)
        return staged
    except Exception:
        staged.unlink(missing_ok=True)
        raise


def _apply_edit_plan(ws: Workspace, plan: dict[str, Any], *, attempt_key: str | None = None) -> dict[str, Any]:
    """Compare-and-swap every planned file, or refuse before source writes."""
    prepared = _prepare(ws, plan, "apply")
    # Capture these immediately before staging/writing.  The diagnostic layer
    # owns freshness evidence; this transaction owns write ordering.
    from ctx.edit_delta import (
        check_caller_impact,
        collect_pre_edit_lsp_callers,
        compute_diff_and_summary,
        diff_public_signatures,
        extract_public_symbols,
        make_lsp_diagnostic_provider,
        merge_diagnostic_deltas,
        merge_removed_symbol_callers,
        warm_cached_lsp_diagnostics,
    )
    from ctx.post_edit_diagnostics import (
        DiagnosticBaseline,
        DiagnosticSnapshot,
        builtin_syntax_snapshot_from_bytes,
        capture_baseline,
        compute_diagnostic_delta,
        verify_post_edit,
    )

    baselines: dict[str, DiagnosticBaseline] = {}
    before_texts: dict[str, str] = {}
    before_builtins: dict[str, DiagnosticSnapshot] = {}
    before_symbols: dict[str, list[dict[str, Any]]] = {}
    pre_edit_removed_callers: dict[str, list[dict[str, Any]]] = {}
    lsp_enabled_pre = os.environ.get("CTX_LSP", "").lower() not in {"off", "0", "false"}
    for item in prepared:
        b_text = item.before.decode("utf-8", "replace")
        a_text = item.after.decode("utf-8", "replace")
        before_texts[item.rel] = b_text
        b_sha = _sha(item.before).removeprefix("sha256:")
        warm_lsp = warm_cached_lsp_diagnostics(
            ws.root, item.rel, timeout=0.25, expected_digest=b_sha
        )
        baselines[item.rel] = capture_baseline(
            ws.root, item.rel, diagnostics=warm_lsp, before_text=b_text
        )
        before_builtins[item.rel] = builtin_syntax_snapshot_from_bytes(
            item.rel, item.before
        )
        before_symbols[item.rel] = extract_public_symbols(b_text, item.rel)
        if lsp_enabled_pre and before_symbols[item.rel]:
            try:
                planned_b = builtin_syntax_snapshot_from_bytes(item.rel, item.after)
                planned_syntax_err = planned_b.available and any(
                    str(d.severity).lower() == "error" for d in planned_b.diagnostics
                )
                if not planned_syntax_err:
                    planned_after_syms = extract_public_symbols(a_text, item.rel)
                    planned_changes = diff_public_signatures(
                        before_symbols[item.rel], planned_after_syms
                    )
                    removed_positions = [
                        ch["beforePos"]
                        for ch in planned_changes
                        if ch.get("afterPos") is None
                        and isinstance(ch.get("beforePos"), list)
                        and len(ch["beforePos"]) == 2
                    ]
                    if removed_positions:
                        pre_edit_removed_callers[item.rel] = collect_pre_edit_lsp_callers(
                            ws,
                            item.rel,
                            removed_positions,
                            exclude_paths=[p.rel for p in prepared],
                            timeout=0.35,
                        )
            except Exception:
                pass

    staged: dict[str, Path] = {}
    committed: list[_PreparedFile] = []
    try:
        for item in prepared:
            staged[item.rel] = _stage(item.path, item.after, item.mode)
        # Validate the entire set after all outputs are staged: no commit starts
        # with a target already known stale.
        for item in prepared:
            if item.path.read_bytes() != item.before:
                raise EditTransactionError(
                    f"{item.rel} changed during preflight; no files were written"
                )
        for item in prepared:
            # Narrow the unavoidable cooperative-CAS race further by checking
            # again directly before this file's rename.  An editor that ignores
            # the protocol can still race between this read and os.replace.
            if item.path.read_bytes() != item.before:
                raise EditTransactionError(f"{item.rel} changed during commit")
            # Rename first, forget second: popping before the rename left a
            # failed rename's temp file tracked by nothing.
            os.replace(staged[item.rel], item.path)
            del staged[item.rel]
            committed.append(item)
    except Exception as e:
        rollback_failed: list[str] = []
        for item in reversed(committed):
            try:
                # Do not overwrite a third party's post-commit change while
                # trying to recover from an internal multi-file failure.
                if item.path.read_bytes() == item.after:
                    restore = _stage(item.path, item.before, item.mode)
                    try:
                        os.replace(restore, item.path)
                    except Exception:
                        # _stage only unlinks on its own failure; a failed
                        # rename here left its temp file beside the target.
                        restore.unlink(missing_ok=True)
                        raise
                else:
                    rollback_failed.append(item.rel)
            except Exception:
                rollback_failed.append(item.rel)
        for temp in staged.values():
            temp.unlink(missing_ok=True)
        reason = str(e)
        if rollback_failed:
            reason += "; rollback could not safely restore: " + ", ".join(rollback_failed)
        raise _refusal(plan, "apply", reason) from None

    diagnostics: dict[str, dict[str, Any]] = {}
    file_deltas: dict[str, Any] = {}
    file_diff_summaries: dict[str, dict[str, int]] = {}
    patch_chunks: list[str] = []
    caller_impact_by_path: dict[str, dict[str, Any]] = {}
    from ctx.lsp import server_for
    from ctx.skeleton import language_for
    import time

    changed_paths = [item.rel for item in prepared]
    lsp_enabled = os.environ.get("CTX_LSP", "").lower() not in {"off", "0", "false"}
    diagnostic_deadline = time.monotonic() + 8

    for item in prepared:
        after_text = item.after.decode("utf-8", "replace")
        before_text = before_texts[item.rel]
        try:
            b_lines = before_text.splitlines(keepends=True)
            a_lines = after_text.splitlines(keepends=True)
            patch_chunks.extend(
                difflib.unified_diff(
                    b_lines, a_lines, fromfile=f"a/{item.rel}", tofile=f"b/{item.rel}"
                )
            )
            _, diff_summary = compute_diff_and_summary(before_text, after_text, item.rel)
        except Exception:
            diff_summary = {"linesAdded": 0, "linesRemoved": 0, "hunks": 0}
        file_diff_summaries[item.rel] = diff_summary

        captured_lsp: list[DiagnosticSnapshot] = []
        try:
            providers = []
            remaining = diagnostic_deadline - time.monotonic()
            if lsp_enabled and server_for(language_for(item.rel)):
                if remaining > 0.1:
                    raw_provider = make_lsp_diagnostic_provider(
                        ws.root,
                        timeout=min(2, remaining / 3),
                        changed_paths=changed_paths,
                    )

                    def _capturing_provider(
                        path: Path,
                        baseline: DiagnosticBaseline,
                        _fn=raw_provider,
                        _sink=captured_lsp,
                    ) -> DiagnosticSnapshot:
                        snap = _fn(path, baseline)
                        _sink.append(snap)
                        return snap

                    providers = [_capturing_provider]
                else:
                    providers = [
                        lambda path, baseline: DiagnosticSnapshot(
                            source="lsp",
                            available=False,
                            reason="transaction diagnostic budget exhausted",
                        )
                    ]
            diag_receipt = verify_post_edit(
                ws.root,
                item.rel,
                baselines[item.rel],
                run_builtin=True,
                persist=True,
                providers=providers,
                expected_digest=_sha(item.after).removeprefix("sha256:"),
            )
            diagnostics[item.rel] = diag_receipt

            # Compute deterministic line-shift-aware diagnostic delta from fresh checks.
            if diag_receipt.get("outcome") in {"clean", "issues"}:
                checks = diag_receipt.get("checks") or []
                builtin_delta = None
                if checks and checks[0].get("freshness") == "fresh":
                    pre_b = before_builtins[item.rel]
                    b_baseline = DiagnosticBaseline(
                        path=item.rel,
                        document_digest=baselines[item.rel].document_digest,
                        diagnostics=pre_b.diagnostics if pre_b.available else (),
                        baseline_available=pre_b.available,
                        before_text_lines=baselines[item.rel].before_text_lines,
                    )
                    after_b = builtin_syntax_snapshot_from_bytes(item.rel, item.after)
                    builtin_delta = compute_diagnostic_delta(
                        after_b,
                        b_baseline,
                        before_text=before_text,
                        after_text=after_text,
                        path=item.rel,
                    )

                lsp_delta = None
                if captured_lsp and len(checks) >= 2 and checks[1].get("freshness") == "fresh":
                    lsp_delta = compute_diagnostic_delta(
                        captured_lsp[0],
                        baselines[item.rel],
                        before_text=before_text,
                        after_text=after_text,
                        path=item.rel,
                    )
                file_deltas[item.rel] = merge_diagnostic_deltas(builtin_delta, lsp_delta)
        except Exception as e:
            # The source transaction has committed.  A diagnostic adapter
            # failure cannot honestly turn that into an apply refusal (nor can
            # it safely roll the user's change back), so disclose unavailable.
            diagnostics[item.rel] = {
                "receiptId": None,
                "outcome": "unavailable",
                "reason": f"diagnostic_error:{type(e).__name__}",
            }

        # 1-hop caller impact ONLY when public signatures/exports changed and
        # post-edit file parses cleanly.
        try:
            after_b_check = builtin_syntax_snapshot_from_bytes(item.rel, item.after)
            has_syntax_err = after_b_check.available and any(
                str(d.severity).lower() == "error" for d in after_b_check.diagnostics
            )
            remaining = diagnostic_deadline - time.monotonic()
            if lsp_enabled and not has_syntax_err and remaining > 0.1:
                after_syms = extract_public_symbols(after_text, item.rel)
                sig_changes = diff_public_signatures(before_symbols[item.rel], after_syms)
                if sig_changes:
                    positions = [
                        ch["afterPos"]
                        for ch in sig_changes
                        if isinstance(ch.get("afterPos"), list)
                        and len(ch["afterPos"]) == 2
                    ]
                    removed_changes = [
                        ch for ch in sig_changes if ch.get("afterPos") is None
                    ]
                    extra_callers = merge_removed_symbol_callers(
                        ws,
                        item.rel,
                        removed_changes,
                        captured_callers=pre_edit_removed_callers.get(item.rel),
                        exclude_paths=changed_paths,
                        scan_timeout_s=min(0.25, remaining),
                    )
                    if positions or extra_callers:
                        impacts = check_caller_impact(
                            ws,
                            item.rel,
                            positions,
                            extra_callers=extra_callers or None,
                            changed_paths=changed_paths,
                            warm_only=True,
                            timeout=min(1.5, remaining),
                        )
                        for row in impacts:
                            caller_impact_by_path.setdefault(row["path"], row)
        except Exception:
            pass

    total_diff_summary = {
        "files": len(prepared),
        "linesAdded": sum(s["linesAdded"] for s in file_diff_summaries.values()),
        "linesRemoved": sum(s["linesRemoved"] for s in file_diff_summaries.values()),
        "hunks": sum(s["hunks"] for s in file_diff_summaries.values()),
    }
    caller_impact_list = [
        caller_impact_by_path[k] for k in sorted(caller_impact_by_path)
    ]

    receipt: dict[str, Any] = {
        "schema": RECEIPT_SCHEMA,
        "workspaceId": ws.workspace_id,
        "operation": "apply",
        "planId": plan["id"],
        "outcome": "applied",
        "diffSummary": total_diff_summary,
        "delta": _aggregate_delta_doc(file_deltas),
        "callerImpact": caller_impact_list,
        "files": [
            _file_receipt(
                item,
                diagnostics[item.rel],
                diff_summary=file_diff_summaries[item.rel],
                delta=(
                    file_deltas[item.rel].to_dict(max_items=8)
                    if item.rel in file_deltas and file_deltas[item.rel] is not None
                    else None
                ),
            )
            for item in prepared
        ],
    }
    key = attempt_key if attempt_key is not None else os.environ.get("CTX_EDIT_ATTEMPT")
    if key:
        receipt["attemptKey"] = key
    # The write already succeeded. Evidence storage failure must stay distinct
    # from apply failure, and makes the result ineligible for prewalk.
    try:
        receipt_store = Store(ws.workspace_id, workspace_root=ws.root)
        try:
            if patch_chunks:
                receipt["patch"] = "blob:" + receipt_store.put_blob(
                    "".join(patch_chunks).encode("utf-8")
                )
            receipt["planRef"] = "blob:" + receipt_store.put_blob(canonical_json(plan))
            receipt["receiptRef"] = "blob:" + receipt_store.put_blob(canonical_json(receipt))
            try:
                from ctx.read_delta import SessionReadLedger

                sid = os.environ.get("CTX_SESSION_ID", "default")
                ledger = SessionReadLedger(ws.root, session_id=sid, ws=ws)
                for item in prepared:
                    if item.before != item.after:
                        b_blob = "blob:" + receipt_store.put_blob(item.before)
                        a_blob = "blob:" + receipt_store.put_blob(item.after)
                        ledger.note_edit(
                            item.rel,
                            before_sha256=_sha(item.before).removeprefix("sha256:"),
                            before_blob_ref=b_blob,
                            after_sha256=_sha(item.after).removeprefix("sha256:"),
                            after_blob_ref=a_blob,
                            total_lines=len(
                                item.after.decode("utf-8", "replace").splitlines()
                            ),
                            ws=ws,
                        )
            except Exception:
                pass
        finally:
            receipt_store.close()
    except Exception as exc:
        receipt["evidenceError"] = type(exc).__name__
    return receipt


def apply_edit_plan(ws: Workspace, plan: dict[str, Any], *, attempt_key: str | None = None) -> dict[str, Any]:
    """Apply with one shared telemetry record for CLI, SDK and expansion."""
    from ctx.edit_outcomes import record_anchored, refusal_outcome
    try:
        result = _apply_edit_plan(ws, plan, attempt_key=attempt_key)
    except EditTransactionError as exc:
        record_anchored(ws, plan, outcome=refusal_outcome(str(exc)))
        raise
    record_anchored(ws, plan, outcome="applied", receipt=result)
    return result


def replace_span(
    ws: Workspace,
    store: Store,
    ref: str,
    span: str,
    replacement: str,
    *,
    apply: bool = False,
    attempt_key: str | None = None,
    speculative: bool = False,
    warm_only: bool = False,
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Plan and preview/apply one anchored replacement without a JSON file.

    This is a local SDK mutation, subject to the same authority as ctx run.
    It does not expose writes through the retrieval MCP server.
    """
    if not apply:
        _validate_preview_timeout(timeout)
    edit = {"path": ref, "span": span, "replacement": replacement}
    if ref.startswith("snapshot:"):
        observation = store.get_manifest(ref.removeprefix("snapshot:"))
        edit.update(path=observation.get("path"), snapshot=ref)
    plan = create_edit_plan(ws, store, {"schema": REQUEST_SCHEMA, "edits": [edit]})
    plan_ref = "blob:" + store.put_blob(canonical_json(plan))
    if apply:
        result = apply_edit_plan(ws, plan, attempt_key=attempt_key)
    else:
        result = preview_edit_plan(
            ws,
            store,
            plan,
            speculative=speculative,
            warm_only=warm_only,
            timeout=timeout,
        )
    return {**result, "planRef": plan_ref}


def load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise EditTransactionError(f"cannot read JSON from {path.name}: {e}") from None
    if not isinstance(value, dict):
        raise EditTransactionError(f"{path.name} must contain a JSON object")
    return value


def write_json(path: Path, value: dict[str, Any]) -> None:
    """Atomically write a human-reviewable JSON artifact."""
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = _stage(path, (json.dumps(value, indent=2, sort_keys=True) + "\n").encode(), 0o100600)
    os.replace(staged, path)


__all__ = [
    "REQUEST_SCHEMA",
    "PLAN_SCHEMA",
    "RECEIPT_SCHEMA",
    "EditTransactionError",
    "create_edit_plan",
    "validate_plan",
    "preview_edit_plan",
    "apply_edit_plan",
    "load_json",
    "write_json",
]
