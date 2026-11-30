"""Epoch checkpoints (SPEC §14).

A checkpoint freezes task state — goal, decisions, hypotheses, evidence
handles with exact coordinates, attempted searches, file status, and
optional pinned edit diffs — into a content-addressed manifest whose
referenced artifacts are pinned against garbage collection. A new
conversation (cache epoch) starts from the rendered document; the old
transcript and ledger stay immutable.
"""

from __future__ import annotations

import re
from typing import Any

from ctx.refs import RefError, parse_ref
from ctx.store import Store
from ctx.textutil import sanitize_for_model, short_id
from ctx.workspace import Workspace


def _one_line(value: str) -> str:
    return " ".join(value.split())


def _format_diagnostic_delta(delta: Any) -> str:
    if delta is None:
        return ""
    if isinstance(delta, str):
        return _one_line(delta)
    if isinstance(delta, dict):
        parts = [f"{_one_line(str(k))}={_one_line(str(v))}" for k, v in sorted(delta.items())]
        return ", ".join(parts)
    return _one_line(str(delta))


def _resolve_edit_diffs(
    store: Store,
    ws: Workspace,
    edit_diffs: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    resolved: list[dict[str, Any]] = []
    for item in edit_diffs or []:
        if not isinstance(item, dict):
            raise RefError(f"checkpoint edit_diff must be a mapping, got {type(item).__name__}")
        raw_path = item.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise RefError(f"checkpoint edit_diff requires a non-empty 'path': {item!r}")
        entry: dict[str, Any] = {"path": _one_line(raw_path)}

        raw_ref = item.get("diffRef")
        if raw_ref is None and "diff_ref" in item:
            raw_ref = item.get("diff_ref")
        if raw_ref is not None and str(raw_ref).strip():
            ref_text = str(raw_ref).strip()
            try:
                ref = parse_ref(ref_text)
            except RefError as e:
                raise RefError(f"checkpoint edit_diff diffRef {ref_text!r}: {e}") from e
            if ref.kind != "blob" or not ref.id:
                raise RefError(
                    f"checkpoint edit_diff diffRef must be blob:<id>, got {ref_text!r}"
                )
            from ctx._retrieval.common import _routed_workspace

            with _routed_workspace(store, ws, ref) as (ev_store, _ev_ws):
                full = ev_store.resolve_id(ref.id, kinds=("blob",))
                ev_store.pin(full)  # survives gc for the life of the checkpoint
            canonical_ref = f"blob:{full[:12]}"
            if ref.workspace_alias:
                canonical_ref = f"ws:{ref.workspace_alias}/{canonical_ref}"
            entry["diffRef"] = canonical_ref

        summary = item.get("summary")
        if isinstance(summary, str) and summary.strip():
            entry["summary"] = _one_line(summary)

        diag = item.get("diagnosticDelta")
        if diag is None and "diagnostic_delta" in item:
            diag = item.get("diagnostic_delta")
        if diag is not None:
            if isinstance(diag, str):
                cleaned = _one_line(diag)
                if cleaned:
                    entry["diagnosticDelta"] = cleaned
            elif isinstance(diag, dict):
                if diag:
                    entry["diagnosticDelta"] = {str(k): v for k, v in sorted(diag.items())}
            else:
                entry["diagnosticDelta"] = diag

        resolved.append(entry)
    return resolved


def create_checkpoint(
    store: Store,
    ws: Workspace,
    *,
    goal: str,
    state: str | None = None,
    decisions: list[str] | None = None,
    hypotheses: list[str] | None = None,
    evidence: list[str] | None = None,
    attempted: list[str] | None = None,
    files: list[str] | None = None,
    edit_diffs: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """Returns (checkpoint_id, rendered document)."""
    resolved_evidence: list[dict[str, str]] = []
    for item in evidence or []:
        # "run:abc123#stdout L100:120  note text" — first token is the ref.
        parts = item.split(None, 1)
        if not parts:
            continue  # blank/whitespace-only evidence line: skip, don't crash
        ref_text = parts[0]
        note = parts[1] if len(parts) > 1 else ""
        try:
            ref = parse_ref(ref_text)
        except RefError as e:
            raise RefError(f"checkpoint evidence {item!r}: {e}") from e
        if ref.id:
            from ctx._retrieval.common import _routed_workspace

            with _routed_workspace(store, ws, ref) as (ev_store, _ev_ws):
                full = ev_store.resolve_id(ref.id)
                ev_store.pin(full)  # survives gc for the life of the checkpoint
            # parse_ref lower-cases the id; ref_text is what the user TYPED,
            # and the ref grammar accepts [0-9a-fA-F]. A case-sensitive
            # replace therefore no-opped on `run:6A1B3F5B#stdout`, silently
            # freezing an unexpanded abbreviation into a checkpoint whose
            # whole promise is exact coordinates. Matched case-insensitively,
            # against the text as typed.
            ref_text = re.sub(
                re.escape(ref.id), full[:12], ref_text, count=1, flags=re.IGNORECASE
            )
        resolved_evidence.append({"ref": ref_text, "note": note})

    resolved_edit_diffs = _resolve_edit_diffs(store, ws, edit_diffs)

    manifest: dict[str, Any] = {
        "schema": "ctx.checkpoint/v1",
        "workspaceId": ws.workspace_id,
        "goal": goal,
        "state": state or "",
        "decisions": list(decisions or []),
        "hypotheses": list(hypotheses or []),
        "evidence": resolved_evidence,
        "attempted": list(attempted or []),
        "files": list(files or []),
        "source": {"gitHead": ws.git.head if ws.git else None},
    }
    if resolved_edit_diffs:
        manifest["editDiffs"] = resolved_edit_diffs
    cp_id = store.put_manifest(manifest, kind="checkpoint")
    store.pin(cp_id)
    return cp_id, render_checkpoint(ws, cp_id, manifest)


def render_checkpoint(ws: Workspace, cp_id: str, manifest: dict[str, Any]) -> str:
    if manifest.get("schema") != "ctx.checkpoint/v1" or "goal" not in manifest:
        raise RefError(
            f"expected checkpoint:<id> (ctx.checkpoint/v1), got {manifest.get('schema') or 'unknown'!r}"
        )
    lines = [f"[ctx checkpoint:{short_id(cp_id)}]"]
    lines.append(f"goal: {manifest['goal']}")
    if manifest.get("state"):
        lines.append(f"state: {manifest['state']}")
    for title, key in (
        ("decisions", "decisions"),
        ("open hypotheses", "hypotheses"),
        ("attempted (incl. negative searches)", "attempted"),
        ("files changed / verification", "files"),
    ):
        items = manifest.get(key) or []
        if items:
            lines.append(f"{title}:")
            lines.extend(f"  - {item}" for item in items)
    edit_diffs = manifest.get("editDiffs") or []
    if edit_diffs:
        lines.append("edit diffs (pinned):")
        for ed in edit_diffs:
            if not isinstance(ed, dict):
                continue
            path = _one_line(str(ed.get("path") or ""))
            ref = _one_line(str(ed.get("diffRef") or ""))
            summary = _one_line(str(ed.get("summary") or ""))
            diag = _format_diagnostic_delta(ed.get("diagnosticDelta"))
            row = f"  - {path}" if path else "  -"
            if ref:
                row += f" ({ref})"
            if summary:
                row += f" — {summary}"
            if diag:
                row += f" [diag: {diag}]"
            lines.append(row)
    ev = manifest.get("evidence") or []
    if ev:
        lines.append("evidence (pinned):")
        for e in ev:
            note = f"  — {e['note']}" if e.get("note") else ""
            lines.append(f"  - {e['ref']}{note}")
    head = (manifest.get("source") or {}).get("gitHead")
    if head:
        lines.append(f"git: HEAD {head[:12]}")
    lines.append(
        "resume: start a new conversation from this document; "
        "retrieve evidence with ctx get/search on the handles above."
    )
    text, _ = sanitize_for_model("\n".join(lines), ws.config.redaction)
    return text


def show_checkpoint(store: Store, ws: Workspace, cp_ref: str) -> str:
    from ctx._retrieval.common import _routed_workspace

    ref = parse_ref(cp_ref)
    if ref.kind != "checkpoint":
        raise RefError(f"expected checkpoint:<id>, got {cp_ref!r}")
    with _routed_workspace(store, ws, ref) as (target_store, target_ws):
        manifest = target_store.get_manifest(ref.id or "")
        if manifest.get("schema") != "ctx.checkpoint/v1" or "goal" not in manifest:
            raise RefError(
                f"expected checkpoint:<id> (ctx.checkpoint/v1), got {manifest.get('schema') or 'unknown'!r}"
            )
        return render_checkpoint(
            target_ws, str(manifest["id"]).removeprefix("sha256:"), manifest
        )
