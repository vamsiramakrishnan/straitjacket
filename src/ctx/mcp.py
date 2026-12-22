"""Bounded MCP retrieval server (SPEC §10.4).

Exposes exactly one stable tool schema with an ``op`` discriminator:
``search | get | stats | map | def | refs | diag | callers | callees | impact |
diff | repo | doctor | investigate | q``. Arbitrary command execution stays
on ``ctx run`` through the native command tool so the user's permission flow
remains visible; this server is bounded-only by construction —
``investigate`` accepts observe-class evidence plans only (execute-class
ops are typed rejections at tier='mcp').

Transport: MCP stdio — newline-delimited JSON-RPC 2.0.
"""

from __future__ import annotations

import collections
import json
import sys
from typing import Any

from ctx import __version__

PROTOCOL_VERSION = "2025-06-18"

#: Declared bounds for the MCP tool's ``maxTokens`` argument. Referenced by
#: BOTH the published schema and the runtime clamp: an advertised bound that
#: nothing enforces is worse than no bound at all.
_MAX_TOKENS_MIN = 64
_MAX_TOKENS_MAX = 4000

TOOL_SCHEMA: dict[str, Any] = {
    "name": "ctx",
    "description": (
        "Execute bounded retrieval against repository state or captured artifacts "
        "without placing unbounded output in model context. Ops: search (multi-pattern "
        "over run:/blob:/repo: refs), get (exact line/byte/record/json-pointer slices), "
        "stats (schema and repository shape), map (ranked budget-fitted codebase map), "
        "def (symbol definition site with snapshot + span), refs (reference sites for "
        "a symbol), diag (deterministic lint/syntax digest), "
        "callers (direct call-graph callers of a symbol), callees (direct call-graph "
        "callees of a symbol), impact (transitive callers of a symbol — blast radius, "
        "bounded depth), diff (regression delta between two captured run: refs), "
        "repo (workspace summary), doctor (health), investigate (one observe-class "
        "ctx.plan/v1 evidence plan executed as a single bounded digest), "
        "q (compose typed evidence in one call: a total `|`-pipeline over "
        "symbols/sites/files/records streams — options.pipeline, e.g. "
        "\"refs Foo | group file | top 3 | get --context 5\"), "
        "pack (turn-one ranked context pack for options.task), "
        "checkpoint (create or show a pinned epoch checkpoint — options.goal or options.show/ref)."
        " relay_watch (subscribe this harness to a relay topic — options.subscriber, options.topic, optional options.selector and options.action), relay_publish (announce an ADDRESS to whoever is watching — options.topic, options.ref, optional options.to/options.note/options.interrupt), relay_pending (what the relay has queued for options.subscriber, without consuming it). task (the collaboration ledger for options.task — claims, handbacks, steward decisions, inbox — or the task list when omitted), inbox (addresses handed to options.node in options.task), send (hand options.node an ADDRESS — options.ref, never content — with an optional bounded options.note)."
        " skill_search (the only way to find skills and MCP SDKs — options.query), skill_load (a skill body, or an SDK's import and tool signatures — options.id)."
    ),
    "annotations": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "openWorldHint": False,
    },
    "inputSchema": {
        "type": "object",
        "required": ["op"],
        "properties": {
            "op": {
                "enum": [
                    "search", "get", "stats", "map",
                    "def", "refs", "diag", "callers", "callees", "impact",
                    "diff", "repo", "doctor", "investigate", "q",
                    "pack", "checkpoint",
                    "task", "inbox", "send",
                    "relay_watch", "relay_publish", "relay_pending",
                    "skill_search", "skill_load",
                ],
                "description": (
                    "Bounded retrieval verb (execute-class ops such as run/py/rewrite stay CLI-only). "
                    "Prefer q (options.pipeline — total '|'-pipeline, max 8 stages, locate → narrow → read in one call) "
                    "or pack (options.task) over multi-turn round-trips; use checkpoint (options.goal or options.show/ref) "
                    "to snapshot state; task/inbox/send and relay_* exchange addresses, never content."
                ),
            },
            "workspace": {
                "type": "string",
                "description": "workspace path or [aliases] name from ctx.toml (omit when server is pinned)",
            },
            "ref": {
                "type": "string",
                "description": "run:<id>[#stdout|#stderr] | blob:<id> | snapshot:<id> | checkpoint:<id> | repo:[path]",
            },
            "patterns": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 16,
                "description": "search patterns (regex by default)",
            },
            "selector": {
                "type": "object",
                "description": "get selector: {lines:'A:B'|'A:B@anchor'} | {bytes:'A:B'} | {records:'A:B'} | {jsonPointer:'/a/0'} | {part:'sheet:#1:1:50'|'slide:1'|'section:1'|'cell:1'|'table:name:1:50'|'member:path'} | {symbol:'Cls.meth'} | {span:'<token from digest>'} | {hashlines:true} | {snapcompact:true}. An anchored repo: line span verifies the content is still there, follows it if it moved, and refuses if it is gone. snapcompact renders the selected slice as a monospace bitmap PNG and returns a blob: ref instead of text (opt-in; requires the `image` extra).",
            },
            "options": {
                "type": "object",
                "description": "search: {fixed,all,context,glob,scope,maxMatches} · map: {budget,focus} · def/refs/diag: {target,symbol,path} · callers/callees/impact: {symbol,depth} · diff: {refA,refB} · investigate: {plan} · q: {pipeline} · pack: {task,budget,maxFiles,history,json} · checkpoint: {goal,state,decisions,hypotheses,evidence,attempted,files,show} · doctor: {antigravity} · task/inbox/send: {task,node,ref,from,note} · relay_*: {subscriber,topic,selector,action,ref,to,note,origin,interrupt} · skill_search: {query,limit} · skill_load: {id}",
            },
            "maxTokens": {
                "type": "integer",
                "minimum": _MAX_TOKENS_MIN,
                "maximum": _MAX_TOKENS_MAX,
            },
        },
        "additionalProperties": False,
    },
}


