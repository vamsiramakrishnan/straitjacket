#!/usr/bin/env python3
"""Release-delta timing eval: background-job capture, BASE tree vs HEAD tree.

What it measures
    Wall-clock cost of ctx background jobs (``ctx run --bg``) in two source
    trees, to answer "did job capture get slower?" for a release that changes
    the supervisor's capped spool (checkpointed tail ring), the pid-liveness
    check and lost-job handling.  Per sample (fresh workspace, fresh
    CTX_STATE_HOME, fresh HOME, all deleted afterwards):
      1. launch   ``python -m ctx run --bg -- python -c <emitter>``
      2. wait     ``python -m ctx job <id> --wait --timeout 300``
                  (bounded wait + finalize + digest)
      3. status   ``python -m ctx job <id>`` on the finished job (CLI cost)
      4. worker   this file re-run as ``--worker`` under the arm's PYTHONPATH:
                  in-process ``jobs.job_status`` and ``jobs.finalize_job``
                  (finalized fast path), median of --worker-reps calls after
                  one discarded warm call.
    The emitter writes a fixed seeded stream of 63-hex-char lines (one 64 KiB
    block repeated, written in 64 KiB chunks) of 1, 20 and 100 MiB at the
    default 64 MiB per-stream cap (100 MiB is capped, so it exercises the tail
    ring) plus a diagnostic cell: 20 MiB with ``[store] max_capture_bytes =
    4 MiB`` in ctx.toml so about 18 MiB flows through the ring.  Derived
    rows: end-to-end (launch start to wait exit), supervisor-recorded
    child_run_s (meta.json endedAt - startedAt), post_end_lag_s, and
    throughput = size / e2e and size / child_run.

Real code driven per tree
    The tree's own CLI (``python -m ctx run/job``), its detached supervisor,
    and ``ctx.jobs.job_status`` / ``ctx.jobs.finalize_job`` via ctx.store and
    ctx.workspace.  PYTHONPATH is the arm's --src; each arm's ctx.__file__ is
    checked (``python -P -c 'import ctx'`` in round 0 and in every worker) to
    lie under that --src.  The parent process is stdlib-only, never imports
    ctx, and runs one arm at a time (no parallelism), alternating the order
    every round (base,head / head,base) with discarded warm-up rounds.

Verdict rule (same for every row)
    noise_floor = max over the two arms of |median(first half of that arm's
    samples, time order) - median(second half)|.  verdict is 'slower' or
    'faster' only if |median(head) - median(base)| > 2 * noise_floor, else
    'within noise'.  For throughput rows (higher is better) the sign is
    inverted so 'slower' always means worse for the user.

How to run
    git worktree add /path/to/base v1.2.2
    git worktree add /path/to/head v1.3.0
    python evals/release_delta/timing_jobs.py \\
        --base-src /path/to/base/src --head-src /path/to/head/src \\
        --out-dir /path/to/out [--samples 40] [--warmup 3] [--worker-reps 20]
    Defaults (40 timed rounds x 4 cells x 2 arms, 3 warm-up rounds) take about
    15 minutes and write up to ~130 MiB of temp spool per 100 MiB sample, so
    run it on an otherwise idle machine.  Use --cells 1MB --samples 6 for a
    quick smoke test.  Output: <out-dir>/timing_jobs/raw.json and summary.json.

Limits
    The emitter is a fast, repetitive in-process writer: a best case for
    throughput and a worst case for relative checkpoint overhead.  Workspaces
    are non-git directories, so git-related paths are not exercised, and lost
    job paths are not timed.  Equal medians show no slowdown beyond the noise
    bounds, not zero cost; end-to-end rows are dominated by two CLI start-ups.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import random
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

NAME = "timing_jobs"
MIB = 1024 * 1024
SEED = 20261205
LOAD_GATE = 1.5
LOAD_WAIT_S = 180
LOAD_STEP_S = 10

# cell name -> (size MiB, ctx.toml max_capture_bytes or None)
CELLS = {
    "1MB": (1, None),
    "20MB": (20, None),
    "100MB": (100, None),
    "20MB_cap4MiB": (20, 4 * MIB),
}

# metric key -> (unit, extractor, lower_is_better)
METRICS = {
    "e2e_s": ("s", lambda s: s["e2e_ns"] / 1e9, True),
    "launch_cli_s": ("s", lambda s: s["launch_ns"] / 1e9, True),
    "wait_cli_s": ("s", lambda s: s["wait_ns"] / 1e9, True),
    "child_run_s": ("s", lambda s: s["child_run_s"], True),
    "post_end_lag_s": ("s", lambda s: s["post_end_lag_s"], True),
    "tput_e2e_MBps": ("MiB/s", lambda s: s["size_mib"] / (s["e2e_ns"] / 1e9), False),
    "tput_child_MBps": ("MiB/s", lambda s: s["size_mib"] / s["child_run_s"], False),
    "status_cli_s": ("s", lambda s: s["status_cli_ns"] / 1e9, True),
    "job_status_inproc_ms": ("ms", lambda s: s["job_status_ns_median"] / 1e6, True),
    "finalize_cached_inproc_ms": ("ms", lambda s: s["finalize_cached_ns_median"] / 1e6, True),
}


# ------------------------------------------------------------------ worker
def worker_main(argv: list[str]) -> int:
    """In-process timing inside an arm's PYTHONPATH (run via ``python -P file --worker``)."""
    ws_dir, job_id, reps, src = argv[0], argv[1], int(argv[2]), argv[3]
    os.chdir(ws_dir)
    import ctx

    f = os.path.realpath(ctx.__file__)
    assert f.startswith(os.path.realpath(src) + os.sep), (f, src)
    from ctx import jobs
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    ws = resolve_workspace(None)
    store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
    try:
        # warm each path once (discarded), then time
        jobs.job_status(store, job_id)
        jobs.finalize_job(ws, store, job_id)
        st, fin = [], []
        for _ in range(reps):
            t = time.perf_counter_ns()
            jobs.job_status(store, job_id)
            st.append(time.perf_counter_ns() - t)
            t = time.perf_counter_ns()
            jobs.finalize_job(ws, store, job_id)
            fin.append(time.perf_counter_ns() - t)
    finally:
        store.close()
    print(json.dumps({
        "ctx_file": f,
        "has_checkpointed_spool": hasattr(jobs, "_CheckpointedSpool"),
        "job_status_ns": st,
        "finalize_cached_ns": fin,
    }))
    return 0


