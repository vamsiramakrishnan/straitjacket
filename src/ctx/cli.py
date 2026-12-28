"""ctx command-line interface.

Latency design: the hook subcommand (`ctx hook antigravity pre-tool-use`)
is dispatched before argparse and before any heavy import, because it runs
on every intercepted tool call. Everything else loads lazily.
"""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv

    # ------------------------------------------------------ hook fast path
    if len(args) >= 3 and args[0] == "hook" and args[1] in ("antigravity", "claude-code", "codex", "hermes", "omp", "opencode", "dsh"):
        if args[3:4] == ["--plugin"]:
            # A host plugin asks. Hooks the user already set up win, so no event is handled twice.
            from ctx.plugin_host import NEUTRAL, wired_elsewhere

            if wired_elsewhere(args[1], args[2]):
                sys.stdout.write(NEUTRAL.get((args[1], args[2]), "{}") + "\n")
                return 0
        if args[2] == "user-prompt-submit":
            from ctx.task_context import main_prompt

            return main_prompt(flavor=args[1])
        if args[2] == "pre-tool-use":
            from ctx.hook import main_pre_tool_use

            return main_pre_tool_use(flavor=args[1])
        if args[2] == "post-tool-use":
            from ctx.hook import main_post_tool_use

            return main_post_tool_use(flavor=args[1])
        if args[2] == "post-tool-use-failure":
            from ctx.hook import main_post_tool_use_failure

            return main_post_tool_use_failure(flavor=args[1])
        # Antigravity has no SessionStart event; its pre-invocation hook is the
        # equivalent slot and shares the pre-flight body.
        if args[2] in ("session-start", "pre-invocation"):
            from ctx.hook import main_session_start

            return main_session_start(flavor=args[1])
        if args[2] == "session-end":
            from ctx.carry import main_leave

            return main_leave()
        if args[2] == "carry-ready":
            from ctx.carry import main_ready

            return main_ready()
        # Unknown hook stage: still emit exactly one valid decision.
        sys.stdout.write('{"decision":"allow"}\n')
        return 0

    leading, rest = _peel_leading_global_flags(args)

    # ------------------------------------------------- statusline fast path
    # `ctx statusline <host>` is invoked by a host's status-line command on
    # every render, so it stays off the full-CLI path: read one JSON payload
    # on stdin, print one line, never raise (a status line must not break the
    # host REPL). `ctx statusline codex --rollout <path>` summarises a Codex
    # session rollout instead (Codex's bar is fixed built-in items).
    if rest and rest[0] == "statusline":
        sl_args: list[str] = []
        i = 0
        while i < len(leading):
            tok = leading[i]
            if tok == "--workspace":
                sl_args.append(tok)
                sl_args.append(leading[i + 1])
                i += 2
            elif tok.startswith("--workspace="):
                sl_args.append(tok)
                i += 1
            elif tok == "--wire":
                if leading[i + 1] not in ("default", "cx1"):
                    print(
                        f"ctx: argument --wire: invalid choice: {leading[i + 1]!r} "
                        "(choose from 'default', 'cx1')",
                        file=sys.stderr,
                    )
                    return 2
                i += 2
            elif tok.startswith("--wire="):
                val = tok.split("=", 1)[1]
                if val not in ("default", "cx1"):
                    print(
                        f"ctx: argument --wire: invalid choice: {val!r} "
                        "(choose from 'default', 'cx1')",
                        file=sys.stderr,
                    )
                    return 2
                i += 1
            else:
                i += 1
        sl_args.extend(rest[1:])
        return _statusline_main(sl_args)

    # ------------------------------------------------- surface gateway fast path
    # `ctx surface gateway` runs the progressive-disclosure MCP server (stdio);
    # it must not parse the full CLI, exactly like `ctx mcp`.
    if len(rest) >= 2 and rest[0] == "surface" and rest[1] == "gateway":
        import os

        from ctx.surface_gateway import serve_gateway

        ws = None
        for idx, tok in enumerate(args):
            if tok == "--workspace" and idx + 1 < len(args):
                ws = args[idx + 1]
            elif tok.startswith("--workspace="):
                ws = tok.split("=", 1)[1] or None
        # --backends <file>: a per-session backend snapshot (from `ctx wrap
        # --surface <profile>`); reveal state then stays in memory.
        backends = None
        if "--backends" in args:
            i = args.index("--backends")
            backends = args[i + 1] if i + 1 < len(args) else None
        return serve_gateway(ws or os.getcwd(), backends_file=backends)

    # ------------------------------------------------- supervisor fast path
    # Hidden: `ctx job _supervise <jobdir>` is spawned detached by
    # `ctx run --bg`; it must not resolve a workspace or parse the full CLI.
    if len(args) >= 3 and args[0] == "job" and args[1] == "_supervise":
        from ctx.jobs import supervise_main

        return supervise_main(args[2])

    if rest and rest[0] == "daemon":
        from ctx.daemon import main as daemon_main

        return daemon_main(rest[1:])

    if rest and rest[0] == "mcp":
        return _mcp_main([*leading, *rest[1:]])

    return _main_slow(args)


def _peel_leading_global_flags(args: list[str]) -> tuple[list[str], list[str]]:
    """Peel leading global flags (``--workspace``, ``--wire``, ``--compact``)
    from ``args`` without importing any modules."""
    leading: list[str] = []
    i = 0
    n = len(args)
    while i < n:
        tok = args[i]
        if tok in ("--workspace", "--wire"):
            if i + 1 >= n:
                break
            leading.append(tok)
            leading.append(args[i + 1])
            i += 2
        elif tok.startswith("--workspace=") or tok.startswith("--wire="):
            leading.append(tok)
            i += 1
        elif tok == "--compact":
            leading.append(tok)
            i += 1
        else:
            break
    return leading, args[i:]


_MCP_USAGE = (
    "usage: ctx mcp [--bounded-only] [--workspace PATH] [--lock-workspace] [--with-edits] [--wire default|cx1] [--compact]\n"
    "\n"
    "Serve the bounded MCP retrieval server over stdio (JSON-RPC 2.0).\n"
    "  --bounded-only    serve observe-class retrieval ops only (default)\n"
    "  --workspace PATH  pin server to PATH (rejects arguments.workspace overrides)\n"
    "  --lock-workspace  pin server to current working directory\n"
    "  --with-edits      also expose ctx_edit anchored edit tool (requires --workspace)\n"
    "  --wire MODE       structured wire format: default (JSON) or cx1 (CX1/1 compact)\n"
    "  --compact         shorthand for --wire cx1\n"
)

_STATUSLINE_USAGE = (
    "usage: ctx statusline <host> [--rollout PATH] [--workspace PATH]\n"
    "\n"
    "Render one compact status line from host JSON on stdin (or a Codex rollout JSONL).\n"
)


def _mcp_main(rest: list[str]) -> int:
    """Fast path for `ctx mcp`: parse flags cleanly before reading stdio."""
    workspace: str | None = None
    bounded_only = False
    with_edits = False
    lock_workspace = False
    explicit_wire: str | None = None
    compact_flag = False
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok in ("-h", "--help"):
            sys.stdout.write(_MCP_USAGE)
            return 0
        if tok == "--bounded-only":
            bounded_only = True
            i += 1
        elif tok == "--with-edits":
            with_edits = True
            i += 1
        elif tok == "--lock-workspace":
            lock_workspace = True
            i += 1
        elif tok == "--compact":
            compact_flag = True
            i += 1
        elif tok == "--wire":
            if i + 1 >= len(rest) or rest[i + 1] not in ("default", "cx1"):
                print("ctx mcp: --wire requires 'default' or 'cx1'", file=sys.stderr)
                sys.stderr.write(_MCP_USAGE)
                return 2
            explicit_wire = rest[i + 1]
            i += 2
        elif tok.startswith("--wire="):
            wire_val = tok.split("=", 1)[1]
            if wire_val not in ("default", "cx1"):
                print("ctx mcp: --wire requires 'default' or 'cx1'", file=sys.stderr)
                sys.stderr.write(_MCP_USAGE)
                return 2
            explicit_wire = wire_val
            i += 1
        elif tok == "--workspace":
            if i + 1 >= len(rest) or not rest[i + 1]:
                print("ctx mcp: --workspace requires a path", file=sys.stderr)
                sys.stderr.write(_MCP_USAGE)
                return 2
            workspace = rest[i + 1]
            i += 2
        elif tok.startswith("--workspace="):
            workspace = tok.split("=", 1)[1]
            if not workspace:
                print("ctx mcp: --workspace requires a path", file=sys.stderr)
                sys.stderr.write(_MCP_USAGE)
                return 2
            i += 1
        else:
            print(f"ctx mcp: unknown argument: {tok}", file=sys.stderr)
            sys.stderr.write(_MCP_USAGE)
            return 2

    # Explicit --wire takes precedence over --compact (matching resolve_wire_mode).
    wire: str | None = (
        explicit_wire
        if explicit_wire is not None
        else ("cx1" if compact_flag else None)
    )
    if wire is None:
        import os

        if os.environ.get("CTX_WIRE", "").strip():
            from ctx.wire import resolve_wire_mode

            try:
                resolve_wire_mode()
            except ValueError as exc:
                print(f"ctx: {exc}", file=sys.stderr)
                return 2

    from ctx.mcp import serve

    return serve(
        bounded_only=bounded_only,
        workspace=workspace,
        with_edits=with_edits,
        lock_workspace=lock_workspace,
        wire=wire,
    )