# Long-lived server: cache workspace resolution + store connections so each
# tool call avoids re-spawning git subprocesses and reopening SQLite.
#
# Bounded LRU-with-TTL (S6 finding): an unbounded cache here holds one open
# sqlite connection per distinct workspace/alias ever seen by a long-lived
# server process — in a multi-workspace session (`ws:<alias>` roots) that
# grows without limit and never releases file descriptors. Eviction, either
# by TTL or by capacity, always closes the evicted Store before dropping it.
_WS_CACHE: "collections.OrderedDict[str | None, tuple[float, Any, Any]]" = (
    collections.OrderedDict()
)
_WS_CACHE_TTL = 10.0
_WS_CACHE_MAXSIZE = 8


def _evict_ws_cache_entry(key: str | None) -> None:
    entry = _WS_CACHE.pop(key, None)
    if entry is not None:
        _, _, store = entry
        try:
            store.close()
        except Exception:
            pass


def _evict_expired_ws_cache(now: float) -> None:
    expired = [k for k, (ts, _, _) in _WS_CACHE.items() if now - ts >= _WS_CACHE_TTL]
    for k in expired:
        _evict_ws_cache_entry(k)


def _resolve_workspace_arg(workspace_arg: str | None) -> str | None:
    """Resolve a ``[aliases]`` name from the default workspace when
    ``workspace_arg`` is a bare alias rather than an existing filesystem path."""
    if not workspace_arg or not isinstance(workspace_arg, str):
        return workspace_arg
    from pathlib import Path

    if Path(workspace_arg).expanduser().exists():
        return workspace_arg
    try:
        from ctx.workspace import resolve_workspace

        base = resolve_workspace(None)
        aliased = base.config.aliases.get(workspace_arg)
        if aliased:
            target = Path(aliased).expanduser()
            if not target.is_absolute():
                target = base.root / target
            return str(target)
    except Exception:
        pass
    return workspace_arg