# ------------------------------------------------------------------- utils
def emitter_script(mib: int, token: str) -> str:
    # The child rebuilds one 64 KiB block (1024 lines of 63 seeded hex chars + "\n")
    # from random.Random(SEED), then writes it mib*16 times: a fixed 64 KiB-chunk stream.
    n = mib * 16
    return (
        f"# {token}\n"
        "import sys,random\n"
        f"r=random.Random({SEED})\n"
        "b=('\\n'.join(('%063x'%r.getrandbits(252))[:63] for _ in range(1024))+'\\n').encode()\n"
        "assert len(b)==65536\n"
        "w=sys.stdout.buffer.write\n"
        f"for _ in range({n}): w(b)\n"
        "sys.stdout.buffer.flush()\n"
    )


def arm_env(src: str, state: Path, home: Path) -> dict[str, str]:
    return {
        "PATH": os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", os.defpath),
        "PYTHONPATH": src,
        "PYTHONDONTWRITEBYTECODE": "1",
        "CTX_SEARCH_ENGINE": "python",
        "CTX_MAP_ENGINE": "builtin",
        "CTX_CODE_ENGINE": "ast",
        "CTX_STATE_HOME": str(state),
        "HOME": str(home),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
    }


def run(cmd, env, cwd, timeout):
    t0 = time.perf_counter_ns()
    p = subprocess.run(cmd, env=env, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                       stdin=subprocess.DEVNULL)
    return p, time.perf_counter_ns() - t0


def kill_leftovers(*needles: str) -> int:
    """SIGKILL (group, then pid) any process whose cmdline contains a needle. Returns count."""
    me = os.getpid()
    my_pgid = os.getpgrp()
    killed = 0
    try:
        entries = os.listdir("/proc")
    except OSError:
        return 0
    for d in entries:
        if not d.isdigit() or int(d) == me:
            continue
        try:
            with open(f"/proc/{d}/cmdline", "rb") as fh:
                cl = fh.read().decode("utf-8", "replace")
        except OSError:
            continue
        if any(n in cl for n in needles):
            pid = int(d)
            try:
                pg = os.getpgid(pid)
                if pg != my_pgid:
                    os.killpg(pg, signal.SIGKILL)
            except OSError:
                pass
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            killed += 1
    return killed


def read_load() -> float | None:
    try:
        with open("/proc/loadavg") as fh:
            return float(fh.read().split()[0])
    except (OSError, ValueError):
        pass
    try:
        return os.getloadavg()[0]
    except (OSError, AttributeError):
        return None


