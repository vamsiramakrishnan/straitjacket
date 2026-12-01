"""`ctx contracts`: cross-repo API contract discovery and matching."""

from __future__ import annotations

import sys


def cmd_contracts(ws, ns) -> int:
    from ctx.api_contracts import (
        filter_contracts_payload,
        format_contracts_report,
        scan_contracts,
    )
    from ctx.commands.emit import emit_structured
    from ctx.textutil import model_visible, redact_strings
    from ctx.wire import resolve_wire_mode

    raw_repos = getattr(ns, "repos", None) or ()
    extra_repos = [raw_repos] if isinstance(raw_repos, str) else list(raw_repos)

    raw_kind = getattr(ns, "kind", None) or ()
    kinds = [raw_kind] if isinstance(raw_kind, str) else list(raw_kind)

    only_orphans = bool(getattr(ns, "orphans", False))
    only_cross_repo = bool(getattr(ns, "cross_repo", False))
    include_aliases = not bool(getattr(ns, "no_aliases", False))
    as_json = bool(getattr(ns, "as_json", False))
    wire_mode = resolve_wire_mode(
        getattr(ns, "wire", None),
        compact=bool(getattr(ns, "compact", False)),
    )

    try:
        payload = scan_contracts(
            ws,
            extra_repos=extra_repos,
            kinds=kinds,
            include_aliases=include_aliases,
        )
    except ValueError as exc:
        print(f"ctx contracts: {exc}", file=sys.stderr)
        return 2

    if as_json or wire_mode == "cx1":
        out = filter_contracts_payload(
            payload,
            only_orphans=only_orphans,
            only_cross_repo=only_cross_repo,
        )
        safe = redact_strings(out, ws.config.redaction)
        print(emit_structured(safe, ns=ns, indent=2, sort_keys=True))
    else:
        report = format_contracts_report(
            payload,
            only_orphans=only_orphans,
            only_cross_repo=only_cross_repo,
        )
        print(model_visible(report, ws.config.redaction))
    return 0