def _resolve_cached(workspace_arg: str | None) -> tuple[Any, Any]:
    import time

    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    now = time.monotonic()
    _evict_expired_ws_cache(now)
    hit = _WS_CACHE.get(workspace_arg)
    if hit is not None:
        _WS_CACHE.move_to_end(workspace_arg)
        return hit[1], hit[2]
    resolved_arg = _resolve_workspace_arg(workspace_arg)
    ws = resolve_workspace(resolved_arg)
    store = Store(
        ws.workspace_id,
        retention_days=ws.config.store.retention_days,
        workspace_root=ws.root,
    )
    _WS_CACHE[workspace_arg] = (now, ws, store)
    _WS_CACHE.move_to_end(workspace_arg)
    while len(_WS_CACHE) > _WS_CACHE_MAXSIZE:
        _evict_ws_cache_entry(next(iter(_WS_CACHE)))
    return ws, store


def _dispatch(args: dict[str, Any]) -> str:
    ws, store = _resolve_cached(args.get("workspace"))
    return dispatch_bounded(ws, store, args)


def _require_str_list(opts: dict[str, Any], field: str) -> list[str] | None:
    """Validate optional list-of-strings checkpoint fields so a bare string is
    never silently iterated into single characters."""
    from ctx.retrieval import RetrievalError

    val = opts.get(field)
    if val is None:
        return None
    if isinstance(val, str) or not isinstance(val, (list, tuple)):
        raise RetrievalError(
            f"options.{field} must be a list of strings (got {type(val).__name__})"
        )
    out: list[str] = []
    for item in val:
        if not isinstance(item, str):
            raise RetrievalError(
                f"options.{field} elements must be strings (got {type(item).__name__})"
            )
        out.append(item)
    return out