def wait_for_quiet(log: list, label: str):
    """Bounded wait (<= LOAD_WAIT_S, LOAD_STEP_S steps) until 1-min load <= LOAD_GATE."""
    deadline = time.monotonic() + LOAD_WAIT_S
    steps = 0
    while steps <= LOAD_WAIT_S // LOAD_STEP_S:
        l1 = read_load()
        log.append({"label": label, "load1": l1, "t": time.time()})
        if l1 is None or l1 <= LOAD_GATE or time.monotonic() >= deadline:
            return l1
        time.sleep(LOAD_STEP_S)
        steps += 1
    return read_load()


def tool_output(argv: list[str]) -> str:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        return (p.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


# ------------------------------------------------------------------ sample
def one_sample(arm: str, src: str, cell: str, root: Path, wreps: int, check_arm: bool) -> dict:
    mib, cap = CELLS[cell]
    sdir = root / f"{arm}-{cell}-{uuid.uuid4().hex[:8]}"
    ws, state, home = sdir / "ws", sdir / "state", sdir / "home"
    for d in (ws, state, home):
        d.mkdir(parents=True)
    # ctx.toml pins the workspace root; cap only for the diagnostic cell.
    (ws / "ctx.toml").write_text("[store]\n" + (f"max_capture_bytes = {cap}\n" if cap else ""))
    env = arm_env(src, state, home)
    token = "TJPROBE" + uuid.uuid4().hex
    script = emitter_script(mib, token)
    py = sys.executable
    rec: dict = {"arm": arm, "cell": cell, "size_mib": mib}
    try:
        if check_arm:
            p, _ = run([py, "-P", "-c", "import ctx,os;print(os.path.realpath(ctx.__file__))"], env, str(ws), 60)
            f = p.stdout.strip()
            assert f.startswith(os.path.realpath(src) + os.sep), (f, src)
            rec["ctx_file"] = f
        t_e2e0 = time.perf_counter_ns()
        p, t_launch = run([py, "-m", "ctx", "run", "--bg", "--", py, "-c", script], env, str(ws), 120)
        if p.returncode != 0:
            raise RuntimeError(f"launch rc={p.returncode} {p.stderr[-400:]}")
        m = re.search(r"ctx job:([0-9a-f]{12})", p.stdout)
        if not m:
            raise RuntimeError("no job id: " + p.stdout[:300])
        job_id = m.group(1)
        p, t_wait = run([py, "-m", "ctx", "job", job_id, "--wait", "--timeout", "300"], env, str(ws), 330)
        t_e2e1 = time.perf_counter_ns()
        wait_end_wall = time.time()
        wait_out = p.stdout
        lines = wait_out.splitlines()
        if p.returncode != 0 or not lines or "finalized" not in lines[0]:
            raise RuntimeError(f"wait rc={p.returncode} out={wait_out[:300]} err={p.stderr[-300:]}")
        # the product's own manifest of the job
        jd = next(state.glob("workspaces/*/audit/jobs/" + job_id))
        meta = json.loads((jd / "meta.json").read_text())
        assert meta["state"] == "done" and meta["exitCode"] == 0, meta
        mm = re.search(r"^stdout: .*$", wait_out, re.M)
        cap_line = re.search(r"^.*captured .*$", wait_out, re.M)
        rec.update(
            job_id=job_id,
            e2e_ns=t_e2e1 - t_e2e0,
            launch_ns=t_launch,
            wait_ns=t_wait,
            child_run_s=meta["endedAt"] - meta["startedAt"],
            sup_start_s=meta["startedAt"] - meta["createdAt"],
            post_end_lag_s=wait_end_wall - meta["endedAt"],
            stdout_line=mm.group(0) if mm else None,
            cap_line=cap_line.group(0)[:160] if cap_line else None,
            wait_head=lines[1][:80] if len(lines) > 1 else None,
        )
        # finished-job read, CLI process level
        p, t_stat = run([py, "-m", "ctx", "job", job_id], env, str(ws), 120)
        if p.returncode != 0:
            raise RuntimeError(f"status rc={p.returncode} {p.stderr[-300:]}")
        rec["status_cli_ns"] = t_stat
        # finished-job read, in-process (arm's own PYTHONPATH)
        p, _ = run([py, "-P", os.path.abspath(__file__), "--worker", str(ws), job_id, str(wreps), src],
                   env, str(ws), 120)
        if p.returncode != 0:
            raise RuntimeError(f"worker rc={p.returncode} {p.stderr[-400:]}")
        w = json.loads(p.stdout.strip().splitlines()[-1])
        rec["worker_ctx_file"] = w["ctx_file"]
        rec["has_checkpointed_spool"] = w["has_checkpointed_spool"]
        rec["job_status_ns_median"] = statistics.median(w["job_status_ns"])
        rec["finalize_cached_ns_median"] = statistics.median(w["finalize_cached_ns"])
        # leftover check BEFORE the final kill: a finished job must have no live process
        rec["leftover_before_kill"] = kill_leftovers(token, str(sdir))
    finally:
        rec["leftover_killed"] = kill_leftovers(token, str(sdir))
        shutil.rmtree(sdir, ignore_errors=True)
    return rec


# ---------------------------------------------------------------- analysis
def p90(xs):
    xs = sorted(xs)
    k = max(0, min(len(xs) - 1, -(-9 * len(xs) // 10) - 1))  # nearest rank
    return xs[k]


def half_median_diff(xs):
    h = len(xs) // 2
    if h == 0:
        return 0.0
    return abs(statistics.median(xs[:h]) - statistics.median(xs[len(xs) - h:]))


def make_row(cell: str, key: str, a: list[float], b: list[float]) -> dict:
    unit, _, lower_better = METRICS[key]
    ma, mb = statistics.median(a), statistics.median(b)
    nf = max(half_median_diff(a), half_median_diff(b))
    d = mb - ma
    pct = 100 * d / ma if ma else float("nan")
    if abs(d) > 2 * nf:
        worse = (d > 0) == lower_better
        verdict = "slower" if worse else "faster"
    else:
        verdict = "within noise"
    return {
        "name": f"{cell}:{key}",
        "unit": unit,
        "base_median": ma,
        "base_p90": p90(a),
        "head_median": mb,
        "head_p90": p90(b),
        "delta_ms_or_unit": d,
        "delta_pct": pct,
        "noise_floor": nf,
        "verdict": verdict,
        "samples": f"{len(a)}+{len(b)}",
    }


def build_rows(samples: list[dict], cells: list[str]) -> list[dict]:
    rows = []
    for cell in cells:
        for key, (_, fn, _) in METRICS.items():
            ser = {}
            for arm in ("base", "head"):
                ordered = sorted((s for s in samples if s["arm"] == arm and s["cell"] == cell),
                                 key=lambda s: s["round"])
                ser[arm] = [fn(s) for s in ordered]
            rows.append(make_row(cell, key, ser["base"], ser["head"]))
    return rows


def print_table(rows: list[dict]) -> None:
    hdr = f"{'row':36s} {'unit':5s} {'base med':>10s} {'base p90':>10s} {'head med':>10s} {'head p90':>10s}" \
          f" {'delta':>10s} {'delta%':>7s} {'noise':>9s}  verdict"
    print(hdr)
    print("-" * len(hdr))
    for r in rows:
        print(f"{r['name']:36s} {r['unit']:5s} {r['base_median']:10.4g} {r['base_p90']:10.4g}"
              f" {r['head_median']:10.4g} {r['head_p90']:10.4g} {r['delta_ms_or_unit']:+10.4g}"
              f" {r['delta_pct']:+6.1f}% {r['noise_floor']:9.3g}  {r['verdict']}")


# --------------------------------------------------------------------- main
def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        return worker_main(sys.argv[2:])
    ap = argparse.ArgumentParser(description="Release-delta timing eval: background-job capture, base vs head tree.")
    ap.add_argument("--base-src", required=True, help="BASE tree's src directory (contains ctx/)")
    ap.add_argument("--head-src", required=True, help="HEAD tree's src directory (contains ctx/)")
    ap.add_argument("--out-dir", required=True, help="output directory; data goes under <out-dir>/timing_jobs/")
    ap.add_argument("--samples", type=int, default=40, help="timed rounds per arm per cell (default 40)")
    ap.add_argument("--warmup", type=int, default=3, help="discarded warm-up rounds (default 3)")
    ap.add_argument("--worker-reps", type=int, default=20, help="in-process calls per sample (default 20)")
    ap.add_argument("--cells", default=",".join(CELLS), help="comma list of cells (default: all)")
    a = ap.parse_args()
    cells = [c for c in a.cells.split(",") if c]
    for c in cells:
        if c not in CELLS:
            ap.error(f"unknown cell {c!r}; choose from {', '.join(CELLS)}")
    if a.samples < 2:
        ap.error("--samples must be >= 2")
    srcs = {"base": os.path.abspath(a.base_src), "head": os.path.abspath(a.head_src)}
    out_dir = Path(a.out_dir).resolve() / NAME
    out_dir.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix=NAME + "_"))
    git = shutil.which("git")
    stat = shutil.which("stat")
    token_roots = [str(root)]

    loadlog: list = []
    samples: list[dict] = []
    t_start = time.time()
    try:
        load_before = wait_for_quiet(loadlog, "before")
        total_rounds = a.warmup + a.samples
        for r in range(total_rounds):
            timed = r >= a.warmup
            order = ["base", "head"] if r % 2 == 0 else ["head", "base"]
            for cell in cells:
                for arm in order:
                    rec = one_sample(arm, srcs[arm], cell, root, a.worker_reps, check_arm=(r == 0))
                    rec["round"] = r
                    rec["timed"] = timed
                    rec["load1_at_start"] = read_load()
                    if timed:
                        samples.append(rec)
                    print(f"r{r} {cell:13s} {arm:4s} e2e={rec['e2e_ns']/1e9:6.3f}s child={rec['child_run_s']:6.3f}s"
                          f" lag={rec['post_end_lag_s']:.3f}s{'' if timed else ' (warmup)'}",
                          file=sys.stderr, flush=True)
            loadlog.append({"label": f"after_round_{r}", "load1": read_load(), "t": time.time()})
        load_after = read_load()
        fs_type = tool_output([stat, "-f", "-c", "%T", str(root)]) if stat else ""
    finally:
        kill_leftovers(*token_roots)
        shutil.rmtree(root, ignore_errors=True)

    rows = build_rows(samples, cells)
    ctx_files = {}
    for arm in ("base", "head"):
        files = sorted({s["worker_ctx_file"] for s in samples if s["arm"] == arm})
        files += sorted({s["ctx_file"] for s in samples if s["arm"] == arm and "ctx_file" in s})
        files = sorted(set(files))
        for f in files:
            assert f.startswith(os.path.realpath(srcs[arm]) + os.sep), (arm, f, srcs[arm])
        ctx_files[arm] = files[0] if len(files) == 1 else files
    loads = [e["load1"] for e in loadlog if e["load1"] is not None]
    environment = {
        "python": sys.version.split()[0],
        "git": tool_output([git, "--version"]) if git else "",
        "cpu_count": os.cpu_count(),
        "platform": platform.platform(),
        "temp_dir_fs": fs_type,
        "load1_before": load_before,
        "load1_after": load_after,
        "load1_max_between_rounds": max(loads) if loads else None,
        "rounds_with_load_above_gate": sum(1 for x in loads if x > LOAD_GATE),
        "wall_s": time.time() - t_start,
    }
    inputs = {
        "seed": SEED,
        "emitter_sizes_mib": {c: CELLS[c][0] for c in cells},
        "max_capture_bytes_by_cell": {c: CELLS[c][1] for c in cells},
        "timed_rounds": a.samples,
        "warmup_rounds": a.warmup,
        "worker_reps": a.worker_reps,
        "order": "alternating each round: base,head / head,base",
        "load_gate_1min": LOAD_GATE,
    }
    checks = {
        "has_checkpointed_spool": {
            arm: sorted({s["has_checkpointed_spool"] for s in samples if s["arm"] == arm}) for arm in ("base", "head")},
        "stdout_identical_between_arms": {
            c: (len({(s["stdout_line"], s["cap_line"]) for s in samples if s["cell"] == c}) == 1) for c in cells},
        "stdout_line_per_cell": {
            c: sorted({(s["stdout_line"] or "", s["cap_line"] or "") for s in samples if s["cell"] == c}) for c in cells},
        "leftover_processes_before_kill_total": sum(s["leftover_before_kill"] for s in samples),
    }
    (out_dir / "raw.json").write_text(json.dumps(
        {"environment": environment, "loadlog": loadlog, "samples": samples}, indent=1))
    summary = {
        "probe": NAME,
        "rows": rows,
        "ctx_files": ctx_files,
        "environment": environment,
        "inputs": inputs,
        "checks": checks,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=1))
    print_table(rows)
    print(f"\nctx_files: {ctx_files}")
    print(f"checks: {checks['has_checkpointed_spool']} leftover={checks['leftover_processes_before_kill_total']}")
    print(f"wrote {out_dir / 'summary.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
