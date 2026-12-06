"""Keep-track and upkeep verbs: init · doctor · gc · pin ·
checkpoint · debt · gain · policy."""

from __future__ import annotations

import sys


def cmd_init(ws, ns) -> int:
    from ctx.installer import init_workspace

    print("\n".join(init_workspace(ws.root)) or "nothing to do")
    # Writing two config files is not a result a user can feel. Say what
    # it bought them and where to go next, so init is never a dead end.
    print()
    print("This repo now has ctx settings (edit ctx.toml to tune budgets).")
    print("Next:")
    print("  ctx setup        hook ctx into the agents you have installed")
    print("  ctx run -- pytest -q  try it on something noisy")
    return 0


def cmd_doctor(ws, ns) -> int:
    from ctx.commands.emit import emit_structured
    from ctx.installer import doctor_checks, doctor_report
    from ctx.workspace import _git_common_repo_root

    if getattr(ns, "as_json", False):
        checks = doctor_checks(ws, antigravity=ns.antigravity)
        common_root = _git_common_repo_root(ws.root)
        linked = common_root is not None and common_root.resolve() != ws.root.resolve()
        ok = all(item_ok for _, item_ok, _ in checks)
        doc = {
            "schema": "ctx.doctor/v1",
            "ok": ok,
            "workspace_id": ws.workspace_id,
            "worktree": "linked" if linked else "primary",
            "checks": [
                {"name": name, "ok": item_ok, "detail": detail}
                for name, item_ok, detail in checks
            ],
        }
        print(emit_structured(doc, ns=ns, indent=2, sort_keys=True))
        return 0 if ok else 1

    report = doctor_report(ws, antigravity=ns.antigravity)
    print(report)
    return 0 if "PROBLEMS" not in report.splitlines()[0] else 1


def cmd_gc(ws, ns) -> int:
    from ctx import bounds
    from ctx.store import Store

    store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
    try:
        # bounds.explicit, not `or`: --retention-days 0 means collect everything
        # already expired. `or` made the one spelling that means 'now' the one
        # spelling that silently did nothing.
        days = int(bounds.explicit(ns.retention_days, ws.config.store.retention_days))
        # An explicitly supplied horizon is the user overriding the configured
        # policy, so it outranks the retention leases that policy minted.
        result = store.gc(days, override_retention=ns.retention_days is not None)
        print(
            f"gc: removed {result['blobs_removed']} blobs, "
            f"{result['manifests_removed']} manifests (retention {days}d)"
        )
        return 0
    finally:
        store.close()


def cmd_pin(ws, ns) -> int:
    from ctx.commands.retrieve import _bad_input_errors, _fail
    from ctx.refs import parse_ref
    from ctx.store import Store

    store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
    try:
        try:
            ref = parse_ref(ns.ref)
            store.pin(ref.id or "")
        except _bad_input_errors() as e:
            # `pin` takes the same handles as `get`; it owes the same attributed
            # message and the same exit code (docs/CLI.md, "Exit codes").
            return _fail("pin", e)
        print(f"pinned {ref.display()}")
        return 0
    finally:
        store.close()


def cmd_checkpoint(ws, ns) -> int:
    from ctx.checkpoint import create_checkpoint, show_checkpoint
    from ctx.commands._errors import bad_input_errors, fail
    from ctx.store import Store

    store = Store(
        ws.workspace_id,
        retention_days=ws.config.store.retention_days,
        workspace_root=ws.root,
    )
    try:
        if ns.show:
            # `--show` takes the same handles as `get`, so it owes the same
            # attributed message and the same exit code. Without this an
            # unresolvable checkpoint fell through to cli.py's blanket handler
            # and exited 1 -- indistinguishable, to a calling script, from ctx
            # itself failing -- while the identical mistake through `ctx get`
            # exited 2 as documented.
            try:
                print(show_checkpoint(store, ws, ns.show))
            except bad_input_errors() as e:
                return fail("checkpoint", e)
            return 0
        if not ns.goal:
            print("ctx checkpoint: --goal is required (or --show <checkpoint:id>)", file=sys.stderr)
            return 2
        try:
            _, doc = create_checkpoint(
                store,
                ws,
                goal=ns.goal,
                state=ns.state,
                decisions=ns.decisions,
                hypotheses=ns.hypotheses,
                evidence=ns.evidence,
                attempted=ns.attempted,
                files=ns.files,
            )
        except bad_input_errors() as e:
            return fail("checkpoint", e)
        print(doc)
        return 0
    finally:
        store.close()


