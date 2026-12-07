"""Coding agents this harness attaches to: wrap · orchestrate ·
antigravity · proxy.

All but `orchestrate` resolve their own workspace (or need none at
all), so they run before the dispatcher resolves one."""

from __future__ import annotations


def cmd_agent(ws, ns) -> int:
    """`ctx agent -p "<task>"` — ctx as the runtime (docs/CODE-SEARCH.md)."""
    import sys

    from ctx.agent import run_agent

    task = ns.task
    if task.startswith("@"):
        try:
            task = ws.confine(task[1:], must_exist=True).read_text(encoding="utf-8")
        except Exception as e:
            print(f"ctx agent: cannot read {task[1:]!r}: {e}", file=sys.stderr)
            return 2
    return run_agent(
        ws, task, model=ns.model, max_turns=ns.max_turns, pack=ns.pack,
        pack_budget=ns.pack_budget, output_format=ns.output_format, verbose=ns.verbose,
    )


def _recover_stale_sessions() -> None:
    """Put back what a crashed hierarchical launch left quarantined. Rows of
    a session that is still running are skipped (its lock is held). Never
    blocks a wrap: a problem is reported on stderr only."""
    import sys

    try:
        from ctx import surface_quarantine as sq

        if not sq.pending(mode="session"):
            return
        done = [r for r in sq.restore(mode="session") if r["status"] != "live-session"]
    except Exception as exc:  # recovery is best-effort here; the launch path re-checks
        print(f"ctx wrap: stale-session recovery skipped ({type(exc).__name__})", file=sys.stderr)
        return
    if done:
        print(f"ctx wrap: restored {len(done)} item(s) left by a crashed hierarchical session",
              file=sys.stderr)
        for line in sq.render([r for r in done if r["status"] != "restored"]):
            if "nothing to" not in line:
                print(line, file=sys.stderr)


def _is_number(token: str) -> bool:
    try:
        float(token)
    except ValueError:
        return False
    return True


