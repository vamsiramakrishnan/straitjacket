"""CLI command handler for `ctx tools` (`status`, `install`)."""

from __future__ import annotations


def cmd_tools(ws, ns) -> int:
    from ctx.tools_install import (
        TOOL_CATALOG,
        install_tools,
        render_status_table,
        select_tools,
    )

    action = getattr(ns, "tools_action", "status") or "status"
    if action == "status":
        print(render_status_table(TOOL_CATALOG))
        return 0
    if action == "install":
        specs = select_tools(
            ws.root,
            install_all=bool(getattr(ns, "all", False)),
            auto=bool(getattr(ns, "auto", False)),
            lsp=bool(getattr(ns, "lsp", False)),
            scip=bool(getattr(ns, "scip", False)),
            semgrep=bool(getattr(ns, "semgrep", False)),
            ast_grep=bool(getattr(ns, "ast_grep", False)),
        )
        rc, lines = install_tools(specs, dry_run=bool(getattr(ns, "dry_run", False)))
        for line in lines:
            print(line)
        print()
        print(render_status_table(specs))
        return rc
    return 2