def cmd_debt(ws, ns) -> int:
    """`ctx debt add|list|resolve` — track work deliberately deferred."""
    from ctx import debt as _debt

    if ns.debt_cmd == "add":
        eid = _debt.add(ws.root, ns.note, ref=ns.ref)
        print(f"declared: {eid}")
        return 0
    if ns.debt_cmd == "resolve":
        ok = _debt.resolve(ws.root, ns.id)
        if ok:
            print("resolved")
            return 0
        print(f"ctx debt: unknown debt id: {ns.id}", file=sys.stderr)
        return 1
    from ctx.textutil import model_visible

    # Notes stored by an earlier call are model-visible content now.
    print(model_visible(_debt.render(ws.root), ws.config.redaction))
    return 0


def _is_non_byte_plan_receipt(ev: dict) -> bool:
    """True for resolver.py `op == "plan"` receipts that carry no byte counts."""
    return (
        str(ev.get("op") or "?") == "plan"
        and "raw_bytes" not in ev
        and "emitted_bytes" not in ev
    )


def _local_midnight_epoch(now: float) -> float:
    import datetime as _dt

    dt = _dt.datetime.fromtimestamp(now)
    return dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


_MAX_GAIN_BYTES = 10**18


def _parse_ts(value) -> float | None:
    import math as _math

    if isinstance(value, bool) or value is None:
        return None
    if not isinstance(value, (int, float, str)):
        return None
    try:
        val = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return val if _math.isfinite(val) else None