def cmd_wrap(ns) -> int:
    """`ctx wrap <host>` — hook the harness into a coding agent. Resolves its
    own workspace, because `--print-config` must work outside one."""
    import sys

    from ctx.hosts import harnessable_hosts, host_by_name, wrapper_for
    from ctx.workspace import resolve_workspace
    from ctx.wrap import guided_setup, print_config, wrap_detect, wrap_setup

    selected_spec = host_by_name(ns.host)
    if selected_spec:
        ns.host = selected_spec.name
    agent_args = list(ns.agent_args)
    # REMAINDER swallows options placed after the host positional;
    # recognize --print-config there too (but never past the `--`).
    if "--print-config" in agent_args:
        tail = agent_args.index("--") if "--" in agent_args else len(agent_args)
        if agent_args.index("--print-config") < tail:
            ns.print_config = True
            agent_args.remove("--print-config")
    use_proxy = False
    if "--proxy" in agent_args:
        tail = agent_args.index("--") if "--" in agent_args else len(agent_args)
        if agent_args.index("--proxy") < tail:
            use_proxy = True
            agent_args.remove("--proxy")
    if "--probe-prefix" in agent_args:
        # Two single-turn sessions (naive, wrapped) and a parity verdict on
        # the first request's prompt composition. Exit 3 when the wrapper
        # costs more prefix than it declares or loses tool deferral.
        tail = agent_args.index("--") if "--" in agent_args else len(agent_args)
        if agent_args.index("--probe-prefix") < tail:
            from ctx.wrap import probe_prefix, render_prefix_parity

            if ns.host != "claude":
                print("ctx wrap: --probe-prefix is a Claude Code probe (ctx wrap claude --probe-prefix)", file=sys.stderr)
                return 2
            ws = resolve_workspace(None)
            verdict = probe_prefix(ws.root, use_proxy=True)
            print(render_prefix_parity(verdict))
            return 0 if verdict.get("ok") else 3
    use_orchestrate = False
    if "--orchestrate" in agent_args:
        tail = agent_args.index("--") if "--" in agent_args else len(agent_args)
        if agent_args.index("--orchestrate") < tail:
            use_orchestrate = True
            agent_args.remove("--orchestrate")
    use_gateway = False
    if "--gateway" in agent_args:
        tail = agent_args.index("--") if "--" in agent_args else len(agent_args)
        if agent_args.index("--gateway") < tail:
            use_gateway = True
            agent_args.remove("--gateway")
    # --surface auto|off|<profile>: the launch-time surface plan (Claude Code
    # only). Accepts `--surface X` and `--surface=X`; never past the `--`.
    surface_mode: str | None = getattr(ns, "surface", None)
    # A bare, empty or repeated --surface is an error here: passed through,
    # the host CLI would reject an option it does not know.
    seen_surface = 1 if surface_mode is not None else 0
    i = 0
    tail = agent_args.index("--") if "--" in agent_args else len(agent_args)
    while i < tail:
        a = agent_args[i]
        if a == "--surface" or a.startswith("--surface="):
            if a == "--surface":
                value = agent_args[i + 1] if i + 1 < tail else ""
                width = 2 if i + 1 < tail else 1
            else:
                value, width = a.split("=", 1)[1], 1
            seen_surface += 1
            if not value.strip() or value.startswith("-") or seen_surface > 1:
                print("ctx wrap: --surface takes exactly one value (auto, off, hierarchical, "
                      "or a profile name) and may be given once", file=sys.stderr)
                return 2
            surface_mode = value.strip()
            del agent_args[i : i + width]
            tail -= width
            continue
        i += 1
    # The rescue flags, in one pass up to the `--`: `--rescue-break-even`,
    # and `--rescue-pct V` or `--rescue-pct=V`. Every occurrence goes (for a
    # repeated percentage the last wins, as with `ctx proxy`): passed
    # through, claude would refuse an option it does not know. The value must
    # sit before `--` and must not be another flag (a token starting with "-"
    # counts as one unless it is a number, so neither claude's `-p` nor
    # `--rescue-break-even` is taken for the percentage); a missing value, or
    # one that is not a number, degrades to 0, with a warning.
    rescue_break_even = False
    rescue_pct = 0.0
    i = 0
    tail = agent_args.index("--") if "--" in agent_args else len(agent_args)
    while i < tail:
        a = agent_args[i]
        if a == "--rescue-break-even":
            del agent_args[i]
            tail -= 1
            rescue_break_even = True
            use_proxy = True  # rescue implies the proxy
            continue
        if a == "--rescue-pct" or a.startswith("--rescue-pct="):
            if a == "--rescue-pct":
                nxt = agent_args[i + 1] if i + 1 < tail else None
                has_value = nxt is not None and not (nxt.startswith("-") and not _is_number(nxt))
                value, width = (nxt, 2) if has_value else (None, 1)
            else:
                value, width = a.split("=", 1)[1], 1
            rescue_pct = 0.0
            if value is None or not value.strip():
                print("ctx wrap: --rescue-pct has no value; using 0 (no threshold trigger)",
                      file=sys.stderr)
            elif not _is_number(value):
                print(f"ctx wrap: --rescue-pct {value!r} is not a number; using 0 "
                      "(no threshold trigger)", file=sys.stderr)
            else:
                rescue_pct = float(value)
            del agent_args[i : i + width]
            tail -= width
            use_proxy = True  # rescue implies the proxy
            continue
        i += 1
    if ns.print_config:
        host = "claude" if ns.host in ("setup", "all") else ns.host
        from ctx.mcp_hosts import HOSTS, render_config
        if host in HOSTS:
            print(render_config(host, resolve_workspace(ns.workspace).root))
            return 0
        print(print_config(host))
        return 0
    ws = resolve_workspace(ns.workspace)
    if ns.host == "detect":
        return wrap_detect(ws.root, probe_version="--versions" in agent_args)
    if agent_args and agent_args[0] == "--":
        agent_args = agent_args[1:]

    wired = tuple(s.name for s in harnessable_hosts())
    spec = host_by_name(ns.host) if ns.host not in ("setup", "all") else None
    wrapper = wrapper_for(spec) if spec else None
    if ns.host not in ("setup", "all") and wrapper is None:
        # Registry-driven: a host that names no wrapper is not wrappable, and
        # saying so beats the old behaviour, where every unmatched name fell
        # through to `wrap_antigravity` — so `ctx wrap gemini` silently
        # harnessed a different agent.
        print(
            f"ctx wrap: {ns.host!r} is not a wrappable host "
            f"(wired: {', '.join(wired)}; `ctx wrap detect` shows the board)",
            file=sys.stderr,
        )
        return 2

    from ctx.mcp_hosts import HOSTS as MCP_HOSTS
    from ctx.surface_launch import HIERARCHICAL, HIERARCHICAL_HOSTS, configured_mode

    _recover_stale_sessions()
    # hierarchical is a launch mode: explicit --surface, or `[surface] wrap =
    # "hierarchical"` in config when the wrap carries agent args to launch.
    hier = surface_mode == HIERARCHICAL or (
        surface_mode is None and bool(agent_args) and ns.host not in ("setup", "all")
        and configured_mode(ws.root) == HIERARCHICAL)
    if hier and ns.host not in HIERARCHICAL_HOSTS:
        from ctx.wrap import hierarchical_refusal

        print(hierarchical_refusal(ns.host), file=sys.stderr)
        return 2
    if hier and ns.host in ("codex", "antigravity"):
        if use_gateway or use_proxy or use_orchestrate:
            print(f"ctx wrap {ns.host}: --surface hierarchical does not combine with "
                  "gateway, proxy, or orchestration", file=sys.stderr)
            return 2
        from ctx.wrap import wrap_antigravity_hierarchical, wrap_codex_hierarchical

        launch = wrap_codex_hierarchical if ns.host == "codex" else wrap_antigravity_hierarchical
        return launch(ws.root, agent_args)
    if surface_mode is not None and ns.host != "claude":
        print(f"ctx wrap {ns.host}: --surface applies to `ctx wrap claude` launches only "
              "(and `--surface hierarchical` to codex/antigravity); ignored (preview a "
              f"profile with `ctx surface compile --profile <name> --host {ns.host}`)",
              file=sys.stderr)
    if ns.host in MCP_HOSTS:
        if use_gateway or use_proxy or use_orchestrate:
            print(f"ctx wrap {ns.host}: gateway, proxy, and orchestration adapters are not implemented for this host", file=sys.stderr)
            return 2
        return wrapper(ws.root, agent_args)

    # --gateway: set up the host(s) AND wire the progressive-disclosure
    # gateway, so unrevealed MCP tool schemas never enter context.
    if use_gateway:
        from ctx.installer import install_gateway

        hosts = tuple(h for h in wired if h in ("claude", "codex", "antigravity")) if ns.host in ("setup", "all") else (ns.host,)
        if ns.host in ("setup", "all"):
            setup_status = wrap_setup(ws.root)
        elif ns.host == "claude":
            setup_status = guided_setup(ws, hosts=["claude"])
        else:
            setup_status = wrapper(ws.root)
        if setup_status:
            return setup_status
        print()
        for h in hosts:
            print(install_gateway(resolve_workspace(str(ws.root)), h, apply=True))
            print()
        return 0
    # Single-command multi-host setup: `setup` detects installed CLIs
    # and harnesses those; `all` forces the three vendor-host integrations.
    if ns.host in ("setup", "all"):
        return wrap_setup(ws.root, force_all=(ns.host == "all"))
    # The one genuine per-host asymmetry, and it is about capability rather
    # than dispatch: only Claude Code supports an ephemeral, zero-residue
    # launch, so agent args mean "run it" there and the other hosts are
    # persistent installs whose wrapper takes the workspace alone.
    if ns.host == "claude":
        if agent_args:
            return wrapper(
                ws.root, agent_args, use_proxy=use_proxy, rescue_pct=rescue_pct,
                rescue_break_even=rescue_break_even,
                orchestrate=use_orchestrate, surface=surface_mode,
            )
        return guided_setup(ws, hosts=["claude"])
    return wrapper(ws.root)


