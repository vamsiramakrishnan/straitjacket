"""Read-only replay over recorded host transcripts: `ctx replay`.

Workspace-free by design — it must run on any machine that has
~/.claude/projects, harnessed or not."""

from __future__ import annotations


def cmd_replay(ns) -> int:
    """`ctx replay` — workspace-free by design: history replay must run on
    any machine that has ~/.claude/projects, harnessed or not."""
    import json as _json
    from pathlib import Path

    from ctx.replay import (
        default_history_paths,
        render_regret,
        render_report,
        simulate_session,
    )

    if getattr(ns, "replay_picker", False):
        # Live ledgers, not transcripts: the evidence-map picker's records
        # joined with later fetches of the same run handle (telemetry).
        from ctx.digest.picker import picker_report, render_picker_report
        from ctx.store import Store
        from ctx.workspace import resolve_workspace

        ws = resolve_workspace(getattr(ns, "workspace", None) or ".")
        store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
        report = picker_report(ws.root, store.audit_dir / "telemetry.jsonl")
        print(_json.dumps(report, indent=2, sort_keys=True) if ns.replay_json
              else render_picker_report(report))
        return 0
    paths = list(ns.transcripts)
    if ns.all_projects:
        paths += default_history_paths()
    if not paths:
        print("no transcripts given (pass paths or --all-projects)")
        return 1
    if getattr(ns, "replay_gold", ""):
        from ctx.trajectory import load_gold, render, score_transcript

        gold = load_gold(ns.replay_gold)
        # `--emit-gold` writes `root: ""` because annotations are repo-relative
        # and the corpus cannot know where the tree was checked out. Left
        # empty, `_relativize` refuses every absolute path — so a native arm's
        # `Read {file_path: /abs/...}` scores as nothing while ctx's own
        # `repo:`-relative output scores fine, and the A/B measures the
        # instrument. The workspace is the right default; `--gold-root`
        # overrides it for a transcript recorded elsewhere.
        # `ctx replay` resolves no workspace by design, so the checkout is the
        # cwd unless named. Both are better than the empty string, which
        # refuses every path it is asked about.
        gold["root"] = str(
            getattr(ns, "replay_gold_root", "") or Path.cwd()
        )
        scored = [
            score_transcript(p, gold, block_overlap=ns.replay_block_overlap)
            for p in paths
        ]
        if ns.replay_json:
            print(_json.dumps(scored, indent=2))
            return 0
        for s in scored:
            print(render(s, title=s.get("instance_id") or ""))
        return 0

    if ns.replay_outcomes:
        from ctx.replay import render_outcomes, session_outcomes

        events = [e for p in paths for e in session_outcomes(p)]
        if ns.replay_append_ledger:
            from ctx.sessiondir import session_reads_path
            from ctx.workspace import resolve_workspace as _rw

            _ws = _rw(ns.workspace)
            ldir = session_reads_path(_ws.root)
            ldir.mkdir(parents=True, exist_ok=True)
            # One name, used twice: the message used to report
            # evidence-outcomes.jsonl while the write went to
            # evidence-followups.jsonl, so a user who followed the message
            # found nothing there.
            ledger = ldir / "evidence-followups.jsonl"
            with ledger.open("a", encoding="utf-8") as fh:
                for e in events:
                    fh.write(_json.dumps(e.payload(), sort_keys=True) + "\n")
            print(f"appended {len(events)} events to {ledger}")
        if ns.replay_json:
            print(_json.dumps([e.payload() for e in events], indent=2))
        else:
            print(render_outcomes(events))
        return 0
    reports = [simulate_session(p) for p in paths]
    if ns.replay_json:
        print(_json.dumps(reports, indent=2))
    elif ns.replay_regret:
        print(render_regret(reports))
    else:
        print(render_report(reports, gaps=ns.gaps))
    return 0