def _statusline_main(rest: list[str]) -> int:
    """Fast path for `ctx statusline <host> [--rollout PATH] [--workspace W]`.
    Handles `-h/--help` and unknown flags with exit 2 before reading stdin;
    runtime render errors fail open (empty stdout, exit 0) so a broken status
    line never surfaces an error into the host's prompt."""
    import json
    import os

    host: str | None = None
    rollout = None
    ws = None
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok in ("-h", "--help"):
            sys.stdout.write(_STATUSLINE_USAGE)
            return 0
        if tok == "--rollout":
            if i + 1 >= len(rest) or not rest[i + 1]:
                print("ctx statusline: --rollout requires a path", file=sys.stderr)
                sys.stderr.write(_STATUSLINE_USAGE)
                return 2
            rollout = rest[i + 1]
            i += 2
        elif tok.startswith("--rollout="):
            rollout = tok.split("=", 1)[1]
            if not rollout:
                print("ctx statusline: --rollout requires a path", file=sys.stderr)
                sys.stderr.write(_STATUSLINE_USAGE)
                return 2
            i += 1
        elif tok == "--workspace":
            if i + 1 >= len(rest) or not rest[i + 1]:
                print("ctx statusline: --workspace requires a path", file=sys.stderr)
                sys.stderr.write(_STATUSLINE_USAGE)
                return 2
            ws = rest[i + 1]
            i += 2
        elif tok.startswith("--workspace="):
            ws = tok.split("=", 1)[1]
            if not ws:
                print("ctx statusline: --workspace requires a path", file=sys.stderr)
                sys.stderr.write(_STATUSLINE_USAGE)
                return 2
            i += 1
        elif tok.startswith("-"):
            print(f"ctx statusline: unknown option: {tok}", file=sys.stderr)
            sys.stderr.write(_STATUSLINE_USAGE)
            return 2
        elif host is None:
            host = tok
            i += 1
        else:
            print(f"ctx statusline: unexpected argument: {tok}", file=sys.stderr)
            sys.stderr.write(_STATUSLINE_USAGE)
            return 2

    from ctx import statusline

    host = host or "claude-code"
    try:
        if rollout is not None:
            line = statusline.codex_rollout_summary(rollout, workspace_root=ws)
        else:
            raw = sys.stdin.read()
            payload = json.loads(raw) if raw.strip() else {}
            if ws is None:
                ws = (
                    _json_dig(payload, "workspace.current_dir", "workspace.project_dir", "cwd")
                    or os.getcwd()
                )
            # A Codex Stop-hook payload carries no tokens but names the session
            # rollout — summarise that for a priced line.
            tp = _json_dig(payload, "transcript_path")
            if host == "codex" and tp:
                line = statusline.codex_rollout_summary(tp, workspace_root=ws)
            else:
                line = statusline.render(host, payload, workspace_root=ws)
    except Exception:
        line = ""
    if line:
        sys.stdout.write(line + "\n")
    return 0


def _json_dig(obj, *paths):
    for path in paths:
        cur = obj
        ok = True
        for key in path.split("."):
            if isinstance(cur, dict) and key in cur:
                cur = cur[key]
            else:
                ok = False
                break
        if ok and isinstance(cur, str) and cur:
            return cur
    return None


# ------------------------------------------------------- command dispatch
# One row per command: the module under ctx.commands that implements it, the
# handler, and whether the dispatcher resolves the workspace for it.
#
# This is a table of strings, not of functions, on purpose. Importing every
# handler at module scope would pull all 34 commands' dependencies into every
# `ctx` invocation — including the hook fast path above, which must stay
# cheap. `_handler_for` imports exactly the one module the invoked command
# needs, which is what the old if/elif chain achieved by inlining.
#
# wants_workspace=False means the handler resolves its own workspace (wrap,
# antigravity) or needs none at all (proxy, replay) — those ran before
# `resolve_workspace` in the chain and still do.
#
# `ctx.cliux` owns the one-line help for each of these names, and
# tests/test_cliux.py holds the two surfaces to each other. Adding a row here
# without a cliux entry (or the reverse) fails that test by design.
_COMMANDS: dict[str, tuple[str, str, bool]] = {
    # module      function            wants_workspace
    "run": ("execute", "cmd_run", True),
    "job": ("execute", "cmd_job", True),
    "jobs": ("execute", "cmd_jobs", True),
    "py": ("execute", "cmd_py", True),
    "seq": ("execute", "cmd_seq", True),
    "search": ("retrieve", "cmd_search", True),
    "get": ("retrieve", "cmd_get", True),
    "stats": ("retrieve", "cmd_stats", True),
    "diff": ("retrieve", "cmd_diff", True),
    "image": ("binary", "cmd_image", True),
    "intake": ("intake", "cmd_intake", True),
    "view": ("view", "cmd_view", True),
    "map": ("retrieve", "cmd_map", True),
    "def": ("retrieve", "cmd_def", True),
    "refs": ("retrieve", "cmd_refs", True),
    "lsp": ("retrieve", "cmd_lsp", True),
    "diag": ("retrieve", "cmd_diag", True),
    "callers": ("retrieve", "cmd_callers", True),
    "callees": ("retrieve", "cmd_callees", True),
    "impact": ("retrieve", "cmd_impact", True),
    "impls": ("retrieve", "cmd_impls", True),
    "cycles": ("retrieve", "cmd_cycles", True),
    "contracts": ("contracts", "cmd_contracts", True),
    "q": ("retrieve", "cmd_q", True),
    "pack": ("retrieve", "cmd_pack", True),
    "capsule": ("retrieve", "cmd_capsule", True),
    "edit": ("edit", "cmd_edit", True),
    "rewrite": ("rewrite", "cmd_rewrite", True),
    "plan": ("plans", "cmd_plan", True),
    "ask": ("plans", "cmd_ask", True),
    "semantic": ("semantic", "cmd_semantic", True),
    "decide": ("decide", "cmd_decide", True),
    "surface": ("surfaces", "cmd_surface", True),
    "prune": ("surfaces", "cmd_prune", True),
    "gain": ("admin", "cmd_gain", True),
    "init": ("admin", "cmd_init", True),
    "doctor": ("admin", "cmd_doctor", True),
    "index": ("admin", "cmd_index", True),
    "gc": ("admin", "cmd_gc", True),
    "pin": ("admin", "cmd_pin", True),
    "checkpoint": ("admin", "cmd_checkpoint", True),
    "debt": ("admin", "cmd_debt", True),
    "skill": ("skills", "cmd_skill", True),
    "policy": ("admin", "cmd_policy", True),
    "ladders": ("admin", "cmd_ladders", True),
    "coverage": ("coverage", "cmd_coverage", True),
    "orchestrate": ("hosts", "cmd_orchestrate", True),
    "collab": ("collab", "cmd_collab", True),
    "compress": ("compress", "cmd_compress", True),
    "task": ("hosts", "cmd_task", True),
    "relay": ("hosts", "cmd_relay", True),
    "setup": ("hosts", "cmd_setup", False),
    "tools": ("tools", "cmd_tools", True),
    "replay": ("history", "cmd_replay", False),
    "wrap": ("hosts", "cmd_wrap", False),
    "agent": ("hosts", "cmd_agent", True),
    "antigravity": ("hosts", "cmd_antigravity", False),
    "proxy": ("hosts", "cmd_proxy", False),
}


# --------------------------------------------------------------- full CLI
#: Verbs that print text stored by an EARLIER call (ledger notes and goals,
#: relay messages): their whole stdout passes the model-visible pipeline
#: once before it is printed (textutil's "what is redacted" statement).
_STORED_TEXT_VERBS = frozenset({"task", "relay"})


def _run_redacting_stdout(handler, ws, ns) -> int:
    import io

    from ctx.textutil import model_visible

    buf = io.StringIO()
    real = sys.stdout
    sys.stdout = buf
    try:
        code = handler(ws, ns)
    finally:
        sys.stdout = real
    out = buf.getvalue()
    if out:
        text = model_visible(out.rstrip("\n"), ws.config.redaction)
        sys.stdout.write(text + "\n")
    return code


def _main_slow(args: list[str]) -> int:
    """The front door, then parse, then one handler. Every command is a row
    in _COMMANDS; nothing is special-cased here."""
    front = _front_door(args)
    if front is not None:
        return front

    first_cmd = _first_command_token(args)
    only_cmd = first_cmd if first_cmd in _COMMANDS else None
    parser = _build_parser(only_command=only_cmd)
    ns = parser.parse_args(args)

    import os

    if os.environ.get("CTX_WIRE", "").strip():
        from ctx.wire import resolve_wire_mode

        try:
            resolve_wire_mode(
                getattr(ns, "wire", None),
                compact=bool(getattr(ns, "compact", False)),
            )
        except ValueError as exc:
            print(f"ctx: {exc}", file=sys.stderr)
            return 2

    from ctx.workspace import WorkspaceError, resolve_workspace

    try:
        handler, wants_workspace = _handler_for(ns.cmd)
        if handler is None:
            parser.error(f"unhandled command {ns.cmd!r}")
            return 2  # pragma: no cover
        if not wants_workspace:
            return handler(ns)
        ws = resolve_workspace(ns.workspace)
        # Every clip of model-visible text honours this workspace's
        # [redaction] policy (textutil.clip_redacting reads the scope).
        from ctx.textutil import redaction_scope

        with redaction_scope(ws.config.redaction):
            if ns.cmd in _STORED_TEXT_VERBS:
                return _run_redacting_stdout(handler, ws, ns)
            return handler(ws, ns)
    except WorkspaceError as e:
        print(f"ctx: workspace error: {e}", file=sys.stderr)
        return 2
    except Exception as e:
        return unhandled(getattr(ns, "cmd", None), e)


# Escape hatch for the blanket handler below. Follows the CTX_* convention
# (CTX_NO_CTAGS, CTX_EMISSION_GATE, …): set to anything truthy.
DEBUG_ENV = "CTX_DEBUG"


def debug_enabled() -> bool:
    import os

    return bool(os.environ.get(DEBUG_ENV))


def format_error(cmd: str | None, e: BaseException, *, hint: bool = True) -> str:
    """The one message an unhandled exception produces, wherever it escapes.

    `str(e)` alone is frequently unactionable AND unattributable: a KeyError
    escaping a handler used to render as

        ctx: 'focus'

    which names neither the command that failed nor the kind of failure. So
    the message always carries the command and the exception type, and
    ``CTX_DEBUG=1`` promotes it to the real traceback (there was previously
    no way anywhere in the tool to ask for one).

    One prefix, not two: the CLI said ``ctx:`` and the MCP server said
    ``ctx error:`` for the same handler. ``ctx:`` wins — it is what every
    verb-attributed message already uses (``ctx get: …``), and over MCP the
    ``isError`` flag already carries the "this is an error" bit."""
    head = f"ctx {cmd}:" if cmd else "ctx:"
    detail = str(e) or repr(e)
    tail = "" if (debug_enabled() or not hint) else f"\n  (set {DEBUG_ENV}=1 for the traceback)"
    return f"{head} {type(e).__name__}: {detail}{tail}"


def unhandled(cmd: str | None, e: BaseException) -> int:
    """Print ``format_error`` (plus the traceback under CTX_DEBUG) and return
    the documented "ctx itself failed" code."""
    if debug_enabled():
        import traceback

        traceback.print_exception(type(e), e, e.__traceback__, file=sys.stderr)
    print(format_error(cmd, e), file=sys.stderr)
    return 1