def cmd_setup(ns) -> int:
    """`ctx setup` — the short, human-facing alias for guided host setup."""
    import sys

    from ctx.installer import SETUP_HOSTS
    from ctx.wrap import wrap_setup
    from ctx.workspace import resolve_workspace

    from ctx.hosts import host_by_name

    hosts = [host_by_name(h).name if host_by_name(h) else h for h in (ns.hosts or [])]
    unknown = sorted(set(hosts) - set(SETUP_HOSTS))
    if unknown:
        print(
            f"ctx setup: unknown host(s): {', '.join(unknown)}; "
            f"choose from {', '.join(SETUP_HOSTS)}",
            file=sys.stderr,
        )
        return 2
    hierarchical = bool(getattr(ns, "hierarchical", False))
    if hierarchical and not getattr(ns, "global_install", False):
        print("ctx setup: --hierarchical requires --global", file=sys.stderr)
        return 2
    if getattr(ns, "global_install", False):
        from ctx.global_setup import install_global

        for line in install_global(
            dry_run=bool(getattr(ns, "dry_run", False)),
            force=bool(getattr(ns, "force", False)),
        ):
            print(line)
        if hierarchical:
            from ctx.global_setup import quarantine_global_skills

            for line in quarantine_global_skills(dry_run=bool(getattr(ns, "dry_run", False))):
                print(line)
        return 0

    root = resolve_workspace(ns.workspace).root
    preview = bool(getattr(ns, "preview", False))
    apply = bool(getattr(ns, "apply", False))
    remove = bool(getattr(ns, "remove", False))
    if preview or remove:
        from ctx.host_config import HOSTS, plan_configuration
        from ctx.config_edit import ConfigError
        if not hosts or any(h not in HOSTS for h in hosts) or ns.all or getattr(ns, "acp", False) or getattr(ns, "prune", False):
            print("ctx setup: --preview/--remove require explicit --host codex and/or --host opencode, without --all, --acp or --prune", file=sys.stderr)
            return 2
        if apply and not remove:
            from ctx.launchform import upgrade as upgrade_launch_forms
            for line in upgrade_launch_forms(root, hosts):
                print(line)
        plan = plan_configuration(root, hosts, remove=remove)
        print(plan.render())
        if plan.blockers:
            return 1
        if apply:
            try:
                plan.apply()
            except (ConfigError, OSError) as exc:
                print(f"ctx setup: {exc}", file=sys.stderr)
                return 1
        return 0
    prune_targets = []
    if getattr(ns, "prune", False):
        from ctx.surface_profiles import HOSTS
        selected = hosts or (list(SETUP_HOSTS) if ns.all else [])
        if not selected:
            from ctx.hosts import installed_harnessable
            selected = [h.name for h in installed_harnessable(workspace_root=root)]
            if not selected:
                selected = [h for h in SETUP_HOSTS if h != "hermes"]
        prune_targets = [h for h in selected if h in HOSTS]
        if not prune_targets:
            print("ctx setup: pruning is not implemented for the selected hosts", file=sys.stderr)
            return 2
    if getattr(ns, "acp", False):
        import json
        from ctx.acp import configure
        if len(hosts) != 1 or not ns.acp_model or ns.all:
            print("ctx setup --acp requires one --host and --acp-model", file=sys.stderr)
            return 2
        try:
            command = json.loads(ns.acp_command) if ns.acp_command else None
            if command is not None and (not isinstance(command, list) or not command
                    or not all(isinstance(a, str) and a and "\0" not in a for a in command)):
                raise ValueError("--acp-command must be a nonempty JSON string array")
            # ACP configuration is separate from interactive MCP setup. Workers
            # receive the MCP server in session/new, in their actual worktree.
            setup_code = wrap_setup(root, hosts, force_repair=bool(ns.repair), apply_config=apply)
            if setup_code:
                return setup_code
            print(configure(root, hosts[0], ns.acp_model, command=command,
                            tier=ns.acp_tier, permissions=ns.acp_permissions))
            return 0
        except ValueError as exc:
            print(f"ctx setup: {exc}", file=sys.stderr)
            return 2
    code = wrap_setup(root, hosts or None, force_all=bool(ns.all), force_repair=bool(ns.repair), apply_config=apply)
    if code == 0 and getattr(ns, "git_exclude", False):
        from ctx.global_setup import apply_git_exclude

        msg = apply_git_exclude(root)
        if msg:
            print(msg)
    if code == 0 and getattr(ns, "prune", False):
        # Bound before bloat, at the moment the harness is installed: the
        # same rule `ctx surface trim` recommends, made the default here.
        from ctx.prune import interactive_prune, render_prune, run_prune
        from ctx.surface_profiles import HOSTS

        targets = tuple(prune_targets)
        if sys.stdin.isatty() and sys.stdout.isatty():
            interactive_prune(root, ask=input, say=print, hosts=targets)
        else:
            print(render_prune(run_prune(root, hosts=targets, apply=True)))
    return code


