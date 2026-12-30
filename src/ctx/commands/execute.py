"""Capture verbs: run · job · jobs · py · seq."""

from __future__ import annotations

import sys

from ctx.commands.emit import (
    _delivery_plan,
    _emit_bounded_digest,
    _emit_run_digest,
)


def _caller_cwd(ws, ns) -> str | None:
    """Where the command runs: ``--cwd`` (relative to the workspace) when
    given, else the directory ``ctx run`` was invoked from -- exactly where
    the command would have run without ctx. A hook rewrite is executed by the
    host's shell in the agent's current directory, so that is this process's
    working directory.

    Outside the workspace (reachable only when the workspace was named
    explicitly) there is no current directory inside it: the workspace root,
    as before. The hook never rewrites a call made from outside the
    workspace, so a rewritten command never moves."""
    if getattr(ns, "cwd", None):
        return ns.cwd
    import os
    from pathlib import Path

    try:
        rel = Path(os.getcwd()).resolve().relative_to(ws.root.resolve())
    except (OSError, ValueError):
        return None
    text = rel.as_posix()
    return None if text in ("", ".") else text


def cmd_run(ws, ns) -> int:
    if not ws.config.tests.quick:
        return _cmd_run(ws, ns)
    from ctx.quicktests import quick_tests

    with quick_tests(ws):
        return _cmd_run(ws, ns)