def _handler_for(cmd: str):
    """Resolve one command name to its implementation, importing exactly the
    one module that implements it (see _COMMANDS). Returns (handler, wants
    workspace); (None, False) for a name the table does not know."""
    entry = _COMMANDS.get(cmd)
    if entry is None:
        return None, False
    module, func, wants_workspace = entry
    from importlib import import_module

    return getattr(import_module("ctx.commands." + module), func), wants_workspace


def _first_command_token(args: list[str]) -> str | None:
    """Locate the subcommand token after skipping leading global flags."""
    value_flags = {"--workspace", "--wire"}
    bool_flags = {"--compact"}
    i = 0
    while i < len(args):
        tok = args[i]
        if tok in value_flags:
            i += 2
            continue
        if any(tok.startswith(f + "=") for f in value_flags) or tok in bool_flags:
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok
    return None


def _front_door(args: list[str]):
    """The human surface, answered before argparse: bare/`help` invocations
    and misspelled commands. Returns an exit code when it handled the call,
    None to fall through to the parser."""
    from ctx import cliux

    # argparse would print all 34 commands in source order as one wall. Show a
    # grouped, plain-English path instead; `help --all` still reveals everything.
    _flags = {a for a in args if a.startswith("-")}
    first_cmd = _first_command_token(args)
    _wants_all = "--all" in _flags or "--help-all" in _flags
    if (
        not args
        or first_cmd == "help"
        or (first_cmd is None and any(f in _flags for f in ("-h", "--help", "--help-all")))
    ):
        # `ctx run --help` must still reach argparse; only bare/global help asks here.
        print(cliux.render_help(show_all=_wants_all))
        return 0
    # `ctx summarise` should suggest a command, not dump the whole list twice.
    if first_cmd is not None and first_cmd not in cliux.all_commands():
        print(cliux.did_you_mean(first_cmd), file=sys.stderr)
        return 2
    return None


