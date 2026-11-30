"""Opt-in, workspace-bound MCP edits using the existing transaction engine."""
from __future__ import annotations

import json
from pathlib import Path

TOOL_SCHEMA = {
    "name": "ctx_edit",
    "description": "Verified edits. plan seals anchored edits and previews a patch; apply uses its planRef. replace previews one anchored span (apply=true writes). rewrite previews a structural multi-file change; rewrite_apply uses that preview's receiptRef. No shell execution. Fetch full receipts/patches with ctx get.",
    "inputSchema": {
        "type": "object", "required": ["op"], "additionalProperties": False,
        "properties": {
            "op": {"enum": ["plan", "apply", "replace", "rewrite", "rewrite_apply"]},
            "workspace": {"type": "string", "description": "Must equal the server's configured workspace"},
            "request": {"type": "object", "description": "ctx.edit-request/v1: schema plus edits [{path, span:'A:B@anchor', replacement}]"},
            "planRef": {"type": "string"}, "receiptRef": {"type": "string"},
            "ref": {"type": "string"}, "span": {"type": "string"},
            "replacement": {"type": "string"}, "pattern": {"type": "string"},
            "language": {"type": "string"}, "glob": {"type": "string"},
            "apply": {"type": "boolean", "default": False},
        },
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
}


def _json_str_bytes(value: str) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _clip_diff_for_budget(diff_text: str, max_bytes: int, patch_ref: str) -> str:
    """Clip a unified diff deterministically so its JSON string fits ``max_bytes``."""
    if max_bytes <= 0 or not diff_text:
        return ""
    if _json_str_bytes(diff_text) <= max_bytes:
        return diff_text
    lines = diff_text.splitlines()
    kept: list[str] = []
    for idx, line in enumerate(lines):
        remaining = len(lines) - (idx + 1)
        tail = (
            f"\n... (+{remaining} diff line(s) omitted; ctx get {patch_ref})"
            if remaining > 0
            else ""
        )
        candidate = "\n".join([*kept, line]) + tail
        if _json_str_bytes(candidate) > max_bytes:
            break
        kept.append(line)
    omitted = len(lines) - len(kept)
    if kept:
        suffix = (
            f"\n... (+{omitted} diff line(s) omitted; ctx get {patch_ref})"
            if omitted > 0
            else ""
        )
        out = "\n".join(kept) + suffix
        if _json_str_bytes(out) <= max_bytes:
            return out
    fallback = f"... ({len(lines)} diff line(s) omitted; ctx get {patch_ref})"
    return fallback if _json_str_bytes(fallback) <= max_bytes else ""


def _read_sanitized_patch(store, result: dict, redaction) -> tuple[str, str | None]:
    from ctx.textutil import sanitize_for_model

    patch_ref = result.get("patch") or result.get("patch_blob")
    if not isinstance(patch_ref, str) or not patch_ref.startswith("blob:"):
        return "", None
    try:
        raw_patch = store.get_blob(patch_ref[5:])
    except Exception:
        return "", patch_ref
    if not raw_patch or b"\x00" in raw_patch[:8192]:
        return "", patch_ref
    # Bound decoding on huge patches before line-clipping.
    truncated_tail = len(raw_patch) > 65536
    sample = raw_patch[:65536].decode("utf-8", "replace")
    if truncated_tail:
        sample = sample.rsplit("\n", 1)[0] + f"\n... (patch exceeds 64 KiB; ctx get {patch_ref})"
    clean, _ = sanitize_for_model(sample, redaction)
    return clean.strip("\n"), patch_ref


def _dumps_compact(obj: dict) -> str:
    return json.dumps(obj, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


def _byte_len(obj: dict) -> int:
    return len(_dumps_compact(obj).encode("utf-8"))


def dispatch(args: dict, root: str) -> str:
    from ctx.mcp import _resolve_cached
    from ctx.edit_transactions import create_edit_plan, preview_edit_plan, apply_edit_plan, replace_span
    from ctx.edit_verification import read_evidence
    from ctx.store import canonical_json
    from ctx.textutil import sanitize_for_model

    if not isinstance(args, dict):
        raise ValueError("ctx_edit arguments must be an object")
    ws, store = _resolve_cached(root)
    if args.get("workspace") and Path(args["workspace"]).resolve() != ws.root.resolve():
        raise ValueError("ctx_edit cannot change the server's workspace")

    def required(name):
        value = args.get(name)
        if not isinstance(value, str) or not value:
            raise ValueError(f"ctx_edit {args.get('op')} requires {name}")
        return value

    op = args.get("op")
    if op == "plan":
        plan = create_edit_plan(ws, store, args.get("request") or {})
        plan_ref = "blob:" + store.put_blob(canonical_json(plan))
        result = {**preview_edit_plan(ws, store, plan), "planRef": plan_ref}
    elif op == "apply":
        plan = read_evidence(store, required("planRef"), "ctx.edit-plan/v1")
        result = apply_edit_plan(ws, plan)
    elif op == "replace":
        replacement = args.get("replacement")
        if not isinstance(replacement, str) or type(args.get("apply", False)) is not bool:
            raise ValueError("replacement must be text and apply must be boolean")
        result = replace_span(ws, store, required("ref"), required("span"), replacement,
                              apply=args.get("apply", False))
    elif op == "rewrite":
        from ctx.astgrep import rewrite_preview
        replacement = args.get("replacement")
        if not isinstance(replacement, str):
            raise ValueError("replacement must be text")
        rows, meta = rewrite_preview(ws, store, required("pattern"), replacement,
                                     language=args.get("language"), glob=args.get("glob"))
        result = {"schema": "ctx.mcp-rewrite-preview/v1", "workspace": str(ws.root),
                  "outcome": "preview", "files": rows, **meta}
    elif op == "rewrite_apply":
        from ctx.astgrep import rewrite_apply
        preview = read_evidence(store, required("receiptRef"), "ctx.mcp-rewrite-preview/v1")
        if preview.get("workspace") != str(ws.root) or preview.get("preview_omitted", 0):
            raise ValueError("rewrite apply requires a complete preview from this workspace; narrow the pattern/glob")
        rows, meta = rewrite_apply(ws, store, preview.get("patch_blob"), preview.get("generation"))
        result = {"outcome": "applied", "files": rows, **meta}
    else:
        raise ValueError(f"unknown ctx_edit operation: {op}")

    raw = canonical_json(result)
    receipt = "blob:" + store.put_blob(raw)
    text, _ = sanitize_for_model(raw.decode("utf-8"), ws.config.redaction)
    sanitized_result = json.loads(text)
    diff_text, patch_ref = _read_sanitized_patch(store, result, ws.config.redaction)
    limit = min(4096, ws.config.budgets.result_tokens * 4)

    full_payload = {**sanitized_result, "receiptRef": receipt}
    if _byte_len(full_payload) <= limit:
        if diff_text and patch_ref and "diff" not in full_payload:
            remaining = limit - _byte_len(full_payload) - 24
            if remaining >= 80:
                clipped = _clip_diff_for_budget(diff_text, min(remaining, 1500), patch_ref)
                if clipped:
                    candidate = {**full_payload, "diff": clipped}
                    if _byte_len(candidate) <= limit:
                        full_payload = candidate
        return _dumps_compact(full_payload)

    # Compact budgeted projection: preserve receiptRef, diagnostic delta,
    # callerImpact, diffSummary, and a concise diff strictly within limit.
    compact: dict = {
        "outcome": sanitized_result.get("outcome"),
        "receiptRef": receipt,
        "omittedBytes": len(raw),
        "next": f"ctx get {receipt}",
        **{k: sanitized_result[k] for k in ("planRef", "patch", "patch_blob") if k in sanitized_result},
    }
    if "diffSummary" in sanitized_result:
        candidate = {**compact, "diffSummary": sanitized_result["diffSummary"]}
        if _byte_len(candidate) <= limit:
            compact = candidate
    if "delta" in sanitized_result and isinstance(sanitized_result["delta"], dict):
        full_delta = sanitized_result["delta"]
        candidate = {**compact, "delta": full_delta}
        if _byte_len(candidate) <= limit:
            compact = candidate
        else:
            slim_delta = {
                k: full_delta[k]
                for k in (
                    "baselineAvailable",
                    "introducedCount",
                    "resolvedCount",
                    "preExistingCount",
                    "reportedCount",
                )
                if k in full_delta
            }
            slim_delta["omitted"] = True
            candidate = {**compact, "delta": slim_delta}
            if _byte_len(candidate) <= limit:
                compact = candidate
    if sanitized_result.get("callerImpact"):
        impact = sanitized_result["callerImpact"]
        candidate = {**compact, "callerImpact": impact}
        if _byte_len(candidate) <= limit:
            compact = candidate
        else:
            candidate = {**compact, "callerImpactCount": len(impact)}
            if _byte_len(candidate) <= limit:
                compact = candidate
    if diff_text and patch_ref:
        remaining = limit - _byte_len(compact) - 24
        if remaining >= 80:
            clipped = _clip_diff_for_budget(diff_text, remaining, patch_ref)
            if clipped:
                candidate = {**compact, "diff": clipped}
                if _byte_len(candidate) <= limit:
                    compact = candidate
    return _dumps_compact(compact)