def _cmd_run(ws, ns) -> int:
    from ctx.execution import ExecutionError, run_capture
    from ctx.store import Store

    command = list(ns.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print("ctx run: no command given (use: ctx run -- <command> [args...])", file=sys.stderr)
        return 2
    if ns.shell and len(command) != 1:
        print("ctx run: --shell mode takes exactly one command string", file=sys.stderr)
        return 2

    structured = bool(getattr(ns, "json", False))
    if structured and (ns.bg or ns.bg_after is not None or getattr(ns, "passthrough", False)):
        print("ctx run: --json requires a foreground run without --passthrough", file=sys.stderr)
        return 2

    store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
    try:
        ns.cwd = _caller_cwd(ws, ns)
        if ns.bg or ns.bg_after is not None:
            return _run_bg(ws, store, ns, command)

        try:
            capture = run_capture(
                ws,
                command,
                cwd=ns.cwd,
                shell=ns.shell,
                timeout=ns.timeout,
                store=store,
            )
        except ExecutionError as e:
            # 127, the documented "command not found" code (docs/CLI.md's
            # exit-code table) and the shell convention. `ctx seq` already mapped
            # the identical ExecutionError to 127; `ctx run` returned a bare 1,
            # so the same failure reported differently depending on which verb
            # you reached it through. One behaviour, two doors, again.
            if structured:
                from ctx.commands.emit import emit_structured

                err_obj = {"schema": "ctx.command-result/v1", "ref": None,
                    "command_exit_code": None, "signal": None, "timed_out": False,
                    "cancelled": False, "error": "launch_failed"}
                print(emit_structured(err_obj, ns=ns, indent=None, sort_keys=False,
                                      ensure_ascii=True, separators=(",", ":")))
            else:
                print(f"ctx run: {e}", file=sys.stderr)
            return 127

        if structured:
            from ctx.toolresult import render_command_result
            from ctx.retrieval import record_telemetry
            from ctx.wire import encode_cx1, resolve_wire_mode
            result = render_command_result(ws, store, capture, focus=ns.focus,
                delivery="digest" if ns.focus else "auto")
            mode = resolve_wire_mode(
                getattr(ns, "wire", None),
                compact=bool(getattr(ns, "compact", False)),
            )
            text = encode_cx1(result.as_dict(), sort_keys=True) if mode == "cx1" else result.to_json()
            record_telemetry(store, "run", sum(s["bytes"] for s in capture.manifest["streams"].values()),
                             len(text.encode()) + 1)
            print(text)
            return 124 if result.timed_out else 0 if result.command_exit_code == 0 else 3

        return _emit_capture(ws, store, ns, command, capture.manifest)
    finally:
        store.close()


def _emit_capture(ws, store, ns, command: list[str], captured: dict,
                  delivered: list | None = None) -> int:
    """The foreground emission of a captured run (``captured`` is its stored
    manifest before any digest): the reflex arc, ``--passthrough``'s verbatim
    path, else the digest. ``ctx run --bg-after T --passthrough`` reaches it
    too for a job that ended inside its window, so both print the same bytes
    and exit with the same status; ``delivered`` then receives ``(text,
    manifest)``, what was printed and under which run address, which the
    job records as its finalization."""
    from ctx.textutil import short_id

    # Reflex arc (docs/REFLEX.md layer 3): a signature already intervened on
    # this session re-arriving here IS the starvation loop — check_command
    # scores it (deduped against the hook's sighting of the same re-run) and
    # reports the densify latch. Latched → render the dense census and
    # declare it in the printed header. Fail-open: broken reflex state means
    # a plain digest, never a failed run.
    sig = None
    dense = False
    import shlex

    cmd_for_gate = command[0] if ns.shell else shlex.join(command)
    try:
        from ctx import reflex

        sig = reflex.command_signature(cmd_for_gate)
        if sig:
            dense = reflex.check_command(ws.root, cmd_for_gate) == "densify" or (
                reflex.densify_latched(ws.root, sig)
            )
    except Exception:
        sig, dense = None, False

    # `--passthrough` (the hook rewrite's mode): output that is complete and
    # fits the inline budget reaches the transcript verbatim, so finalize
    # the manifest and emit directly without rendering or importing digest
    # profiles unless `--focus` is requested.
    passthrough = bool(getattr(ns, "passthrough", False))
    verbatim = passthrough and _passthrough_fits(
        ws, captured, cmd_str=cmd_for_gate, dense=dense
    )
    note = None
    if ns.shell:
        from ctx._proc import capture_shell_choice

        note = capture_shell_choice()[1]
    if verbatim and not ns.focus:
        import hashlib
        from ctx import POLICY_VERSION
        from ctx.execution import focus_hash, update_manifest_digest

        streams = captured["streams"]
        raw_sig = f"{streams['stdout']['blob']}:{streams['stderr']['blob']}".encode("utf-8")
        digest_meta = {
            "profile": "passthrough/v1",
            "policy": POLICY_VERSION,
            "focusHash": focus_hash(None),
            "bytesHash": "sha256:" + hashlib.sha256(raw_sig).hexdigest(),
        }
        _, manifest = update_manifest_digest(store, captured, digest_meta)
        return _emit_passthrough(ws, store, manifest, note=note, delivered=delivered)

    from ctx.digest import render_run_digest

    outcome = (
        "success" if captured["result"]["exitCode"] == 0 else "failure"
    )
    plan = _delivery_plan(
        ws,
        outcome=outcome,
        family="run",
        base_tokens=ws.config.budgets.digest_tokens,
        signature=sig,
    )
    digest, manifest = render_run_digest(
        store, ws, captured, focus=ns.focus, dense=dense,
        contained=not verbatim, record_delivery=not verbatim, picker=not verbatim,
        plan=plan,
    )
    if delivered is not None and not verbatim:
        delivered.append((digest, manifest))
    # A digest that omitted content is an intervention (hypothesis: the model
    # uses the digest, not a re-run). Record it so the reflex arc can score
    # the next command against it.
    try:
        if sig:
            from ctx import reflex

            if reflex.has_omissions(digest):
                short = short_id(manifest.get("id", ""))
                reflex.note_intervention(
                    ws.root, sig, short, hints=reflex.count_hints(digest)
                )
    except Exception:
        pass
    if dense:
        # Printed declaration only — the stored digest identity/meta hash is
        # computed inside render_run_digest and never sees reflex state.
        from ctx.reflex import densify_header

        digest = densify_header(digest) + "\n" + digest
    if verbatim:
        return _emit_passthrough(ws, store, manifest, note=note, delivered=delivered)
    if note:
        digest = digest.rstrip("\n") + "\n" + note
    rc = _emit_run_digest(ws, digest, manifest, store=store, signature=sig)
    # Under a hook rewrite the host renders our exit status as the command's.
    # ctx's own `3` ("the thing you asked about failed") is right for a human
    # or a script that called ctx on purpose; for a rewritten tool call it
    # reads as a foreign failure code, and the model cannot see the real one.
    return _native_exit(manifest) if passthrough else rc


def _native_exit(manifest: dict) -> int:
    """The wrapped command's own status: 124 on timeout, else its exit code."""
    from ctx._proc import native_exit_status

    return native_exit_status(manifest["result"])


def _passthrough_fits(ws, manifest: dict, *, cmd_str: str = "", dense: bool = False) -> bool:
    """Can this capture be emitted as the shell would have, byte for byte?
    Uses :func:`ctx.gate_policy.resolve_gate` so ``ctx run --passthrough``
    shares the same raise thresholds and shadow-price pressure as the emission gate."""
    try:
        from ctx.gate_policy import command_intent, resolve_gate

        streams = manifest["streams"]
        total = sum(int(s["bytes"]) for s in streams.values())
        if any(manifest["result"].get(k) for k in ("timedOut", "cancelled", "outputLimited")):
            return False
        if any(
            str(s.get("mediaType", "")).startswith("application/octet-stream")
            for s in streams.values() if int(s["bytes"])
        ):
            return False
        budgets = ws.config.budgets
        exit_code = manifest["result"].get("exitCode")
        is_error = exit_code is not None and exit_code != 0
        if dense and exit_code == 0:
            # The latch reads a re-run as "the digest hid something". A test
            # or build run again after an edit is the ordinary loop, and a
            # passing one has no failure to look for: the usual limit holds,
            # and over it the (denser) digest is printed.
            dense = command_intent(cmd_str) != "verdict"
        dec = resolve_gate(
            getattr(ws, "root", None),
            base_bytes=int(budgets.max_inline_bytes),
            base_lines=int(budgets.max_inline_lines),
            result_tokens=int(budgets.result_tokens),
            window_pressure_pct=float(budgets.window_pressure_pct),
            cmd_str=cmd_str,
            is_error=is_error,
            dense=dense,
        )
        if total > dec.threshold_bytes:
            return False
        if sum(int(s["lines"]) for s in streams.values()) > dec.threshold_lines:
            return False
        return True
    except Exception:
        return False


def _emit_passthrough(ws, store, manifest: dict, note: str | None = None,
                      delivered: list | None = None) -> int:
    """Print the captured output verbatim (redacted like a digest would be),
    then the run handle on one line so the artifact stays retrievable.
    ``note`` (one line) says the shell was not one the host would use;
    ``delivered`` (see :func:`_emit_capture`) receives what was printed."""
    from ctx.digest.base import DigestContext
    from ctx.textutil import sanitize_for_model, short_id, write_exact

    ctx = DigestContext.load(store, ws, manifest, focus=None)
    parts = [v.text for v in (ctx.stdout, ctx.stderr) if v.bytes]
    text = "".join(p if p.endswith("\n") else p + "\n" for p in parts)
    text, _redactions = sanitize_for_model(text, ws.config.redaction)
    code = _native_exit(manifest)
    emitted = text + (note + "\n" if note else "") + f"[ctx run:{short_id(manifest['id'])} · exit {code}]"
    from ctx.retrieval import record_telemetry
    record_telemetry(store, "run", sum(s["bytes"] for s in manifest["streams"].values()),
                     len(emitted.encode("utf-8")) + 1)
    write_exact(emitted, newline=True)
    if delivered is not None:
        delivered.append((emitted, manifest))
    return code


def _run_bg(ws, store, ns, command: list[str]) -> int:
    """`ctx run --bg / --bg-after T`: supervised launch, then a bounded
    patience window. Finished in time → what a foreground run prints, byte
    for byte (with ``--passthrough``, the foreground passthrough output and
    the command's own exit status). Still running → job handle, exit 0."""
    from ctx.jobs import (
        JobError,
        JobLaunchError,
        backgrounded_status,
        finalize_job,
        job_capture_manifest,
        launcher_backgrounded,
        mark_delivered,
        record_delivered,
        start_job,
        wait_for_done,
    )
    from ctx.workspace import WorkspaceError

    # `--bg` promises a handle ("background immediately: … transcript gets a
    # job handle"), so it must not race its own supervisor. Expressed as a
    # zero patience window it did: `wait_for_done` checks job state before it
    # checks the deadline, so a child that finished before the first poll —
    # `echo` on a loaded runner — finalized inline and the transcript got no
    # address at all. Only `--bg-after` has a window to wait out.
    patience = ns.bg_after
    try:
        job_id = start_job(
            ws, store, command,
            cwd=ns.cwd, shell=ns.shell, timeout=ns.timeout, focus=ns.focus,
            backgrounded=patience is None,
        )
    except (JobError, WorkspaceError) as e:
        print(f"ctx run: {e}", file=sys.stderr)
        return 1
    passthrough = bool(getattr(ns, "passthrough", False))
    try:
        if patience is not None and wait_for_done(
            store, job_id, timeout=max(0.0, patience)
        ):
            mark_delivered(store, job_id)  # printed here: never announced
            # A job that ended inside the window prints exactly what the
            # same `ctx run` prints in the foreground: the reflex arc, the
            # delivery plan and, with --passthrough, the verbatim output and
            # the command's own exit status. The hook adds --bg-after to
            # model-typed long-runners, which must not change what they print.
            # What it printed is the job's finalization (ctx jobs, a later
            # ctx job <id>), as the digest was in 1.8.
            captured = job_capture_manifest(ws, store, job_id)
            if captured is not None:
                delivered: list = []
                rc = _emit_capture(ws, store, ns, command, captured, delivered=delivered)
                if delivered:
                    record_delivered(store, job_id, *delivered[-1])
                return rc
            digest, manifest = finalize_job(ws, store, job_id)
            rc = _emit_run_digest(ws, digest, manifest, store=store)
            return _native_exit(manifest) if passthrough else rc
        if patience is not None:
            launcher_backgrounded(store, job_id)
        print(backgrounded_status(store, job_id, wait_slice_s=ws.config.jobs.wait_slice_s))
        return 0
    except JobLaunchError as e:
        if e.kind == "not_found":
            # What `ctx run` says and exits with in the foreground (127, the
            # documented "command not found"), so a --bg-after the hook added
            # changes nothing about a missing program.
            print(f"ctx run: {e.detail}", file=sys.stderr)
            return 127
        print(f"ctx run: {e}", file=sys.stderr)
        return 1
    except JobError as e:
        print(f"ctx run: {e}", file=sys.stderr)
        return 1


def _wait_flags(ns) -> bool:
    """``--match``, ``--until``, ``--stall`` and ``--done-only`` imply ``--wait``."""
    return bool(
        getattr(ns, "wait", False)
        or getattr(ns, "match", None) is not None
        or getattr(ns, "until", None) is not None
        or getattr(ns, "stall", None) is not None
        or getattr(ns, "done_only", False)
    )


def _job_wait(ws, store, job_id: str, ns) -> int:
    """`ctx job <id> --wait`: the job's digest when it ends (the exit code
    `ctx job` always gave a finished job: 0, 3 when it failed, 124 when its
    own --timeout stopped it), 0 with a compact status on an early wake, 124
    with a compact status when the bound is reached (--timeout, else
    [jobs] wait_slice_s; 0 there means no bound), and for a job that never
    started what a plain `ctx job <id>` prints, exit 3."""
    import re

    from ctx.jobs import JobLaunchError, finalize_job, job_status, wait_job
    from ctx.textutil import short_id

    pattern = None
    if getattr(ns, "match", None) is not None:
        try:
            pattern = re.compile(ns.match)
        except re.error as e:
            print(f"ctx job: --match is not a valid regular expression ({e})", file=sys.stderr)
            return 2
    stall = getattr(ns, "stall", None)
    if stall is not None and not stall > 0:
        print("ctx job: --stall takes a number of seconds above 0", file=sys.stderr)
        return 2
    until = getattr(ns, "until", None)
    policy = ws.config.decider
    if until is not None:
        until = " ".join(str(until).split())
        if not until:
            print("ctx job: --until needs a condition to judge", file=sys.stderr)
            return 2
        if policy.mode != "on":
            from ctx.config import user_config_path

            path = user_config_path() or "<account home>/.config/ctx/config.toml"
            state = "off" if policy.mode == "off" else "in shadow mode"
            print(
                f"ctx job: --until needs the decider, which is {state}; turn it on with "
                f'[decider] mode = "on" in {path}, or wake on a line with --match REGEX',
                file=sys.stderr,
            )
            return 2
    done_only = bool(getattr(ns, "done_only", False))
    slice_s = int(ws.config.jobs.wait_slice_s)
    if ns.timeout is not None:
        bound, label = max(0.0, float(ns.timeout)), "--timeout"
    elif slice_s > 0:
        bound, label = float(slice_s), "cache-aware slice"
    else:
        bound, label = None, ""
    # The decider is consulted only when it is not off (so `off` imports no
    # network module) and only for questions this wait acts on.
    decider = policy if policy.mode in ("shadow", "on") and (until or not done_only) else None
    try:
        result = wait_job(
            ws, store, job_id, bound_s=bound, bound_label=label, match=pattern,
            stall_s=stall, until=until, done_only=done_only, lines=ns.tail,
            decider=decider, wait_slice_s=slice_s,
        )
    except JobLaunchError:
        # What a plain `ctx job <id>` prints and returns for a job that never
        # started (3: the thing asked about failed), not 2 ("fix the
        # arguments"): the hook turns a second plain look into this wait.
        print(job_status(store, job_id, tail=ns.tail, wait_slice_s=slice_s))
        return 3
    if result.outcome == "done":
        digest, manifest = finalize_job(ws, store, job_id)
        print(f"[ctx job:{job_id} finalized → run:{short_id(manifest['id'])}]")
        return _emit_run_digest(ws, digest, manifest, store=store, keep_command=True)
    print(result.status)
    return 0 if result.outcome == "wake" else 124


def cmd_job(ws, ns) -> int:
    from ctx.jobs import (
        JobError,
        finalize_job,
        job_state,
        job_status,
        kill_job,
        resolve_job_id,
    )
    from ctx.store import Store
    from ctx.textutil import short_id

    store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
    try:
        try:
            job_id = resolve_job_id(store, ns.job_id)
            if getattr(ns, "announce", False):
                # The detached completion hook the supervisor spawns. Prints the
                # queued signals rather than the digest: nothing is watching this
                # process's stdout, and the digest is what the *receiver* will
                # fetch from the address it is handed.
                from ctx.jobs import announce_job

                queued = announce_job(ws, store, job_id)
                if queued is None:
                    print(f"job {job_id} finalized · already announced, nothing queued")
                    return 0
                for row in queued:
                    print(f"queued {row['kind']} for {row['to']} · {row['signal_id']}")
                if not queued:
                    print(f"job {job_id} finalized · nobody watching, nothing queued")
                return 0
            if ns.kill:
                digest, manifest = kill_job(ws, store, job_id)
                short = short_id(manifest["id"])
                print(f"[ctx job:{job_id} killed · finalized → run:{short}]")
                _emit_run_digest(ws, digest, manifest, store=store, keep_command=True)
                return 0
            if _wait_flags(ns):
                return _job_wait(ws, store, job_id, ns)
            state = job_state(store, job_id)
            if state in ("done", "lost", "finalized"):  # a lost job is terminal: finalize it, exit 3
                digest, manifest = finalize_job(ws, store, job_id)
                short = short_id(manifest["id"])
                print(f"[ctx job:{job_id} finalized → run:{short}]")
                # The plain query was the one branch that computed the run's
                # exit code and then returned 0: `ctx run --bg -- false`, then a
                # later bare `ctx job <id>`, reported success.
                return _emit_run_digest(ws, digest, manifest, store=store, keep_command=True)
            status = job_status(
                store, job_id, tail=ns.tail, wait_slice_s=ws.config.jobs.wait_slice_s
            )
            print(status)
            # 3, not 1: "the thing you asked about failed" is not "ctx failed".
            # run/py/seq already draw that line (see _emit_run_digest), and the
            # 1 here collided with this function's own JobError handler on the
            # next line — a caller could not tell a failed job from a bad job id.
            return 3 if state == "failed" else 0
        except JobError as e:
            print(f"ctx job: {e}", file=sys.stderr)
            return 2
    finally:
        store.close()


def cmd_jobs(ws, ns=None) -> int:
    """`ctx jobs` takes no options; ns is accepted for dispatch uniformity."""
    from ctx.jobs import list_jobs
    from ctx.store import Store

    store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
    try:
        print(list_jobs(store))
        return 0
    finally:
        store.close()


def cmd_py(ws, ns) -> int:
    from ctx.execution import ExecutionError
    from ctx.pyeval import run_eval
    from ctx.store import Store

    if ns.file:
        full = ws.confine(ns.file, must_exist=True)
        rel = ws.relativize(full)
        if ws.is_ignored(rel):
            print(f"ctx py: path is excluded from capture by policy: {rel}", file=sys.stderr)
            return 2
        script = full.read_text(encoding="utf-8")
    elif ns.script in (None, "-"):
        if sys.stdin.isatty():
            print(
                "ctx py: no script given (pass text, --file <path>, or pipe stdin)",
                file=sys.stderr,
            )
            return 2
        script = sys.stdin.read()
    else:
        script = ns.script

    store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
    try:
        try:
            text, code, timed_out = run_eval(
                ws, store, script, timeout=ns.timeout, cwd=ns.cwd, focus=ns.focus
            )
        except ExecutionError as e:
            print(f"ctx py: {e}", file=sys.stderr)
            return 1

        # Delivery plan (EDC §13): zero-hop inline uses the result budget;
        # failure asymmetry (a failing script's traceback is evidence — timeout
        # 124 included, docs/LADDERS.md edge 4) and window pressure compose in
        # the resolver, floor-protected.
        base = (
            ws.config.budgets.result_tokens
            if "output (complete):" in text
            else ws.config.budgets.digest_tokens
        )
        plan = _delivery_plan(
            ws,
            outcome="success" if code == 0 else "failure",
            family="eval",
            base_tokens=base,
        )
        _emit_bounded_digest(ws, store, text, plan)
        # 124 is the documented TIMEOUT code, so it may only be returned when the
        # runner actually timed the child out. A script that returns 124 itself is
        # a plain failure -- reading the child's exit code as a timeout signal was
        # the defect (a script cannot be trusted to describe why it stopped).
        if timed_out:
            return 124
        return 0 if code == 0 else 3
    finally:
        store.close()


def cmd_seq(ws, ns) -> int:
    """`ctx seq` — run several commands as one step."""
    from ctx.seq import run_seq
    from ctx.store import Store as _Store

    # `--step` (documented in docs/CLI.md) and the positional form are the
    # same list. Flags first, then positionals -- the order a reader of
    # `ctx seq --step A --step B C` would expect.
    steps = [*getattr(ns, "step", []), *(ns.steps or [])]
    if not steps:
        print("ctx seq: at least one step is required "
              "(positional, or --step 'cmd' repeated)", file=sys.stderr)
        return 2
    store = _Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
    try:
        text, code, timed_out = run_seq(
            ws, store, steps,
            halt_on_fail=not ns.keep_going,
            timeout=ns.timeout, focus=ns.focus,
        )
        # Delivery plan (EDC §13): seq always emits against the result
        # budget; failure asymmetry + pressure compose in the resolver.
        # Engagement parity with run/eval (docs/LADDERS.md edge 1): lean
        # or passive sessions must not pay for suggestion lines here
        # either — _emit_bounded_digest applies the same filter.
        plan = _delivery_plan(
            ws,
            outcome="success" if code == 0 else "failure",
            family="seq",
            base_tokens=ws.config.budgets.result_tokens,
        )
        _emit_bounded_digest(ws, store, text, plan)
        # Same contract as `ctx py`: 124 means the RUNNER timed a step out,
        # which only the timed_out flag can say (docs/CLI.md exit codes).
        if timed_out:
            return 124
        return 0 if code == 0 else 3
    finally:
        store.close()