def _build_parser(only_command: str | None = None):
    """The whole `ctx` argument surface, built in one place. Argparse is
    imported here, not at module scope, so the fast paths in main() never pay
    for it. Every subcommand's one-liner is overwritten from cliux at the end,
    so the vocabulary a user meets is edited in one file."""
    import argparse

    from ctx import cliux

    class _Parser(argparse.ArgumentParser):
        """argparse's default usage line is the 34-name brace expansion, so a
        single mistyped flag re-floods the wall we just removed. Print the
        compact usage and point at `ctx help` instead."""

        def error(self, message: str):  # noqa: D102
            self.exit(2, f"ctx: {message}\n\nSee:  ctx help\n")

    parser = _Parser(
        prog="ctx",
        usage="ctx [--workspace PATH] <command> [args]",
        description=cliux.TAGLINE,
        epilog=cliux.QUICKSTART,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    from ctx import __version__

    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
        help="print the installed ctx-harness version and exit",
    )
    parser.add_argument(
        "--workspace", metavar="PATH",
        help="repo to work in (default: the git root above the current directory)",
    )
    parser.add_argument(
        "--wire", choices=("default", "cx1"), default=None,
        help="structured wire format: default (JSON) or cx1 (CX1/1 compact lossless)",
    )
    parser.add_argument(
        "--compact", action="store_true", default=False,
        help="shorthand for --wire cx1 on structured outputs",
    )

    def _add_wire_flags(p) -> None:
        p.add_argument(
            "--wire", choices=("default", "cx1"), default=argparse.SUPPRESS,
            help="structured wire format: default (JSON) or cx1 (CX1/1 compact lossless)",
        )
        p.add_argument(
            "--compact", action="store_true", default=argparse.SUPPRESS,
            help="shorthand for --wire cx1",
        )

    sub = parser.add_subparsers(dest="cmd", required=True)
    def _want(name: str) -> bool:
        return only_command is None or only_command == name


    if _want('semantic'):
        p_semantic = sub.add_parser("semantic", help="explicit model analysis over selected evidence")
        semantic_sub = p_semantic.add_subparsers(dest="semantic_cmd", required=True)
        p_semantic_prepare = semantic_sub.add_parser("prepare", help="freeze a selection without calling a model")
        p_semantic_prepare.add_argument("request_file", help="request JSON in the workspace, or - for stdin")
        for name in ("run", "resume", "show"):
            p_semantic_action = semantic_sub.add_parser(name, help={
                "run": "execute the plan's explicitly configured worker",
                "resume": "continue a saved map within its remaining root budget",
                "show": "read the latest report without invoking a worker",
            }[name])
            p_semantic_action.add_argument("handle", help="prepared plan's blob: handle")
            if name != "show":
                p_semantic_action.add_argument("--retry-failed", action="store_true",
                                               help="retry failed or uncertain partitions using additional budget")

    if _want('decide'):
        p_decide = sub.add_parser(
            "decide",
            help="ask the decision model a yes/no, choice or score question about a text",
            description=(
                "Ask the hosted decision model ([decider], off unless the account-home\n"
                "config turns it on) one question about the text on stdin or in --file.\n"
                "Only the last [decider] max_input_bytes of the text are sent (the tail),\n"
                "with every secret redacted; a repeat within 6 hours is answered from a\n"
                "local memo without a request."),
            epilog=(
                "output and exit codes:\n"
                "  yes/no (default)  'yes p=0.93' exits 0, 'no p=0.07' exits 1 (p is P(yes);\n"
                "                    the split is at 0.5, apply your own threshold to p)\n"
                "  --choice          'choice=<id> p=0.99' exits 0\n"
                "  --score           'score=1.12 level=1 (<level>) p=0.83' exits 0\n"
                "  --json            the parsed answer as JSON, with the same exit codes\n"
                "  exit 2            the decider is not on, bad flags or input, or the request\n"
                "                    failed (timeout, http error, missing key, malformed answer)\n"
                "\n"
                "from a ctx py script:\n"
                "  r = subprocess.run([\"ctx\", \"decide\", \"Did the deploy fail?\"], input=log,\n"
                "                     capture_output=True, text=True)\n"
                "  if r.returncode == 0: ...   # yes"),
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        p_decide.add_argument("question", nargs="?", help="the question, in plain words")
        p_decide.add_argument(
            "--session-report", action="store_true",
            help='how good "start a new session" advice would have been here ([decider] sessions)')
        p_decide.add_argument(
            "--file", metavar="PATH",
            help="ask about this workspace file instead of stdin (the ignore and secret-path "
                 "rules apply)")
        p_decide.add_argument(
            "--choice", action="extend", nargs="+", metavar="ID[=DESCRIPTION]",
            help="a choice question: 2 to 32 options, by id with an optional description")
        p_decide.add_argument(
            "--score", action="extend", nargs="+", metavar="LEVEL",
            help="a score question: 2 to 10 levels, lowest first")
        p_decide.add_argument("--json", dest="as_json", action="store_true",
                              help="print the parsed answer as canonical JSON")

    if _want('setup'):
        p_setup = sub.add_parser(
            "setup", prog="ctx setup",
            help="detect, configure, and verify installed agents",
        )
        p_setup.add_argument(
            "--host", dest="hosts", action="append",
            help="configure one host (repeatable; default: detect installed hosts)",
        )
        p_setup.add_argument(
            "--all", action="store_true",
            help="request setup for every supported host (Hermes activation needs its CLI)",
        )
        p_setup.add_argument(
            "--repair", action="store_true",
            help="bypass the ready receipt, refresh managed config, and verify again",
        )
        config_mode = p_setup.add_mutually_exclusive_group()
        config_mode.add_argument("--preview", action="store_true", help="show exact Codex/OpenCode configuration diffs without writing")
        config_mode.add_argument("--apply", action="store_true", help="apply safe configuration additions after preview; conflicts still refuse")
        p_setup.add_argument("--remove", action="store_true", help="preview removal of owned Codex/OpenCode contributions; add --apply to remove")
        p_setup.add_argument("--acp", action="store_true", help="configure ACP orchestration for one --host")
        p_setup.add_argument("--acp-model", help="exact model id advertised by the ACP agent")
        p_setup.add_argument("--acp-command", help="override ACP command as a JSON argv array")
        p_setup.add_argument("--acp-tier", choices=("economy", "standard", "frontier"), default="standard")
        p_setup.add_argument("--acp-permissions", choices=("deny", "allow_once"), default="deny",
                            help="how unattended ACP requests are answered; default deny")
        p_setup.add_argument(
            "--prune", action="store_true",
            help="after setup, defer the capabilities this repo does not use and "
                 "compile each configured host's minimal config (ctx prune --apply)",
        )
        p_setup.add_argument(
            "--global", dest="global_install", action="store_true",
            help="install user-global hooks, MCP config, statusLine, private-ledger default, and skill",
        )
        p_setup.add_argument(
            "--git-exclude", action="store_true",
            help="add ctx-harness repo files to .git/info/exclude so git status stays clean",
        )
        p_setup.add_argument(
            "--dry-run", action="store_true",
            help="preview --global changes without writing files",
        )
        p_setup.add_argument(
            "--force", action="store_true",
            help="overwrite an existing unmanaged global SKILL.md during --global setup",
        )
        p_setup.add_argument(
            "--hierarchical", action="store_true",
            help="with --global: move non-kernel ~/.gemini/skills and ~/.agents/skills into the "
                 "ctx catalog (reachable via `ctx skill search`); undo: ctx surface restore",
        )

    if _want('tools'):
        p_tools = sub.add_parser(
            "tools", prog="ctx tools",
            help="inspect and install companion CLI tools (ast-grep, semgrep, LSPs, SCIP)",
        )
        tools_sub = p_tools.add_subparsers(dest="tools_action")
        tools_sub.add_parser("status", help="show installed/missing status for companion tools")
        p_tools_inst = tools_sub.add_parser(
            "install", help="install companion tools (isolated semgrep, ast-grep wheel, LSPs, SCIP)",
        )
        p_tools_inst.add_argument("--all", action="store_true", help="install all supported tools")
        p_tools_inst.add_argument("--auto", action="store_true", help="detect repo languages and install matching tools (default)")
        p_tools_inst.add_argument("--lsp", action="store_true", help="install matching LSP servers")
        p_tools_inst.add_argument("--scip", action="store_true", help="install matching SCIP indexers")
        p_tools_inst.add_argument("--semgrep", action="store_true", help="install semgrep in an isolated uv/pipx tool env")
        p_tools_inst.add_argument("--ast-grep", action="store_true", help="install ast-grep CLI via pure Python wheel")
        p_tools_inst.add_argument("--dry-run", action="store_true", help="print install commands without executing them")

    if _want('run'):
        p_run = sub.add_parser("run", help="execute a command with birth-time capture")
        p_run.add_argument("--focus", help="deterministic evidence-selection query")
        p_run.add_argument("--cwd", help="working directory relative to the workspace")
        p_run.add_argument("--shell", action="store_true", help="run one string through the shell")
        p_run.add_argument("--json", action="store_true",
                           help="one ctx.command-result/v1 object with typed command status and bounded output")
        _add_wire_flags(p_run)
        p_run.add_argument(
            "--passthrough", action="store_true",
            help="hook mode: exit with the wrapped command's own status, and when the "
                 "whole output fits the inline budget print it verbatim (the run: "
                 "handle follows on one line) instead of a receipt",
        )
        p_run.add_argument("--timeout", type=float, default=600.0)
        p_run.add_argument(
            "--bg", action="store_true",
            help="background immediately: supervised run, transcript gets a job handle",
        )
        p_run.add_argument(
            "--bg-after", type=float, dest="bg_after", metavar="T",
            help="stay foreground up to T seconds; if still running, background",
        )
        p_run.add_argument("command", nargs=argparse.REMAINDER, help="-- <command> [args...]")

    if _want('search'):
        p_search = sub.add_parser("search", help="multi-pattern bounded search")
        p_search.add_argument("ref", metavar="handle",
                              help="what to search: repo:path, a run:/blob: handle, or runs: for every saved run")
        p_search.add_argument("patterns", nargs="+")
        p_search.add_argument("--fixed", action="store_true", help="fixed strings, not regex")
        p_search.add_argument("--all", action="store_true", help="require all patterns per target")
        p_search.add_argument("--context", type=int, default=0)
        p_search.add_argument("--glob", help="path glob for repo: searches")
        p_search.add_argument("--scope", help="named monorepo scope from ctx.toml")
        p_search.add_argument("--max-matches", type=int, dest="max_matches")

    if _want('get'):
        p_get = sub.add_parser("get", help="exact bounded slice of a file or artifact")
        p_get.add_argument("ref", metavar="handle",
                           help="what to read: repo:path, or a run:/blob: handle")
        p_get.add_argument(
            "--lines",
            help="A:B line span, or A:B@anchor to verify the content is still there",
        )
        p_get.add_argument("--bytes", help="A:B byte span")
        p_get.add_argument("--records", help="A:B record span (JSONL)")
        p_get.add_argument("--json-pointer", dest="json_pointer", help="RFC 6901 pointer")
        p_get.add_argument(
            "--part",
            help="structured container/notebook part (e.g. sheet:#1:1:50, slide:1, section:1, cell:1, table:users:1:50, member:path)",
        )
        p_get.add_argument("--symbol", help="Python def/class dotted name (stdlib ast)")
        p_get.add_argument("--span", help="opaque span token minted by a digest")
        p_get.add_argument(
            "--hashlines", action="store_true",
            help="prefix each line with its content tag (L40:a3| …)")
        p_get.add_argument(
            "--snapcompact", action="store_true",
            help="render the slice as a monospace bitmap PNG blob instead of text "
                 "(opt-in cost/format tradeoff; requires the `image` extra)")

    if _want('diff'):
        p_diff = sub.add_parser("diff", help="run-to-run regression delta digest")
        p_diff.add_argument("ref_a", metavar="handle_before", help="the earlier run handle")
        p_diff.add_argument("ref_b", metavar="handle_after", help="the later run handle")

    if _want('image'):
        p_image = sub.add_parser(
            "image", help="inspect or compare binary image/PDF evidence"
        )
        p_image.add_argument(
            "image_cmd", choices=("digest", "diff"),
            help="digest <file>... or diff <before> <after>",
        )
        p_image.add_argument("files", nargs="+", help="workspace-relative file path(s)")

    if _want('intake'):
        p_intake = sub.add_parser(
            "intake",
            help="store pasted text, a file, stdin or the clipboard; print a short digest and a handle",
        )
        p_intake.add_argument(
            "path", nargs="?", metavar="PATH",
            help="workspace file to store, or - for stdin (default when stdin is piped)",
        )
        p_intake.add_argument("--label", help="what this is (paste, log, spec…); part of its identity")
        p_intake.add_argument("--name", help="display name, e.g. the original file name")
        p_intake.add_argument("--focus", help="terms the digest should favour")
        p_intake.add_argument("--json", action="store_true", help="print the ctx.intake/v1 receipt")
        p_intake.add_argument("--clip", action="store_true", help="read the system clipboard")
        p_intake.add_argument(
            "--copy", action="store_true",
            help="put the digest on the clipboard, to paste instead of the payload",
        )
        p_intake.add_argument(
            "--chunks", metavar="handle",
            help="list every chunk of a stored text handle (paged), instead of storing anything",
        )
        p_intake.add_argument(
            "--from", dest="start", type=int, default=1, metavar="N",
            help="with --chunks: first chunk number to list",
        )

    if _want('view'):
        p_view = sub.add_parser(
            "view",
            help="overview-first look at an image or video, with zoom on demand",
            description=(
                "Look at an image, screen recording or video without paying for "
                "every pixel. With no selector an image gives a downscaled "
                "overview with a labelled grid, and a video gives a contact sheet "
                "of timestamped frames plus a metadata census. Zoom reads the "
                "ORIGINAL pixels or frames. The result is a short digest, a "
                "workspace-relative file to open, and exact `next:` commands. "
                "Needs the `image` extra (Pillow) for images and ffmpeg for video; "
                "a missing engine is reported, never a traceback."
            ),
        )
        p_view.add_argument(
            "target",
            help="a file inside the workspace, or a blob:<id> / run:<id>[#stream] address")
        p_view.add_argument("--fit", type=int, metavar="N",
                            help="longest edge in pixels (image/frame) or sheet width")
        p_view.add_argument("--grid", metavar="RxC",
                            help="rows x columns of the labelled grid, e.g. 3x4")
        p_view.add_argument("--cell", metavar="C",
                            help="crop a grid cell (B2) or range (A1:B2) from the original")
        p_view.add_argument("--region", metavar="R",
                            help="crop pixels x,y,w,h or percentages x%%,y%%,w%%,h%% "
                                 "from the original")
        p_view.add_argument("--at", metavar="T",
                            help="one video frame at T: seconds (90) or clock (1:30 = 90s)")
        p_view.add_argument("--range", metavar="A-B",
                            help="a time range, each side seconds or clock: 2-9 or "
                                 "1:23-1:30 ('A:B' is refused as ambiguous); the "
                                 "sheet or scenes cover just this")
        p_view.add_argument("--every", type=float, metavar="S",
                            help="with --range: a frame every S seconds")
        p_view.add_argument("--count", type=int, metavar="N",
                            help="with --range or --sheet: N evenly spaced frames")
        p_view.add_argument("--sheet", action="store_true",
                            help="contact sheet of timestamped frames (video default)")
        p_view.add_argument("--scenes", action="store_true",
                            help="timestamps where the picture changes sharply")
        p_view.add_argument("--subs", action="store_true",
                            help="extract an embedded text subtitle track")
        p_view.add_argument("--json", action="store_true",
                            help="emit the same facts as JSON (schema ctx.view/v1)")

    if _want('edit'):
        p_edit = sub.add_parser(
            "edit", help="plan, preview, and safely apply anchored line edits"
        )
        edit_sub = p_edit.add_subparsers(dest="edit_cmd", required=True)
        p_edit_plan = edit_sub.add_parser(
            "plan", help="seal an anchored edit request against current snapshots"
        )
        p_edit_plan.add_argument("file", help="workspace-relative ctx.edit-request/v1 JSON")
        p_edit_plan.add_argument("--out", required=True, help="workspace-relative plan JSON path")
        p_edit_preview = edit_sub.add_parser(
            "preview", help="preview a sealed ctx.edit-plan/v1 JSON"
        )
        p_edit_preview.add_argument("file", help="workspace-relative plan JSON path")
        p_edit_preview.add_argument(
            "--receipt", help="also write the safe receipt to this workspace-relative path"
        )
        p_edit_preview.add_argument(
            "--speculative", action="store_true",
            help="run shadow in-memory syntax, LSP diagnostic, and caller impact preview without touching disk",
        )
        p_edit_preview.add_argument(
            "--warm-only", action="store_true",
            help="with --speculative, query only already-warm LSP brokers (never cold-spawn)",
        )
        p_edit_preview.add_argument(
            "--timeout", type=float, default=4.0,
            help="shadow LSP timeout in seconds for --speculative preview (default 4.0)",
        )
        _add_wire_flags(p_edit_preview)

        p_edit_apply = edit_sub.add_parser(
            "apply", help="apply a sealed ctx.edit-plan/v1 JSON"
        )
        p_edit_apply.add_argument("file", help="workspace-relative plan JSON path")
        p_edit_apply.add_argument(
            "--receipt", help="also write the safe receipt to this workspace-relative path"
        )
        _add_wire_flags(p_edit_apply)

        p_replace = edit_sub.add_parser("replace", help="preview or apply one anchored span")
        p_replace.add_argument("ref", help="snapshot:id, repo:path, or workspace-relative path")
        p_replace.add_argument("--lines", required=True, help="A:B@anchor, or A:B with an immutable snapshot")
        p_replace.add_argument("--replacement-file", required=True, help="UTF-8 replacement file")
        p_replace.add_argument("--apply", action="store_true", help="apply instead of preview")
        p_replace.add_argument("--speculative", action="store_true",
                               help="run shadow syntax/LSP/caller preview without touching disk")
        p_replace.add_argument("--warm-only", action="store_true",
                               help="with --speculative, use only already-warm LSP brokers")
        p_replace.add_argument("--timeout", type=float, default=4.0,
                               help="shadow LSP timeout in seconds for --speculative preview")
        p_replace.add_argument("--receipt", help="write the full receipt to this path")
        _add_wire_flags(p_replace)

        p_verify = edit_sub.add_parser("verify", help="verify an apply receipt against exact bytes")
        p_verify.add_argument("ref", help="blob: apply receipt")
        p_verify.add_argument("--kind", choices=("syntax", "types", "behavior"), default="behavior")
        p_verify.add_argument("--timeout", type=float, default=60.0)
        p_verify.add_argument("--witness", action="append", default=[], help="also bind this check input file")
        p_verify.add_argument("--receipt", help="write the full verification receipt")
        p_verify.add_argument("command", nargs=argparse.REMAINDER, help="-- command [args...]")

        p_handoff = edit_sub.add_parser("handoff", help="request prewalk from verified progress")
        p_handoff.add_argument("--verification", required=True, help="blob: verification receipt")
        p_handoff.add_argument("--state", required=True, help="checklist and investigation JSON file")

        p_expand = edit_sub.add_parser("expand", help="preview structural expansion from a verified example")
        p_expand.add_argument("--verification", required=True)
        p_expand.add_argument("--pattern", required=True)
        p_expand.add_argument("--replacement", required=True)
        p_expand.add_argument("--lang", required=True)
        p_expand.add_argument("--glob", required=True)
        p_expand.add_argument("--receipt")

        p_advise = edit_sub.add_parser("advise", help="select an edit format from paired evaluation rows")
        p_advise.add_argument("file", help="workspace-relative evaluation JSONL")
        p_advise.add_argument("--model", required=True)
        p_advise.add_argument("--shape", required=True)
        p_advise.add_argument("--strategy", choices=("format", "prewalk"), default="format")
        p_advise.add_argument("--executor-model", help="required for prewalk strategy advice")

    if _want('rewrite'):
        p_rewrite = sub.add_parser(
            "rewrite", help="structural multi-file rewrite in one op (find+edit, transactional)")
        p_rewrite.add_argument("pattern", help="ast-grep metavariable pattern, e.g. 'foo($A)'")
        p_rewrite.add_argument("replacement", help="rewrite template, e.g. 'bar($A)'")
        p_rewrite.add_argument("--lang", help="language: py|js|ts|go|rust|…")
        p_rewrite.add_argument("--glob", help="path glob to scope files")
        p_rewrite.add_argument("--apply", action="store_true",
                               help="write the change (default: preview the diff only)")

    if _want('stats'):
        p_stats = sub.add_parser("stats", help="bounded schema/shape statistics")
        p_stats.add_argument("ref", nargs="?", default="repo:", metavar="handle",
                             help="what to describe (default: this repo)")
        p_stats.add_argument("--scope", help="named monorepo scope")
        p_stats.add_argument(
            "--session",
            action="store_true",
            help="render the current session's wire scorecard (proxy required)",
        )

    if _want('py'):
        p_py = sub.add_parser(
            "py", help="run a Python script; only its digest returns"
        )
        p_py.add_argument(
            "script", nargs="?", help="script text ('-' or omitted reads stdin/heredoc)"
        )
        p_py.add_argument("--file", help="read the script from a workspace file")
        p_py.add_argument("--cwd", help="working directory relative to the workspace")
        p_py.add_argument("--timeout", type=float, default=600.0)
        p_py.add_argument("--focus", help="deterministic evidence-selection query")

    if _want('job'):
        p_job = sub.add_parser("job", help="inspect or control a backgrounded run")
        p_job.add_argument("job_id", help="job id from `ctx run --bg` (prefix ok)")
        p_job.add_argument("--tail", type=int, metavar="N", help="show last N spool lines")
        p_job.add_argument(
            "--wait", action="store_true",
            help="block until the job ends (then its digest), its new output needs attention "
                 "(a prompt, a ready line; exit 0 with a short status), or [jobs] "
                 "wait_slice_s passes (240 s, under the prompt-cache lifetime; exit 124)",
        )
        p_job.add_argument(
            "--timeout", type=float, metavar="T",
            help="bound this wait at T seconds instead of [jobs] wait_slice_s",
        )
        p_job.add_argument(
            "--match", metavar="REGEX",
            help="also wake when a new output line matches REGEX (Python re; implies --wait)",
        )
        p_job.add_argument(
            "--until", metavar="TEXT",
            help="also wake when the decider judges TEXT met by the new output; needs "
                 '[decider] mode = "on" (implies --wait)',
        )
        p_job.add_argument(
            "--stall", type=float, metavar="S",
            help="also wake after S seconds of this wait without new output (implies --wait)",
        )
        p_job.add_argument(
            "--done-only", action="store_true", dest="done_only",
            help="wake only when the job ends or on what you asked for (--match, --until, "
                 "--stall), not on prompts, ready lines or the decider (implies --wait)",
        )
        p_job.add_argument(
            "--kill", action="store_true",
            help="SIGKILL the process group; finalize what spooled",
        )
        p_job.add_argument(
            "--announce", action="store_true",
            help="finalize and publish this job's address to the relay "
                 "(the supervisor runs this itself when a harness is watching jobs)",
        )

    if _want('jobs'):
        sub.add_parser("jobs", help="list this workspace's backgrounded runs")

    if _want('seq'):
        p_seq = sub.add_parser("seq", help="declared command tree: N steps, one round")
        # Both spellings. docs/CLI.md documents the repeatable `--step` form and
        # only the positional was registered, so every invocation that followed
        # the documentation verbatim died on an argparse error. Accepting both is
        # the honest resolution: the documented form works, and the positional
        # that everything else already uses keeps working.
        p_seq.add_argument("steps", nargs="*", default=[],
                           help="shell command strings, run in order")
        p_seq.add_argument("--step", action="append", dest="step", default=[],
                           metavar="CMD",
                           help="a step, repeatable (equivalent to a positional)")
        p_seq.add_argument("--keep-going", action="store_true", dest="keep_going",
                           help="run remaining steps after a failure (default: halt)")
        p_seq.add_argument("--timeout", type=float, help="per-step timeout seconds")
        p_seq.add_argument("--focus", help="bias step digests toward this question")

    if _want('gain'):
        p_gain = sub.add_parser("gain", help="cumulative token/cost savings from telemetry")
        p_gain.add_argument("--json", action="store_true", dest="as_json", help="emit structured JSON")
        p_gain.add_argument("-v", "--verbose", action="store_true", help="show per-verb token and USD breakdown")
        _add_wire_flags(p_gain)

    if _want('prune'):
        p_prune = sub.add_parser(
            "prune",
            help="defer the tools, skills and agents this repo does not use; "
                 "compile each host's minimal config (preview unless --apply)",
        )
        p_prune.add_argument("--apply", action="store_true",
                             help="write the compiled host configs and the receipt (no questions)")
        p_prune.add_argument("--yes", action="store_true",
                             help="accept the rule's recommendation for every prompt and apply")
        p_prune.add_argument("--interactive", action="store_true",
                             help="ask, even when stdin is not a terminal")
        p_prune.add_argument("--host", dest="hosts", action="append",
                             choices=("claude", "codex", "antigravity"),
                             help="compile for this host (repeatable; default claude)")
        p_prune.add_argument("--probe-mcp", action="store_true",
                             help="spawn MCP servers to measure real per-tool schema tokens")
        p_prune.add_argument("--keep", action="append",
                             help="capability id to keep visible regardless (repeatable)")
        p_prune.add_argument("--json", action="store_true", help="machine-readable report")

    if _want('surface'):
        p_surface = sub.add_parser(
            "surface",
            help="audit the capability surface (input side of containment): "
                 "inventory · audit · explain · trim",
        )
        p_surface.add_argument(
            "surface_cmd",
            choices=("inventory", "audit", "explain", "trim", "graph", "compile",
                     "reconcile", "referee", "install-gateway", "restore"),
            help="inventory · audit · explain · trim · graph · compile · reconcile · "
                 "referee · install-gateway · restore",
        )
        p_surface.add_argument("target", nargs="?", help="capability id for `explain`")
        p_surface.add_argument("--json", action="store_true", help="emit structured JSON")
        p_surface.add_argument(
            "--probe-mcp", action="store_true",
            help="spawn each MCP server to measure its real per-tool schema tokens",
        )
        p_surface.add_argument("--profile", help="profile name for `compile` (read-only|local-dev|review|full or ctx.toml)")
        p_surface.add_argument("--host", default=None, choices=("claude", "codex", "antigravity"),
                               help="target host for `compile` (default: claude); "
                                    "`restore`: only this host's quarantined skills (default: all)")
        p_surface.add_argument("--apply", action="store_true",
                               help="`compile`: write the minimal config under .ctx-surface/")
        p_surface.add_argument("--intent", default="",
                               help="`reconcile`: task-intent text used to trigger reveals")
        p_surface.add_argument("--phase", help="`reconcile`: override inferred phase (explore|edit|verify|deliver)")
        p_surface.add_argument("--enforce", action="store_true",
                               help="`reconcile`: apply actions to gateway state (else shadow only)")

    if _want('replay'):
        p_replay = sub.add_parser(
            "replay",
            help="deterministic open-loop replay of recorded Claude Code transcripts",
        )
        p_replay.add_argument("transcripts", nargs="*", help="transcript .jsonl paths")
        p_replay.add_argument(
            "--all-projects",
            action="store_true",
            help="replay every session under ~/.claude/projects",
        )
        p_replay.add_argument("--gaps", action="store_true", help="aggregate coverage-gap table")
        p_replay.add_argument(
            "--regret", dest="replay_regret", action="store_true",
            help="evidence-regret scoreboard: R = actual − oracle per profile "
            "(the measured rate–distortion frontier gap, docs/THEORY.md)",
        )
        p_replay.add_argument(
            "--outcomes", dest="replay_outcomes", action="store_true",
            help="evidence_followup/v1 scoreboard: which emissions were observably "
            "followed up (association, not causation; deterministic, read-only; "
            "open windows censored)",
        )
        p_replay.add_argument(
            "--append-ledger", dest="replay_append_ledger", action="store_true",
            help="with --outcomes: append the events to the workspace "
            ".ctx-session-reads/evidence-followups.jsonl ledger (the input to "
            "`ctx policy compile --plan-value`) — an explicit user action, "
            "never a runtime side effect",
        )
        p_replay.add_argument(
            "--gold", dest="replay_gold", default="",
            help="score the trajectory against a ctx.gold/v1 file: which annotated "
                 "regions the agent actually opened, at what token cost",
        )
        p_replay.add_argument(
            "--gold-root", dest="replay_gold_root", default="",
            help="checkout the transcript's absolute paths are under (default: the "
                 "workspace). Gold annotations are repo-relative and the file "
                 "carries no root, so without this a native arm's absolute "
                 "Read/Edit paths score as nothing",
        )
        p_replay.add_argument(
            "--block-overlap", dest="replay_block_overlap", type=float, default=0.5,
            help="fraction of a gold block that must be observed to count (default 0.5)",
        )
        p_replay.add_argument(
            "--picker", dest="replay_picker", action="store_true",
            help="evidence-map picker report from this workspace's ledgers: per mode, "
                 "digests, follow-up fetches of the same handle, shadow disagreement")
        p_replay.add_argument("--json", dest="replay_json", action="store_true")

    if _want('debt'):
        p_debt = sub.add_parser("debt", help="declared-omission ledger for deferred decisions")
        debt_sub = p_debt.add_subparsers(dest="debt_cmd", required=True)
        p_da = debt_sub.add_parser("add", help="declare a deferred decision")
        p_da.add_argument("note", help="what was deferred and why")
        p_da.add_argument("--ref", default="", help="coordinates, e.g. repo:src/x.py:120")
        debt_sub.add_parser("list", help="show outstanding declared debt")
        p_dr = debt_sub.add_parser("resolve", help="mark a debt entry resolved")
        p_dr.add_argument("id", help="entry id from `ctx debt list`")

    if _want('skill'):
        p_skill = sub.add_parser("skill", help="search, load and build the skill and MCP SDK catalog")
        skill_sub = p_skill.add_subparsers(dest="skill_cmd", required=True)
        p_ss = skill_sub.add_parser("search", help="rank skills and MCP SDKs for a query")
        p_ss.add_argument("query", nargs="+", help="words describing the task")
        p_ss.add_argument("--limit", type=int, default=8, help="results to show (default 8)")
        p_ss.add_argument("--json", dest="skill_json", action="store_true")
        p_sl = skill_sub.add_parser("load", help="print one skill's body, or an SDK's import and tool signatures")
        p_sl.add_argument("id", help="id from `ctx skill search` (or a unique name)")
        p_sl.add_argument("--json", dest="skill_json", action="store_true")
        p_sli = skill_sub.add_parser("list", help="every catalog card, with shadowed duplicates")
        p_sli.add_argument("--json", dest="skill_json", action="store_true")
        p_sb = skill_sub.add_parser("sdk-build", help="generate ctx_sdk modules for stdio MCP servers")
        p_sb.add_argument("--server", action="append", help="only this server (repeatable)")
        p_sb.add_argument("--anvil", default="auto", metavar="MODE",
                          help="anvil probing mode passed to the generator (default auto)")
        p_sb.add_argument("--json", dest="skill_json", action="store_true")

    if _want('compress'):
        p_compress = sub.add_parser("compress", help="extract local evidence and preserve the original")
        p_compress.add_argument("file")
        p_compress.add_argument("--query", required=True)
        p_compress.add_argument("--budget-bytes", type=int, default=2048)
        p_compress.add_argument("--require-line", action="append", type=int, default=[])
        p_compress.add_argument("--cache-prefix", help="stable reference file kept before changing evidence/query")

    if _want('collab'):
        p_col = sub.add_parser(
            "collab",
            help="hand bounded tasks between your coding agents with leases, "
                 "completion packets, and cross-reviews",
        )
        col_sub = p_col.add_subparsers(dest="col_cmd", required=True)
        p_cn = col_sub.add_parser("new", help="create a task")
        p_cn.add_argument("--goal", required=True)
        p_cn.add_argument("--owns", default="", help="comma-separated paths the worker owns")
        p_cn.add_argument("--avoid", default="", help="comma-separated paths to never touch")
        p_cn.add_argument("--verify", default="", help="acceptance command")
        p_cn.add_argument("--context", default="", help="comma-separated files to read first")
        p_cn.add_argument("--by", default="coordinator", help="creating harness")
        col_sub.add_parser("list", help="tasks with holder, status, reviews")
        p_cs = col_sub.add_parser("show", help="full event history for one task")
        p_cs.add_argument("task_id")
        p_cc = col_sub.add_parser("claim", help="take the lease on a task")
        p_cc.add_argument("task_id")
        p_cc.add_argument("--by", required=True, help="harness claiming (e.g. codex)")
        p_cp = col_sub.add_parser("complete", help="file a completion packet")
        p_cp.add_argument("task_id")
        p_cp.add_argument("--by", required=True)
        p_cp.add_argument("--status", required=True, choices=("done", "blocked", "failed"))
        p_cp.add_argument("--summary", required=True)
        p_cp.add_argument("--files", default="", help="comma-separated changed paths")
        p_cp.add_argument("--verification", default="", help="command run + result")
        p_cp.add_argument("--followups", default="", help="comma-separated follow-ups")
        p_ch = col_sub.add_parser("handoff", help="print or run a handoff prompt for a harness")
        p_ch.add_argument("task_id")
        p_ch.add_argument("--to", required=True, choices=("claude", "codex", "gemini", "agy"))
        p_ch.add_argument("--run", action="store_true",
                          help="execute headless now instead of printing the packet")
        p_ch.add_argument("--timeout", type=float, default=900.0)
        p_ch.add_argument("--model", default="", help="explicit receiving model")
        p_ch.add_argument("--mode", choices=("plan", "accept-edits"), default="")
        p_ch.add_argument("--conversation", default="", help="explicit agy conversation ID; never latest")
        p_ch.add_argument("--json", action="store_true", help="agy structured response")
        p_cr = col_sub.add_parser("review", help="record or run a cross-harness review")
        p_cr.add_argument("task_id")
        p_cr.add_argument("--by", required=True, help="reviewer harness")
        p_cr.add_argument("--verdict", choices=("approve", "reject"))
        p_cr.add_argument("--evidence", default="")
        p_cr.add_argument("--run", action="store_true",
                          help="ask the reviewer harness headlessly instead of recording manually")
        p_cr.add_argument("--timeout", type=float, default=900.0)
        p_cr.add_argument("--model", default="", help="explicit reviewer model")
        p_ci = col_sub.add_parser("integrate", help="integration gate verdict")
        p_ci.add_argument("task_id")
        p_ci.add_argument("--accept", dest="accepted", action="store_true")
        p_ci.add_argument("--reject", dest="accepted", action="store_false")
        p_ci.set_defaults(accepted=None)
        p_ci.add_argument("--note", default="")
        p_cplan = col_sub.add_parser("plan", help="attach up to eight validated task steps")
        p_cplan.add_argument("task_id")
        p_cplan.add_argument("--by", required=True)
        p_cplan.add_argument("--file", required=True, help="JSON array of goal/check objects")
        p_progress = col_sub.add_parser("progress", help="record step completion evidence")
        p_progress.add_argument("task_id")
        p_progress.add_argument("--by", required=True)
        p_progress.add_argument("--step", type=int, required=True, help="zero-based step index")
        p_progress.add_argument("--status", choices=("done", "blocked"), required=True)
        p_progress.add_argument("--evidence", required=True)
        p_cv = col_sub.add_parser("verify", help="execute the task acceptance command locally")
        p_cv.add_argument("task_id")
        p_launch = col_sub.add_parser("launch", help="start a durable asynchronous agy session")
        p_launch.add_argument("task_id")
        p_launch.add_argument("--model", required=True)
        p_launch.add_argument("--mode", choices=("plan", "accept-edits"), default="plan")
        p_launch.add_argument("--conversation", default="")
        p_launch.add_argument("--timeout", type=float, default=300)
        p_launch.add_argument("--prompt-file", help="additional task evidence; at most 32 KiB")
        for action in ("prewalk", "continue"):
            p_stage = col_sub.add_parser(action, help="isolated native agy guide/continuation stage")
            p_stage.add_argument("target", help="task ID for prewalk; guide session ID for continue")
            p_stage.add_argument("--model", required=True)
            p_stage.add_argument("--timeout", type=float, default=300)
        p_watch = col_sub.add_parser("watch", help="wait for the first or all terminal sessions")
        p_watch.add_argument("sessions", nargs="+")
        p_watch.add_argument("--until", choices=("any", "all"), default="any")
        p_watch.add_argument("--timeout", type=float, default=30)
        for action in ("status", "cancel", "events", "recover"):
            p_session = col_sub.add_parser(action, help=f"{action} for a durable session")
            p_session.add_argument("session")
            if action == "events":
                p_session.add_argument("--after", type=int, default=0)

    if _want('ladders'):
        p_lad = sub.add_parser(
            "ladders",
            help="conditionality audit: every escalation ladder, its rungs, and "
                 "what this workspace actually recorded climbing",
        )
        p_lad.add_argument("--json", action="store_true", dest="ladders_json",
                           help="machine-readable")
        p_lad.add_argument("--corpus", dest="ladders_corpus", metavar="DIR",
                           help="aggregate across every workspace under DIR "
                                "(a directory of recorded sessions). Static "
                                "ladders -- guard mode, deployment tier -- are one "
                                "value per workspace, so their distribution is only "
                                "visible across a corpus")

    if _want('coverage'):
        from ctx.governance import HOSTS as _GOV_HOSTS

        p_cov = sub.add_parser(
            "coverage",
            help="per host, which tool calls ctx governs and by which route, and "
                 "which recorded calls escaped it",
        )
        p_cov.add_argument("--json", action="store_true", dest="coverage_json",
                           help="machine-readable")
        p_cov.add_argument("--host", dest="coverage_host", choices=_GOV_HOSTS, default=None,
                           help="show one host dialect only")
        p_cov.add_argument("--session", dest="coverage_session", metavar="ID", default=None,
                           help="observed calls for one session id, or 'last' for the newest "
                                "(default: every session on record)")

    if _want('map'):
        p_map = sub.add_parser("map", help="ranked, budget-fitted codebase map")
        p_map.add_argument("--budget", type=int, default=600, help="token budget")
        p_map.add_argument("--focus", help="boost files whose path or symbols match")

    if _want('pack'):
        p_pack = sub.add_parser(
            "pack", help="ranked, budgeted context pack for a task (files, symbols, history)"
        )
        p_pack.add_argument("task", help="the task text, @path to read it from a file, or - for stdin")
        p_pack.add_argument("--budget", type=int, default=None, help="token budget (default 2500)")
        p_pack.add_argument("--files", type=int, default=None, dest="max_files",
                            help="files to rank into the pack (default 8)")
        p_pack.add_argument("--no-history", action="store_true", dest="no_history",
                            help="skip the git history signal")
        p_pack.add_argument("--json", action="store_true", dest="as_json", help="machine-readable pack")
        _add_wire_flags(p_pack)

    if _want('capsule'):
        p_cap = sub.add_parser(
            "capsule", help="evidence that travels: pack cited handles into one verifiable file"
        )
        p_cap.add_argument("action", choices=("export", "verify", "import"))
        p_cap.add_argument("path", help="the capsule file to write or read")
        p_cap.add_argument("--handle", action="append", default=None,
                           help="a handle to close over (repeatable); e.g. run:8d8335db6848#stdout")
        p_cap.add_argument("--task", default=None,
                           help="close over every address a task ledger cited")
        p_cap.add_argument("--note", default=None, help="one line recorded in the capsule index")
        p_cap.add_argument("--include-task-text", action="store_true", dest="include_task_text",
                           help="also include checkpoint manifests, which carry the goal and "
                                "reasoning in your own words (excluded by default)")
        p_cap.add_argument("--no-pin", action="store_true", dest="no_pin",
                           help="on import, do not pin the manifests against gc")
        p_cap.add_argument("--json", action="store_true", dest="as_json", help="machine-readable report")

    if _want('def'):
        p_def = sub.add_parser("def", help="symbol definition site (snapshot + span)")
        p_def.add_argument("target", help="repo:<path>:<Symbol.dotted>")

    if _want('refs'):
        p_refs = sub.add_parser("refs", help="reference sites for a symbol")
        p_refs.add_argument("symbol", help="name or Class.method dotted name")
        p_refs.add_argument("--path", help="restrict sites to a subtree")

    if _want('lsp'):
        p_lsp = sub.add_parser(
            "lsp", help="ask the language server: definition, references, hover at a position or symbol"
        )
        p_lsp.add_argument("what", choices=("def", "refs", "hover", "diagnostics", "rename", "actions"))
        p_lsp.add_argument("--new-name", help="replacement symbol name for rename")
        p_lsp.add_argument("--action-index", type=int, help="plan this code action from the current response")
        p_lsp.add_argument("--out", help="write a sealed edit plan; use ctx edit preview/apply afterwards")
        p_lsp.add_argument(
            "target",
            help="<path>:<line>:<col> (1-based) or repo:<path>:<Symbol.dotted> (position from the skeleton)",
        )
        p_lsp.add_argument("--timeout", type=float, default=None,
                           help="seconds to wait for the server (default 20; whole-repo indexers need more)")

    if _want('diag'):
        p_diag = sub.add_parser("diag", help="deterministic lint/syntax digest")
        p_diag.add_argument("path", nargs="?", help="restrict to a subtree")

    _UNSCOPED_HELP = (
        "also include edges resolved only by repo-wide name match (the "
        "caller's file neither defines nor imports the target) — candidates, "
        "not facts"
    )

    if _want('callers'):
        p_callers = sub.add_parser("callers", help="who calls this symbol (call graph)")
        p_callers.add_argument("symbol", help="name or Class.method dotted name")
        p_callers.add_argument("--unscoped", action="store_true", help=_UNSCOPED_HELP)

    if _want('callees'):
        p_callees = sub.add_parser("callees", help="what this symbol calls (call graph)")
        p_callees.add_argument("symbol", help="name or Class.method dotted name")
        p_callees.add_argument("--unscoped", action="store_true", help=_UNSCOPED_HELP)

    if _want('impact'):
        p_impact = sub.add_parser("impact", help="transitive callers / blast radius")
        p_impact.add_argument("symbol", help="name or Class.method dotted name")
        p_impact.add_argument("--depth", type=int, default=6, help="max hops (≤6)")
        p_impact.add_argument("--unscoped", action="store_true", help=_UNSCOPED_HELP)

    if _want('cycles'):
        p_cycles = sub.add_parser("cycles", help="circular imports, or mutual recursion")
        p_cycles.add_argument("--calls", action="store_true",
                              help="cycles in the call graph instead of the import graph")
        p_cycles.add_argument("--unscoped", action="store_true", help=_UNSCOPED_HELP)

    if _want('impls'):
        p_impls = sub.add_parser("impls", help="what implements/extends this type (hierarchy)")
        p_impls.add_argument("symbol", help="type name or dotted qualified name")
        p_impls.add_argument("--depth", type=int, default=6, help="max subtype hops (≤6)")

    if _want('contracts'):
        p_contracts = sub.add_parser(
            "contracts", help="discover and match HTTP, gRPC, GraphQL, topic and env API contracts across repos"
        )
        p_contracts.add_argument(
            "--repo", dest="repos", action="append", default=[], metavar="PATH",
            help="extra repository path to scan alongside this workspace and its aliases (repeatable)",
        )
        p_contracts.add_argument(
            "--kind", action="append", default=[],
            choices=("http", "grpc", "graphql", "topic", "env"),
            help="filter by contract kind (repeatable)",
        )
        p_contracts.add_argument("--orphans", action="store_true", help="show only unmatched providers or consumers")
        p_contracts.add_argument("--cross-repo", action="store_true", help="show only contracts matched across different repos")
        p_contracts.add_argument("--no-aliases", action="store_true", help="do not automatically scan [aliases] repos")
        p_contracts.add_argument("--json", action="store_true", dest="as_json", help="emit structured JSON")
        _add_wire_flags(p_contracts)

    if _want('q'):
        p_q = sub.add_parser(
            "q", help="total pipeline algebra: '<stage> | <stage> | …' over typed streams"
        )
        p_q.add_argument(
            "query",
            help="e.g. 'refs TokenBucket | group file | top 3 | get --context 5'",
        )
        p_q.add_argument(
            "--trace", action="store_true", help="append per-stage row provenance"
        )

    if _want('plan'):
        p_plan = sub.add_parser(
            "plan", help="compiled evidence plans: validate | price | run | ops"
        )
        plan_sub = p_plan.add_subparsers(dest="plan_cmd", required=True)
        for _pc, _help in (
            ("validate", "static totality/capability check; typed rejections"),
            ("price", "pre-execution cost card (nodes, units, wall budget)"),
            ("run", "execute the plan DAG; one investigation digest returns"),
        ):
            _pp = plan_sub.add_parser(_pc, help=_help)
            _pp.add_argument(
                "plan_file", nargs="?", default="-",
                help="plan JSON path ('-' or omitted reads stdin)",
            )
            if _pc == "run":
                # Absorbed from the old top-level `investigate`, which was this same
                # execution plus a replan ledger — a flag, never a second command.
                _pp.add_argument(
                    "--replans", type=int, default=None,
                    help="how many replans this question may take "
                    "(default from ctx.toml [plan])",
                )
                _pp.add_argument(
                    "--advise", dest="inv_advise", action="store_true",
                    help="afterwards, report which operator order the recorded "
                    "history would have preferred (report only; nothing is changed)",
                )
            if _pc == "price":
                _pp.add_argument(
                    "--value", dest="plan_value_explain", action="store_true",
                    help="also show the shadow follow-up ranking of the plan's ops "
                    "(Wilson lower bounds over compiled counts; report only)",
                )
        plan_sub.add_parser("ops", help="registered logical operators (the plan author's inventory)")

    if _want('ask'):
        p_ask = sub.add_parser(
            "ask",
            help="answer a repository question via a typed intent preset "
            "(locate|impact|diagnose|trace|compare|verify|review) — one evidence plan",
        )
        p_ask.add_argument("question", help="the repository question (plain text)")
        p_ask.add_argument(
            "--intent", dest="ask_intent", default=None,
            help="locate|impact|diagnose|trace|compare|verify|review (required "
            "unless unambiguous; the error suggests one — it never guesses and runs)",
        )
        p_ask.add_argument(
            "--symbol", dest="ask_symbol", default=None,
            help="the subject symbol (overrides inference from the question)",
        )
        p_ask.add_argument(
            "--run", dest="ask_run", default=None,
            help="run handle: the failure run for diagnose; run A for compare "
            "(default: the latest captured run)",
        )
        p_ask.add_argument(
            "--against", dest="ask_against", default=None,
            help="compare: run B (the second run handle to diff --run against)",
        )
        p_ask.add_argument(
            "--command", dest="ask_command", default=None,
            help="verify/review: the test command to run (default: python -m pytest -q)",
        )
        p_ask.add_argument("--depth", dest="ask_depth", type=int, default=None,
                           help="impact/trace blast-radius depth (≤6)")
        p_ask.add_argument(
            "--plan", dest="ask_show_plan", action="store_true",
            help="print the compiled ctx.plan/v1 and disclosure, do not execute",
        )
        p_ask.add_argument(
            "--replans", type=int, default=None,
            help="epoch allowance for this objective (default from ctx.toml [plan])",
        )

    if _want('policy'):
        p_policy = sub.add_parser("policy", help="compiled steering policy")
        pol_sub = p_policy.add_subparsers(dest="policy_cmd", required=True)
        p_pc = pol_sub.add_parser("compile", help="compile policy from telemetry")
        p_pc.add_argument("--min-runs", type=int, dest="min_runs")
        p_pc.add_argument(
            "--plan-value", dest="plan_value", action="store_true",
            help="also compile [plan_value] priors from the evidence-outcome "
            "ledger (advisory investigation-ranking input; deterministic, "
            "reviewable, never written by runtime)",
        )
        pol_sub.add_parser("show", help="print the compiled policy")

    if _want('init'):
        sub.add_parser("init", help="write ctx.toml and .ctxignore templates")

    if _want('index'):
        p_index = sub.add_parser(
            "index", help="build the SCIP index the exact refs/def tier reads"
        )
        p_index.add_argument(
            "--language", help="index this language (default: the workspace's dominant one)"
        )
        p_index.add_argument(
            "--list", action="store_true", dest="list_indexers",
            help="show which indexers are installed, and what this workspace needs",
        )
        p_index.add_argument("--timeout", type=float, default=900.0)
        p_index.add_argument(
            "--text", action="store_true",
            help="build or refresh only the text index (trigrams, symbols, fingerprints)",
        )
        p_index.add_argument(
            "--status", action="store_true", help="report what is indexed and how current it is"
        )

    if _want('doctor'):
        p_doctor = sub.add_parser("doctor", help="validate installation and store health")
        p_doctor.add_argument("--antigravity", action="store_true")
        p_doctor.add_argument("--json", action="store_true", dest="as_json", help="emit structured JSON")
        _add_wire_flags(p_doctor)

    if _want('gc'):
        p_gc = sub.add_parser("gc", help="mark-and-sweep expired artifacts")
        p_gc.add_argument("--retention-days", type=int, dest="retention_days")

    if _want('pin'):
        p_pin = sub.add_parser("pin", help="pin an artifact against garbage collection")
        p_pin.add_argument("ref", metavar="handle", help="the artifact handle to keep")

    if _want('checkpoint'):
        p_cp = sub.add_parser("checkpoint", help="freeze task state into a new cache epoch")
        p_cp.add_argument("--goal", help="task goal (required to create)")
        p_cp.add_argument("--state", help="current state summary")
        p_cp.add_argument("--decision", action="append", default=[], dest="decisions")
        p_cp.add_argument("--hypothesis", action="append", default=[], dest="hypotheses")
        p_cp.add_argument(
            "--evidence", action="append", default=[],
            help="'<ref> [note]' — handle plus optional coordinates/note; pinned",
        )
        p_cp.add_argument("--attempted", action="append", default=[])
        p_cp.add_argument("--file", action="append", default=[], dest="files")
        p_cp.add_argument("--show", help="render an existing checkpoint:<id>")

    if _want('proxy'):
        p_proxy = sub.add_parser(
            "proxy", help="pass-through observer proxy for Anthropic API traffic"
        )
        p_proxy.add_argument("--port", type=int, required=True)
        p_proxy.add_argument("--upstream", required=True, help="e.g. https://api.anthropic.com")
        p_proxy.add_argument("--state-dir", required=True, dest="state_dir")
        p_proxy.add_argument("--workspace-id", default="", dest="workspace_id")
        p_proxy.add_argument(
            "--rescue-pct", type=float, default=0.0, dest="rescue_pct",
            help="opt-in Tier-1 lossless rescue: at this %% of the working budget "
            "(the window, at most CTX_WORKING_BUDGET_TOKENS, default 200K tokens), "
            "elide old large tool_results to file-backed stubs (0 = no threshold "
            "trigger: a pure observer unless --rescue-break-even is given)",
        )
        p_proxy.add_argument(
            "--rescue-break-even", action="store_true", dest="rescue_break_even",
            help="opt-in: open a rescue epoch only when it pays for its cache rebuild; "
            "dead content (superseded Reads and edits, resolved failed edits) is elided "
            "at any fullness, old large results only from --rescue-pct on",
        )
        p_proxy.add_argument(
            "--workspace-root", default=None, dest="workspace_root",
            help="the repository whose pricing override --rescue-break-even reads "
            "(`ctx wrap` passes it; otherwise inferred from --state-dir when it is "
            "the `ctx wrap` layout, else the shipped price table only)",
        )

    if _want('agent'):
        p_agent = sub.add_parser(
            "agent", help="run a task with ctx as the host: lean tools, ctx retrieval, a pack at turn one"
        )
        p_agent.add_argument("-p", "--print", dest="task", required=True,
                             help="the task (print mode; @path reads it from a file)")
        p_agent.add_argument("--model", default=None)
        p_agent.add_argument("--max-turns", type=int, default=None, dest="max_turns")
        p_agent.add_argument("--output-format", choices=("text", "json"), default="text",
                             dest="output_format")
        p_agent.add_argument("--pack", action="store_true",
                             help="put a ctx pack of where to look in the first turn (off by default: "
                                  "on DeepSWE with haiku it cost tests, see the receipt)")
        p_agent.add_argument("--pack-budget", type=int, default=2500, dest="pack_budget")
        p_agent.add_argument("--verbose", action="store_true", help="stream turns to stderr")

    if _want('wrap'):
        p_wrap = sub.add_parser(
            "wrap",
            help="set up or run the harness for a supported coding-agent host",
        )
        p_wrap.add_argument(
            "host",
            choices=["setup", "all", "detect", "claude", "antigravity",
                     "antigravity-sdk", "codex", "hermes", "open-hermes",
                     "omp", "oh-my-pi", "opencode", "dsh"],
            help="'setup' detects & harnesses installed CLIs; 'all' forces every "
            "supported host; 'detect' lists installed CLIs priced by model",
        )
        p_wrap.add_argument(
            "--print-config", action="store_true", dest="print_config",
            help="print the host configuration instead of launching",
        )
        p_wrap.add_argument(
            "--surface", dest="surface", default=None, metavar="auto|off|hierarchical|PROFILE",
            help="launch-time capability-surface plan for `wrap claude`; `hierarchical` also "
            "for codex/antigravity (default: [surface] wrap in ctx.toml, else auto)",
        )
        p_wrap.add_argument("agent_args", nargs=argparse.REMAINDER, help="-- <agent args...>")

    if _want('orchestrate'):
        p_orch = sub.add_parser(
            "orchestrate",
            help="route a task's phases across installed harnesses by model cost "
            "(harness collaboration); prices the plan, then runs it",
        )
        p_orch.add_argument(
            "task", nargs="?", default="",
            help="the task to collaborate on (omit when replaying with --resume)",
        )
        p_orch.add_argument(
            "--dry-run", action="store_true", dest="dry_run",
            help="print the priced routing plan and stop (launch no harness)",
        )
        p_orch.add_argument(
            "--run", action="store_true", dest="force_run",
            help="execute even when [orchestrate] confirm=true",
        )
        p_orch.add_argument(
            "--resume", metavar="TASK", default=None,
            help="replay a task ledger: finished nodes are restored, the rest run",
        )

    if _want('task'):
        p_task = sub.add_parser(
            "task", help="the task ledger: how harnesses collaborated on a task"
        )
        task_sub = p_task.add_subparsers(dest="task_cmd", required=True)
        p_tp = task_sub.add_parser("prepare", help="prepare a bounded investigation with fixed checks")
        p_tp.add_argument("request_file", help="task request JSON in the workspace, or - for stdin")
        for action in ("run", "resume", "apply", "cancel"):
            p_tx = task_sub.add_parser(action, help={"run": "investigate and verify a repair in a retained worktree",
                "resume": "continue from durable operation results and remaining budget",
                "apply": "apply a verified patch to its clean original checkout",
                "cancel": "stop dispatch and cancel owned running processes"}[action])
            p_tx.add_argument("task", metavar="TASK")
            if action in ("run", "resume"):
                p_tx.add_argument("--retry-failed", action="store_true",
                                  help="allow another charged attempt after a failed or uncertain call")
        task_sub.add_parser("ls", help="tasks with a ledger in this workspace, newest first")
        p_ts = task_sub.add_parser("show", help="claims, handbacks, steward decisions, inbox")
        p_ts.add_argument("task", metavar="TASK")
        p_ti = task_sub.add_parser("inbox", help="addresses sent to one node")
        p_ti.add_argument("task", metavar="TASK")
        p_ti.add_argument("node", metavar="NODE")
        p_tsend = task_sub.add_parser(
            "send", help="send a node an address (never content) — the handoff bus"
        )
        p_tsend.add_argument("task", metavar="TASK")
        p_tsend.add_argument("node", metavar="NODE", help="destination node id")
        p_tsend.add_argument("ref", help="an address: checkpoint:, run:, blob:, repo:…@anchor")
        p_tsend.add_argument("--from", dest="sender", default="operator",
                             help="sending node id (default: operator)")
        p_tsend.add_argument("--note", default=None,
                             help="bounded note (≤200 chars); the ref carries the content")

    if _want('relay'):
        p_relay = sub.add_parser(
            "relay", help="the cross-harness relay: tell another harness, between turns"
        )
        relay_sub = p_relay.add_subparsers(dest="relay_cmd", required=True)

        p_rw = relay_sub.add_parser("watch", help="subscribe a harness to a topic")
        p_rw.add_argument("subscriber", help="<host> or <host>:<session>, e.g. claude or codex:9f1a")
        p_rw.add_argument("topic", choices=["job", "task", "digest", "edit", "peer"])
        p_rw.add_argument("--selector", default="", help="narrow within the topic (prefix match)")
        p_rw.add_argument("--action", default="advise", choices=["report", "advise", "interrupt"],
                          help="what a matching signal should do to you (default: advise)")
        p_rw.add_argument("--ttl", type=float, default=6 * 3600, help="seconds (default: 6h)")

        p_ru = relay_sub.add_parser("unwatch", help="retire a watch")
        p_ru.add_argument("watch_id", metavar="WATCH")

        p_rp = relay_sub.add_parser("publish", help="announce to whoever is watching")
        p_rp.add_argument("topic", choices=["job", "task", "digest", "edit", "peer"])
        p_rp.add_argument("ref", help="an address: run:, checkpoint:, blob:, repo:… (never content)")
        p_rp.add_argument("--selector", default="", help="what this is about, e.g. a job id")
        p_rp.add_argument("--origin", default="operator", help="who is announcing (default: operator)")
        p_rp.add_argument("--to", default="", help="one subscriber instead of the watchers")
        p_rp.add_argument("--note", default=None, help="bounded note (≤200 chars)")
        p_rp.add_argument("--ttl", type=float, default=6 * 3600)

        p_rs = relay_sub.add_parser(
            "signal", help="send one harness an address, or interrupt it at its next tool call"
        )
        p_rs.add_argument("to", help="<host> or <host>:<session>")
        p_rs.add_argument("ref", help="an address the receiver resolves with ctx get")
        p_rs.add_argument("--interrupt", action="store_true",
                          help="stop that harness at its next tool call (not mid-stream)")
        p_rs.add_argument("--topic", default="peer", choices=["job", "task", "digest", "edit", "peer"])
        p_rs.add_argument("--selector", default="")
        p_rs.add_argument("--origin", default="operator")
        p_rs.add_argument("--note", default=None, help="bounded note (≤200 chars)")
        p_rs.add_argument("--ttl", type=float, default=6 * 3600)

        p_rd = relay_sub.add_parser("drain", help="take what is queued for a harness, by hand")
        p_rd.add_argument("host", help="host id, e.g. claude")
        p_rd.add_argument("--session", default="", help="narrow to one session")
        p_rd.add_argument("--peek", action="store_true", help="show without marking delivered")

        relay_sub.add_parser("status", help="what is queued and who is listening")
        relay_sub.add_parser("gc", help="drop settled rows from the queue")

    if _want('antigravity'):
        p_agy = sub.add_parser("antigravity", help="Antigravity integration")
        agy_sub = p_agy.add_subparsers(dest="agy_cmd", required=True)
        p_install = agy_sub.add_parser("install", help="render the repo-scoped plugin")
        p_install.add_argument("--scope", default="workspace", choices=["workspace"])
        p_install.add_argument("--workspace", dest="agy_workspace", default=".")

    try:
        for _action in sub._choices_actions:  # noqa: SLF001
            _line = cliux.help_line(_action.dest)
            if _line:
                _action.help = _line
    except Exception:  # pragma: no cover - cosmetic only
        pass

    return parser


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