def _parse_byte_count(value) -> int | None:
    import math as _math

    if value is None:
        return 0
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= _MAX_GAIN_BYTES else None
    if isinstance(value, float):
        if not _math.isfinite(value) or value < 0 or value > _MAX_GAIN_BYTES:
            return None
        try:
            parsed = int(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return parsed if 0 <= parsed <= _MAX_GAIN_BYTES else None
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            parsed = int(s)
        except (TypeError, ValueError, OverflowError):
            return None
        return parsed if 0 <= parsed <= _MAX_GAIN_BYTES else None
    return None


def _render_bar(pct: float, width: int = 16) -> str:
    clamped = max(0.0, min(100.0, float(pct)))
    filled = max(0, min(width, round(clamped * width / 100.0)))
    return "█" * filled + "░" * (width - filled)


def _finalize_gain_bucket(
    events: int,
    raw_bytes: int,
    emitted_bytes: int,
    rate_in: float,
    rate_cached: float,
) -> dict:
    saved_bytes = max(0, raw_bytes - emitted_bytes)
    saved_pct = round((saved_bytes / raw_bytes) * 100.0, 1) if raw_bytes > 0 else 0.0
    est_tokens_saved = saved_bytes // 4
    return {
        "events": events,
        "raw_bytes": raw_bytes,
        "emitted_bytes": emitted_bytes,
        "saved_bytes": saved_bytes,
        "saved_pct": saved_pct,
        "est_tokens_saved": est_tokens_saved,
        "est_spend_avoided_usd": round(est_tokens_saved * rate_in / 1e6, 4),
        "est_spend_avoided_cached_usd": round(est_tokens_saved * rate_cached / 1e6, 4),
    }


def _load_telemetry_entries(path) -> list[dict]:
    import json as _json

    if not path.is_file():
        return []
    entries: list[dict] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            ev = _json.loads(line)
        except _json.JSONDecodeError:
            continue
        if isinstance(ev, dict):
            entries.append(ev)
    return entries


def _summarize_gain_events(
    entries,
    *,
    now: float | None = None,
    price=None,
    model: str | None = None,
) -> dict:
    """Aggregate byte-bearing telemetry rows into Today / Last 7 days / All time
    windows and per-verb totals with dual input/cache-read USD bounds."""
    import time as _time

    from ctx import pricing

    ref_now = _time.time() if now is None else float(now)
    midnight_ts = _local_midnight_epoch(ref_now)
    cutoff_7d = ref_now - 7 * 86400
    max_window_ts = ref_now + 3600.0

    resolved_price = price if price is not None else pricing.price_for(model or "")
    rate_in = float(resolved_price.input)
    rate_cached = float(resolved_price.cache_read)

    win_acc = {
        "today": {"events": 0, "raw": 0, "emitted": 0},
        "last_7d": {"events": 0, "raw": 0, "emitted": 0},
        "all_time": {"events": 0, "raw": 0, "emitted": 0},
    }
    per_op: dict[str, dict[str, int]] = {}

    for ev in entries:
        if not isinstance(ev, dict) or _is_non_byte_plan_receipt(ev):
            continue
        raw = _parse_byte_count(ev.get("raw_bytes"))
        emitted = _parse_byte_count(ev.get("emitted_bytes"))
        if raw is None or emitted is None:
            continue
        op = str(ev.get("op") or "?")
        op_slot = per_op.setdefault(op, {"events": 0, "raw": 0, "emitted": 0})
        op_slot["events"] += 1
        op_slot["raw"] += raw
        op_slot["emitted"] += emitted

        all_slot = win_acc["all_time"]
        all_slot["events"] += 1
        all_slot["raw"] += raw
        all_slot["emitted"] += emitted

        ts = _parse_ts(ev.get("ts"))
        if ts is not None and ts <= max_window_ts:
            if ts >= cutoff_7d:
                slot_7d = win_acc["last_7d"]
                slot_7d["events"] += 1
                slot_7d["raw"] += raw
                slot_7d["emitted"] += emitted
            if ts >= midnight_ts:
                slot_today = win_acc["today"]
                slot_today["events"] += 1
                slot_today["raw"] += raw
                slot_today["emitted"] += emitted

    windows = {
        key: _finalize_gain_bucket(
            acc["events"], acc["raw"], acc["emitted"], rate_in, rate_cached
        )
        for key, acc in win_acc.items()
    }
    all_time = windows["all_time"]
    total_raw = all_time["raw_bytes"]
    total_emitted = all_time["emitted_bytes"]
    ratio_total = total_raw / max(1, total_emitted) if all_time["events"] > 0 else 0.0

    by_verb: dict[str, dict] = {}
    for op, s in sorted(per_op.items()):
        bucket = _finalize_gain_bucket(
            s["events"], s["raw"], s["emitted"], rate_in, rate_cached
        )
        bucket["compression_ratio"] = round(s["raw"] / max(1, s["emitted"]), 2)
        by_verb[op] = bucket

    return {
        "events": all_time["events"],
        "raw_bytes": total_raw,
        "emitted_bytes": total_emitted,
        "saved_bytes": all_time["saved_bytes"],
        "saved_pct": all_time["saved_pct"],
        "compression_ratio": round(ratio_total, 2),
        "est_tokens_saved": all_time["est_tokens_saved"],
        "est_spend_avoided_usd": all_time["est_spend_avoided_usd"],
        "est_spend_avoided_cached_usd": all_time["est_spend_avoided_cached_usd"],
        "model": model or None,
        "rate_per_mtok_in": rate_in,
        "rate_per_mtok_cache_read": rate_cached,
        "windows": windows,
        "by_verb": by_verb,
    }


def _gain_pricing_notes(model: str | None, workspace_root) -> tuple[list[str], list[str]]:
    """(unpriced_models, pricing_caveats) for the model ``ctx gain`` rates its
    savings at. A model priced at a guess is named, not silently priced: one
    that fell through to the fallback row, or a versioned id that matched only
    a generic shipped family row (``opus`` for ``claude-opus-6``). A model
    whose row has a long-context card gets a caveat too: savings are rated on
    aggregate bytes with no request count, so they use base rates, and the
    caveat says how low that can read (:meth:`Price.long_context_caveat`, the
    wording aggregate usage without a request count shares). No recorded
    model -> nothing to name (the text output already says the rate is an
    assumption)."""
    if not model:
        return [], []
    from ctx import pricing

    price, matched = pricing.price_match(model, workspace_root=workspace_root)
    caveat = price.long_context_caveat()
    return ([] if matched else [model]), ([caveat] if caveat else [])


def cmd_gain(ws, ns=None) -> int:
    """Cumulative containment savings, made legible (rtk's `gain` lesson:
    the metric users can watch is the metric that keeps the harness on)."""
    import json as _json

    from ctx import pricing
    from ctx.engagement import session_model
    from ctx.store import Store

    as_json = bool(getattr(ns, "as_json", False)) if ns is not None else False
    verbose = bool(getattr(ns, "verbose", False)) if ns is not None else False
    store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
    try:
        path = store.audit_dir / "telemetry.jsonl"
        entries = _load_telemetry_entries(path)
        model = session_model(ws.root)
        price = pricing.price_for(model or "", workspace_root=ws.root)
        summary = _summarize_gain_events(entries, price=price, model=model)
        unpriced_models, pricing_caveats = _gain_pricing_notes(model, ws.root)

        if summary["events"] == 0:
            if as_json:
                from ctx.commands.emit import emit_structured

                print(
                    emit_structured(
                        {
                            "schema": "ctx.gain/v1",
                            "workspace_id": ws.workspace_id,
                            "events": 0,
                            "raw_bytes": 0,
                            "emitted_bytes": 0,
                            "compression_ratio": 0.0,
                            "est_tokens_saved": 0,
                            "est_spend_avoided_usd": 0.0,
                            "est_spend_avoided_cached_usd": 0.0,
                            "model": None,
                            "unpriced_models": [],
                            "pricing_caveats": [],
                            "rate_per_mtok_in": summary["rate_per_mtok_in"],
                            "rate_per_mtok_cache_read": summary["rate_per_mtok_cache_read"],
                            "windows": summary["windows"],
                            "by_verb": {},
                        },
                        ns=ns,
                        indent=2,
                        sort_keys=True,
                    )
                )
                return 0
            # Two failures in one line, before: it went to stdout while every
            # other error goes to stderr, and it blamed the user for not having
            # run anything — when the usual cause is that nothing is hooked, so
            # commands ran and were never intercepted. `ctx doctor` answers
            # exactly that question ("an agent is wrapped"), so send them there.
            print(
                "ctx gain: no telemetry for this workspace yet.\n"
                "  Most often this means no agent is hooked, not that nothing ran —\n"
                "  commands went straight to the shell and ctx never saw them.\n"
                "  Check:  ctx doctor        (look for 'an agent is wrapped')\n"
                "  Fix:    ctx setup    (hook the agents you have installed)",
                file=sys.stderr,
            )
            return 1

        if as_json:
            from ctx.commands.emit import emit_structured

            doc = {
                "schema": "ctx.gain/v1",
                "workspace_id": ws.workspace_id,
                "events": summary["events"],
                "raw_bytes": summary["raw_bytes"],
                "emitted_bytes": summary["emitted_bytes"],
                "compression_ratio": summary["compression_ratio"],
                "est_tokens_saved": summary["est_tokens_saved"],
                "est_spend_avoided_usd": summary["est_spend_avoided_usd"],
                "est_spend_avoided_cached_usd": summary["est_spend_avoided_cached_usd"],
                "model": summary["model"],
                "unpriced_models": unpriced_models,
                "pricing_caveats": pricing_caveats,
                "rate_per_mtok_in": summary["rate_per_mtok_in"],
                "rate_per_mtok_cache_read": summary["rate_per_mtok_cache_read"],
                "windows": summary["windows"],
                "by_verb": summary["by_verb"],
            }
            print(emit_structured(doc, ns=ns, indent=2, sort_keys=True))
            return 0

        # Byte sizes go through the one shared formatter (`1.4 MiB`), the same
        # one every digest header uses — this was the last place rendering raw
        # `{n:,} bytes` by hand.
        from ctx.textutil import fmt_bytes

        total_raw = summary["raw_bytes"]
        total_emitted = summary["emitted_bytes"]
        ratio_total = total_raw / max(1, total_emitted)
        saved_tok = summary["est_tokens_saved"]
        rate = summary["rate_per_mtok_in"]
        cache_rate = summary["rate_per_mtok_cache_read"]
        spend_usd = saved_tok * rate / 1e6
        cached_usd = saved_tok * cache_rate / 1e6

        print(f"[ctx gain · workspace {ws.workspace_id[:12]}]")
        print(
            f"contained: {fmt_bytes(total_raw)} raw -> {fmt_bytes(total_emitted)} emitted "
            f"({ratio_total:.1f}x · {summary['saved_pct']:.1f}% saved)"
        )
        print(f"est tokens kept out of context: {saved_tok:,}")
        if model:
            print(
                f"est spend avoided (input-priced): ~${spend_usd:.2f} in / ~${cached_usd:.2f} cached "
                f"({model} @ ${rate:g}/Mtok in, ${cache_rate:g}/Mtok cached)"
            )
        else:
            # No session model recorded yet. A min-to-max sweep of the whole price
            # table spans ~100x, which is not an answer a human can use. Quote one
            # number at the table's mid-tier fallback, name the assumption, and say
            # how to make it exact.
            print(
                f"est spend avoided (input-priced): ~${spend_usd:.2f} in / ~${cached_usd:.2f} cached "
                f"(assuming ${rate:g}/Mtok in, ${cache_rate:g}/Mtok cached — no model seen yet; "
                f"run under `ctx wrap` for your real rate)"
            )

        if unpriced_models:
            print(f"price row missing, generic or unusable (estimated rates): {', '.join(unpriced_models)}")
        for caveat in pricing_caveats:
            print(f"pricing caveat: {caveat}")

        print("windows:")
        for key, label in (
            ("today", "Today"),
            ("last_7d", "Last 7 days"),
            ("all_time", "All time"),
        ):
            w = summary["windows"][key]
            bar = _render_bar(w["saved_pct"], width=16)
            w_in = w["est_tokens_saved"] * rate / 1e6
            w_cached = w["est_tokens_saved"] * cache_rate / 1e6
            ev_word = "event" if w["events"] == 1 else "events"
            print(
                f"  {label:<11s}  {bar}  {w['saved_pct']:>5.1f}%  "
                f"{w['est_tokens_saved']:>9,} tok  "
                f"(${w_in:.2f} in / ${w_cached:.2f} cached · {w['events']:,} {ev_word})"
            )
        print("note: ~4 B/tok heuristic; hot-cache savings use cache-read rate")

        print("by verb:")
        for op, s in sorted(summary["by_verb"].items(), key=lambda kv: -kv[1]["raw_bytes"]):
            ratio = s["raw_bytes"] / max(1, s["emitted_bytes"])
            if verbose:
                v_in = s["est_tokens_saved"] * rate / 1e6
                v_cached = s["est_tokens_saved"] * cache_rate / 1e6
                print(
                    f"  {op:7s} {s['events']:>5,} events · {fmt_bytes(s['raw_bytes']):>12} -> "
                    f"{fmt_bytes(s['emitted_bytes']):>10} ({ratio:.1f}x · {s['saved_pct']:>5.1f}%) · "
                    f"{s['est_tokens_saved']:,} tok · "
                    f"${v_in:.2f} in / ${v_cached:.2f} cached"
                )
            else:
                print(
                    f"  {op:7s} {s['events']:>5,} events · {fmt_bytes(s['raw_bytes']):>12} -> "
                    f"{fmt_bytes(s['emitted_bytes']):>10} ({ratio:.1f}x)"
                )
        return 0
    finally:
        store.close()


def cmd_policy(ws, ns) -> int:
    if ns.policy_cmd == "show":
        path = ws.root / "ctx-policy.toml"
        if path.is_file():
            print(path.read_text(encoding="utf-8"))
        else:
            print("no compiled policy")
        return 0
    try:
        from ctx.policy import compile_policy, render_policy, write_policy
    except ImportError:
        print("policy module not available", file=sys.stderr)
        return 1
    from ctx.store import Store

    store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
    try:
        kwargs = {"min_runs": ns.min_runs} if ns.min_runs is not None else {}
        if getattr(ns, "plan_value", False):
            from ctx.policy import compile_plan_value

            kwargs["plan_value"] = compile_plan_value(ws)
        policy = compile_policy(store, ws, **kwargs)
        print(render_policy(policy))
        print(f"written: {write_policy(ws, policy)}")
        return 0
    finally:
        store.close()


def cmd_ladders(ws, ns) -> int:
    """`ctx ladders` — the conditionality audit, measured rather than asserted.

    The "measured today?" column in docs/LADDERS.md was hand-maintained, which
    made it the part of the audit most likely to drift into advertising. This
    derives it: a ladder is measurable when it declares a signal naming a
    ledger that exists, and the report shows the real distribution or says
    exactly why there is none.
    """
    import json as _json

    from ctx import ladders as _ladders

    raw = _raw_ladders_config(ws)
    corpus = getattr(ns, "ladders_corpus", None)
    if corpus:
        roots = _ladders.discover_workspaces(corpus)
        if getattr(ns, "ladders_json", False):
            print(_json.dumps({
                "schema": "ctx.ladders/v1",
                "corpus": str(corpus),
                "workspaces": len(roots),
                "ladders": [
                    {"key": lad.key, "name": lad.name,
                     **_ladders.measure_corpus(roots, lad)}
                    for lad in _ladders.configured(raw)
                ],
            }, indent=2, sort_keys=True))
            return 0
        print(_ladders.report_corpus(corpus, raw))
        return 0
    if getattr(ns, "ladders_json", False):
        out = {
            "schema": "ctx.ladders/v1",
            "ladders": [
                {
                    "key": lad.key,
                    "name": lad.name,
                    "axis": lad.axis,
                    "rungs": list(lad.rungs),
                    "traversed_by": lad.traversed_by,
                    "latching": lad.latching,
                    **_ladders.measure(ws.root, lad),
                }
                for lad in _ladders.configured(raw)
            ],
            "config_problems": _ladders.validate(raw),
        }
        print(_json.dumps(out, indent=2, sort_keys=True))
        return 0
    print(_ladders.report(ws.root, raw))
    return 0


def _raw_ladders_config(ws) -> dict:
    """The `[ladders]` table straight from ctx.toml.

    Read raw rather than through Config: rung lists are a per-ladder open
    vocabulary, and threading them through the typed Config dataclass would
    mean a field per ladder — the copy-per-consumer this registry exists to
    remove.
    """
    import tomllib

    path = ws.root / "ctx.toml"
    try:
        with open(path, "rb") as fh:
            return (tomllib.load(fh) or {}).get("ladders") or {}
    except (OSError, ValueError):
        return {}


def _index_text(ws, store) -> int:
    from ctx import codeindex
    from ctx.textutil import fmt_bytes, fmt_int

    if not codeindex.enabled():
        print("ctx index: text index is off (CTX_SEARCH_INDEX=off)", file=sys.stderr)
        return 1
    idx = codeindex.open_index(store, ws, build=True)
    assert idx is not None
    try:
        rc, st = idx.last_sync, idx.status()
    finally:
        idx.close()
    print(f"[ctx index · text · {fmt_int(st['files'])} files · {fmt_bytes(st['bytes'])} · "
          f"{st['segments']} segment{'s' if st['segments'] != 1 else ''}]")
    print(f"synced: {rc['indexed']} indexed · {rc['removed']} removed · "
          f"{rc['binary']} binary skipped · {rc['ms']:.0f} ms"
          + (" · compacted" if rc.get("compacted") else ""))
    langs = ", ".join(f"{k} {v}" for k, v in sorted(st["languages"].items(), key=lambda kv: (-kv[1], kv[0])))
    print(f"languages: {langs}")
    return 0


def _index_status(ws, store) -> int:
    from ctx import codeindex, scip_ingest
    from ctx.textutil import fmt_bytes, fmt_int

    idx = codeindex.Index(store, ws)
    try:
        st = idx.status()
        n, nbytes = idx.corpus_estimate()
    finally:
        idx.close()
    print("[ctx index · status]")
    if st["built"]:
        print(f"  text: {fmt_int(st['files'])} files indexed · {st['segments']} segments · "
              f"{fmt_bytes(st['bytes'])} · synced before every query (stat sweep)")
    else:
        big = n > codeindex.IMPLICIT_BUILD_MAX_FILES or nbytes > codeindex.IMPLICIT_BUILD_MAX_BYTES
        print(f"  text: not built · corpus {fmt_int(n)} files / {fmt_bytes(nbytes)} · "
              + ("too large to build inside a query; run ctx index --text" if big
                 else "builds on first search"))
    index = scip_ingest.find_index(ws, store)
    if index is None:
        print("  scip: none (ctx index --list for indexers)")
    else:
        current = scip_ingest.index_is_current(ws, index)
        stale = scip_ingest.stale_files(ws, index)
        if current:
            print("  scip: present · current")
        elif stale is None:
            print("  scip: present · stale (no per-file basis; re-run ctx index)")
        else:
            print(f"  scip: present · {len(stale)} file(s) changed since indexing — "
                  "answered per file from the lower rungs, the rest exact")
    return 0


def cmd_index(ws, ns) -> int:
    """`ctx index` — build the SCIP index the precise tier reads.

    ctx has read SCIP since M-K4 but never produced one, so the exact rung of
    the `refs`/`def` ladders was unreachable in any repository that did not
    already index itself, and answers came from the regex floor instead.
    """
    from ctx import scip_index
    from ctx.store import Store
    from ctx.textutil import fmt_bytes

    store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
    try:
        if getattr(ns, "status", False):
            return _index_status(ws, store)
        # The text index (docs/CODE-SEARCH.md) needs no toolchain, so every
        # `ctx index` refreshes it first; --text stops there. It is what
        # `ctx search`, the q search stage and `ctx pack` narrow with, synced
        # again before every query, so this is a warm-up, not a requirement.
        if not getattr(ns, "list_indexers", False):
            text_rc = _index_text(ws, store)
            if getattr(ns, "text", False):
                return text_rc
        if getattr(ns, "list_indexers", False):
            print("[ctx index · available indexers]")
            for lang, binary in scip_index.roster().items():
                mark = "✓" if binary else "·"
                detail = binary or "not installed"
                print(f"  {mark} {lang:<12} {detail}")
            present = scip_index.dominant_languages(ws)
            print(f"in this workspace: {', '.join(present) or 'no indexable language'}")
            return 0

        languages = [ns.language] if ns.language else scip_index.dominant_languages(ws)
        if not languages:
            print("ctx index: no indexable language in this workspace", file=sys.stderr)
            return 1

        errors = []
        for lang in languages:
            try:
                path, size = scip_index.build(
                    ws, store, language=lang, timeout=ns.timeout
                )
            except scip_index.IndexError_ as e:
                errors.append(f"{lang}: {e}")
                continue
            print(f"[ctx index · {lang} · {fmt_bytes(size)}]")
            print(f"stored: {path}")
            print("next:")
            print("  ctx refs <symbol>          # now exact, not textual")
            print("  ctx def repo:<path>:<sym>  # compiler coordinates")
            return 0

        for line in errors:
            print(f"ctx index: {line}", file=sys.stderr)
        print(
            "ctx index: no index built; the refs/def ladders keep their "
            "existing rungs (see `ctx index --list`)",
            file=sys.stderr,
        )
        return 1
    finally:
        store.close()
