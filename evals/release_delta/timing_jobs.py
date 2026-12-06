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
    checked (``python -P -c 'import ctx'`` once per arm before the rounds,
    and in every worker and sample) to lie under that --src.  The parent process is stdlib-only, never imports
    ctx, and runs one arm at a time (no parallelism), alternating the order
    every round (base,head / head,base) with discarded warm-up rounds.

Verdict rule (same for every row)
    noise_floor = max over both arms of BOTH |median(first half) -
    median(second half)| and |median(even-index samples) - median(odd-index
    samples)| (samples in round order).  verdict is 'slower' or 'faster' only
    if |median(head) - median(base)| > 2 * noise_floor, else 'within noise'.
    For throughput rows (higher is better) the sign is inverted so 'slower'
    always means worse for the user.  Samples are paired by round, so each row
    also reports paired_median_delta (median of head - base per round) and
    frac_pairs_head_slower (fraction of rounds where head was worse).

How to run
    From the repo root:
        git fetch --tags origin
        git worktree add ../sj-v1.2.2 v1.2.2
        git worktree add ../sj-v1.3.0 v1.3.0
        <python> evals/release_delta/timing_jobs.py \\
            --base-src ../sj-v1.2.2/src --head-src ../sj-v1.3.0/src \\
            --out-dir <dir> [--samples 40] [--warmup 3] [--worker-reps 20]
    <python> must be a Python 3.11+ that has ctx's dependencies installed
    (e.g. pathspec): the arms reuse sys.executable, so the interpreter that
    launches the runner is the one that runs ctx.  Linux only (it reads /proc
    for the load average and for the leftover-process sweep).
    Defaults: 40 timed rounds, 3 warm-up rounds, 20 worker reps, 4 cells x 2
    arms.  The 100 MiB cell writes at least that much temp spool per sample,
    so run it on an otherwise idle machine with the disk space to spare.  Output: <out-dir>/timing_jobs/raw.json and
    summary.json.  Measured on a 4-core VM: a smoke run (--samples 4
    --warmup 1, all four cells) took 106 s; the default full run has not
    been timed on this edit.

Arm environment
    Each subprocess starts from os.environ minus every CTX_*, PYTHON*, XDG_*
    and GIT_* variable, then sets PATH (dirname(sys.executable) prepended),
    PYTHONPATH=<arm src>, PYTHONDONTWRITEBYTECODE=1, CTX_SEARCH_ENGINE=python,
    CTX_MAP_ENGINE=builtin, CTX_CODE_ENGINE=ast, and a fresh CTX_STATE_HOME,
    HOME and XDG_*_HOME under the sample's own temp directory.  Nothing else
    is added.  summary.json records ctx files relative to each arm's src and
    each arm's ctx.__version__ (no machine paths).  The runner exits non-zero
    if --base-src and --head-src are the same directory, if either subprocess
    step times out, or if the arms do not differ in the checkpointed spool
    (unless --allow-no-spool-delta); it warns if both versions are equal.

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
    if not Path(f).is_relative_to(Path(os.path.realpath(src))):
        raise RuntimeError(f"worker: ctx imported from {f}, not under {src}")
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
        "ctx_version": ctx.__version__,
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


ENV_DROP_PREFIXES = ("CTX_", "PYTHON", "XDG_", "GIT_")


def arm_env(src: str, state: Path, home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(ENV_DROP_PREFIXES)}
    path = env.get("PATH") or os.defpath
    exe_dir = os.path.dirname(sys.executable)
    if exe_dir:
        path = exe_dir + os.pathsep + path
    env.update({
        "PATH": path,
        "PYTHONPATH": src,
        "PYTHONDONTWRITEBYTECODE": "1",
        "CTX_SEARCH_ENGINE": "python",
        "CTX_MAP_ENGINE": "builtin",
        "CTX_CODE_ENGINE": "ast",
        "CTX_STATE_HOME": str(state),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
    })
    return env


def _killpg(p: subprocess.Popen) -> None:
    try:
        os.killpg(p.pid, signal.SIGKILL)  # child is its own session/group leader
    except OSError:
        pass