def cmd_orchestrate(ws, ns) -> int:
    """`ctx orchestrate` — route a task's phases across installed harnesses
    by model cost. Usually a wrap mode rather than something a human types.
    `--resume TASK` replays a task ledger instead of planning afresh."""
    from ctx.orchestrator import orchestrate

    # `resume` is passed only when set, so an `orchestrate` that predates the
    # task ledger (injected fakes included) keeps its signature.
    extra = {"resume": ns.resume} if getattr(ns, "resume", None) else {}
    code, text = orchestrate(
        ws, ns.task, dry_run=ns.dry_run, force_run=ns.force_run, **extra
    )
    from ctx.textutil import model_visible

    # Phase details quote agent stderr and ledger notes: model-visible text.
    print(model_visible(text, ws.config.redaction))
    return code


def cmd_task(ws, ns) -> int:
    """`ctx task ls|show|inbox|send` — read and write the task ledger.

    The ledger is the bus harnesses collaborate over (docs/TASK-LEDGER.md).
    `send` is the only writer here and it carries an ADDRESS, never content:
    the receiving node resolves it with `ctx get`."""
    import sys

    from ctx import taskledger as ledger

    if ns.task_cmd in {"prepare", "run", "resume", "apply", "cancel"}:
        from ctx.commands.tasks import cmd_execution_task
        return cmd_execution_task(ws, ns)

    if ns.task_cmd == "ls":
        ids = ledger.list_tasks(ws.root)
        if not ids:
            print("no task ledgers in this workspace (run `ctx orchestrate`)")
            return 0
        for tid in ids:
            st = ledger.task_state(ledger.load(ws.root, tid))
            if "execution" in st.checkpoints:
                from ctx.task_runtime import totals
                usage = totals(st.operations.values())
                print(f"{tid}  operations {usage['steps']}  model calls {usage['calls']}  "
                      f"known cost ${usage['known_cost_usd']:.4f}  unknown-cost calls {usage['unknown_cost_calls']}")
                continue
            done = sum(1 for n in st.nodes.values() if n.done)
            print(f"{tid}  nodes {done}/{len(st.nodes)} done  spent ${st.spent_usd:.4f}"
                  + ("" if st.cost_complete else " (partial)"))
        return 0
    if ns.task_cmd == "show":
        rows = ledger.load(ws.root, ns.task)
        if "investigation" in ledger.task_state(rows).checkpoints:
            from ctx.commands.tasks import cmd_execution_task
            return cmd_execution_task(ws, ns)
        if not rows:
            print(f"ctx task: unknown task {ns.task}", file=sys.stderr)
            return 2
        print(ledger.render_task(ledger.task_state(rows)))
        return 0
    if ns.task_cmd == "inbox":
        st = ledger.task_state(ledger.load(ws.root, ns.task))
        msgs = ledger.inbox_for(st, ns.node)
        if not msgs:
            print(f"inbox for {ns.node}: empty")
            return 0
        for m in msgs:
            note = f" — {m['note']}" if m.get("note") else ""
            print(f"from {m.get('from')}: {m.get('ref')}{note}")
        return 0
    if ns.task_cmd == "send":
        try:
            row = ledger.append(ws.root, ledger.inbox_row(
                ns.task, to=ns.node, sender=ns.sender, ref=ns.ref, note=ns.note,
            ))
        except ledger.LedgerError as e:
            print(f"ctx task send: {e}", file=sys.stderr)
            return 2
        print(f"sent to {row['to']}: {row['ref']}")
        return 0
    print(f"ctx task: unknown subcommand {ns.task_cmd}", file=sys.stderr)
    return 2