def dispatch_bounded(ws, store, args: dict[str, Any], *, runtime=None) -> str:
    """Shared bounded retrieval dispatch; callers own workspace and connection.

    The SDK uses a fresh Store per worker, so SQLite connections and the MCP
    server's process-local workspace cache never cross thread boundaries.
    """
    # Heavy modules load lazily so server startup stays fast.
    from ctx import bounds
    from ctx.retrieval import Selector, RetrievalError, get, search, stats, charge_turn_budget, _span, _span_anchored

    op = args.get("op")
    raw_opts = args.get("options")
    if raw_opts is not None and not isinstance(raw_opts, dict):
        raise RetrievalError("options must be a JSON object")
    opts: dict[str, Any] = raw_opts or {}

    max_tokens = args.get("maxTokens")
    bounded_max_tokens: int | None = None
    if isinstance(max_tokens, int) and not isinstance(max_tokens, bool):
        # Enforce the range the schema DECLARES. It was advertised and never
        # checked, so a negative cap flowed into the budgets below and out to
        # textutil.bounded as a negative slice (ctx.bounds). Schema and check
        # read the same constants so they cannot drift apart again.
        bounded_max_tokens = max(_MAX_TOKENS_MIN, min(_MAX_TOKENS_MAX, max_tokens))
        # Tighten budgets to the caller's cap (never loosen beyond policy),
        # on a per-call copy so the cached workspace stays pristine.
        from dataclasses import replace

        b = ws.config.budgets
        ws = replace(
            ws,
            config=replace(
                ws.config,
                budgets=replace(
                    b,
                    result_tokens=min(b.result_tokens, bounded_max_tokens),
                    digest_tokens=min(b.digest_tokens, bounded_max_tokens),
                ),
            ),
        )

    if op == "search":
        result = search(
            store,
            ws,
            args.get("ref") or "repo:",
            list(args.get("patterns") or []),
            fixed=bool(opts.get("fixed")),
            mode_all=bool(opts.get("all")),
            context=bounds.count(bounds.explicit(opts.get("context"), 0)),
            glob=opts.get("glob"),
            scope=opts.get("scope"),
            max_matches=opts.get("maxMatches"),
        )
    elif op == "get":
        sel_raw = args.get("selector")
        if sel_raw is not None and not isinstance(sel_raw, dict):
            raise RetrievalError("selector must be a JSON object")
        sel_raw = sel_raw or {}
        # The MCP surface takes the same anchored grammar as the CLI. An agent
        # reaching ctx through a tool call gets the same verifiable address it
        # would get from a shell command -- two spellings of one contract, not
        # a strong surface and a weak one.
        la, lb, lanchor = (
            _span_anchored(sel_raw["lines"]) if sel_raw.get("lines") else (None, None, None)
        )
        selector = Selector(
            lines=(la, lb) if la is not None else None,
            lines_anchor=lanchor,
            hashlines=bool(sel_raw.get("hashlines")),
            snapcompact=bool(sel_raw.get("snapcompact")),
            bytes=_span(sel_raw["bytes"]) if sel_raw.get("bytes") else None,
            records=_span(sel_raw["records"]) if sel_raw.get("records") else None,
            json_pointer=sel_raw.get("jsonPointer"),
            part=sel_raw.get("part"),
            symbol=sel_raw.get("symbol"),
            span=sel_raw.get("span"),
        )
        if not args.get("ref"):
            raise RetrievalError("get requires a ref")
        result = get(store, ws, args["ref"], selector)
    elif op == "stats":
        result = stats(store, ws, args.get("ref") or "repo:", scope=opts.get("scope"))
    elif op == "map":
        from ctx.repomap import repo_map

        result = repo_map(
            store,
            ws,
            budget=bounds.count(bounds.explicit(opts.get("budget"), 600)),
            focus=opts.get("focus"),
        )
    elif op in ("def", "refs", "diag"):
        from ctx.codeverbs import cmd_def, cmd_diag, cmd_refs

        if op == "def":
            target = opts.get("target") or args.get("ref")
            if not target:
                raise RetrievalError("def requires options.target (repo:<path>:<Symbol>)")
            result = cmd_def(store, ws, target)
        elif op == "refs":
            symbol = opts.get("symbol")
            if not symbol:
                raise RetrievalError("refs requires options.symbol")
            result = cmd_refs(store, ws, symbol, opts.get("path"))
        else:
            result = cmd_diag(store, ws, opts.get("path"))
    elif op in ("callers", "callees", "impact"):
        from ctx.callgraph import cmd_callees, cmd_callers, cmd_impact

        symbol = opts.get("symbol") or args.get("ref")
        if not symbol:
            raise RetrievalError(f"{op} requires options.symbol")
        if op == "callers":
            result = cmd_callers(store, ws, symbol)
        elif op == "callees":
            result = cmd_callees(store, ws, symbol)
        else:
            result = cmd_impact(
                store,
                ws,
                symbol,
                depth=bounds.count(bounds.explicit(opts.get("depth"), 6)),
            )
    elif op == "diff":
        from ctx.rundiff import run_diff

        ref_a = opts.get("refA")
        ref_b = opts.get("refB")
        if not ref_a or not ref_b:
            raise RetrievalError("diff requires options.refA and options.refB (run: refs)")
        result = run_diff(store, ws, ref_a, ref_b)
    elif op == "investigate":
        from ctx.plan_exec import execute_plan

        plan_doc = opts.get("plan")
        if not isinstance(plan_doc, dict):
            raise RetrievalError(
                "investigate requires options.plan (a ctx.plan/v1 JSON object)"
            )
        # Bounded-only by construction (SPEC §10.4): the MCP tier validates
        # at tier='mcp', so execute-class ops are typed rejections here.
        result, _code = execute_plan(ws, store, plan_doc, tier="mcp", runtime=runtime)
    elif op == "q":
        # The composition algebra, finally on the bounded tier. `ctx q` shipped
        # CLI-only on the stated grounds that MCP wiring would churn the prefix
        # asset -- true, but one enum entry plus one options key is a far
        # smaller delta than the tool it was being weighed against, and the
        # cost of the deferral was that the sharpest turn-compressing surface
        # we have was reachable only by shelling out. Totality is what makes
        # this safe here: no loops, no recursion, hard 8-stage cap, every
        # stage's cost statically boundable -- the property `ctx py` can never
        # have, which is why py stays CLI-only and this does not. run_query's
        # default may_execute=False keeps it observe-only: `fails last` with
        # no captured run teaches the test command instead of running the
        # repository's suite (ToolSession.query reaches this op too).
        from ctx.query import run_query

        pipeline = opts.get("pipeline")
        if not isinstance(pipeline, str) or not pipeline.strip():
            raise RetrievalError(
                "q requires options.pipeline — e.g. "
                "\"refs TokenBucket | group file | top 3\""
            )
        # run_query returns (rendered, exit_code) and already applies
        # bounded(...) against result_tokens, which _dispatch has tightened to
        # the caller's maxTokens above. A query error renders as its own
        # teaching line; surface it as a typed error rather than as content,
        # so a malformed pipeline cannot read as an empty result.
        text, code = run_query(ws, store, pipeline)
        if code != 0:
            raise RetrievalError(text)
        result = text
    elif op == "pack":
        from ctx.pack import DEFAULT_BUDGET_TOKENS, DEFAULT_MAX_FILES, build_pack, render_pack
        from ctx.textutil import model_visible, redact_strings

        task = opts.get("task")
        if not isinstance(task, str) or not task.strip():
            raise RetrievalError("pack requires options.task (non-empty task description)")
        budget_tokens = bounds.count(bounds.explicit(opts.get("budget"), DEFAULT_BUDGET_TOKENS))
        if bounded_max_tokens is not None:
            budget_tokens = min(budget_tokens, bounded_max_tokens)
        max_files = bounds.count(
            bounds.explicit(opts.get("maxFiles", opts.get("max_files")), DEFAULT_MAX_FILES)
        )
        pack = build_pack(
            store,
            ws,
            task,
            budget_tokens=budget_tokens,
            max_files=max_files,
            history=bool(opts.get("history", True)),
        )
        if opts.get("json"):
            from ctx.wire import format_structured, resolve_wire_mode

            wire_mode = resolve_wire_mode(
                opts.get("wire"),
                compact=bool(opts.get("compact", False)),
            )
            result = format_structured(
                redact_strings(pack.payload(), ws.config.redaction),
                mode=wire_mode,
                indent=2,
                sort_keys=True,
            )
        else:
            result = model_visible(render_pack(pack), ws.config.redaction)
    elif op == "checkpoint":
        from ctx.checkpoint import create_checkpoint, show_checkpoint

        show_ref = opts.get("show") or args.get("ref")
        if show_ref:
            result = show_checkpoint(store, ws, str(show_ref))
        else:
            goal = opts.get("goal")
            if not isinstance(goal, str) or not goal.strip():
                raise RetrievalError(
                    "checkpoint requires options.goal (or options.show / ref)"
                )
            _cp_id, result = create_checkpoint(
                store,
                ws,
                goal=goal,
                state=opts.get("state"),
                decisions=_require_str_list(opts, "decisions"),
                hypotheses=_require_str_list(opts, "hypotheses"),
                evidence=_require_str_list(opts, "evidence"),
                attempted=_require_str_list(opts, "attempted"),
                files=_require_str_list(opts, "files"),
            )
    elif op in ("relay_watch", "relay_publish", "relay_pending"):
        from ctx.textutil import model_visible

        # Notes stored by other agents are model-visible content.
        result = model_visible(_relay_ops(ws, op, opts), ws.config.redaction)
    elif op in ("task", "inbox", "send"):
        from ctx.textutil import model_visible

        result = model_visible(_task_ops(ws, op, opts), ws.config.redaction)
    elif op in ("skill_search", "skill_load"):
        result = _skill_ops(ws, op, opts)
    elif op == "repo":
        result = stats(store, ws, "repo:")
    elif op == "doctor":
        from ctx.installer import doctor_report

        if "antigravity" in opts:
            ag = bool(opts.get("antigravity"))
        else:
            ag = (ws.root / ".agents" / "plugins" / "ctx-harness").exists()
        result = doctor_report(ws, antigravity=ag)
    else:
        import difflib

        valid_ops = list(TOOL_SCHEMA["inputSchema"]["properties"]["op"]["enum"])
        close = difflib.get_close_matches(str(op or ""), valid_ops, n=3, cutoff=0.5)
        hint = f" (did you mean: {', '.join(close)}?)" if close else ""
        raise RetrievalError(
            f"unknown op {op!r}{hint}; valid ops: {', '.join(valid_ops)}"
        )

    warning = charge_turn_budget(store, ws, result)
    if warning:
        result = warning + "\n" + result
    return result


