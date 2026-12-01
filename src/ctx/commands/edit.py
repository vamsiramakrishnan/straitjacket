"""The addressable edit transaction CLI: plan, preview, apply."""

from __future__ import annotations

import sys


def _confine_output_path(ws, raw_path: str):
    from ctx.edit_transactions import EditTransactionError

    dest = ws.confine(raw_path)
    rel_asked = ws.relativize_as_asked(raw_path)
    rel_real = ws.relativize(dest)
    if ws.is_ignored(rel_asked) or ws.is_ignored(rel_real):
        raise EditTransactionError(
            f"output path excluded by policy: {rel_asked}",
            code="excluded_path",
        )
    return dest


def cmd_edit(ws, ns) -> int:
    import json

    from ctx.edit_transactions import (
        EditTransactionError,
        apply_edit_plan,
        create_edit_plan,
        load_json,
        preview_edit_plan,
        replace_span,
        write_json,
    )
    from ctx.store import Store

    store = Store(
        ws.workspace_id,
        retention_days=ws.config.store.retention_days,
        workspace_root=ws.root,
    )
    from ctx.edit_verification import Check, VerificationError, verify_edit
    from ctx.astgrep import EngineMissing, RewriteError

    try:
        if ns.edit_cmd == "advise":
            from ctx.edit_policy import choose_format, choose_prewalk, load_rows
            rows = load_rows(ws.confine(ns.file, must_exist=True))
            if ns.strategy == "prewalk":
                if not ns.executor_model:
                    raise VerificationError("prewalk advice requires --executor-model")
                decision = choose_prewalk(rows, guide_model=ns.model,
                                          executor_model=ns.executor_model, shape=ns.shape)
            else:
                decision = choose_format(rows, model=ns.model, shape=ns.shape)
            print(json.dumps(decision, sort_keys=True, separators=(",", ":")))
            return 0
        if ns.edit_cmd == "expand":
            from ctx.edit_expansion import plan_expansion
            result = plan_expansion(ws, store, ns.verification, pattern=ns.pattern,
                                    replacement=ns.replacement, language=ns.lang, glob=ns.glob)
            if ns.receipt:
                write_json(_confine_output_path(ws, ns.receipt), result)
            _emit_result(ws, store, result)
            return 0
        if ns.edit_cmd == "handoff":
            from ctx.prewalk import create_handoff
            state = load_json(ws.confine(ns.state, must_exist=True))
            result = create_handoff(ws, store, ns.verification, state)
            print(result["signal"])
            return 0
        if ns.edit_cmd == "verify":
            command = list(ns.command)
            if command and command[0] == "--":
                command.pop(0)
            result = verify_edit(ws, store, ns.ref,
                                 [Check(ns.kind, tuple(command), ns.timeout)], witnesses=ns.witness)
            if ns.receipt:
                write_json(_confine_output_path(ws, ns.receipt), result)
            _emit_result(ws, store, result)
            return 0 if result["outcome"] == "passed" else 3
        if ns.edit_cmd == "replace":
            replacement_path = ws.confine(ns.replacement_file, must_exist=True)
            if ws.is_ignored(ws.relativize(replacement_path)):
                raise EditTransactionError("replacement file excluded by policy")
            result = replace_span(
                ws,
                store,
                ns.ref,
                ns.lines,
                replacement_path.read_text(encoding="utf-8"),
                apply=ns.apply,
                speculative=bool(getattr(ns, "speculative", False)),
                warm_only=bool(getattr(ns, "warm_only", False)),
                timeout=float(getattr(ns, "timeout", 4.0) or 4.0),
            )
            if ns.receipt:
                write_json(_confine_output_path(ws, ns.receipt), result)
            _emit_result(ws, store, result, ns=ns)
            return 0
        if ns.edit_cmd in {"preview", "apply"} and ns.file.startswith("blob:"):
            from ctx.edit_verification import read_evidence
            value = read_evidence(store, ns.file, "ctx.edit-plan/v1")
        else:
            source = ws.confine(ns.file, must_exist=True)
            value = load_json(source)
        if ns.edit_cmd == "plan":
            destination = _confine_output_path(ws, ns.out)
            result = create_edit_plan(ws, store, value)
            write_json(destination, result)
            print(
                f"[ctx edit · planned] {len(result['edits'])} edit(s) · "
                f"plan {result['id']} · wrote {ws.relativize_as_asked(ns.out)}"
            )
            return 0
        if ns.edit_cmd == "preview":
            result = preview_edit_plan(
                ws,
                store,
                value,
                speculative=bool(getattr(ns, "speculative", False)),
                warm_only=bool(getattr(ns, "warm_only", False)),
                timeout=float(getattr(ns, "timeout", 4.0) or 4.0),
            )
        else:
            result = apply_edit_plan(ws, value)
        if ns.receipt:
            write_json(_confine_output_path(ws, ns.receipt), result)
        _emit_result(ws, store, result, ns=ns)
        return 0
    except (VerificationError, RewriteError, EngineMissing) as e:
        print(f"ctx edit: {e}", file=sys.stderr)
        return 2
    except EditTransactionError as e:
        receipt_path = getattr(ns, "receipt", None)
        if receipt_path and e.receipt is not None:
            try:
                write_json(_confine_output_path(ws, receipt_path), e.receipt)
            except Exception as receipt_err:
                print(f"ctx edit: {receipt_err}", file=sys.stderr)
        print(f"ctx edit: {e}", file=sys.stderr)
        return 2
    finally:
        store.close()


__all__ = ["cmd_edit"]


def _emit_result(ws, store, result, *, ns=None):
    """Preserve full receipts; bound only their model-visible projection."""
    import json
    from ctx.store import canonical_json
    from ctx.textutil import estimate_tokens, redact_strings, sanitize_for_model
    from ctx.wire import encode_cx1, resolve_wire_mode

    mode = resolve_wire_mode(
        getattr(ns, "wire", None) if ns is not None else None,
        compact=bool(getattr(ns, "compact", False)) if ns is not None else False,
    )
    raw = canonical_json(result)
    if mode == "cx1":
        safe_obj = redact_strings(result, ws.config.redaction)
        text = encode_cx1(safe_obj, sort_keys=True)
    else:
        text, _ = sanitize_for_model(raw.decode("utf-8"), ws.config.redaction)
    if estimate_tokens(len(text.encode("utf-8"))) > ws.config.budgets.result_tokens:
        ref = "blob:" + store.put_blob(raw)
        compact = {"outcome": result.get("outcome"), "receiptRef": ref,
                   "omittedBytes": len(raw), "files": len(result.get("files", [])),
                   "next": f"ctx get {ref}"}
        if mode == "cx1":
            text = encode_cx1(compact, sort_keys=True)
        else:
            text = json.dumps(compact, sort_keys=True, separators=(",", ":"))
    print(text)
