#!/usr/bin/env python3
"""Wall clock: what each rescue trigger costs per proxied request, in ONE source tree.

What it measures
    RescueState.maybe_rescue's wall time on every request of rescue_1m's seeded
    360-turn session (about 900K raw prompt tokens, a 3.6 MB body, at the last
    request), in four modes, each with its own RescueState and state dir:
      threshold_70   RescueState(dir, 70): the default trigger (`--rescue-pct 70`)
      break_even_70  RescueState(dir, 70, break_even=True) (`--rescue-break-even`)
      break_even_0   RescueState(dir, 0, break_even=True): dead content only
      parse_only     json.loads of the same body: the floor any rewriting mode pays
    All four are timed on the same request one after the other, the order
    rotating every request, so drift in machine load hits them alike. The window
    percentage handed to each mode is its own previous rewritten prompt (bytes / 4)
    over the 200K working budget, as the proxy would see it. Break-even modes run
    on a synthetic clock, 20 s per request, so the cache never goes cold.
    The whole session is replayed --samples times (fresh state each time); each
    request's time is the median over the samples. Rows: median and p95 over all
    requests and over the last 60 (the largest bodies), and the median of the
    paired per-request differences against threshold_70.

    Why a separate runner: rescue_1m records per-request time too, but with three
    cells in parallel; this one runs alone, in one worker process (whose blob
    archiving uses up to 8 threads, as in the proxy), after waiting for a quiet
    machine (1-minute load average at most 1.5, at most 3 minutes, recorded).

How to run
    From the repo root, with a Python 3.11+ that has ctx's dependencies:
        python evals/release_delta/timing_rescue_trigger.py --head-src src --out-dir <dir> [--samples 3]
    The worker runs in a clean environment (rescue_1m's arm environment:
    PYTHONPATH=<head src>, fresh HOME/TMPDIR/CTX_STATE_HOME, inherited CTX_*,
    PYTHON*, XDG_*, GIT_* dropped) and fails if ctx is not imported from --head-src,
    or if that tree's RescueState has no break_even option.
    Writes <out-dir>/timing_rescue_trigger/{raw,summary}.json and prints the rows.

Limits
    One tree, one machine; the synthetic session is rescue_1m's (tool mix and
    sizes are assumptions). Request bodies are built in the worker before timing
    starts and are not part of any measurement.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

NAME = "timing_rescue_trigger"
MODES = ("threshold_70", "break_even_70", "break_even_0", "parse_only")
WORKING_BUDGET = 200_000
LAST_N = 60
QUIET_LOAD = 1.5
QUIET_WAIT_S = 180
WORKER_TIMEOUT_S = 3600


def _rescue_1m():
    path = Path(__file__).with_name("rescue_1m.py")
    spec = importlib.util.spec_from_file_location("rescue_1m_for_timing", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def worker(out_path: str, samples: int, turns: int) -> None:
    import inspect

    import ctx
    from ctx.rescue import RescueState
    from ctx.sessiondir import LEDGER_DIR_NAME

    if "break_even" not in inspect.signature(RescueState).parameters:
        raise RuntimeError("this tree's RescueState has no break_even option")
    r1m = _rescue_1m()
    structure = r1m.build_structure(r1m.SEED, turns)
    _scale, msgs = r1m.calibrate(structure)
    system = r1m._Text(r1m.SEED + 2).lines(r1m.SYSTEM_BYTES, numbered=False, tag="system")
    model = "claude-sonnet-5-5"
    bodies = [r1m.request_body(model, system, msgs[: 1 + 2 * k], cache_mark=True) for k in range(1, turns + 1)]

    per_sample: list[dict[str, list[int]]] = []
    for s in range(samples):
        root = Path(tempfile.mkdtemp(prefix="rescue-trigger-ws-"))
        clock = [0.0]
        states = {}
        for mode in MODES[:3]:
            d = root / mode / LEDGER_DIR_NAME / "proxy"
            d.mkdir(parents=True)
            if mode == "threshold_70":
                states[mode] = RescueState(d, 70.0)
            else:
                pct = 70.0 if mode == "break_even_70" else 0.0
                states[mode] = RescueState(d, pct, break_even=True, clock=lambda: clock[0])
        pct_in: dict[str, float | None] = {m: None for m in MODES}
        times: dict[str, list[int]] = {m: [] for m in MODES}
        for k, body in enumerate(bodies):
            clock[0] += 20.0
            order = MODES[k % len(MODES):] + MODES[: k % len(MODES)]
            for mode in order:
                if mode == "parse_only":
                    t0 = time.perf_counter_ns()
                    json.loads(body)
                    times[mode].append(time.perf_counter_ns() - t0)
                    continue
                t0 = time.perf_counter_ns()
                out, _n = states[mode].maybe_rescue(body, pct_in[mode])
                times[mode].append(time.perf_counter_ns() - t0)
                pct_in[mode] = 100.0 * (len(out) // 4) / WORKING_BUDGET
        for st in states.values():
            st.close()
        per_sample.append(times)
        print(f"sample {s + 1}/{samples} done", file=sys.stderr, flush=True)
    Path(out_path).write_text(json.dumps({
        "ctx_file": ctx.__file__, "ctx_version": ctx.__version__, "turns": turns,
        "body_bytes": [len(b) for b in bodies], "samples": per_sample,
    }))


def _p95(xs: list[float]) -> float:
    s = sorted(xs)
    return s[min(len(s) - 1, (len(s) * 95) // 100)]


def summarize(raw: dict) -> list[dict]:
    n = len(raw["body_bytes"])
    med = {m: [statistics.median(sample[m][i] for sample in raw["samples"]) / 1e6 for i in range(n)]
           for m in MODES}
    rows = []
    for m in MODES:
        for label, xs in (("all requests", med[m]), (f"last {LAST_N} requests", med[m][-LAST_N:])):
            rows.append({"name": f"maybe_rescue, {m}, {label}", "unit": "ms",
                         "median": round(statistics.median(xs), 2), "p95": round(_p95(xs), 2)})
    for m in ("break_even_70", "break_even_0"):
        for label, lo in (("all requests", 0), (f"last {LAST_N} requests", n - LAST_N)):
            diffs = [med[m][i] - med["threshold_70"][i] for i in range(max(0, lo), n)]
            rows.append({"name": f"{m} minus threshold_70 (paired), {label}", "unit": "ms",
                         "median": round(statistics.median(diffs), 2), "p95": round(_p95(diffs), 2)})
    return rows


def main() -> None:
    ap = argparse.ArgumentParser(description="maybe_rescue wall time per request, by trigger, one tree")
    ap.add_argument("--head-src", help="the tree's src directory (contains the ctx package)")
    ap.add_argument("--out-dir")
    ap.add_argument("--samples", type=int, default=3)
    ap.add_argument("--turns", type=int, default=360, help="session length; other values are for smoke tests")
    ap.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--wout", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if sys.version_info < (3, 11):
        raise SystemExit("needs Python 3.11 or newer")
    if a.worker:
        worker(a.wout, a.samples, a.turns)
        return
    if not (a.head_src and a.out_dir):
        ap.error("--head-src and --out-dir are required")
    if a.samples < 1 or a.turns <= LAST_N:
        ap.error(f"--samples must be >= 1 and --turns > {LAST_N}")
    src = os.path.abspath(a.head_src)
    if not os.path.isfile(os.path.join(src, "ctx", "__init__.py")):
        ap.error(f"--head-src {src!r} has no ctx/__init__.py")
    r1m = _rescue_1m()
    out = Path(os.path.abspath(a.out_dir)) / NAME
    out.mkdir(parents=True, exist_ok=True)

    load_before = r1m._load()
    waited = 0
    while load_before and load_before[0] > QUIET_LOAD and waited < QUIET_WAIT_S:
        time.sleep(10)
        waited += 10
        load_before = r1m._load()
    quiet = not load_before or load_before[0] <= QUIET_LOAD
    if not quiet:
        print(f"warning: 1-minute load average still {load_before[0]} after {waited}s", file=sys.stderr)

    home = tempfile.mkdtemp(prefix="rescue-trigger-home-")
    raw_path = out / "raw.json"
    t0 = time.time()
    r1m._run("worker", [sys.executable, "-P", os.path.abspath(__file__), "--worker", "--wout", str(raw_path),
                        "--samples", str(a.samples), "--turns", str(a.turns)],
             r1m._arm_env(src, home), WORKER_TIMEOUT_S, cwd=home)
    raw = json.loads(raw_path.read_text())
    ctx_file = r1m._rel_under(raw["ctx_file"], src, "worker")
    rows = summarize(raw)
    summary = {
        "probe": NAME, "rows": rows, "ctx_file": ctx_file, "ctx_version": raw["ctx_version"],
        "inputs": {"turns": raw["turns"], "samples": a.samples, "modes": list(MODES),
                   "working_budget": WORKING_BUDGET, "last_n": LAST_N,
                   "max_body_bytes": max(raw["body_bytes"])},
        "environment": dict(r1m._environment(load_before), quiet_wait_s=waited, quiet=quiet),
        "runtime_s": round(time.time() - t0, 1),
    }
    r1m._no_abs_paths(summary)
    (out / "summary.json").write_text(json.dumps(summary, indent=1))
    w = max(len(r["name"]) for r in rows)
    print(f"{'name':<{w}}  unit  {'median':>8}  {'p95':>8}")
    for r in rows:
        print(f"{r['name']:<{w}}  {r['unit']:<4}  {r['median']:>8.2f}  {r['p95']:>8.2f}")
    print(f"\nctx {raw['ctx_version']} ({ctx_file}); summary: {out / 'summary.json'}")


if __name__ == "__main__":
    main()