#: Most results one skill_search returns, whatever options.limit asks.
_SKILL_SEARCH_MAX = 20


def _skill_ops(ws, op: str, opts: dict[str, Any]) -> str:
    """The skill/SDK catalog over MCP: the hierarchical surface hides every
    skill but the kernel, so this search is how an agent finds the rest.
    A SKILL.md is file content: it passes the model-visible pipeline, then
    the result budget (already tightened to the caller's maxTokens)."""
    from ctx import bounds, skill_catalog as cat
    from ctx.retrieval import RetrievalError
    from ctx.textutil import bounded, model_visible

    try:
        if op == "skill_search":
            query = opts.get("query")
            if not isinstance(query, str) or not query.strip():
                raise RetrievalError("skill_search requires options.query (words describing the task)")
            limit = min(_SKILL_SEARCH_MAX, bounds.count(bounds.explicit(opts.get("limit"), 8)))
            cards = cat.build_index(ws.root)
            text, more = cat.render_search(query, cat.rank(cards, query, limit), len(cards)), None
        else:
            skill_id = opts.get("id")
            if not isinstance(skill_id, str) or not skill_id.strip():
                raise RetrievalError("skill_load requires options.id (from skill_search)")
            doc = cat.load(ws.root, skill_id)
            text, more = cat.render_load(doc), cat.rest_of(doc)
    except cat.SkillCatalogError as e:
        raise RetrievalError(str(e)) from None
    return bounded(model_visible(text, ws.config.redaction), ws.config.budgets.result_tokens,
                   truncation_continuation=more)


