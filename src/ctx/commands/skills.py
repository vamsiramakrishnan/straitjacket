"""`ctx skill search|load|list|sdk-build` — the catalog behind the
hierarchical surface: skills and MCP-backed SDKs are found by search, loaded
by id, and executed through `ctx py` with `from ctx_sdk import <server>`.

Every printed line passes the model-visible pipeline: a SKILL.md is file
content like any other, and may quote a credential.
"""

from __future__ import annotations

import sys


def _emit(ws, ns, text: str, payload, more: str | None = None) -> int:
    from ctx.textutil import bounded, model_visible, redact_strings

    if getattr(ns, "skill_json", False):
        import json

        print(json.dumps(redact_strings(payload, ws.config.redaction), indent=2, sort_keys=True))
        return 0
    print(bounded(model_visible(text, ws.config.redaction), ws.config.budgets.result_tokens,
                  truncation_continuation=more))
    return 0


def cmd_skill(ws, ns) -> int:
    from ctx import skill_catalog as cat

    sub = ns.skill_cmd
    try:
        if sub == "search":
            cards = cat.build_index(ws.root)
            query = " ".join(ns.query)
            results = cat.rank(cards, query, ns.limit)
            return _emit(ws, ns, cat.render_search(query, results, len(cards)), results)
        if sub == "load":
            doc = cat.load(ws.root, ns.id)
            return _emit(ws, ns, cat.render_load(doc), doc, cat.rest_of(doc))
        if sub == "list":
            cards = cat.build_index(ws.root)
            return _emit(ws, ns, cat.render_list(cards), [cat.public_card(c) for c in cards])
        if sub == "sdk-build":
            return _sdk_build(ws, ns)
    except cat.SkillCatalogError as e:
        print(f"ctx skill {sub}: {e}", file=sys.stderr)
        return 2
    print(f"ctx skill: unknown subcommand {sub!r}", file=sys.stderr)
    return 2


def _sdk_build(ws, ns) -> int:
    try:
        from ctx.mcp_sdk import build_all
    except ImportError as e:
        print(
            f"ctx skill sdk-build: SDK generator unavailable ({type(e).__name__}: {e}); "
            "this ctx build does not ship ctx.mcp_sdk",
            file=sys.stderr,
        )
        return 2
    rows = build_all(ws.root, servers=list(ns.server or []) or None, use_anvil=ns.anvil)
    lines = [f"[ctx skill sdk-build · {len(rows)} servers]"]
    for r in rows:
        tools = r.get("tools")
        n = len(tools) if isinstance(tools, (list, tuple)) else tools
        reason = f" — {r['reason']}" if r.get("reason") else ""
        lines.append(f"{r.get('name')}: {r.get('status')}" + (f" ({n} tools)" if n else "") + reason)
    lines += ["next:", "  ctx skill search <words>"]
    _emit(ws, ns, "\n".join(lines), rows)
    return 1 if any(r.get("status") == "refused" for r in rows) else 0