def cmd_antigravity(ns) -> int:
    """`ctx antigravity install` — render the repo-scoped plugin. Resolves
    its own workspace: the global `--workspace` falls back to the
    subcommand's own `--workspace`."""
    from ctx.installer import install_antigravity
    from ctx.workspace import resolve_workspace

    ws = resolve_workspace(ns.workspace or ns.agy_workspace)
    print(install_antigravity(ws))
    return 0


def cmd_proxy(ns) -> int:
    """`ctx proxy` — pass-through observer for host API traffic. Never
    resolves a workspace: the state dir is passed explicitly."""
    from pathlib import Path as _Path

    from ctx.proxy import serve_proxy

    serve_proxy(
        ns.port,
        ns.upstream,
        _Path(ns.state_dir),
        ns.workspace_id,
        rescue_pct=ns.rescue_pct,
        rescue_break_even=getattr(ns, "rescue_break_even", False),
        workspace_root=_Path(ns.workspace_root) if getattr(ns, "workspace_root", None) else None,
    )
    return 0


def cmd_relay(ws, ns) -> int:
    """`ctx relay watch|publish|signal|status|drain|gc` — the cross-harness relay.

    The relay is the direction the task ledger never had: it lets one harness
    reach another *between* turns instead of only leaving a record for
    whoever reads next (docs/RELAY.md). Like `ctx task send`, every write
    here carries an ADDRESS and a bounded note — never content. Delivery
    happens at the receiving harness's next hook boundary, which is a real
    bound and is reported as such by `status`.
    """
    from ctx import relay

    if ns.relay_cmd == "watch":
        row = relay.watch(
            ws.root,
            subscriber=ns.subscriber,
            topic=ns.topic,
            selector=ns.selector or "",
            action=ns.action,
            ttl_seconds=ns.ttl,
        )
        print(f"watching {row['topic']}"
              + (f"/{row['selector']}" if row["selector"] else "")
              + f" as {row['subscriber']} → {row['action']}")
        print(f"watch: {row['watch_id']}")
        print(f"retire: ctx relay unwatch {row['watch_id']}")
        return 0

    if ns.relay_cmd == "unwatch":
        ok = relay.unwatch(ws.root, ns.watch_id)
        print(f"retired {ns.watch_id}" if ok else f"no such watch: {ns.watch_id}")
        return 0 if ok else 1

    if ns.relay_cmd in ("publish", "signal"):
        if ns.relay_cmd == "signal" and ns.interrupt:
            row = relay.interrupt(
                ws.root, to=ns.to, ref=ns.ref, origin=ns.origin,
                note=ns.note or "", ttl_seconds=ns.ttl,
            )
            print(f"interrupt queued for {row['to']} · {row['signal_id']}")
            print("delivery: at that harness's next tool call (pre-tool-use)")
            return 0
        queued = relay.publish(
            ws.root,
            topic=ns.topic,
            selector=ns.selector or "",
            ref=ns.ref,
            origin=ns.origin,
            note=ns.note or "",
            ttl_seconds=ns.ttl,
            to=getattr(ns, "to", None) or None,
        )
        if not queued:
            # Not an error: publishing is silent by design, so a producer
            # never has to know who is listening. Say so, so the operator is
            # not left wondering whether the write failed.
            print(f"published {ns.topic} · nobody is watching it, nothing queued")
            return 0
        for row in queued:
            print(f"queued {row['kind']} for {row['to']} · {row['signal_id']}")
        return 0

    if ns.relay_cmd == "drain":
        subscriber = relay.subscriber_id(ns.host, ns.session or None)
        text, signals = relay.drain(
            ws.root, subscriber, stage="cli", record=not ns.peek
        )
        if not signals:
            print(f"nothing pending for {subscriber}")
            return 0
        print(text)
        if ns.peek:
            print("\n(peek: not marked delivered)")
        return 0

    if ns.relay_cmd == "gc":
        dropped = relay.gc(ws.root)
        print(f"dropped {dropped} settled row{'s' if dropped != 1 else ''}")
        return 0

    st = relay.status(ws.root)
    print(f"[ctx relay] {st['signals']} signals · {st['delivered']} delivered · "
          f"{st['expired']} expired")
    print(f"queue: {st['path']}")
    if st["watches"]:
        print("watching:")
        for w in st["watches"]:
            print(f"  {w['subscriber']:<24} {w['topic']}"
                  + (f"/{w['selector']}" if w.get("selector") else "")
                  + f" → {w['action']}  ({w['watch_id']})")
    else:
        print("watching: nobody")
    if st["pending_by_subscriber"]:
        print("pending:")
        for sub, n in sorted(st["pending_by_subscriber"].items()):
            print(f"  {sub:<24} {n}")
        print("delivery: at each harness's next hook boundary "
              "(tool call, or turn start)")
    else:
        print("pending: nothing")
    return 0