def _task_ops(ws, op: str, opts: dict[str, Any]) -> str:
    """The ledger through MCP, so an agent inside ANY harness can read its
    inbox and hand an address to another node without shelling out. Same
    contract as `ctx task`: send carries an address, never content."""
    from ctx import taskledger as ledger
    from ctx.retrieval import RetrievalError

    task = opts.get("task")
    if op == "task":
        if not task:
            ids = ledger.list_tasks(ws.root)
            return "\n".join(ids) if ids else "no task ledgers in this workspace"
        rows = ledger.load(ws.root, str(task))
        if not rows:
            raise RetrievalError(f"unknown task {task}")
        return ledger.render_task(ledger.task_state(rows))
    node = opts.get("node")
    if not task or not node:
        raise RetrievalError(f"{op} requires options.task and options.node")
    if op == "inbox":
        st = ledger.task_state(ledger.load(ws.root, str(task)))
        msgs = ledger.inbox_for(st, str(node))
        if not msgs:
            return f"inbox for {node}: empty"
        return "\n".join(
            f"from {m.get('from')}: {m.get('ref')}" + (f" — {m['note']}" if m.get("note") else "")
            for m in msgs
        )
    ref = opts.get("ref")
    if not isinstance(ref, str) or not ref:
        raise RetrievalError("send requires options.ref (an address)")
    try:
        row = ledger.append(ws.root, ledger.inbox_row(
            str(task), to=str(node), sender=str(opts.get("from") or "agent"),
            ref=ref, note=opts.get("note"),
        ))
    except ledger.LedgerError as e:
        raise RetrievalError(str(e)) from None
    return f"sent to {row['to']}: {row['ref']}"