def run(step: str, cmd, env, cwd, timeout) -> tuple[subprocess.CompletedProcess, int]:
    """Run cmd in its own session; kill its whole group on timeout, error or non-zero exit."""
    t0 = time.perf_counter_ns()
    p = subprocess.Popen(cmd, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _killpg(p)
        p.kill()
        try:
            p.communicate(timeout=10)
        except subprocess.SubprocessError:
            pass
        raise SystemExit(f"step {step!r} timed out after {timeout}s: {' '.join(map(str, cmd))[:200]}")
    except BaseException:
        _killpg(p)
        p.kill()
        raise
    dt = time.perf_counter_ns() - t0
    if p.returncode != 0:
        _killpg(p)  # failure: do not leave grandchildren behind
    return subprocess.CompletedProcess(cmd, p.returncode, out, err), dt


def _scan_leftovers(needles) -> list[int]:
    """PIDs (not this process) whose cmdline contains any needle. Does not signal."""
    me = os.getpid()
    found: list[int] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return found
    for d in entries:
        if not d.isdigit() or int(d) == me:
            continue
        try:
            with open(f"/proc/{d}/cmdline", "rb") as fh:
                cl = fh.read().decode("utf-8", "replace")
        except OSError:
            continue
        if any(n in cl for n in needles):
            found.append(int(d))
    return found


def find_leftovers(*needles: str) -> int:
    """Count-only: live processes matching a needle (no signal sent)."""
    return len(_scan_leftovers(needles))


def kill_leftovers(*needles: str) -> int:
    """SIGKILL (group, then pid) any process whose cmdline contains a needle. Returns count."""
    my_pgid = os.getpgrp()
    pids = _scan_leftovers(needles)
    for pid in pids:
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
    return len(pids)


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
        p, _ = run("tool " + os.path.basename(argv[0]), argv, dict(os.environ), None, 30)
        return (p.stdout or "").strip()
    except (OSError, SystemExit):
        return ""


# ------------------------------------------------------------------ sample
def under_src(path: str, src: str) -> bool:
    return Path(path).is_relative_to(Path(os.path.realpath(src)))


def rel_to_src(path: str, src: str) -> str:
    return Path(path).relative_to(Path(os.path.realpath(src))).as_posix()


def make_dirs(root: Path, label: str) -> tuple[Path, Path, Path, Path]:
    sdir = root / f"{label}-{uuid.uuid4().hex[:8]}"
    ws, state, home = sdir / "ws", sdir / "state", sdir / "home"
    for d in (ws, state, home):
        d.mkdir(parents=True)
    return sdir, ws, state, home


def check_arm(arm: str, src: str, root: Path) -> tuple[str, str]:
    """Import ctx the way the arms do; return (file relative to src, __version__)."""
    sdir, ws, state, home = make_dirs(root, f"{arm}-check")
    try:
        env = arm_env(src, state, home)
        code = "import ctx,os,json;print(json.dumps([os.path.realpath(ctx.__file__), getattr(ctx, '__version__', None)]))"
        p, _ = run(f"{arm} import check", [sys.executable, "-P", "-c", code], env, str(ws), 60)
        if p.returncode != 0:
            raise SystemExit(f"{arm}: cannot import ctx from {src} with {sys.executable}: {p.stderr[-400:]}")
        f, ver = json.loads(p.stdout.strip().splitlines()[-1])
        if not under_src(f, src):
            raise SystemExit(f"{arm}: ctx imported from {f}, not under --src {src}")
        if not ver:
            raise SystemExit(f"{arm}: ctx at {f} has no __version__")
        return rel_to_src(f, src), ver
    finally:
        shutil.rmtree(sdir, ignore_errors=True)


def one_sample(arm: str, src: str, cell: str, root: Path, wreps: int) -> dict:
    mib, cap = CELLS[cell]
    sdir, ws, state, home = make_dirs(root, f"{arm}-{cell}")
    # ctx.toml pins the workspace root; cap only for the diagnostic cell.
    (ws / "ctx.toml").write_text("[store]\n" + (f"max_capture_bytes = {cap}\n" if cap else ""))
    env = arm_env(src, state, home)
    token = "TJPROBE" + uuid.uuid4().hex
    script = emitter_script(mib, token)
    py = sys.executable
    tag = f"{arm}/{cell}"
    rec: dict = {"arm": arm, "cell": cell, "size_mib": mib}
    try:
        t_e2e0 = time.perf_counter_ns()
        p, t_launch = run(f"launch {tag}", [py, "-m", "ctx", "run", "--bg", "--", py, "-c", script], env, str(ws), 120)
        if p.returncode != 0:
            raise RuntimeError(f"launch rc={p.returncode} {p.stderr[-400:]}")
        m = re.search(r"ctx job:([0-9a-f]{12})", p.stdout)
        if not m:
            raise RuntimeError("no job id: " + p.stdout[:300])
        job_id = m.group(1)
        p, t_wait = run(f"wait {tag}", [py, "-m", "ctx", "job", job_id, "--wait", "--timeout", "300"], env, str(ws), 330)
        t_e2e1 = time.perf_counter_ns()
        wait_end_wall = time.time()
        wait_out = p.stdout
        lines = wait_out.splitlines()
        if p.returncode != 0 or not lines or "finalized" not in lines[0]:
            raise RuntimeError(f"wait rc={p.returncode} out={wait_out[:300]} err={p.stderr[-300:]}")
        # the product's own manifest of the job
        jd = next(state.glob("workspaces/*/audit/jobs/" + job_id), None)
        if jd is None:
            raise RuntimeError(f"no job dir for job {job_id} under {state}")
        meta = json.loads((jd / "meta.json").read_text())
        if not (meta["state"] == "done" and meta["exitCode"] == 0):
            raise RuntimeError(f"job {job_id} not done/exit 0: {meta}")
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
        p, t_stat = run(f"status {tag}", [py, "-m", "ctx", "job", job_id], env, str(ws), 120)
        if p.returncode != 0:
            raise RuntimeError(f"status rc={p.returncode} {p.stderr[-300:]}")
        rec["status_cli_ns"] = t_stat
        # finished-job read, in-process (arm's own PYTHONPATH)
        p, _ = run(f"worker {tag}", [py, "-P", os.path.abspath(__file__), "--worker", str(ws), job_id, str(wreps), src],
                   env, str(ws), 120)
        if p.returncode != 0:
            raise RuntimeError(f"worker rc={p.returncode} {p.stderr[-400:]}")
        w = json.loads(p.stdout.strip().splitlines()[-1])
        if not under_src(w["ctx_file"], src):
            raise RuntimeError(f"worker ctx {w['ctx_file']} not under {src}")
        rec["worker_ctx_file_rel"] = rel_to_src(w["ctx_file"], src)
        rec["ctx_version"] = w["ctx_version"]
        rec["has_checkpointed_spool"] = w["has_checkpointed_spool"]
        rec["job_status_ns_median"] = statistics.median(w["job_status_ns"])
        rec["finalize_cached_ns_median"] = statistics.median(w["finalize_cached_ns"])
        # recorded, not gated: the supervisor may still be exiting just after
        # wait returns. kill_leftovers below removes whatever is left either way.
        rec["leftover_before_kill"] = find_leftovers(token, str(sdir))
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


def parity_median_diff(xs):
    if len(xs) < 2:
        return 0.0
    return abs(statistics.median(xs[0::2]) - statistics.median(xs[1::2]))


def make_row(cell: str, key: str, a: dict[int, float], b: dict[int, float]) -> dict:
    """a, b: round -> value for base, head (round order = time order)."""
    unit, _, lower_better = METRICS[key]
    av = [a[r] for r in sorted(a)]
    bv = [b[r] for r in sorted(b)]
    ma, mb = statistics.median(av), statistics.median(bv)
    nf_halves = max(half_median_diff(av), half_median_diff(bv))
    nf_parity = max(parity_median_diff(av), parity_median_diff(bv))
    nf = max(nf_halves, nf_parity)
    d = mb - ma
    pct = 100 * d / ma if ma else float("nan")
    if abs(d) > 2 * nf:
        worse = (d > 0) == lower_better
        verdict = "slower" if worse else "faster"
    else:
        verdict = "within noise"
    common = sorted(set(a) & set(b))
    diffs = [b[r] - a[r] for r in common]
    head_worse = [(x > 0) == lower_better for x in diffs if x != 0]
    return {
        "name": f"{cell}:{key}",
        "unit": unit,
        "base_median": ma,
        "base_p90": p90(av),
        "head_median": mb,
        "head_p90": p90(bv),
        "delta_ms_or_unit": d,
        "delta_pct": pct,
        "noise_floor": nf,
        "noise_floor_halves": nf_halves,
        "noise_floor_parity": nf_parity,
        "paired_median_delta": statistics.median(diffs) if diffs else None,
        "frac_pairs_head_slower": (sum(head_worse) / len(diffs)) if diffs else None,
        "verdict": verdict,
        "samples": f"{len(av)}+{len(bv)}",
    }


def build_rows(samples: list[dict], cells: list[str]) -> list[dict]:
    rows = []
    for cell in cells:
        for key, (_, fn, _) in METRICS.items():
            ser = {arm: {s["round"]: fn(s) for s in samples if s["arm"] == arm and s["cell"] == cell}
                   for arm in ("base", "head")}
            rows.append(make_row(cell, key, ser["base"], ser["head"]))
    return rows


def print_table(rows: list[dict]) -> None:
    hdr = f"{'row':36s} {'unit':5s} {'base med':>10s} {'base p90':>10s} {'head med':>10s} {'head p90':>10s}" \
          f" {'delta':>10s} {'delta%':>7s} {'noise':>9s} {'pairmed':>10s} {'slow%':>6s}  verdict"
    print(hdr)
    print("-" * len(hdr))
    for r in rows:
        pm = r["paired_median_delta"]
        fr = r["frac_pairs_head_slower"]
        print(f"{r['name']:36s} {r['unit']:5s} {r['base_median']:10.4g} {r['base_p90']:10.4g}"
              f" {r['head_median']:10.4g} {r['head_p90']:10.4g} {r['delta_ms_or_unit']:+10.4g}"
              f" {r['delta_pct']:+6.1f}% {r['noise_floor']:9.3g}"
              f" {('%+10.4g' % pm) if pm is not None else 'n/a':>10s}"
              f" {('%5.0f%%' % (100 * fr)) if fr is not None else '   n/a':>6s}  {r['verdict']}")


# --------------------------------------------------------------------- main
def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        return worker_main(sys.argv[2:])
    if sys.platform != "linux" or not os.path.isdir("/proc"):
        raise SystemExit("timing_jobs.py needs Linux: it reads /proc to find and kill leftover job processes")
    ap = argparse.ArgumentParser(description="Release-delta timing eval: background-job capture, base vs head tree.")
    ap.add_argument("--base-src", required=True, help="BASE tree's src directory (contains ctx/)")
    ap.add_argument("--head-src", required=True, help="HEAD tree's src directory (contains ctx/)")
    ap.add_argument("--out-dir", required=True, help="output directory; data goes under <out-dir>/timing_jobs/")
    ap.add_argument("--samples", type=int, default=40, help="timed rounds per arm per cell (default 40)")
    ap.add_argument("--warmup", type=int, default=3, help="discarded warm-up rounds (default 3)")
    ap.add_argument("--worker-reps", type=int, default=20, help="in-process calls per sample (default 20)")
    ap.add_argument("--cells", default=",".join(CELLS), help="comma list of cells (default: all)")
    ap.add_argument("--allow-no-spool-delta", action="store_true",
                    help="do not fail when base lacks / head has not the checkpointed spool (other tag pairs)")
    a = ap.parse_args()
    cells = [c for c in a.cells.split(",") if c]
    if not cells:
        ap.error("--cells is empty")
    if len(set(cells)) != len(cells):
        ap.error("--cells has duplicates")
    for c in cells:
        if c not in CELLS:
            ap.error(f"unknown cell {c!r}; choose from {', '.join(CELLS)}")
    if a.samples < 2:
        ap.error("--samples must be >= 2")
    if a.warmup < 0:
        ap.error("--warmup must be >= 0")
    if a.worker_reps < 1:
        ap.error("--worker-reps must be >= 1")
    srcs = {"base": os.path.realpath(a.base_src), "head": os.path.realpath(a.head_src)}
    if srcs["base"] == srcs["head"]:
        raise SystemExit(f"--base-src and --head-src are the same directory: {srcs['base']}")
    for arm, sp in srcs.items():
        if not os.path.isfile(os.path.join(sp, "ctx", "__init__.py")):
            raise SystemExit(f"--{arm}-src {sp} has no ctx/__init__.py")
    out_dir = Path(a.out_dir).resolve() / NAME
    out_dir.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix=NAME + "_"))
    git = shutil.which("git")
    stat = shutil.which("stat")
    token_roots = [str(root)]

    loadlog: list = []
    samples: list[dict] = []
    arm_ctx: dict[str, tuple[str, str]] = {}
    t_start = time.time()
    try:
        for arm in ("base", "head"):
            arm_ctx[arm] = check_arm(arm, srcs[arm], root)
        if arm_ctx["base"][1] == arm_ctx["head"][1]:
            print(f"WARNING: both arms report ctx.__version__ {arm_ctx['base'][1]}", file=sys.stderr, flush=True)
        load_before = wait_for_quiet(loadlog, "before")
        total_rounds = a.warmup + a.samples
        for r in range(total_rounds):
            timed = r >= a.warmup
            order = ["base", "head"] if r % 2 == 0 else ["head", "base"]
            for cell in cells:
                for arm in order:
                    rec = one_sample(arm, srcs[arm], cell, root, a.worker_reps)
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
    ctx_files: dict[str, str] = {}
    ctx_versions: dict[str, str] = {}
    for arm in ("base", "head"):
        rels = {s["worker_ctx_file_rel"] for s in samples if s["arm"] == arm} | {arm_ctx[arm][0]}
        vers = {s["ctx_version"] for s in samples if s["arm"] == arm} | {arm_ctx[arm][1]}
        if len(rels) != 1 or len(vers) != 1:
            raise RuntimeError(f"{arm}: inconsistent ctx file/version across samples: {sorted(rels)} {sorted(vers)}")
        ctx_files[arm] = rels.pop()
        ctx_versions[arm] = vers.pop()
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
    spool = {arm: sorted({s["has_checkpointed_spool"] for s in samples if s["arm"] == arm}) for arm in ("base", "head")}
    same_out = {c: (len({(s["stdout_line"], s["cap_line"]) for s in samples if s["cell"] == c}) == 1) for c in cells}
    spool_delta = spool["base"] == [False] and spool["head"] == [True]
    checks = {
        "has_checkpointed_spool": spool,
        "arms_differ_in_checkpointed_spool": spool_delta,
        "versions_equal": ctx_versions["base"] == ctx_versions["head"],
        "stdout_identical_between_arms": same_out,
        "stdout_line_per_cell": {
            c: sorted({(s["stdout_line"] or "", s["cap_line"] or "") for s in samples if s["cell"] == c}) for c in cells},
        "leftover_processes_before_kill_total": sum(s["leftover_before_kill"] for s in samples),
    }
    problems = []
    if not spool_delta and not a.allow_no_spool_delta:
        problems.append(f"arms do not differ in the checkpointed spool (base {spool['base']}, head {spool['head']})")
    if not all(same_out.values()):
        problems.append(f"stdout/capture digest differs between samples/arms: {[c for c, v in same_out.items() if not v]}")
    checks["arms_valid"] = not problems
    checks["problems"] = problems
    summary = {
        "probe": NAME,
        "rows": rows,
        "ctx_files": ctx_files,
        "ctx_versions": ctx_versions,
        "environment": environment,
        "inputs": inputs,
        "checks": checks,
    }
    # raw.json may hold machine paths; write it first so a leak below keeps the samples
    (out_dir / "raw.json").write_text(json.dumps(
        {"environment": environment, "loadlog": loadlog, "samples": samples}, indent=1))
    text = json.dumps(summary, indent=1)
    for leak in (srcs["base"], srcs["head"], str(root)):
        if leak in text:
            raise RuntimeError(f"summary.json would contain a machine path ({leak})")
    (out_dir / "summary.json").write_text(text)
    print_table(rows)
    print(f"\nctx_files: {ctx_files}  versions: {ctx_versions}")
    print(f"checks: spool={spool} leftover={checks['leftover_processes_before_kill_total']} arms_valid={checks['arms_valid']}")
    print(f"wrote {out_dir / 'summary.json'}")
    if problems:
        for pr in problems:
            print("FAIL: " + pr, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