def _relay_ops(ws, op: str, opts: dict[str, Any]) -> str:
    """The cross-harness relay through MCP.

    The point of putting it here rather than only on the CLI: an agent that
    is about to start a long build should be able to say "tell me when this
    lands" from inside whatever harness it is running in, and an agent that
    has just discovered the schema changed should be able to stop its peer
    without shelling out. Same contract as `ctx relay`: every write carries
    an ADDRESS and a bounded note, never content.
    """
    from ctx import relay
    from ctx.retrieval import RetrievalError

    try:
        if op == "relay_watch":
            row = relay.watch(
                ws.root,
                subscriber=str(opts.get("subscriber") or ""),
                topic=str(opts.get("topic") or "job"),
                selector=str(opts.get("selector") or ""),
                action=str(opts.get("action") or "advise"),
            )
            return (
                f"watching {row['topic']}"
                + (f"/{row['selector']}" if row["selector"] else "")
                + f" as {row['subscriber']} -> {row['action']}\nwatch: {row['watch_id']}"
            )

        if op == "relay_publish":
            ref = opts.get("ref")
            if not isinstance(ref, str) or not ref:
                raise RetrievalError("relay_publish requires options.ref (an address)")
            origin = str(opts.get("origin") or "agent")
            if opts.get("interrupt"):
                to = opts.get("to")
                if not isinstance(to, str) or not to:
                    raise RetrievalError("an interrupt needs options.to")
                row = relay.interrupt(
                    ws.root, to=to, ref=ref, origin=origin,
                    note=str(opts.get("note") or ""),
                )
                return (
                    f"interrupt queued for {row['to']} ({row['signal_id']}); "
                    "it lands at that harness's next tool call, not mid-turn"
                )
            queued = relay.publish(
                ws.root,
                topic=str(opts.get("topic") or "peer"),
                selector=str(opts.get("selector") or ""),
                ref=ref,
                origin=origin,
                note=str(opts.get("note") or ""),
                to=str(opts.get("to") or "") or None,
            )
            if not queued:
                return "published; nobody is watching that topic, nothing queued"
            return "\n".join(
                f"queued {r['kind']} for {r['to']} ({r['signal_id']})" for r in queued
            )

        subscriber = opts.get("subscriber")
        if not isinstance(subscriber, str) or not subscriber:
            raise RetrievalError("relay_pending requires options.subscriber")
        signals = relay.pending(ws.root, subscriber)
        return relay.render(signals) if signals else f"nothing pending for {subscriber}"
    except relay.RelayError as e:
        raise RetrievalError(str(e)) from None


def _tool_call(
    params: dict[str, Any],
    *,
    edit_workspace: str | None = None,
    pinned_workspace: str | None = None,
) -> dict[str, Any]:
    from pathlib import Path

    if not isinstance(params, dict):
        return {
            "content": [{"type": "text", "text": "ctx: ValueError: params must be a JSON object"}],
            "isError": True,
        }
    name = params.get("name")
    if name != "ctx" and not (name == "ctx_edit" and edit_workspace):
        return {
            "content": [{"type": "text", "text": f"unknown tool {name!r}"}],
            "isError": True,
        }
    args = params.get("arguments") or {}
    try:
        if not isinstance(args, dict):
            raise ValueError(f"{name} arguments must be an object")
        if name == "ctx_edit":
            from ctx.mcp_edits import dispatch
            text = dispatch(args, edit_workspace)
        else:
            if pinned_workspace is not None:
                req_ws = args.get("workspace")
                if req_ws:
                    if Path(str(req_ws)).expanduser().resolve() != Path(pinned_workspace).expanduser().resolve():
                        from ctx.retrieval import RetrievalError

                        raise RetrievalError(
                            "workspace is pinned for this MCP server; "
                            "omit arguments.workspace to query the pinned workspace"
                        )
                args = {**args, "workspace": pinned_workspace}
            text = _dispatch(args)
        return {"content": [{"type": "text", "text": text}], "isError": False}
    except Exception as e:
        # Same handler, same prefix as the CLI (`ctx:`, not `ctx error:`) and
        # the same exception-type attribution. No CTX_DEBUG hint in the text:
        # the traceback still goes to this server's stderr, and a hint line
        # here would be model context spent on advice the model cannot take.
        from ctx.cli import debug_enabled, format_error

        if debug_enabled():
            import traceback

            traceback.print_exception(type(e), e, e.__traceback__, file=sys.stderr)
        text = format_error(args.get("op") if isinstance(args, dict) else None, e, hint=False)
        return {"content": [{"type": "text", "text": text}], "isError": True}


def _meta_workspace(params: dict[str, Any]) -> str | None:
    """Fallback workspace path carried by a host in JSON-RPC ``params._meta``."""
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        return None
    for list_key in ("antigravity.google/workspace_paths", "workspace_paths", "workspacePaths"):
        paths = meta.get(list_key)
        if isinstance(paths, list) and paths and isinstance(paths[0], str) and paths[0]:
            return paths[0]
    for str_key in ("workspace_path", "workspacePath"):
        val = meta.get(str_key)
        if isinstance(val, str) and val:
            return val
    return None


def serve(
    bounded_only: bool = True,
    workspace: str | None = None,
    with_edits: bool = False,
    lock_workspace: bool = False,
    wire: str | None = None,
) -> int:
    """Run the stdio MCP server until EOF. ``bounded_only`` is the only
    supported v1 mode and is accepted for forward compatibility."""
    from pathlib import Path

    del bounded_only
    if wire is not None:
        from ctx.wire import resolve_wire_mode

        wire = resolve_wire_mode(wire)
    if with_edits and not workspace:
        print("ctx mcp --with-edits requires --workspace", file=sys.stderr)
        return 2
    # Pin whenever --workspace is explicitly given on CLI OR --lock-workspace is set.
    pinned_workspace: str | None = None
    if workspace:
        pinned_workspace = str(Path(workspace).expanduser().resolve())
    elif lock_workspace:
        pinned_workspace = str(Path.cwd().resolve())
    stdin = sys.stdin.buffer
    stdout = sys.stdout

    def reply(msg_id: Any, result: Any = None, error: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result
        stdout.write(json.dumps(msg, separators=(",", ":")) + "\n")
        stdout.flush()

    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(msg, dict):
            continue  # e.g. a JSON array/batch: msg.get below would raise AttributeError
        method = msg.get("method")
        msg_id = msg.get("id")
        raw_params = msg.get("params")
        if raw_params is not None and not isinstance(raw_params, dict):
            if msg_id is not None:
                reply(
                    msg_id,
                    error={"code": -32602, "message": "Invalid params: expected JSON object"},
                )
            continue
        if method == "initialize":
            reply(
                msg_id,
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "ctx-harness", "version": __version__},
                },
            )
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            schemas = [TOOL_SCHEMA]
            if with_edits:
                from ctx.mcp_edits import TOOL_SCHEMA as EDIT_SCHEMA
                schemas.append(EDIT_SCHEMA)
            reply(msg_id, {"tools": schemas})
        elif method == "tools/call":
            if not isinstance(raw_params, dict):
                if msg_id is not None:
                    reply(
                        msg_id,
                        error={"code": -32602, "message": "Invalid params: expected JSON object"},
                    )
                continue
            params = raw_params
            fallback_ws = pinned_workspace or _meta_workspace(params)
            if fallback_ws:
                arguments = params.get("arguments")
                if arguments is None:
                    arguments = {}
                if isinstance(arguments, dict) and not arguments.get("workspace"):
                    params = {**params, "arguments": {**arguments, "workspace": fallback_ws}}
            if wire is not None and params.get("name") == "ctx":
                arguments = params.get("arguments")
                if isinstance(arguments, dict):
                    opts = arguments.get("options")
                    if opts is None:
                        opts = {}
                    if isinstance(opts, dict) and "wire" not in opts and "compact" not in opts:
                        params = {
                            **params,
                            "arguments": {**arguments, "options": {**opts, "wire": wire}},
                        }
            reply(
                msg_id,
                _tool_call(
                    params,
                    edit_workspace=pinned_workspace if with_edits else None,
                    pinned_workspace=pinned_workspace,
                ),
            )
        elif method == "ping":
            reply(msg_id, {})
        elif msg_id is not None:
            reply(msg_id, error={"code": -32601, "message": f"method not found: {method}"})
    return 0
